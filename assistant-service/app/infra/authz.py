"""Which batches a user may read. Independently replaceable.

The service asks one question: of these batch IDs, which can this user read?
It is asked on every submission and every history read, so revoked access
hides affected turns immediately (decision 7).

Only SyntheticAuthorizer exists. It reads synthetic_auth.batch_access, a table
created by the synthetic seed. Production replaces the class (ASSISTANT_AUTHORIZER),
for example with claims from the trusted gateway; nothing else changes.
"""

from collections.abc import Iterable
from typing import Protocol

from psycopg_pool import AsyncConnectionPool

from ..config import Settings


class BatchAuthorizer(Protocol):
    async def readable(self, user: str, batch_ids: Iterable[str]) -> set[str]:
        """The subset of batch_ids the user may read."""
        ...


class SyntheticAuthorizer:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def readable(self, user: str, batch_ids: Iterable[str]) -> set[str]:
        ids = sorted(set(batch_ids))
        if not ids:
            return set()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT batch_id FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = ANY(%s)",
                (user, ids),
            )
            return {row[0] for row in await cur.fetchall()}


def make_authorizer(settings: Settings, pool: AsyncConnectionPool) -> BatchAuthorizer:
    if settings.authorizer == "synthetic":
        return SyntheticAuthorizer(pool)
    raise ValueError(f"unknown authorizer {settings.authorizer!r}")
