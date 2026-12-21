"""Application-enforced SQL restrictions (defense in depth).

Scope is enforced again, independently, by the Analytics implementation (the
reference, scoped_sql/: generated views, per-transaction grants, a read-only role).
This guard rejects anything outside the approved shape before it reaches the
database, and gives the model a clear reason:

- exactly one SELECT statement (CTEs allowed, all read-only);
- relations: approved catalog names and the statement's own CTEs, unqualified;
- functions: an allowlist (aggregates, arithmetic, dates, windows);
- no SELECT INTO, row locks, functions in FROM, parameters or XML.

Parsing uses pglast, PostgreSQL's own parser.
"""

from collections.abc import Iterator
from dataclasses import dataclass

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

ALLOWED_FUNCTIONS = frozenset({
    # aggregates
    "avg", "count", "sum", "min", "max", "stddev", "stddev_pop", "stddev_samp", "variance",
    "var_pop", "var_samp", "percentile_cont", "percentile_disc", "mode", "corr", "covar_pop",
    "covar_samp", "regr_slope", "regr_intercept", "regr_r2", "bool_and", "bool_or",
    # arithmetic
    "abs", "round", "ceil", "ceiling", "floor", "trunc", "sqrt", "power", "ln", "log", "exp",
    "sign", "mod", "width_bucket",
    # dates and text
    "date_trunc", "date_part", "extract", "to_char", "lower", "upper", "length",
    # windows
    "row_number", "rank", "dense_rank", "percent_rank", "cume_dist", "ntile", "lag", "lead",
    "first_value", "last_value",
})

_WRITES = (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)
_NOT_ALLOWED = {
    ast.RangeFunction: "Functions in FROM are not allowed",
    ast.RangeTableFunc: "Table functions are not allowed",
    ast.RangeTableSample: "TABLESAMPLE is not allowed",
    ast.ParamRef: "Parameters are not allowed",
    ast.XmlExpr: "XML functions are not allowed",
    ast.XmlSerialize: "XML functions are not allowed",
}


class SqlRejected(Exception):
    """The statement is outside the approved shape. The message is shown to the model."""


@dataclass(frozen=True)
class CheckedSql:
    text: str  # as submitted
    normalized: str  # deparsed: equal for equivalent formatting, used to detect repeats
    relations: frozenset[str]  # approved relations it reads
    statement: ast.SelectStmt


def _walk(node: object) -> Iterator[ast.Node]:
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, ast.Node):
        yield node
        for attr in node.__slots__:
            yield from _walk(getattr(node, attr, None))


def _function_name(node: ast.FuncCall) -> str:
    parts = [p.sval for p in node.funcname]
    # The parser qualifies some SQL-standard forms (EXTRACT, ...) with pg_catalog.
    if len(parts) == 2 and parts[0] == "pg_catalog":
        return parts[1]
    if len(parts) != 1:
        raise SqlRejected(f"Schema-qualified function {'.'.join(parts)} is not allowed")
    return parts[0]


def check_sql(sql: str, allowed_relations: frozenset[str]) -> CheckedSql:
    try:
        statements = parse_sql(sql)
    except ParseError as exc:
        raise SqlRejected(f"SQL syntax error: {exc}") from None
    if len(statements) != 1:
        raise SqlRejected("Send exactly one SQL statement")
    statement = statements[0].stmt
    if not isinstance(statement, ast.SelectStmt):
        raise SqlRejected("Only SELECT statements are allowed")

    nodes = list(_walk(statement))
    ctes = {n.ctename for n in nodes if isinstance(n, ast.CommonTableExpr)}
    relations = set()
    for node in nodes:
        if isinstance(node, _WRITES):
            raise SqlRejected("Only SELECT statements are allowed")
        for kind, reason in _NOT_ALLOWED.items():
            if isinstance(node, kind):
                raise SqlRejected(reason)
        if isinstance(node, ast.SelectStmt):
            if node.intoClause is not None:
                raise SqlRejected("SELECT INTO is not allowed")
            if node.lockingClause:
                raise SqlRejected("Row locks are not allowed")
        elif isinstance(node, ast.RangeVar):
            if node.schemaname or node.catalogname:
                raise SqlRejected(f"Use relation names without a schema: {node.relname}")
            if node.relname in ctes:
                continue
            if node.relname not in allowed_relations:
                raise SqlRejected(f"Unknown relation {node.relname}. Available: {', '.join(sorted(allowed_relations)) or 'none'}")
            relations.add(node.relname)
        elif isinstance(node, ast.FuncCall):
            name = _function_name(node)
            if name not in ALLOWED_FUNCTIONS:
                raise SqlRejected(f"Function {name} is not allowed")
    if not relations:
        raise SqlRejected("The query must read at least one relation")
    return CheckedSql(text=sql, normalized=RawStream()(statements[0]), relations=frozenset(relations),
                      statement=statement)


def describe(checked: CheckedSql) -> str:
    """A short, service-written transformation note for a chart, e.g.
    'avg(latency_ms) per iteration from analysis_a. Filter: iteration NOT IN (2).'"""
    stmt = checked.statement
    while stmt.larg is not None:  # set operations: describe the left side
        stmt = stmt.larg
    def stream(node: ast.Node) -> str:
        return RawStream()(node)  # a RawStream keeps its output between calls: one per fragment

    aggregates = []
    for target in stmt.targetList or ():
        value = getattr(target, "val", None)
        if isinstance(value, ast.FuncCall):
            aggregates.append(stream(value))
    parts = []
    head = ", ".join(aggregates)
    groups = [stream(g) for g in (stmt.groupClause or ())]
    if head and groups:
        head += f" per {', '.join(groups)}"
    elif groups:
        head = f"Grouped by {', '.join(groups)}"
    source = f"from {', '.join(sorted(checked.relations))}"
    parts.append(f"{head} {source}" if head else f"From {', '.join(sorted(checked.relations))}")
    if stmt.whereClause is not None:
        parts.append(f"Filter: {stream(stmt.whereClause)}")
    return ". ".join(parts) + "."
