"""The reference analytics (scoped_sql/) against real PostgreSQL: the SQL guard
and database-enforced scope together, plus the operational cases: failed grant
cleanup, connection reuse, concurrent users, limits, timeouts and the isolation
check. Database-only isolation is in test_isolation_db.py."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from assistant.application.sql_guard import check_sql
from assistant.domain import ScopeError, SqlFailed
from dev.setup import CATALOG
from scoped_sql.analytics import ScopedSqlAnalytics
from scoped_sql.catalog import Catalog
from tests.conftest import engine, needs_db

pytestmark = needs_db

NAMES = Catalog.load(CATALOG).names
# 6^12 rows: minutes of work, passes the guard.
SLOW = "SELECT count(*) AS n FROM " + ", ".join(f"analysis_a t{i}" for i in range(12))


def checked(sql):
    return check_sql(sql, NAMES)


def test_context_describes_batches_and_relations_without_physical_names(analytics):
    scope = analytics.load_context(["batch-0419", "batch-0420"])
    assert scope.batch_ids == ["batch-0419", "batch-0420"]
    assert scope.batches[1].analyses == {"analysis_a": "available", "analysis_b": "missing"}
    a = scope.relations["analysis_a"]
    assert list(a.columns) == ["batch_id", "iteration", "latency_ms"]
    assert (a.columns["latency_ms"].type, a.columns["latency_ms"].unit) == ("double precision", "ms")
    assert "run-0419" not in repr(scope) and "etl." not in repr(scope) and "source_ip" not in repr(scope)
    assert analytics.load_context(["batch-0422"]).batches[0].analyses["analysis_a"] == "pending"


def test_ambiguous_metadata_is_a_scope_error(analytics, admin):
    admin.execute("INSERT INTO etl.analysis_metadata VALUES ('batch-0419', 'analysis_a', 'completed', 6)")
    try:
        with pytest.raises(ScopeError, match="more than one analysis_a"):
            analytics.load_context(["batch-0419"])
    finally:
        admin.execute("DELETE FROM etl.analysis_metadata WHERE ctid = (SELECT max(ctid) FROM etl.analysis_metadata)")


def test_selected_batches_only(analytics):
    rows = analytics.run(
        checked("SELECT batch_id, iteration, avg(latency_ms) AS mean_ms FROM analysis_a GROUP BY 1, 2 ORDER BY 1, 2"),
        analytics.load_context(["batch-0419", "batch-0420"]), 10)
    assert rows.columns == ["batch_id", "iteration", "mean_ms"] and rows.types == ["text", "int4", "float8"]
    assert rows.rows == [["batch-0419", 0, 12.0], ["batch-0419", 1, 15.0], ["batch-0419", 2, 48.0],
                         ["batch-0420", 0, 10.0], ["batch-0420", 1, 13.0], ["batch-0420", 2, 15.0]]
    assert not rows.truncated


def test_missing_analysis_is_simply_not_granted(analytics):
    scope = analytics.load_context(["batch-0419", "batch-0420"])
    rows = analytics.run(checked("SELECT batch_id, count(*) AS n FROM analysis_b GROUP BY 1"), scope, 10)
    assert rows.rows == [["batch-0419", 3]]
    assert scope.coverage_gaps() == ["analysis_b is missing for batch-0420."]


def test_failed_cleanup_on_a_reused_connection_grants_nothing(dsns, app_engine, monkeypatch):
    reader = engine(dsns.reader, pool_size=1, max_overflow=0)  # one reader connection: always reused
    analytics = ScopedSqlAnalytics(app_engine, reader, Catalog.load(CATALOG))
    try:
        assert analytics.verify_isolation() == []

        def broken_revoke(xid):
            raise RuntimeError("simulated cleanup failure")

        monkeypatch.setattr(analytics, "_revoke", broken_revoke)
        q = checked("SELECT batch_id, max(latency_ms) AS top FROM analysis_a GROUP BY 1")
        first = analytics.run(q, analytics.load_context(["batch-0419"]), 10)
        with app_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM assistant_scope.grants")).scalar() == 1  # left behind
        second = analytics.run(q, analytics.load_context(["batch-0420"]), 10)
        assert first.rows == [["batch-0419", 50.0]]
        assert second.rows == [["batch-0420", 16.0]]  # not batch-0419: nothing inherited
        assert reader.pool.checkedin() == 1  # both queries used the same connection
        assert analytics.purge_stale_grants() == 2
    finally:
        reader.dispose()


def test_concurrent_users_never_see_each_others_rows(analytics):
    mine = analytics.load_context(["batch-0419"])
    theirs = analytics.load_context(["batch-0421"])  # synthetic-user-2's batch
    q = checked("SELECT batch_id, max(latency_ms) AS top FROM analysis_a GROUP BY 1")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda i: analytics.run(q, mine if i % 2 == 0 else theirs, 10), range(24)))
    for i, rows in enumerate(results):
        assert rows.rows == ([["batch-0419", 50.0]] if i % 2 == 0 else [["batch-0421", 999.0]])


def test_row_and_byte_limits_truncate(app_engine, reader_engine):
    scope_of = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(CATALOG)).load_context
    four = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(CATALOG), max_rows=4)
    rows = four.run(checked("SELECT iteration, latency_ms FROM analysis_a"), scope_of(["batch-0419"]), 10)
    assert len(rows.rows) == 4 and rows.truncated
    small = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(CATALOG), max_bytes=40)
    rows = small.run(checked("SELECT batch_id, latency_ms FROM analysis_a"), scope_of(["batch-0419"]), 10)
    assert rows.truncated and 0 < len(rows.rows) < 6
    tiny = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(CATALOG), max_bytes=10)
    rows = tiny.run(checked("SELECT batch_id, latency_ms FROM analysis_a"), scope_of(["batch-0419"]), 10)
    assert rows.rows == [] and rows.truncated  # the first row alone is over: truncated, not empty


def test_statement_timeout_stops_the_query_and_cleans_up(analytics, admin):
    started = time.monotonic()
    with pytest.raises(SqlFailed, match="exceeded the 0.3 s limit"):
        analytics.run(checked(SLOW), analytics.load_context(["batch-0419"]), 0.3)
    assert time.monotonic() - started < 3
    assert admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' "
                         "AND state = 'active'").fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM assistant_scope.grants").fetchone() == (0,)
    ok = analytics.run(checked("SELECT count(*) AS n FROM analysis_a"), analytics.load_context(["batch-0419"]), 10)
    assert ok.rows == [[6]]  # the connection recovered


def test_database_errors_reach_the_model_sanitized(analytics):
    with pytest.raises(SqlFailed, match='column "nope" does not exist'):
        analytics.run(checked("SELECT nope FROM analysis_a"), analytics.load_context(["batch-0419"]), 10)


def test_queries_are_refused_until_isolation_is_verified_and_when_it_fails(app_engine, reader_engine, admin):
    admin.execute("GRANT USAGE ON SCHEMA etl TO assistant_reader")
    admin.execute("GRANT SELECT ON etl.analysis_a TO assistant_reader")
    try:
        unchecked = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(CATALOG))
        assert unchecked.problems is None
        with pytest.raises(SqlFailed, match="disabled"):  # verified on first use, and refused
            unchecked.run(checked("SELECT count(*) AS n FROM analysis_a"), unchecked.load_context(["batch-0419"]), 10)
        assert unchecked.problems == ["reader can read source table etl.analysis_a directly"]
    finally:
        admin.execute("REVOKE SELECT ON etl.analysis_a FROM assistant_reader")
        admin.execute("REVOKE USAGE ON SCHEMA etl FROM assistant_reader")
