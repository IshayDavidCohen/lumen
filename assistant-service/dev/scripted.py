"""SYNTHETIC: a deterministic stand-in for the model, for local development and tests.

It reads the same prompt a real model would (CONTEXT, OBSERVATION and SERVICE
messages, assistant/application/prompt.py) and answers with protocol actions, so the loop,
SQL execution and chart binding run exactly as they will with the on-prem
model. It covers the PRODUCT.md demonstration:

  Graph    "Plot mean latency by iteration"   -> query_and_plot, one trace per batch
           "Exclude iteration 2" (follow-up)  -> the same query without iteration 2
           anything else without a chart yet  -> final_answer with options
  Analyze  "What changed?"                    -> execute_sql, then final_answer with
                                                 the largest per-iteration change
  Normal   any                                -> final_answer, no data

Markers in the request inject faults for tests (#fail, #malformed, ...): see
_faults below. A pause longer than the call's timeout ends as a real HTTP call
would: ProviderError after timeout_s. Never deployed.

    complete = ScriptedModel().complete     # (messages, timeout_s) -> str
"""

import time
import json
import re
from typing import Any

from assistant.application.prompt import CONTEXT, OBSERVATION, SERVICE
from assistant.domain import ProviderError

PromptMessage = dict[str, str]

TITLE = "Mean latency by iteration (ms)"
LATENCY = "analysis_a"


def _payload(message: PromptMessage, prefix: str) -> dict[str, Any] | None:
    if message["role"] != "user" or not message["content"].startswith(prefix):
        return None
    return json.loads(message["content"].split("\n", 1)[1])


def excluded_iterations(text: str) -> list[int]:
    """Iterations named after "exclude", "excluding", "without" or "except" (same rule as the M1 mock)."""
    found: list[int] = []
    pattern = r"(?:exclud\w*|without|except)\s+(?:iterations?\s+)?(\d+(?:\s*(?:,|and|or)\s*(?:iterations?\s+)?\d+)*)"
    for match in re.finditer(pattern, text, re.IGNORECASE):
        found += [int(n) for n in re.findall(r"\d+", match.group(1))]
    return sorted(set(found))


def _ms(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _latency_sql(excluded: list[int]) -> str:
    where = f" WHERE iteration NOT IN ({', '.join(map(str, excluded))})" if excluded else ""
    return ("SELECT batch_id, iteration, AVG(latency_ms) AS mean_ms FROM analysis_a"
            f"{where} GROUP BY batch_id, iteration ORDER BY batch_id, iteration")


def _figure() -> dict[str, Any]:
    return {
        "data": [{"type": "bar", "x": "$iteration", "y": "$mean_ms", "group": "$batch_id"}],
        "layout": {"title": {"text": TITLE},
                   "xaxis": {"title": {"text": "iteration"}, "type": "category"},
                   "yaxis": {"title": {"text": "mean_ms"}}},
    }


def _final(content: str, **extra: Any) -> dict[str, Any]:
    return {"action": "final_answer", "content": content, **extra}


def _pause(seconds: float, timeout_s: float) -> None:
    if seconds >= timeout_s:
        time.sleep(timeout_s)
        raise ProviderError("The model did not answer in time")
    time.sleep(seconds)


class ScriptedModel:
    def __init__(self) -> None:
        self._failed: set[str] = set()  # #fail fails once per request text, so Retry recovers

    def complete(self, messages: list[PromptMessage], timeout_s: float) -> str:
        context = next(p for m in messages if (p := _payload(m, CONTEXT)) is not None)
        observations = [p for m in messages if (p := _payload(m, OBSERVATION)) is not None]
        service = [m["content"] for m in messages if m["role"] == "user" and m["content"].startswith(SERVICE)]
        previous = [m["content"] for m in messages if m["role"] == "assistant"]

        if service and "budget" in service[-1]:
            return json.dumps(self._summary(observations))
        faulty = self._faults(context["request"], observations, service, previous, timeout_s)
        if faulty is not None:
            return faulty
        mode = context["mode"]
        if mode == "graph":
            action = self._graph(context, observations)
        elif mode == "analyze":
            action = self._analyze(context, observations)
        else:
            action = _final(
                "p95 is the 95th percentile: 95% of measurements are at or below it."
                if "p95" in context["request"].lower() else
                "I can explain concepts and earlier answers here. To look at measurements, "
                "choose Graph or Analyze with a batch selected.")
        return json.dumps(action)

    # ── The demonstration ──

    @staticmethod
    def _queryable(context: dict[str, Any]) -> list[str]:
        return [b["batch_id"] for b in context["batches"] if b["analyses"].get(LATENCY) in ("available", "empty")]

    def _graph(self, context: dict[str, Any], observations: list[dict[str, Any]]) -> dict[str, Any]:
        request = context["request"]
        if not self._queryable(context):
            ids = ", ".join(b["batch_id"] for b in context["batches"])
            return _final(f"There are no latency measurements ({LATENCY}) for {ids}, so there is nothing to plot.")
        errors = [o["error"] for o in observations if "error" in o]
        if len(errors) >= 2:  # one corrected attempt after feedback, then explain
            return _final(f"I couldn't build the chart: {errors[-1]}")
        excluded = excluded_iterations(request)
        earlier_chart = any(turn.get("charts") for turn in context["history"])
        if "latency" not in request.lower() and not excluded and not earlier_chart:
            return _final(f"Which graph should I make? I can plot mean latency by iteration from {LATENCY}.",
                          options=["Plot mean latency by iteration",
                                   "Plot mean latency by iteration, excluding iteration 2"])
        return {"action": "query_and_plot", "sql": _latency_sql(excluded), "figure": _figure()}

    def _analyze(self, context: dict[str, Any], observations: list[dict[str, Any]]) -> dict[str, Any]:
        if not self._queryable(context):
            ids = ", ".join(b["batch_id"] for b in context["batches"])
            return _final(f"There are no latency measurements ({LATENCY}) for {ids}, so there is nothing to analyze.")
        results = [o for o in observations if "result_id" in o]
        if not results:
            if observations:
                return _final(f"I couldn't query the data: {observations[-1].get('error', 'unknown error')}")
            return {"action": "execute_sql", "sql": _latency_sql(excluded_iterations(context["request"]))}
        result = results[-1]
        if result["truncated"] and not result["rows"]:
            # Partial with nothing shown, never "no rows". The preview note says why: the first row
            # alone exceeded the query limit, or the rows are too large for the preview.
            return _final(f"I couldn't read the result ({result.get('preview', 'it hit a size limit')}); "
                          "narrow the question.")
        if result["row_count"] == 0:
            return _final("The query returned no rows, so there is nothing to analyze.")
        artifact = {"type": "plotly", "result_id": result["result_id"], "figure": _figure()}
        if not result["rows"]:  # rows too large to preview; the chart still binds the full result
            return _final(f"The result has {result['row_count']} rows, too large to preview here; "
                          "see the chart.", artifacts=[artifact])
        means: dict[str, dict[int, float]] = {}
        for batch_id, iteration, mean in result["rows"]:
            means.setdefault(batch_id, {})[iteration] = mean
        order = [b for b in context["batches"] if b["batch_id"] in means]
        if len(order) >= 2:
            a, b = order[0]["batch_id"], order[1]["batch_id"]
            common = sorted(set(means[a]) & set(means[b]))
            if common:
                i = max(common, key=lambda k: abs(means[b][k] - means[a][k]))
                diff = abs(means[b][i] - means[a][i])
                return _final(
                    f"Compared with {a}, {b} changed most at iteration {i}: {_ms(means[a][i])} ms to "
                    f"{_ms(means[b][i])} ms, a {_ms(diff)} ms difference. "
                    "This comparison does not establish a cause.", artifacts=[artifact])
        batch = order[0]["batch_id"]
        values = means[batch]
        top = max(values, key=values.get)
        listing = ", ".join(f"iteration {k} {_ms(v)} ms" for k, v in sorted(values.items()))
        return _final(f"Mean latency for {batch}: {listing}. Iteration {top} is the highest at {_ms(values[top])} ms.",
                      artifacts=[artifact])

    @staticmethod
    def _summary(observations: list[dict[str, Any]]) -> dict[str, Any]:
        results = [o for o in observations if "result_id" in o]
        if not results:
            return _final("I ran out of steps before getting any results.")
        last = results[-1]
        return _final(f"I ran out of steps. The last result ({last['result_id']}) has "
                      f"{len(last['rows'])} rows over {', '.join(last['columns'])}.")

    # ── Fault injection for tests ──

    def _faults(self, request: str, observations: list[dict[str, Any]], service: list[str],
                previous: list[str], timeout_s: float) -> str | None:
        if "#fail" in request and request not in self._failed:
            self._failed.add(request)
            raise ProviderError("Simulated model failure (#fail). Retry to recover.")
        if "#slow" in request:
            _pause(3600, timeout_s)  # never answers: the call times out
        if "#wait" in request and not observations:
            _pause(1.5, timeout_s)  # long enough to restart or crash something meanwhile
        if "#hold" in request and not observations:
            _pause(20, timeout_s)  # spans a broker or worker restart
        if "#malformed-always" in request:
            return 'Sure! {"action":"final_answer","content":"x"}'
        if "#malformed" in request and not service:
            return '```json\n{"action":"final_answer","content":"x"}\n```'
        if "#repeat" in request:
            return json.dumps({"action": "execute_sql", "sql": "SELECT count(*) AS n FROM analysis_a"})
        if "#budget" in request:
            n = len(previous)
            return json.dumps({"action": "execute_sql",
                               "sql": f"SELECT count(*) AS n FROM analysis_a WHERE iteration <> {n}"})
        if "#sql-slow" in request and not observations:
            joined = ", ".join(f"analysis_a t{i}" for i in range(12))
            return json.dumps({"action": "execute_sql", "sql": f"SELECT count(*) AS n FROM {joined}"})
        if "#literal" in request and not observations:
            return json.dumps({"action": "query_and_plot", "sql": _latency_sql([]),
                               "figure": {"data": [{"type": "bar", "x": [0, 1, 2], "y": [12, 15, 48]}]}})
        if "#mixed" in request and len(observations) == 1 and "result_id" in observations[0]:
            good = {"type": "plotly", "result_id": observations[0]["result_id"], "figure": _figure()}
            bad = {**good, "figure": {"data": [{"type": "bar", "x": "$iteration", "y": "$nope"}]}}
            return json.dumps(_final("Two charts.", artifacts=[good, bad]))  # rejected, then answered normally
        if "#foreign" in request and not observations:
            return json.dumps(_final("See the chart.", artifacts=[
                {"type": "plotly", "result_id": "r9", "figure": _figure()}]))
        if "#raw" in request and not observations:
            return json.dumps({"action": "query_and_plot", "sql": "SELECT batch_id, iteration, latency_ms FROM analysis_a",
                               "figure": {"data": [{"type": "scatter", "mode": "markers", "x": "$iteration",
                                                    "y": "$latency_ms", "group": "$batch_id"}]}})
        return None
