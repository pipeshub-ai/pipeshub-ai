"""A database client with a test's pool in place of its own, for the real-database tests in this folder."""

from __future__ import annotations


class OwnPool:
    """The client with another pool in place of its own: asyncpg's ``Pool.acquire`` cannot be replaced on the pool."""

    def __init__(self, client: object, pool: object) -> None:
        self._client = client
        self._other_pool = pool

    def get_pool(self) -> object:
        return self._other_pool

    async def __aenter__(self) -> OwnPool:
        await self._client.__aenter__()  # type: ignore[attr-defined]
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.__aexit__(*exc)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self._client, name)
