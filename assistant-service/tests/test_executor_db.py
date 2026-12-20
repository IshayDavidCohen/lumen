"""The executor against real PostgreSQL: both layers together, plus the
operational cases: failed grant cleanup, connection reuse, concurrent users,
cancellation, limits, and the startup isolation check.
"""

import asyncio
import time

import pytest

from app.application.sql_guard import check_sql
from app.domain.catalog import load_catalog
from app.domain.errors import SqlFailed
from app.infra.etl_access import relation_types, resolve_scope
from app.infra.executor import Executor
from tests.conftest import SERVICE, make_settings, needs_db

pytestmark = needs_db

CATALOG = load_catalog(str(SERVICE / "synthetic" / "catalog.toml"))
# 6^12 rows: minutes of work, passes the guard.
SLOW = "SELECT count(*) AS n FROM " + ", ".join(f"analysis_a t{i}" for i in range(12))


async def scope_for(db, *batch_ids):
    async with db.app.connection() as conn:
        types = await relation_types(conn, CATALOG)
        return await resolve_scope(conn, CATALOG, types, list(batch_ids))


async def ready(db, settings) -> Executor:
    executor = Executor(db, settings)
    assert await executor.verify_isolation(CATALOG) == []
    return executor


def checked(sql):
    return check_sql(sql, CATALOG.names)


async def test_selected_batches_only_through_the_executor(db, settings):
    executor = await ready(db, settings)
    result = await executor.run(
        checked("SELECT batch_id, iteration, avg(latency_ms) AS mean_ms FROM analysis_a GROUP BY 1, 2 ORDER BY 1, 2"),
        await scope_for(db, "batch-0419", "batch-0420"), "r1")
    assert result.columns == ["batch_id", "iteration", "mean_ms"]
    assert result.rows == [["batch-0419", 0, 12.0], ["batch-0419", 1, 15.0], ["batch-0419", 2, 48.0],
                           ["batch-0420", 0, 10.0], ["batch-0420", 1, 13.0], ["batch-0420", 2, 15.0]]
    assert result.batch_ids == ["batch-0419", "batch-0420"] and not result.truncated
    assert result.is_numeric("mean_ms") and not result.is_numeric("batch_id")


async def test_missing_analysis_is_simply_not_granted(db, settings):
    executor = await ready(db, settings)
    scope = await scope_for(db, "batch-0419", "batch-0420")
    assert scope.batches[1].analyses == {"analysis_a": "available", "analysis_b": "missing"}
    result = await executor.run(checked("SELECT batch_id, count(*) AS n FROM analysis_b GROUP BY 1"), scope, "r1")
    assert result.rows == [["batch-0419", 3]]
    assert scope.coverage_gaps() == ["analysis_b is missing for batch-0420."]


async def test_failed_cleanup_on_a_reused_connection_grants_nothing(dsns, monkeypatch):
    from app.infra.database import open_worker_database

    settings = make_settings(dsns, max_concurrent_executions=1)  # one reader connection: always reused
    db = await open_worker_database(settings)
    try:
        executor = await ready(db, settings)

        async def broken_revoke(xid):
            raise RuntimeError("simulated cleanup failure")

        monkeypatch.setattr(executor, "_revoke", broken_revoke)
        q = checked("SELECT batch_id, max(latency_ms) AS top FROM analysis_a GROUP BY 1")
        first = await executor.run(q, await scope_for(db, "batch-0419"), "r1")
        async with db.app.connection() as conn:
            left = await (await conn.execute("SELECT count(*) FROM assistant_scope.grants")).fetchone()
        assert left == (1,)  # the stale grant really is there
        second = await executor.run(q, await scope_for(db, "batch-0420"), "r2")
        assert first.rows == [["batch-0419", 50.0]]
        assert second.rows == [["batch-0420", 16.0]]  # not batch-0419: nothing inherited
        assert db.reader.get_stats()["pool_size"] == 1  # both queries used the same connection
        assert await executor.purge_stale_grants() == 2
    finally:
        await db.close()


async def test_concurrent_users_never_see_each_others_rows(db, settings):
    executor = await ready(db, settings)
    mine = await scope_for(db, "batch-0419")
    theirs = await scope_for(db, "batch-0421")  # synthetic-user-2's batch
    q = checked("SELECT batch_id, max(latency_ms) AS top FROM analysis_a GROUP BY 1")
    results = await asyncio.gather(*[
        executor.run(q, mine if i % 2 == 0 else theirs, f"r{i}") for i in range(24)])
    for i, result in enumerate(results):
        expected = [["batch-0419", 50.0]] if i % 2 == 0 else [["batch-0421", 999.0]]
        assert result.rows == expected


async def test_row_limit_truncates_without_reading_everything(dsns):
    from app.infra.database import open_worker_database

    settings = make_settings(dsns, query_max_rows=4)
    db = await open_worker_database(settings)
    try:
        executor = await ready(db, settings)
        result = await executor.run(checked("SELECT iteration, latency_ms FROM analysis_a"),
                                    await scope_for(db, "batch-0419"), "r1")
        assert len(result.rows) == 4 and result.truncated
        preview = result.preview(max_rows=2, max_bytes=8192)
        assert preview["row_count"] is None and preview["truncated"] and len(preview["rows"]) == 2
    finally:
        await db.close()


async def test_byte_limit_truncates(dsns):
    from app.infra.database import open_worker_database

    settings = make_settings(dsns, query_max_bytes=40)
    db = await open_worker_database(settings)
    try:
        executor = await ready(db, settings)
        result = await executor.run(checked("SELECT batch_id, latency_ms FROM analysis_a"),
                                    await scope_for(db, "batch-0419"), "r1")
        assert result.truncated and 0 < len(result.rows) < 6
    finally:
        await db.close()


async def test_statement_timeout(dsns):
    from app.infra.database import open_worker_database

    settings = make_settings(dsns, query_timeout_ms=300)
    db = await open_worker_database(settings)
    try:
        executor = await ready(db, settings)
        started = time.monotonic()
        with pytest.raises(SqlFailed, match="exceeded the 0.3 s limit"):
            await executor.run(checked(SLOW), await scope_for(db, "batch-0419"), "r1")
        assert time.monotonic() - started < 3
        ok = await executor.run(checked("SELECT count(*) AS n FROM analysis_a"), await scope_for(db, "batch-0419"), "r2")
        assert ok.rows == [[6]]
    finally:
        await db.close()


async def test_cancellation_stops_the_server_query_and_cleans_up(db, settings, admin):
    executor = await ready(db, settings)
    task = asyncio.create_task(executor.run(checked(SLOW), await scope_for(db, "batch-0419"), "r1"))
    await asyncio.sleep(0.5)
    running = admin.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' AND state = 'active'").fetchone()
    assert running == (1,)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(20):
        active = admin.execute("SELECT count(*) FROM pg_stat_activity "
                               "WHERE usename = 'assistant_reader' AND state = 'active'").fetchone()
        if active == (0,):
            break
        await asyncio.sleep(0.1)
    assert active == (0,)
    assert admin.execute("SELECT count(*) FROM assistant_scope.grants").fetchone() == (0,)
    result = await executor.run(checked("SELECT count(*) AS n FROM analysis_a"), await scope_for(db, "batch-0419"), "r2")
    assert result.rows == [[6]]  # the pool recovered


async def test_database_errors_reach_the_model_sanitized(db, settings):
    executor = await ready(db, settings)
    with pytest.raises(SqlFailed, match='column "nope" does not exist'):
        await executor.run(checked("SELECT nope FROM analysis_a"), await scope_for(db, "batch-0419"), "r1")
    with pytest.raises(SqlFailed, match="distinct name"):
        await executor.run(checked("SELECT iteration, iteration FROM analysis_a"), await scope_for(db, "batch-0419"), "r1")


async def test_startup_check_disables_sql_when_the_reader_can_read_a_source_table(db, settings, admin):
    admin.execute("GRANT USAGE ON SCHEMA etl TO assistant_reader")
    admin.execute("GRANT SELECT ON etl.analysis_a TO assistant_reader")
    try:
        executor = Executor(db, settings)
        problems = await executor.verify_isolation(CATALOG)
        assert problems == ["reader can read source table etl.analysis_a directly"]
        with pytest.raises(SqlFailed, match="disabled"):
            await executor.run(checked("SELECT count(*) AS n FROM analysis_a"), await scope_for(db, "batch-0419"), "r1")
    finally:
        admin.execute("REVOKE SELECT ON etl.analysis_a FROM assistant_reader")
        admin.execute("REVOKE USAGE ON SCHEMA etl FROM assistant_reader")


async def test_executor_refuses_until_verified(db, settings):
    with pytest.raises(SqlFailed, match="disabled"):
        await Executor(db, settings).run(checked("SELECT count(*) AS n FROM analysis_a"),
                                         await scope_for(db, "batch-0419"), "r1")


async def test_a_first_row_over_the_byte_limit_is_truncated_not_empty(dsns):
    from app.infra.database import open_worker_database

    settings = make_settings(dsns, query_max_bytes=10)  # every row is longer than 10 bytes
    db = await open_worker_database(settings)
    try:
        executor = await ready(db, settings)
        result = await executor.run(checked("SELECT batch_id, latency_ms FROM analysis_a"),
                                    await scope_for(db, "batch-0419"), "r1")
        assert result.rows == [] and result.truncated and not result.empty
    finally:
        await db.close()
