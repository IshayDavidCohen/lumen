"""The investigation loop (LLM_PROTOCOL.md): one question in, one validated reply out.

  prompt -> model -> parse -> policy -> act -> observe -> ... -> reply

    reply = investigate(question, mode, history, scope,
                        complete=llm.complete, analytics=analytics, limits=limits,
                        checkpoint=lambda: None)

  complete(messages, timeout_s) -> str   one model response (ProviderError if it cannot answer)
  analytics                              context and scoped queries (analytics.py)
  checkpoint()                           called before every model call and query; raises
                                         Stopped once the execution is cancelled or no
                                         longer owned. Pass lambda: None outside an execution.

Actions (protocol.py): execute_sql runs a guarded query and shows the model a
bounded preview; query_and_plot binds a chart to its result; final_answer
validates the text and any charts it cites. Ends when:
  - the model finishes: returns Reply(content, trace);
  - the query or model-call budget runs out, or two steps in a row make no
    progress: one reserved call summarizes the evidence, marked incomplete;
  - the format is still invalid after max_format_repairs, or the deadline
    passes, or the model fails: raises Failed (the message is for the user).

No database, queue, credential or transaction is touched here.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from ..domain import BATCH_COLUMN, Content, Failed, Limits, ProviderError, Result, Scope, ScopeError, SqlFailed, Turn
from . import prompt
from .analytics import Analytics
from .charts import ChartRejected, bind
from .protocol import ALLOWED_ACTIONS, Artifact, ExecuteSql, FinalAnswer, ModelFigure, QueryAndPlot, parse_action
from .sql_guard import CheckedSql, SqlRejected, check_sql, describe

INCOMPLETE = "This answer is incomplete: the investigation stopped before it finished."
SUMMARY = ("budget exhausted. Do not query again. Reply with final_answer: summarize only the evidence "
           "in the observations above and say what remains unknown.")

Complete = Callable[[list[dict[str, str]], float], str]


@dataclass
class Reply:
    content: dict[str, Any]  # openapi.yaml Content, already validated
    trace: dict[str, Any]  # internal: the queries, and the SQL and figure behind each chart (for follow-ups)


def investigate(question: str, mode: str, history: list[Turn], scope: Scope, *, complete: Complete,
                analytics: Analytics, limits: Limits, checkpoint: Callable[[], None] = lambda: None) -> Reply:
    run = _Run(question, mode, scope, limits, complete, analytics, checkpoint)
    try:
        return run.loop(history)
    except (ProviderError, ScopeError) as exc:
        raise Failed(str(exc)) from None


def _format_error(exc: ValidationError) -> str:
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ()))
    return f"{where}: {first.get('msg', 'invalid')}" if where else first.get("msg", "invalid JSON")


def _with_coverage(text: str, gaps: list[str]) -> str:
    if not gaps:
        return text
    note = "Coverage: " + " ".join(gaps)
    return f"{text}\n\n{note}" if text else note


class _Run:
    """State of one investigation."""

    def __init__(self, question: str, mode: str, scope: Scope, limits: Limits, complete: Complete,
                 analytics: Analytics, checkpoint: Callable[[], None]):
        self.question, self.mode, self.scope, self.limits = question, mode, scope, limits
        self.complete, self.analytics, self.checkpoint = complete, analytics, checkpoint
        self.deadline = time.monotonic() + limits.execution_deadline_s
        self.sql_left = limits.sql_budget[mode]
        self.calls_left = limits.model_call_budget[mode]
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
        words = set(re.findall(r"[a-z0-9_]+", question.lower()))
        self.relevant: set[str] = {name for name in scope.relations if name in words}
        self.messages: list[dict[str, str]] = []

    # ── Messages ──

    def observe(self, payload: dict[str, Any]) -> None:
        self.messages.append({"role": "user", "content": prompt.observation(payload, self.sql_left, self.calls_left)})

    def reject(self, error: str, *, stall: bool = False) -> None:
        self.stalls = self.stalls + 1 if stall else 0
        self.observe({"error": error})

    def time_left(self, cap: float) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Failed(f"Timed out after {self.limits.execution_deadline_s:g} s. "
                         "Coverage is incomplete; try a narrower question.")
        return max(1.0, min(cap, left))

    # ── The loop ──

    def loop(self, history: list[Turn]) -> Reply:
        context = prompt.build_context(self.mode, self.question, self.scope, history, self.sql_left, self.calls_left)
        self.messages = prompt.initial_messages(context)
        while True:
            if self.stalls >= 2 or self.calls_left <= 1:
                if self.summarizing:
                    raise Failed("Ran out of steps before finishing.")
                self.summarizing = True
                self.calls_left = min(self.calls_left, 1)
                self.messages.append({"role": "user", "content": prompt.service(SUMMARY)})
            self.checkpoint()
            try:
                text = self.complete(self.messages, self.time_left(self.limits.model_timeout_s))
            except ProviderError:
                self.time_left(0)  # a call cut short by the deadline reports the deadline
                raise
            self.calls_left -= 1
            self.messages.append({"role": "assistant", "content": text})

            try:
                action = parse_action(text)
            except ValidationError as exc:
                if self.summarizing or self.repairs >= self.limits.max_format_repairs:
                    raise Failed("The model returned an invalid response.") from None
                self.repairs += 1
                self.messages.append({"role": "user", "content": prompt.service(
                    f"invalid response ({_format_error(exc)}). Reply with exactly one JSON object: "
                    f"one of {', '.join(sorted(ALLOWED_ACTIONS[self.mode]))}.")})
                continue

            if action.action not in ALLOWED_ACTIONS[self.mode] or (self.summarizing and action.action != "final_answer"):
                allowed = ["final_answer"] if self.summarizing else sorted(ALLOWED_ACTIONS[self.mode])
                self.reject(f"{action.action} is not allowed now. Allowed: {', '.join(allowed)}.", stall=True)
                continue

            if isinstance(action, ExecuteSql):
                self.query(action.sql)
            elif isinstance(action, QueryAndPlot):
                result = self.query(action.sql, reuse=True)
                if result is not None and result.empty:
                    # Deterministic, no further model call. Only for a genuinely empty
                    # result: a truncated one with no rows goes to bind, which rejects it.
                    text = f"No rows matched, so there is nothing to plot. Query: {result.note}"
                    gaps = self.scope.coverage_gaps(sorted(result.relations | self.relevant))
                    return self.accepted({"text": _with_coverage(text, gaps), "artifacts": []}, [])
                if result is not None:
                    bound = self.chart(action.figure, result)
                    if bound is not None and (done := self.accepted({"text": "", "artifacts": [bound[0]]},
                                                                    [bound[1]])):
                        return done
            elif isinstance(action, FinalAnswer):
                done = self.final(action)
                if done is not None:
                    return done

    # ── Actions ──

    def query(self, sql: str, *, reuse: bool = False) -> Result | None:
        """Run one query and observe it. reuse: a query that already ran returns its
        result (query_and_plot correcting only its figure) instead of a no-progress rejection."""
        try:
            checked, rejection = check_sql(sql, frozenset(self.scope.relations)), ""
        except SqlRejected as exc:
            checked, rejection = None, str(exc)
        if reuse and checked is not None and checked.normalized in self.ran:
            return self.results[self.ran[checked.normalized]]
        if self.sql_left <= 0:
            self.calls_left = min(self.calls_left, 1)  # go straight to the summary
            self.observe({"error": "No SQL queries left."})
            return None
        self.sql_left -= 1  # rejected attempts count too
        if checked is None:
            self.reject(rejection)
            return None
        self.relevant.update(checked.relations)
        if checked.normalized in self.ran:
            self.reject(f"This query already ran as {self.ran[checked.normalized]}. Use that result.", stall=True)
            return None
        self.checkpoint()
        try:
            rows = self.analytics.run(checked, self.scope, self.time_left(self.limits.query_timeout_s))
        except SqlFailed as exc:
            self.reject(str(exc))
            return None
        if len(set(rows.columns)) != len(rows.columns):
            self.reject("Give every result column a distinct name (use AS).")
            return None
        result = self._result(f"r{len(self.results) + 1}", checked, rows)
        self.results[result.result_id] = result
        self.ran[checked.normalized] = result.result_id
        self.queries.append({"result_id": result.result_id, "sql": checked.text})
        self.stalls = 0
        self.observe(result.preview(self.limits.preview_max_rows, self.limits.preview_max_bytes))
        return result

    def _result(self, result_id: str, checked: CheckedSql, rows) -> Result:
        if BATCH_COLUMN in rows.columns:
            index = rows.columns.index(BATCH_COLUMN)
            batch_ids = list(dict.fromkeys(str(r[index]) for r in rows.rows if r[index] is not None))
        else:  # every batch the query could see
            batch_ids = [b.batch_id for b in self.scope.batches
                         if any(b in self.scope.queryable(name) for name in checked.relations)]
        return Result(result_id=result_id, sql=checked.text, relations=checked.relations, columns=rows.columns,
                      types=rows.types, rows=rows.rows, truncated=rows.truncated, batch_ids=batch_ids,
                      note=describe(checked))

    def chart(self, figure: ModelFigure, result: Result) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """(chart, trace entry), or None after a rejection. The entry is kept only
        if the reply carrying the chart is accepted."""
        note = result.note
        if self.mode != "normal":
            # The analyses this query read, and those the request named but it did not.
            note = " ".join([note, *self.scope.coverage_gaps(sorted(result.relations | self.relevant))])
        try:
            chart = bind(figure, result, note=note, max_points=self.limits.chart_max_points,
                         max_bytes=self.limits.chart_max_bytes)
        except ChartRejected as exc:
            self.reject(str(exc))
            return None
        return chart, {"sql": result.sql, "figure": figure.model_dump(), "batch_ids": chart["batch_ids"],
                       "note": chart["note"]}

    def final(self, action: FinalAnswer) -> Reply | None:
        if self.mode == "normal" and action.artifacts:
            self.reject("Normal mode cannot attach figures.", stall=True)
            return None
        charts, entries, omitted = [], [], []
        for artifact in action.artifacts:
            result = self.results.get(artifact.result_id)
            if result is not None and result.empty:
                omitted.append(f"A chart for {artifact.result_id} was omitted: its query returned no rows.")
                continue
            bound = self.artifact(artifact, result)
            if bound is None:
                if self.summarizing:
                    omitted.append(f"A chart for {artifact.result_id} was omitted: it could not be drawn.")
                    continue  # last call: answer without the broken figure
                return None
            charts.append(bound[0])
            entries.append(bound[1])
        text = " ".join([action.content, *omitted])
        if self.summarizing:
            text = f"{text}\n\n{INCOMPLETE}"
        if self.mode != "normal" and self.relevant:
            text = _with_coverage(text, self.scope.coverage_gaps(sorted(self.relevant)))
        content: dict[str, Any] = {"text": text, "artifacts": charts}
        if action.options:
            content["options"] = action.options
        return self.accepted(content, entries)

    def artifact(self, artifact: Artifact, result: Result | None) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if result is None:
            known = ", ".join(self.results) or "none"
            self.reject(f"Unknown result {artifact.result_id}. Results from this reply: {known}.")
            return None
        return self.chart(artifact.figure, result)

    def accepted(self, content: dict[str, Any], entries: list[dict[str, Any]]) -> Reply | None:
        """The reply as stored and served: validated against the HTTP Content type
        first, so a completed reply can never make the conversation unreadable.
        Only now do its charts enter the trace."""
        try:
            Content.model_validate(content)
        except ValidationError as exc:
            self.reject(f"The reply is invalid ({_format_error(exc)}).")
            return None
        self.charts.extend(entries)
        return Reply(content, {"queries": self.queries, "charts": self.charts})
