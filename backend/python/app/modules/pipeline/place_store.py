"""Where a recovery pass keeps its place per organisation: the cluster's key-value store, under the indexing service's ``state:`` prefix.

One implementation for every pass that resumes where it stopped: a subclass names its key prefix, what it is called in the log, the empty
place and how a stored value is read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Generic, TypeVar

if TYPE_CHECKING:
    import logging

P = TypeVar("P")


class ConfigPlaceStoreBase(Generic[P]):
    """The place of one pass per organisation. A store that cannot be read or written costs the place (the pass starts again, which is
    safe), never the pass."""

    PREFIX: str = ""
    #: What the log calls the place, as in "Could not read the <WHAT>'s place of <org>".
    WHAT: str = "pass"

    def __init__(self, config_service: Any, logger: logging.Logger) -> None:  # noqa: ANN401
        self._config = config_service
        self._logger = logger

    def _empty(self) -> P:
        raise NotImplementedError

    def _read(self, raw: object) -> P:
        raise NotImplementedError

    def _write(self, place: P) -> object:
        raise NotImplementedError

    async def load(self, org_id: str) -> P:
        try:
            return self._read(await self._config.get_config(self.PREFIX + org_id, None, use_cache=False, keep_in_cache=False))
        except Exception as exc:
            self._logger.warning("Could not read the %s's place of %s (%s): it starts over", self.WHAT, org_id, type(exc).__name__)
            return self._empty()

    async def save(self, org_id: str, place: P) -> None:
        try:
            written = self._write(place)
            if not await self._config.update_config(self.PREFIX + org_id, lambda _current: written, keep_in_cache=False):
                self._logger.warning("The %s's place of %s was not saved", self.WHAT, org_id)
        except Exception as exc:
            self._logger.warning("Could not save the %s's place of %s (%s)", self.WHAT, org_id, type(exc).__name__)
