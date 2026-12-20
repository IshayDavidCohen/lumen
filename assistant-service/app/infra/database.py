"""Connection pools. Each process opens only what it needs, with its own
credentials (ARCHITECTURE.md, Database isolation).

app:    assistant-api: conversation storage and the outbox.
        assistant-worker: execution state, grants, context lookup.
        Autocommit; multi-statement work uses explicit transactions.
reader: assistant-worker only. assistant_reader, generated SQL only. Sized to
        max_concurrent_executions, which also bounds concurrent queries. The
        executor manages its transactions explicitly (BEGIN ... ROLLBACK).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from psycopg import AsyncConnection, OperationalError
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import SecretStr

from ..config import Settings
from ..domain.errors import Unavailable


@asynccontextmanager
async def connection(pool: AsyncConnectionPool) -> AsyncIterator[AsyncConnection]:
    """pool.connection(), with a lost or unreachable database raised as Unavailable,
    so the application can retry without knowing the driver."""
    try:
        async with pool.connection() as conn:
            yield conn
    except (OperationalError, PoolTimeout) as exc:
        raise Unavailable(type(exc).__name__) from exc


@dataclass
class Database:
    app: AsyncConnectionPool
    reader: AsyncConnectionPool | None = None

    async def close(self) -> None:
        if self.reader is not None:
            await self.reader.close()
        await self.app.close()


async def _autocommit(conn: AsyncConnection) -> None:
    await conn.set_autocommit(True)


async def _pool(url: SecretStr, max_size: int, name: str, settings: Settings) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(
        url.get_secret_value(), min_size=1, max_size=max_size, configure=_autocommit, open=False,
        check=AsyncConnectionPool.check_connection, timeout=settings.pool_timeout_s, name=name,
    )
    await pool.open(wait=True, timeout=15)
    return pool


async def open_api_database(settings: Settings) -> Database:
    if not settings.api_database_url:
        raise RuntimeError("ASSISTANT_API_DATABASE_URL is required")
    return Database(app=await _pool(settings.api_database_url, settings.api_pool_max, "assistant-api", settings))


async def open_worker_database(settings: Settings) -> Database:
    if not (settings.worker_database_url and settings.reader_database_url):
        raise RuntimeError("ASSISTANT_WORKER_DATABASE_URL and ASSISTANT_READER_DATABASE_URL are required")
    app = await _pool(settings.worker_database_url, settings.worker_pool_max, "assistant-worker", settings)
    try:
        reader = await _pool(settings.reader_database_url, settings.max_concurrent_executions,
                             "assistant-reader", settings)
    except BaseException:
        await app.close()
        raise
    return Database(app=app, reader=reader)
