"""Binds a model figure to a stored result and checks it against the Plotly subset.

The model never sends data: x, y and the optional group are "$column"
references into one result of this execution. The service resolves them to
ordinary arrays, so React renders exactly what the database returned.

  {"type": "bar", "x": "$iteration", "y": "$mean_ms", "group": "$batch_id"}

group splits the rows into one trace per distinct value, named by that value,
in first-appearance order (decision 2): one chart can compare batches.
"""

import json
from typing import Any

from ..domain.models import Result
from .protocol import ModelFigure

TRACE_TYPES = {"bar", "scatter"}
SCATTER_MODES = {"markers", "lines", "lines+markers"}
AXIS_TYPES = {"linear", "log", "category", "date"}
BARMODES = {"group", "stack", "overlay", "relative"}
TRACE_KEYS = {"type", "mode", "name", "orientation", "x", "y", "group"}
LAYOUT_KEYS = {"title", "xaxis", "yaxis", "barmode", "showlegend"}
AXIS_KEYS = {"title", "type"}
MAX_LABEL = 120


class ChartRejected(Exception):
    """The figure cannot be bound or breaks a limit. The message is shown to the model."""


def _column(value: Any, result: Result, key: str) -> str:
    if not isinstance(value, str) or not value.startswith("$"):
        raise ChartRejected(f'{key} must be a "$column" reference into {result.result_id}; literal values are not allowed')
    name = value[1:]
    if name not in result.columns:
        raise ChartRejected(f"{result.result_id} has no column {name}. Columns: {', '.join(result.columns)}")
    return name


def _choice(value: Any, allowed: set[str] | tuple[str, ...]) -> bool:
    """A model-supplied enum value: text and one of allowed (a list or object is not hashable)."""
    return isinstance(value, str) and value in allowed


def _label(value: Any, where: str) -> dict[str, str]:
    text = value.get("text") if isinstance(value, dict) and set(value) <= {"text"} else value
    if not isinstance(text, str) or len(text) > MAX_LABEL:
        raise ChartRejected(f"{where} must be text of at most {MAX_LABEL} characters")
    return {"text": text}


def _layout(layout: dict[str, Any]) -> dict[str, Any]:
    unknown = set(layout) - LAYOUT_KEYS
    if unknown:
        raise ChartRejected(f"Unsupported layout fields: {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    if "title" in layout:
        out["title"] = _label(layout["title"], "layout.title")
    for axis in ("xaxis", "yaxis"):
        if axis not in layout:
            continue
        spec = layout[axis]
        if not isinstance(spec, dict) or set(spec) - AXIS_KEYS:
            raise ChartRejected(f"{axis} supports only title and type")
        out[axis] = {}
        if "title" in spec:
            out[axis]["title"] = _label(spec["title"], f"{axis}.title")
        if "type" in spec:
            if not _choice(spec["type"], AXIS_TYPES):
                raise ChartRejected(f"{axis}.type must be one of {', '.join(sorted(AXIS_TYPES))}")
            out[axis]["type"] = spec["type"]
    if "barmode" in layout:
        if not _choice(layout["barmode"], BARMODES):
            raise ChartRejected(f"barmode must be one of {', '.join(sorted(BARMODES))}")
        out["barmode"] = layout["barmode"]
    if "showlegend" in layout:
        if not isinstance(layout["showlegend"], bool):
            raise ChartRejected("showlegend must be true or false")
        out["showlegend"] = layout["showlegend"]
    return out


def _numeric(result: Result, column: str) -> None:
    if result.is_numeric(column):
        return
    if all(v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)) for v in result.column(column)):
        return
    raise ChartRejected(f"{column} is not numeric; the value axis needs numbers")


def bind(figure: ModelFigure, result: Result, *, note: str, max_points: int, max_bytes: int) -> dict[str, Any]:
    """A Chart (openapi.yaml) for this figure and result, or ChartRejected."""
    if result.truncated and not result.rows:
        raise ChartRejected(
            f"the first row of {result.result_id} alone exceeds the result size limit. "
            "Select fewer or narrower columns, or aggregate in SQL.")
    if result.truncated:
        raise ChartRejected(
            f"{result.result_id} is partial (the query hit a row or byte limit). "
            "Aggregate in SQL or narrow the range before plotting.")
    if not result.rows:
        raise ChartRejected(f"{result.result_id} has no rows; there is nothing to plot")
    traces: list[dict[str, Any]] = []
    batch_ids: list[str] = []
    for spec in figure.data:
        unknown = set(spec) - TRACE_KEYS
        if unknown:
            raise ChartRejected(f"Unsupported trace fields: {', '.join(sorted(unknown))}")
        kind = spec.get("type")
        if not _choice(kind, TRACE_TYPES):
            raise ChartRejected("Trace type must be bar or scatter")
        base: dict[str, Any] = {"type": kind}
        if "mode" in spec:
            if kind != "scatter" or not _choice(spec["mode"], SCATTER_MODES):
                raise ChartRejected("mode applies to scatter only: markers, lines or lines+markers")
            base["mode"] = spec["mode"]
        horizontal = False
        if "orientation" in spec:
            if kind != "bar" or not _choice(spec["orientation"], ("v", "h")):
                raise ChartRejected("orientation applies to bar only: v or h")
            base["orientation"] = spec["orientation"]
            horizontal = spec["orientation"] == "h"
        x = _column(spec.get("x"), result, "x")
        y = _column(spec.get("y"), result, "y")
        _numeric(result, x if horizontal else y)
        xs, ys = result.column(x), result.column(y)

        if "group" in spec:
            if "name" in spec:
                raise ChartRejected("Use either name or group in a trace, not both")
            group = _column(spec["group"], result, "group")
            split: dict[str, tuple[list[Any], list[Any]]] = {}
            for gx, gy, key in zip(xs, ys, result.column(group)):
                bucket = split.setdefault(str(key), ([], []))
                bucket[0].append(gx)
                bucket[1].append(gy)
            for key, (gx, gy) in split.items():
                traces.append({**base, "name": key, "x": gx, "y": gy})
            if group == "batch_id":
                batch_ids += list(split)
        else:
            if "name" in spec:
                base["name"] = _label(spec["name"], "name")["text"]
            traces.append({**base, "x": xs, "y": ys})

    points = sum(len(t["x"]) for t in traces)
    if points > max_points:
        raise ChartRejected(f"The figure would plot {points} points; the limit is {max_points}. Aggregate in SQL first.")
    layout = _layout(figure.layout)
    if sum(t["type"] == "bar" for t in traces) > 1 and "barmode" not in layout:
        layout["barmode"] = "group"
    chart = {
        "type": "plotly",
        "figure": {"data": traces, "layout": layout},
        "batch_ids": list(dict.fromkeys(batch_ids)) or result.batch_ids,
        "note": note,
    }
    size = len(json.dumps(chart))
    if size > max_bytes:
        raise ChartRejected(f"The figure is {size} bytes; the limit is {max_bytes}. Aggregate in SQL first.")
    return chart
