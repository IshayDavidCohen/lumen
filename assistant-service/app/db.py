"""Two connection pools with separate credentials (ARCHITECTURE.md, Database isolation).

app:    assistant_app. Conversation storage, grants, context lookup. Autocommit;
        multi-statement work uses explicit transactions.
reader: assistant_reader. Generated SQL only. Sized to max_concurrent_executions,
        which also bounds concurrent queries. The executor manages its
        transactions explicitly (BEGIN ... ROLLBACK) so cancellation stays simple.
"""

from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from .config import Settings


@dataclass
class Database:
    app: AsyncConnectionPool
    reader: AsyncConnectionPool

    async def close(self) -> None:
        await self.reader.close()
        await self.app.close()


async def _autocommit(conn: AsyncConnection) -> None:
    await conn.set_autocommit(True)


async def open_database(settings: Settings) -> Database:
    if not (settings.app_database_url and settings.reader_database_url):
        raise RuntimeError("ASSISTANT_APP_DATABASE_URL and ASSISTANT_READER_DATABASE_URL are required")
    app = AsyncConnectionPool(
        settings.app_database_url.get_secret_value(),
        min_size=1, max_size=settings.app_pool_max, configure=_autocommit, open=False,
        check=AsyncConnectionPool.check_connection, name="assistant-app",
    )
    reader = AsyncConnectionPool(
        settings.reader_database_url.get_secret_value(),
        min_size=1, max_size=settings.max_concurrent_executions, configure=_autocommit, open=False,
        check=AsyncConnectionPool.check_connection, name="assistant-reader",
    )
    await app.open(wait=True, timeout=15)
    await reader.open(wait=True, timeout=15)
    return Database(app=app, reader=reader)
