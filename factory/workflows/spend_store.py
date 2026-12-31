from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, cast

from pydantic_ai_harness.spend_limits import PostgresSpendStore, SpendEntry, Spent

PoolProvider = Callable[[], Awaitable[Any]]


class LazyPostgresSpendStore:
    """A `BatchSpendStore` that connects on its first call, with one `PostgresSpendStore` per event loop's pool.

    The workflows runtime constructs `SpendLimits` with the agents at import, before any task (and any event loop)
    exists, and its `read`/`accrue` operations run in chained tasks that open their own pool. The in-process modes
    share it so both paths count spend the same way.
    """

    def __init__(self, pool: PoolProvider | None = None, *, table: str = "spend") -> None:
        self._pool = pool
        self._table = table
        self._stores: dict[int, PostgresSpendStore] = {}

    async def _store(self) -> PostgresSpendStore:
        if self._pool is None:
            from factory.db import workflows_db

            pool = await workflows_db().pool()
        else:
            pool = await self._pool()
        store = self._stores.get(id(pool))
        if store is None:
            store = self._stores[id(pool)] = PostgresSpendStore(cast(Any, pool), table=self._table)
        return store

    async def get_many(self, keys: Sequence[str]) -> Mapping[str, Spent]:
        return await (await self._store()).get_many(keys)

    async def add_many(self, entries: Sequence[SpendEntry]) -> Mapping[str, Spent]:
        return await (await self._store()).add_many(entries)
