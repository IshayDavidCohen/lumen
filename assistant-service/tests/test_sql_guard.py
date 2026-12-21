"""APPLICATION-ENFORCED restrictions: the SQL guard alone, no database.

These are defense in depth and model feedback. Isolation does not depend on
them: test_isolation_db.py proves the database enforces scope without the guard.
"""

import pytest

from assistant.application.sql_guard import SqlRejected, check_sql, describe

RELATIONS = frozenset({"analysis_a", "analysis_b"})

ACCEPTED = [
    "SELECT iteration, AVG(latency_ms) AS mean_ms FROM analysis_a GROUP BY iteration ORDER BY iteration",
    "SELECT batch_id, iteration, avg(latency_ms) AS mean_ms FROM analysis_a WHERE iteration NOT IN (2) GROUP BY 1, 2",
    "WITH m AS (SELECT batch_id, iteration, avg(latency_ms) AS v FROM analysis_a GROUP BY 1, 2) SELECT * FROM m",
    "SELECT a.batch_id, b.loss_pct FROM analysis_a a JOIN analysis_b b USING (batch_id, iteration)",
    "SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FROM analysis_a",
    "SELECT iteration, latency_ms - lag(latency_ms) OVER (ORDER BY iteration) FROM analysis_a",
    "SELECT count(*) FROM analysis_a WHERE latency_ms > (SELECT avg(latency_ms) FROM analysis_a)",
    "SELECT extract(year FROM DATE '2026-12-20') AS y, count(*) FROM analysis_a GROUP BY 1",
    "SELECT iteration FROM analysis_a UNION SELECT iteration FROM analysis_b",
]


@pytest.mark.parametrize("sql", ACCEPTED)
def test_accepted(sql):
    assert check_sql(sql, RELATIONS).relations <= RELATIONS


REJECTED = [
    ("SELECT 1; SELECT 2 FROM analysis_a", "exactly one"),
    ("SELECT * FROM analysis_a; COMMIT", "exactly one"),
    ("DELETE FROM analysis_a", "Only SELECT"),
    ("WITH d AS (DELETE FROM analysis_a RETURNING *) SELECT * FROM d", "Only SELECT"),
    ("SELECT * INTO t FROM analysis_a", "SELECT INTO"),
    ("SELECT * FROM analysis_a FOR UPDATE", "Row locks"),
    ("SELECT * FROM etl.analysis_a", "without a schema"),
    ("SELECT * FROM assistant_scope.grants", "without a schema"),
    ("SELECT * FROM grants", "Unknown relation"),
    ("SELECT * FROM pg_class", "Unknown relation"),
    ("SELECT * FROM generate_series(1, 3)", "Functions in FROM"),
    ("SELECT pg_sleep(10) FROM analysis_a", "pg_sleep"),
    ("SELECT now() FROM analysis_a", "now"),
    ("SELECT set_config('x', 'y', true) FROM analysis_a", "set_config"),
    ("SELECT current_setting('search_path') FROM analysis_a", "current_setting"),
    ("SELECT pg_catalog.pg_read_file('x') FROM analysis_a", "pg_read_file"),
    ("SELECT public.f(latency_ms) FROM analysis_a", "Schema-qualified"),
    ("SELECT * FROM analysis_a WHERE iteration = $1", "Parameters"),
    ("SELECT * FROM analysis_a TABLESAMPLE SYSTEM (10)", "TABLESAMPLE"),
    ("SET search_path = etl", "Only SELECT"),
    ("SELECT 1", "at least one relation"),
    ("SELEC iteration FROM analysis_a", "syntax error"),
]


@pytest.mark.parametrize("sql,reason", REJECTED)
def test_rejected(sql, reason):
    with pytest.raises(SqlRejected, match=reason):
        check_sql(sql, RELATIONS)


def test_normalization_ignores_formatting_but_not_values():
    a = check_sql("select  iteration, AVG( latency_ms ) from analysis_a where iteration<>2 group by 1", RELATIONS)
    b = check_sql("SELECT iteration, avg(latency_ms) FROM analysis_a WHERE iteration <> 2 GROUP BY 1", RELATIONS)
    c = check_sql("SELECT iteration, avg(latency_ms) FROM analysis_a WHERE iteration <> 1 GROUP BY 1", RELATIONS)
    assert a.normalized == b.normalized != c.normalized


def test_cte_names_are_not_reported_as_relations():
    checked = check_sql("WITH t AS (SELECT * FROM analysis_b) SELECT * FROM t", RELATIONS)
    assert checked.relations == {"analysis_b"}


def test_service_written_chart_note():
    checked = check_sql(
        "SELECT iteration, AVG(latency_ms) AS mean_ms FROM analysis_a WHERE iteration NOT IN (2) "
        "GROUP BY iteration ORDER BY iteration", RELATIONS)
    assert describe(checked) == "avg(latency_ms) per iteration from analysis_a. Filter: iteration NOT IN (2)."
    plain = check_sql("SELECT iteration, latency_ms FROM analysis_a", RELATIONS)
    assert describe(plain) == "From analysis_a."
