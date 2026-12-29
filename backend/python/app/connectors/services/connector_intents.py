"""Durable per-connector intents in the KV store.

A connector or KB delete owes cleanup that must survive a crash or a lost
event after its graph rows are gone, when nothing else remembers the connector
existed. The deleting service records an intent first, the cleanup clears it,
and a leader-elected loop runs whatever is left behind, backing off per
attempt. Each kind of cleanup gets its own directory.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.configuration_service import NO_CHANGE, delete_config_confirmed
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_detached, system
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

def owner_of(item: dict[str, Any]) -> object:
    """The org a stored app or intent belongs to: compared with the caller's, never acted as."""
    return item.get("orgId")


def names_another_org(app: dict[str, Any], org_id: str | None) -> bool:
    """Whether the stored ``app`` names an org other than ``org_id``. Of the document that was read and nothing else, so it
    can be asked inside a transaction; an app that names no org is told by its links (``held_by_another_org``)."""
    return owner_of(app) not in (None, "", org_id)


async def exists_in_any_org(graph_provider: IGraphDBProvider, connector_id: str) -> bool:
    """Whether any org holds the connector: a store that scopes reads by org answers None for another org's. Only that
    it exists is told. Raises when the store cannot answer."""
    async def read() -> bool:
        with system("connector_exists"):
            return await graph_provider.get_document(
                connector_id, CollectionNames.APPS.value, raise_on_error=True
            ) is not None

    # Detached: the caller may have an org bound, which a system scope may not be nested in.
    return await spawn_detached(read(), name="connector-exists")


# What a read intent carries about where it came from; never stored.
KEYS = "_keys"
UNSCOPED_AT = "_unscopedAt"
_SETTLED = "settled-"
# Takes the place of an entry whose write was not answered, until that write can no longer be on its way. No reader takes
# it for an intent.
_WITHDRAWN = {"withdrawn": True}
_WITHDRAWN_TTL_SECONDS = 60 * 60
# A person waits for the answer, 90 s at most, and the first write can have taken half of it.
_SETTLE_SECONDS = 20.0


class IntentWriteUnanswered(Exception):
    """The store answered neither the write of an intent nor the question whether it is there: it may be stored."""


def _merged(entries: list[dict[str, Any]], keep_first: tuple[str, ...] = ()) -> dict[str, Any]:
    """The newest of one connector's entries, with the record groups all of them name, and the ``keep_first`` fields of
    the oldest entry that has any: a later request (a redelivery after the app row went) can no longer read them."""
    merged = dict(max(entries, key=lambda e: int(e.get("requestedAt") or 0)))
    first = min((e for e in entries if any(e.get(k) is not None for k in keep_first)),
                key=lambda e: int(e.get("requestedAt") or 0), default=None)
    if first is not None:
        merged |= {k: first.get(k) for k in keep_first}
    lists = [merged.get("recordGroupIds"), *(e.get("recordGroupIds") for e in entries)]
    groups = [group for groups in lists if isinstance(groups, list) for group in groups]
    if groups:
        merged["recordGroupIds"] = list(dict.fromkeys(groups))
    return merged


class ConnectorIntentStore:
    """Every delete request has an entry of its own, ``{directory}{org}/{connector}/{request}``, and settling an intent
    removes the entries that were read and no other. So nothing recorded meanwhile, by the same org or another one, can
    be removed or replaced, and no check has to be atomic with a write."""

    def __init__(self, directory: str, error_type: type[Exception], what: str, keep_first: tuple[str, ...] = ()) -> None:
        self.directory = directory
        self.keep_first = keep_first
        self.error_type = error_type
        self.what = what

    def _combined(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """What one connector's entries say together."""
        return _merged(entries, self.keep_first)

    def prefix(self, org_id: str, connector_id: str) -> str:
        return f"{self.directory}{org_id}/{connector_id}/"

    def _unscoped_key(self, connector_id: str) -> str:
        """Where earlier versions kept the intent, one for all orgs. Only ever read: a replica of such a version may put
        another org's intent there at any time. Once done with, it is named by a ``settled-`` entry of its org."""
        return f"{self.directory}{connector_id}"

    async def record(
        self,
        config_service: ConfigurationService,
        *,
        org_id: str,
        connector_id: str,
        now_ms: int | None = None,
        **fields: Any,  # noqa: ANN401
    ) -> None:
        """Raises ``error_type`` when the intent is not stored, and never will be. Also when the store does not answer and
        nobody can say: then its cause is an ``IntentWriteUnanswered``."""
        intent = {
            "orgId": org_id,
            "connectorId": connector_id,
            **fields,
            "requestedAt": get_epoch_timestamp_in_ms() if now_ms is None else now_ms,
        }
        key = self.prefix(org_id, connector_id) + uuid4().hex
        failure: Exception | None = None
        try:
            stored = await config_service.create_config_if_absent(key, intent)
        except Exception as e:  # also one raised after the value was stored
            stored, failure = False, e
        try:
            async with asyncio.timeout(_SETTLE_SECONDS):
                stored = stored or await self._was_stored(config_service, key)
        except (ConnectionError, TimeoutError) as e:
            failure = IntentWriteUnanswered(str(e))
        if not stored:
            raise self.error_type(f"could not record {self.what} for connector {connector_id}") from failure

    @staticmethod
    async def _was_stored(config_service: ConfigurationService, key: str) -> bool:
        """Whether a write of ``key`` that reported no success is stored all the same: its answer can be lost. Asked by
        creating the key, so when that succeeds the first write not only did not arrive but no longer can."""
        if await config_service.create_config_if_absent(key, _WITHDRAWN, ttl_seconds=_WITHDRAWN_TTL_SECONDS):
            return False
        found = await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        return found is not None and found != _WITHDRAWN

    async def read(self, config_service: ConfigurationService, org_id: str, connector_id: str) -> dict[str, Any] | None:
        """The org's pending intent for the connector, as ``list`` gives it. Raises when the store cannot answer."""
        keys = await config_service.list_keys_in_directory(self.prefix(org_id, connector_id))
        pending = await self._pending(config_service, [*keys, self._unscoped_key(connector_id)], raise_on_error=True)
        return next((i for i in pending if (owner_of(i), i["connectorId"]) == (org_id, connector_id)), None)

    async def clear(self, config_service: ConfigurationService, intent: dict[str, Any]) -> bool:
        """Settle ``intent``, as ``read`` or ``list`` gave it. A failed write is returned, not raised: the intent then
        runs again, and every cleanup behind one is idempotent."""
        prefix = self.prefix(str(owner_of(intent)), str(intent["connectorId"]))
        try:
            if UNSCOPED_AT in intent and not await config_service.create_config_if_absent(
                f"{prefix}{_SETTLED}{intent[UNSCOPED_AT]}",
                {"orgId": owner_of(intent), "connectorId": intent["connectorId"]},
            ):
                return False
            cleared = [await delete_config_confirmed(config_service, key) for key in intent.get(KEYS) or []]
        except Exception:
            return False
        return all(cleared)

    async def reschedule(
        self, config_service: ConfigurationService, intent: dict[str, Any], *, next_attempt_at: int,
        fields: dict[str, Any] | None = None, failed: bool = True,
    ) -> bool:
        """Count a failed attempt on ``intent`` (with the ``fields`` the caller names) and hold it until
        ``next_attempt_at``. ``failed`` False holds it without counting one."""
        count = 1 if failed else 0
        updated = {k: v for k, v in intent.items() if k not in (KEYS, UNSCOPED_AT)}
        updated |= {**(fields or {}), "attempts": int(intent.get("attempts") or 0) + count, "nextAttemptAt": next_attempt_at}
        # Its newest entry; one only an earlier version recorded gets an entry of its own, always the same.
        own = intent.get(KEYS) or []
        request = f"unscoped-{intent[UNSCOPED_AT]}" if UNSCOPED_AT in intent else uuid4().hex
        key = own[0] if own else self.prefix(str(owner_of(intent)), str(intent["connectorId"])) + request
        wrote = {"done": False}

        def count_attempt(current: Any) -> Any:  # noqa: ANN401
            wrote["done"] = False  # a lost race reads again: only the last answer counts
            if isinstance(current, dict):
                # On the entry as stored now: only the attempt and the fields named here change.
                wrote["done"] = True
                return {**current, **(fields or {}), "attempts": int(current.get("attempts") or 0) + count,
                        "nextAttemptAt": next_attempt_at}
            if own:
                return NO_CHANGE  # cleared meanwhile (the cleanup settled): not written back
            wrote["done"] = True
            return updated

        await config_service.update_config(key, count_attempt)
        return wrote["done"]

    async def set_state(
        self, config_service: ConfigurationService, intent: dict[str, Any], state: str, *, expected: tuple[str | None, ...],
        where: dict[str, Any] | None = None, **fields: Any,  # noqa: ANN401
    ) -> bool:
        """Move ``intent`` from one of the ``expected`` states (and while its fields are as in ``where``) to ``state``: one
        compare-and-set on its newest entry, so of two callers that want different states exactly one wins. False, with nothing
        written, when it is in another state or was cleared. Raises when the store does not answer."""
        own = intent.get(KEYS) or []
        moved = {"done": False}

        def move(current: Any) -> Any:  # noqa: ANN401
            moved["done"] = isinstance(current, dict) and current.get("state") in expected and all(
                current.get(name) == value for name, value in (where or {}).items()
            )
            return {**current, **fields, "state": state} if moved["done"] else NO_CHANGE

        if own:
            await config_service.update_config(own[0], move, keep_in_cache=False)
        if moved["done"]:
            intent.update(fields, state=state)
        return moved["done"]

    async def clear_for_org(self, config_service: ConfigurationService, org_id: str) -> int:
        """Drop every intent of one erased org: the org purge removes what they would clean up, and they would fail
        for ever once the org's graph and settings are gone. Returns how many were dropped."""
        dropped = 0
        for intent in await self.list(config_service):
            if owner_of(intent) == org_id and await self.clear(config_service, intent):
                dropped += 1
        return dropped

    async def list(self, config_service: ConfigurationService) -> list[dict[str, Any]]:
        """Every pending intent, one per org and connector, oldest first; malformed entries are skipped."""
        return await self._pending(config_service, await config_service.list_keys_in_directory(self.directory))

    async def _pending(
        self, config_service: ConfigurationService, keys: Iterable[str], *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        own: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
        unscoped: dict[tuple[str, str], dict[str, Any]] = {}
        settled: set[str] = set()
        for key in keys:
            shared = "/" not in key.removeprefix(self.directory)
            if not shared and key.rsplit("/", 1)[-1].startswith(_SETTLED):
                settled.add(key)
                continue
            # A shared one that cannot be read is not only this org's, and must not keep its own from settling.
            try:
                value = await config_service.get_config(
                    key, use_cache=False, **({"raise_on_error": True} if raise_on_error and not shared else {}),
                )
            except SecretUnavailable as e:
                if raise_on_error and not shared:
                    raise
                # It stays stored, so it is not lost; the others still run.
                logger.warning("Skipping a %s intent that cannot be read (key=%s, reason=%s)", self.what, key, e.reason)
                continue
            if not isinstance(value, dict) or not owner_of(value) or not value.get("connectorId"):
                continue
            if not isinstance(value.get("requestedAt") or 0, (int, float)):
                continue
            at = (str(owner_of(value)), str(value["connectorId"]))
            if shared and key == self._unscoped_key(at[1]):
                unscoped[at] = value
            elif key.startswith(self.prefix(*at)):
                own.setdefault(at, []).append((key, value))
        intents = []
        for at in own.keys() | unscoped.keys():
            # By key too: entries of one request can share their time, and a store lists them in any order.
            entries = sorted(own.get(at, []), key=lambda e: (int(e[1].get("requestedAt") or 0), e[0]), reverse=True)
            values, extra = [value for _, value in entries], {KEYS: [key for key, _ in entries]}
            earlier = unscoped.get(at)
            if earlier is not None and f"{self.prefix(*at)}{_SETTLED}{earlier.get('requestedAt')}" not in settled:
                values.append(earlier)
                extra[UNSCOPED_AT] = earlier.get("requestedAt")
            if values:
                intents.append({**self._combined(values), **extra})
        return sorted(intents, key=lambda i: (int(i.get("requestedAt") or 0), str(i["connectorId"])))
