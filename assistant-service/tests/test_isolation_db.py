"""DATABASE-ENFORCED isolation: no application code in the path.

Every query here runs directly as assistant_reader, bypassing the SQL guard,
the executor and the orchestrator, to prove the database alone limits
generated SQL to the batches granted to the current transaction.
Application-enforced restrictions are tested separately (test_sql_guard.py).
"""

import psycopg
import pytest

from tests.conftest import needs_db

pytestmark = needs_db

OUTLIER = 999  # batch-0421 (run-0421), never granted in these tests unless stated


@pytest.fixture
def reader(dsns):
    with psycopg.connect(dsns.reader, autocommit=True) as conn:
        yield conn


@pytest.fixture
def app(dsns):
    with psycopg.connect(dsns.app, autocommit=True) as conn:
        yield conn


def begin(reader) -> str:
    reader.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY")
    return reader.execute("SELECT pg_current_xact_id()::text").fetchone()[0]


def grant(app, xid: str, *rows: tuple[str, str, str]) -> None:
    for relation, batch_id, value in rows:
        app.execute("INSERT INTO assistant_scope.grants (xid, relation, batch_id, filter_value) "
                    "VALUES (%s::xid8, %s, %s, %s)", (xid, relation, batch_id, value))


A_0419 = ("analysis_a", "batch-0419", "run-0419")
A_0420 = ("analysis_a", "batch-0420", "run-0420")
A_0421 = ("analysis_a", "batch-0421", "run-0421")
B_0419 = ("analysis_b", "batch-0419", "batch-0419")


def error(reader, query: str) -> psycopg.Error:
    reader.execute("ROLLBACK")
    with pytest.raises(psycopg.Error) as info:
        reader.execute(query)
    return info.value


def test_query_without_a_filter_returns_only_granted_rows(reader, app):
    grant(app, begin(reader), A_0419)
    rows = reader.execute("SELECT batch_id, iteration, latency_ms FROM analysis_a").fetchall()
    assert len(rows) == 6 and {r[0] for r in rows} == {"batch-0419"}
    means = reader.execute("SELECT iteration, avg(latency_ms) FROM analysis_a GROUP BY 1 ORDER BY 1").fetchall()
    assert means == [(0, 12.0), (1, 15.0), (2, 48.0)]


def test_without_a_grant_every_view_is_empty(reader):
    begin(reader)
    assert reader.execute("SELECT count(*) FROM analysis_a").fetchone() == (0,)
    assert reader.execute("SELECT count(*) FROM analysis_b").fetchone() == (0,)


def test_two_selected_batches_never_include_the_unauthorized_run(reader, app):
    grant(app, begin(reader), A_0419, A_0420)
    rows = reader.execute("SELECT batch_id, max(latency_ms) FROM analysis_a GROUP BY 1 ORDER BY 1").fetchall()
    assert rows == [("batch-0419", 50.0), ("batch-0420", 16.0)]


def test_joins_stay_scoped(reader, app):
    grant(app, begin(reader), A_0419)  # analysis_b not granted
    assert reader.execute(
        "SELECT count(*) FROM analysis_a a JOIN analysis_b b USING (batch_id, iteration)").fetchone() == (0,)
    reader.execute("ROLLBACK")
    grant(app, begin(reader), A_0419, B_0419)
    rows = reader.execute(
        "SELECT a.batch_id, b.loss_pct FROM analysis_a a JOIN analysis_b b USING (batch_id, iteration) "
        "WHERE a.iteration = 2").fetchall()
    assert {r[0] for r in rows} == {"batch-0419"} and all(float(r[1]) < 50 for r in rows)


def test_a_grant_does_not_outlive_its_transaction_even_without_cleanup(reader, app):
    xid = begin(reader)
    grant(app, xid, A_0421)
    reader.execute("ROLLBACK")  # cleanup deliberately skipped: the grant row stays
    assert app.execute("SELECT count(*) FROM assistant_scope.grants WHERE xid = %s::xid8", (xid,)).fetchone() == (1,)
    pid = reader.execute("SELECT pg_backend_pid()").fetchone()
    for _ in range(3):  # same connection, new transactions
        begin(reader)
        assert reader.execute("SELECT pg_backend_pid()").fetchone() == pid
        assert reader.execute("SELECT count(*) FROM analysis_a").fetchone() == (0,)
        reader.execute("ROLLBACK")


def test_stale_grants_are_purged_once_their_transaction_ended(reader, app):
    xid = begin(reader)
    grant(app, xid, A_0419)
    still_running = app.execute(
        "DELETE FROM assistant_scope.grants WHERE xid < pg_snapshot_xmin(pg_current_snapshot())").rowcount
    assert still_running == 0  # the transaction is open: kept
    reader.execute("ROLLBACK")
    assert app.execute(
        "DELETE FROM assistant_scope.grants WHERE xid < pg_snapshot_xmin(pg_current_snapshot())").rowcount == 1


def test_concurrent_transactions_see_only_their_own_grants(dsns, app):
    with psycopg.connect(dsns.reader, autocommit=True) as user1, psycopg.connect(dsns.reader, autocommit=True) as user2:
        grant(app, begin(user1), A_0419)
        grant(app, begin(user2), A_0421)
        q = "SELECT DISTINCT batch_id, max(latency_ms) OVER () FROM analysis_a"
        assert user1.execute(q).fetchall() == [("batch-0419", 50.0)]
        assert user2.execute(q).fetchall() == [("batch-0421", float(OUTLIER))]


def test_security_barrier_stops_leaks_through_errors(reader, app):
    # Without security_barrier the planner may evaluate this condition on
    # run-0421's rows before the grant join and fail with division by zero,
    # revealing that a 999 ms row exists.
    grant(app, begin(reader), A_0419)
    rows = reader.execute("SELECT count(*) FROM analysis_a WHERE 1 / (latency_ms::int - 999) <> 7").fetchone()
    assert rows == (6,)


@pytest.mark.parametrize("query,sqlstate", [
    ("SELECT * FROM etl.analysis_a", "42501"),  # base table
    ("SELECT * FROM analysis_a_unknown", "42P01"),
    ("SELECT source_ip FROM analysis_a", "42703"),  # column not exposed
    ("SELECT * FROM etl.batches", "42501"),
    ("SELECT * FROM synthetic_auth.batch_access", "42501"),
    ("SELECT * FROM assistant_scope.grants", "42501"),
    ("SELECT * FROM assistant.messages", "42501"),
    ("INSERT INTO assistant_scope.grants VALUES ('1', 'analysis_a', 'x', 'run-0421')", "25006"),
    ("DELETE FROM analysis_a", "25006 55000"),  # read-only, or join views are not updatable
    ("CREATE TEMP TABLE t (x int)", "25006"),
    ("SELECT pg_read_file('pg_hba.conf')", "42501"),
])
def test_direct_access_and_writes_are_denied(reader, query, sqlstate):
    assert error(reader, query).sqlstate in sqlstate.split()


def test_session_settings_cannot_widen_scope(reader, app):
    begin(reader)
    reader.execute("SELECT set_config('assistant.scope', 'run-0421', true)")
    reader.execute("SET LOCAL search_path = etl, assistant_scope")
    assert reader.execute("SELECT count(*) FROM analysis_a").fetchone() == (0,)
    reader.execute("ROLLBACK")
    assert error(reader, "SET SESSION AUTHORIZATION assistant_app").sqlstate == "42501"
    assert error(reader, "SET ROLE assistant_app").sqlstate == "42501"


def test_statements_after_commit_run_without_grants(reader, app):
    grant(app, begin(reader), A_0419)
    cur = reader.cursor()
    cur.execute("SELECT 1; COMMIT; SELECT count(*) FROM analysis_a")  # simple protocol
    results = [cur.fetchall() if cur.description else None]
    while cur.nextset():
        results.append(cur.fetchall() if cur.description else None)
    assert results[-1] == [(0,)]


def test_the_extended_protocol_refuses_several_statements(reader):
    begin(reader)
    with pytest.raises(psycopg.errors.SyntaxError, match="multiple commands"):
        reader.execute("DECLARE c CURSOR FOR SELECT 1; SELECT 2", binary=True)


def test_repeatable_read_fails_closed(reader, app):
    reader.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    xid = reader.execute("SELECT pg_current_xact_id()::text").fetchone()[0]  # snapshot taken here
    grant(app, xid, A_0419)
    assert reader.execute("SELECT count(*) FROM analysis_a").fetchone() == (0,)


def test_reader_privileges_match_the_design(reader):
    q = lambda sql: reader.execute(sql).fetchone()[0]
    assert q("SELECT current_setting('default_transaction_read_only')") == "on"
    assert q("SELECT current_setting('search_path')") == "assistant_scope"
    assert q("SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls FROM pg_roles WHERE rolname = current_user") is False
    assert q("SELECT has_schema_privilege('etl', 'USAGE')") is False
    assert q("SELECT has_table_privilege('assistant_scope.grants', 'SELECT')") is False
    assert q("SELECT has_table_privilege('assistant_scope.analysis_a', 'SELECT')") is True
