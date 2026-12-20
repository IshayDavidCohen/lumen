"""The bounded execution loop (LLM_PROTOCOL.md).

  resolve scope -> prompt -> model -> parse -> policy -> act -> observe -> ...

Ends when:
  - the model finishes (final_answer, or query_and_plot with a valid chart): completed;
  - the investigation budget runs out (SQL queries or model calls), or two
    steps in a row make no progress: one reserved model call summarizes the
    evidence so far, and the answer says it is incomplete (decision 3);
  - the response format is still invalid after max_format_repairs: failed;
  - the deadline passes: failed;
  - the user cancels: the worker cancels this task; nothing is written.

Every terminal write is fenced (infra/execution_repository.py), so nothing lands after cancellation.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import ValidationError

from ..config import Settings, backoff
from ..domain.catalog import Catalog
from ..domain.errors import ProviderError, ScopeError, SqlFailed, Unavailable
from ..domain.models import Content, Job, Outcome, Result, Scope, Turn
from . import prompt
from .charts import ChartRejected, bind
from .ports import Analytics, BatchAuthorizer, Executions, ModelProvider
from .protocol import ALLOWED_ACTIONS, Artifact, ExecuteSql, FinalAnswer, ModelFigure, QueryAndPlot, parse_action
from .sql_guard import SqlRejected, check_sql

log = logging.getLogger(__name__)

STAGES = {"normal": "Writing answer", "graph": "Building chart", "analyze": "Querying data"}
INCOMPLETE = "This answer is incomplete: the investigation stopped before it finished."
SUMMARY = ("budget exhausted. Do not query again. Reply with final_answer: summarize only the evidence "
           "in the observations above and say what remains unknown.")


class Lost(Exception):
    """Ownership lost: cancelled, failed by the sweep, or lease expired."""


class Failed(Exception):
    """Ends the execution as failed. The message is shown to the user."""


def _format_error(exc: ValidationError) -> str:
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ()))
    return f"{where}: {first.get('msg', 'invalid')}" if where else first.get("msg", "invalid JSON")


def _with_coverage(text: str, gaps: list[str]) -> str:
    if not gaps:
        return text
    note = "Coverage: " + " ".join(gaps)
    return f"{text}\n\n{note}" if text else note


class Run:
    """State of one execution."""

    def __init__(self, job: Job, scope: Scope, settings: Settings):
        self.job = job
        self.scope = scope
        self.settings = settings
        self.sql_left = settings.sql_budget[job.mode]
        self.calls_left = settings.model_call_budget[job.mode]
        self.repairs = 0
        self.stalls = 0
        self.summarizing = False
        self.results: dict[str, Result] = {}
        self.ran: dict[str, str] = {}  # normalized SQL -> result_id
        self.queries: list[dict[str, Any]] = []
        self.charts: list[dict[str, Any]] = []  # trace: what follow-ups may re-query
        # Analyses relevant to the investigation, for the coverage disclosure: every approved
        # relation a query referenced (even one that failed or returned nothing) and every
        # approved relation the request names.
        words = set(re.findall(r"[a-z0-9_]+", job.request.lower()))
        self.relevant: set[str] = {name for name in scope.relations if name in words}
        self.messages: list[dict[str, str]] = []

    def observe(self, payload: dict[str, Any]) -> None:
        self.messages.append({"role": "user", "content": prompt.observation(payload, self.sql_left, self.calls_left)})

    def reject(self, error: str, *, stall: bool = False) -> None:
        self.stalls = self.stalls + 1 if stall else 0
        self.observe({"error": error})


class Orchestrator:
    def __init__(self, executions: Executions, analytics: Analytics, provider: ModelProvider,
                 authorizer: BatchAuthorizer, catalog: Catalog, settings: Settings):
        self._executions = executions
        self._analytics = analytics
        self._provider = provider
        self._authz = authorizer
        self._catalog = catalog
        self._settings = settings

    async def run(self, job: Job) -> Outcome:
        """Runs to a terminal state, unless ownership is lost. Every write is fenced
        (infra/execution_repository.py), so after a cancellation or an expired lease nothing is written.
        Any unexpected error, including before the first stage update, fails the
        execution now rather than leaving it to the sweep. CancelledError
        propagates (the worker's monitor, or a shutdown)."""
        try:
            async with asyncio.timeout(self._settings.execution_deadline_s):
                if not await self._executions.set_stage(job, STAGES[job.mode]):
                    raise Lost
                content, trace = await self._investigate(job)
        except Lost:
            log.info("execution %s: no longer owned, stopping", job.execution_id)
            return Outcome.LOST
        except TimeoutError:
            error = (f"Timed out after {self._settings.execution_deadline_s} s. "
                     "Coverage is incomplete; try a narrower question.")
        except (Failed, ProviderError, ScopeError) as exc:
            error = str(exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("execution %s failed", job.execution_id)
            error = "Something went wrong while preparing the reply."
        else:
            return await self._persist(job, "completed", lambda: self._executions.complete(job, content, trace))
        return await self._persist(job, "failed", lambda: self._executions.fail(job, error))

    async def _persist(self, job: Job, status: str, write: Callable[[], Awaitable[bool]]) -> Outcome:
        """The terminal write, retried with backoff on transient database errors
        (up to persist_attempts) without repeating any inference: the response is
        already computed. Each attempt is fenced, so it lands only while this
        claim still owns a live lease; cancellation and expiry still win. A
        write whose commit outcome is unknown is resolved with written()."""
        s = self._settings
        for attempt in range(s.persist_attempts):
            try:
                if await write():
                    return Outcome.SAVED
                # Fenced out, or an earlier attempt committed after all.
                return Outcome.SAVED if await self._executions.written(job, status) else Outcome.LOST
            except Unavailable as exc:
                if attempt + 1 == s.persist_attempts:
                    log.error("execution %s: result not saved after %d attempts (%s); the sweep will fail it",
                              job.execution_id, s.persist_attempts, type(exc).__name__)
                    break
                delay = backoff(attempt, s.retry_backoff_initial_s, s.retry_backoff_max_s)
                log.warning("execution %s: saving the result failed (%s); retrying in %.1f s",
                            job.execution_id, type(exc).__name__, delay)
                await asyncio.sleep(delay)
        return Outcome.UNSAVED

    async def _check(self, job: Job) -> None:
        """Between analytical operations: stop if cancelled or the lease is gone."""
        if not await self._executions.owns(job):
            raise Lost

    async def _scope(self, job: Job) -> Scope:
        readable = await self._authz.readable(job.owner_id, job.batch_ids)
        revoked = [b for b in job.batch_ids if b not in readable]
        if revoked:
            raise Failed(f"You no longer have access to {', '.join(revoked)}.")
        return await self._analytics.load_scope(self._catalog, job.batch_ids)

    async def _history(self, job: Job) -> list[Turn]:
        """The latest prompt_history_turns earlier turns the user can still read.
        (prompt.py then keeps only those within the current selection.)"""
        limit = self._settings.prompt_history_turns
        if limit <= 0:
            return []
        turns = await self._executions.history(job, limit * 2)
        readable = await self._authz.readable(job.owner_id, {b for t in turns for b in t.batch_ids})
        return [t for t in turns if set(t.batch_ids) <= readable][-limit:]

    async def _investigate(self, job: Job) -> tuple[dict[str, Any], dict[str, Any]]:
        scope = await self._scope(job)
        run = Run(job, scope, self._settings)
        turns = await self._history(job)
        context = prompt.build_context(job.mode, job.request, scope, turns, run.sql_left, run.calls_left)
        run.messages = prompt.initial_messages(context)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.execution_deadline_s

        while True:
            if run.stalls >= 2 or run.calls_left <= 1:
                if run.summarizing:
                    raise Failed("Ran out of steps before finishing.")
                run.summarizing = True
                run.calls_left = min(run.calls_left, 1)
                run.messages.append({"role": "user", "content": prompt.service(SUMMARY)})
            await self._check(job)
            timeout = max(1.0, min(self._settings.model_timeout_s, deadline - loop.time()))
            text = await self._provider.complete(run.messages, timeout=timeout)
            run.calls_left -= 1
            run.messages.append({"role": "assistant", "content": text})

            try:
                action = parse_action(text)
            except ValidationError as exc:
                if run.summarizing or run.repairs >= self._settings.max_format_repairs:
                    raise Failed("The model returned an invalid response.") from None
                run.repairs += 1
                run.messages.append({"role": "user", "content": prompt.service(
                    f"invalid response ({_format_error(exc)}). Reply with exactly one JSON object: "
                    f"one of {', '.join(sorted(ALLOWED_ACTIONS[job.mode]))}.")})
                continue

            if action.action not in ALLOWED_ACTIONS[job.mode] or (run.summarizing and action.action != "final_answer"):
                allowed = ["final_answer"] if run.summarizing else sorted(ALLOWED_ACTIONS[job.mode])
                run.reject(f"{action.action} is not allowed now. Allowed: {', '.join(allowed)}.", stall=True)
                continue

            if isinstance(action, ExecuteSql):
                await self._query(run, action.sql)
            elif isinstance(action, QueryAndPlot):
                result = await self._query(run, action.sql, reuse=True)
                if result is not None and result.empty:
                    # Deterministic, no further model call (decision 4). Only for a genuinely
                    # empty result: a truncated one with no rows goes to bind, which rejects it.
                    text = f"No rows matched, so there is nothing to plot. Query: {result.note}"
                    gaps = run.scope.coverage_gaps(sorted(result.relations | run.relevant))
                    return self._accepted(run, {"text": _with_coverage(text, gaps), "artifacts": []}, [])
                if result is not None:
                    bound = self._chart(run, action.figure, result)
                    if bound is not None and (done := self._accepted(run, {"text": "", "artifacts": [bound[0]]},
                                                                     [bound[1]])):
                        return done
            elif isinstance(action, FinalAnswer):
                done = self._final(run, action)
                if done is not None:
                    return done

    # ── Actions ──

    async def _query(self, run: Run, sql: str, *, reuse: bool = False) -> Result | None:
        """Run one query and observe it. reuse: a query that already ran returns its
        result (query_and_plot correcting only its figure) instead of a no-progress rejection."""
        try:
            checked, rejection = check_sql(sql, frozenset(run.scope.relations)), ""
        except SqlRejected as exc:
            checked, rejection = None, str(exc)
        if reuse and checked is not None and checked.normalized in run.ran:
            return run.results[run.ran[checked.normalized]]
        if run.sql_left <= 0:
            run.calls_left = min(run.calls_left, 1)  # go straight to the summary
            run.observe({"error": "No SQL queries left."})
            return None
        run.sql_left -= 1  # rejected attempts count too
        if checked is None:
            run.reject(rejection)
            return None
        run.relevant.update(checked.relations)
        if checked.normalized in run.ran:
            run.reject(f"This query already ran as {run.ran[checked.normalized]}. Use that result.", stall=True)
            return None
        result_id = f"r{len(run.results) + 1}"
        await self._check(run.job)
        try:
            result = await self._analytics.run(checked, run.scope, result_id)
        except SqlFailed as exc:
            run.reject(str(exc))
            return None
        run.results[result_id] = result
        run.ran[checked.normalized] = result_id
        run.queries.append({"result_id": result_id, "sql": checked.text})
        run.stalls = 0
        run.observe(result.preview(self._settings.preview_max_rows, self._settings.preview_max_bytes))
        return result

    def _chart(self, run: Run, figure: ModelFigure, result: Result) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(chart, trace entry), or None after a rejection. The entry is kept only
        if the reply carrying the chart is accepted."""
        note = result.note
        if run.job.mode != "normal":
            # The analyses this query read, and those the request named but it did not.
            note = " ".join([note, *run.scope.coverage_gaps(sorted(result.relations | run.relevant))])
        try:
            chart = bind(figure, result, note=note, max_points=self._settings.chart_max_points,
                         max_bytes=self._settings.chart_max_bytes)
        except ChartRejected as exc:
            run.reject(str(exc))
            return None
        return chart, {"sql": result.sql, "figure": figure.model_dump(), "batch_ids": chart["batch_ids"],
                       "note": chart["note"]}

    def _final(self, run: Run, action: FinalAnswer) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if run.job.mode == "normal" and action.artifacts:
            run.reject("Normal mode cannot attach figures.", stall=True)
            return None
        charts, entries, omitted = [], [], []
        for artifact in action.artifacts:
            result = run.results.get(artifact.result_id)
            if result is not None and result.empty:
                omitted.append(f"A chart for {artifact.result_id} was omitted: its query returned no rows.")
                continue
            bound = self._artifact(run, artifact, result)
            if bound is None:
                if run.summarizing:
                    omitted.append(f"A chart for {artifact.result_id} was omitted: it could not be drawn.")
                    continue  # last call: answer without the broken figure
                return None
            charts.append(bound[0])
            entries.append(bound[1])
        text = " ".join([action.content, *omitted])
        if run.summarizing:
            text = f"{text}\n\n{INCOMPLETE}"
        if run.job.mode != "normal" and run.relevant:
            text = _with_coverage(text, run.scope.coverage_gaps(sorted(run.relevant)))
        content: dict[str, Any] = {"text": text, "artifacts": charts}
        if action.options:
            content["options"] = action.options
        return self._accepted(run, content, entries)

    def _artifact(self, run: Run, artifact: Artifact, result: Result | None) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if result is None:
            known = ", ".join(run.results) or "none"
            run.reject(f"Unknown result {artifact.result_id}. Results from this reply: {known}.")
            return None
        return self._chart(run, artifact.figure, result)

    def _accepted(self, run: Run, content: dict[str, Any],
                  entries: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The reply as stored and served: validated against the HTTP Content type
        first, so a completed reply can never make the conversation unreadable.
        Only now do its charts enter the trace."""
        try:
            Content.model_validate(content)
        except ValidationError as exc:
            run.reject(f"The reply is invalid ({_format_error(exc)}).")
            return None
        run.charts.extend(entries)
        return content, self._trace(run)

    @staticmethod
    def _trace(run: Run) -> dict[str, Any]:
        return {"queries": run.queries, "charts": run.charts}
