"""Chart binding and the Plotly subset (no database)."""

import pytest

from app.charts import ChartRejected, bind
from app.executor import Result
from app.protocol import ModelFigure
from app.schemas import Chart


def result(truncated=False) -> Result:
    return Result(
        result_id="r1", sql="SELECT ...", relations=frozenset({"analysis_a"}),
        columns=["batch_id", "iteration", "mean_ms"], types=["text", "int4", "float8"],
        rows=[["batch-0419", 0, 12.0], ["batch-0419", 1, 15.0], ["batch-0419", 2, 48.0],
              ["batch-0420", 0, 10.0], ["batch-0420", 1, 13.0], ["batch-0420", 2, 15.0]],
        truncated=truncated, batch_ids=["batch-0419", "batch-0420"])


def figure(**trace) -> ModelFigure:
    return ModelFigure(data=[{"type": "bar", "x": "$iteration", "y": "$mean_ms", **trace}],
                       layout={"title": "Mean latency (ms)", "xaxis": {"title": "iteration", "type": "category"}})


def chart(fig: ModelFigure, res: Result | None = None, **limits) -> dict:
    return bind(fig, res or result(), note="n", max_points=limits.get("points", 5000), max_bytes=limits.get("bytes", 524288))


def test_group_makes_one_trace_per_batch_and_validates_as_a_chart():
    c = chart(figure(group="$batch_id"))
    assert [(t["name"], t["x"], t["y"]) for t in c["figure"]["data"]] == [
        ("batch-0419", [0, 1, 2], [12.0, 15.0, 48.0]), ("batch-0420", [0, 1, 2], [10.0, 13.0, 15.0])]
    assert c["figure"]["layout"] == {"title": {"text": "Mean latency (ms)"}, "barmode": "group",
                                     "xaxis": {"title": {"text": "iteration"}, "type": "category"}}
    assert c["batch_ids"] == ["batch-0419", "batch-0420"]
    Chart.model_validate(c)


def test_without_group_one_trace_with_all_rows():
    c = chart(figure(name="all"))
    assert len(c["figure"]["data"]) == 1 and len(c["figure"]["data"][0]["x"]) == 6
    assert "barmode" not in c["figure"]["layout"]


@pytest.mark.parametrize("fig,reason", [
    (ModelFigure(data=[{"type": "bar", "x": [0, 1, 2], "y": [12, 15, 48]}]), "literal values"),
    (figure(y="$nope"), "no column nope"),
    (figure(y="$batch_id"), "not numeric"),
    (figure(group="$batch_id", name="x"), "either name or group"),
    (ModelFigure(data=[{"type": "pie", "x": "$iteration", "y": "$mean_ms"}]), "bar or scatter"),
    (figure(marker={"color": "red"}), "Unsupported trace fields"),
    (figure(mode="lines"), "scatter only"),
    (ModelFigure(data=[{"type": "bar", "x": "$iteration", "y": "$mean_ms"}],
                 layout={"images": [{"source": "http://example.invalid/x.png"}]}), "Unsupported layout"),
    (ModelFigure(data=[{"type": "bar", "x": "$iteration", "y": "$mean_ms"}],
                 layout={"xaxis": {"type": "radial"}}), "xaxis.type"),
])
def test_rejected_figures(fig, reason):
    with pytest.raises(ChartRejected, match=reason):
        chart(fig)


def test_truncated_results_are_never_plotted():
    with pytest.raises(ChartRejected, match="partial"):
        chart(figure(), result(truncated=True))


def test_point_and_byte_limits():
    with pytest.raises(ChartRejected, match="6 points; the limit is 5"):
        chart(figure(), points=5)
    with pytest.raises(ChartRejected, match="bytes"):
        chart(figure(), bytes=100)
