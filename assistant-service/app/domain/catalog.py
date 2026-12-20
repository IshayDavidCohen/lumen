"""Approved relations: the single source of truth for what generated SQL may read.

One TOML file (ASSISTANT_CATALOG_PATH) declares each relation's source table,
how its rows map to a batch, the exposed columns with units and descriptions,
and grouping keys. From it:

- migrate.py generates the restricted views in assistant_scope (migrate.view_ddl);
- application/sql_guard.py allows only these relation names;
- application/prompt.py describes them to the model.

Column types are read from the database (see infra/etl_access.relation_types), so
nothing here repeats the ETL schema.
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import tomllib
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

SCOPE_SCHEMA = "assistant_scope"
GRANTS_TABLE = "grants"
BATCH_COLUMN = "batch_id"  # every view exposes it; added from the grant, never from the source

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]{0,62}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Column(_Strict):
    description: str = ""
    unit: str | None = None


class Filter(_Strict):
    column: Identifier
    # Which batch attribute the column holds: the batch's run_id or its batch_id.
    by: Literal["run_id", "batch_id"]


class Relation(_Strict):
    name: Identifier
    source: Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")]
    description: str = ""
    filter: Filter
    columns: Annotated[dict[Identifier, Column], Field(min_length=1)]
    grouping: list[Identifier] = []

    @field_validator("columns")
    @classmethod
    def _no_batch_column(cls, columns: dict[str, Column]) -> dict[str, Column]:
        if BATCH_COLUMN in columns:
            raise ValueError(f"{BATCH_COLUMN} is added to every view; do not list it")
        return columns

    @model_validator(mode="after")
    def _grouping_is_exposed(self) -> "Relation":
        unknown = set(self.grouping) - set(self.columns) - {BATCH_COLUMN}
        if unknown:
            raise ValueError(f"grouping keys not exposed: {sorted(unknown)}")
        return self

    @property
    def source_schema(self) -> str:
        return self.source.split(".")[0]

    @property
    def source_table(self) -> str:
        return self.source.split(".")[1]


class Catalog(_Strict):
    relations: dict[str, Relation]

    @classmethod
    def load(cls, path: Path) -> "Catalog":
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        relations = {name: {"name": name, **body} for name, body in raw.get("relations", {}).items()}
        return cls(relations=relations)

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.relations)


@lru_cache
def load_catalog(path: str) -> Catalog:
    return Catalog.load(Path(path))
