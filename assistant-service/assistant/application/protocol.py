"""Model protocol v2.1 (LLM_PROTOCOL.md). Internal: never returned over HTTP.

The model answers with exactly one JSON object, one of three actions. Anything
else (unknown fields, Markdown fences, prose around the JSON, several objects)
is a format error the loop (investigate.py) may repair at most max_format_repairs times.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from ..domain import Mode

NonEmpty = Annotated[str, StringConstraints(min_length=1)]


class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelFigure(_Action):
    """Plotly subset with "$column" bindings into a result, never literal arrays.

    Traces may add group: "$column" for one trace per distinct value (v2.1).
    Binding and validation against the result happen in charts.py.
    """

    data: Annotated[list[dict[str, Any]], Field(min_length=1)]
    layout: dict[str, Any] = {}


class Artifact(_Action):
    type: Literal["plotly"]
    result_id: NonEmpty
    figure: ModelFigure


class ExecuteSql(_Action):
    action: Literal["execute_sql"]
    sql: NonEmpty


class QueryAndPlot(_Action):
    action: Literal["query_and_plot"]
    sql: NonEmpty
    figure: ModelFigure


class FinalAnswer(_Action):
    action: Literal["final_answer"]
    content: NonEmpty
    artifacts: list[Artifact] = []
    # Response choices when asking the user for information (replaces v1 "clarification").
    options: Annotated[list[NonEmpty], Field(min_length=1)] | None = None


ModelAction = Annotated[ExecuteSql | QueryAndPlot | FinalAnswer, Field(discriminator="action")]

ALLOWED_ACTIONS: dict[Mode, frozenset[str]] = {
    "normal": frozenset({"final_answer"}),  # without artifacts
    "graph": frozenset({"execute_sql", "query_and_plot", "final_answer"}),
    "analyze": frozenset({"execute_sql", "final_answer"}),
}

_adapter: TypeAdapter[ModelAction] = TypeAdapter(ModelAction)


def parse_action(text: str) -> ExecuteSql | QueryAndPlot | FinalAnswer:
    """Parse one model response. Raises pydantic.ValidationError on any format error."""
    return _adapter.validate_json(text)
