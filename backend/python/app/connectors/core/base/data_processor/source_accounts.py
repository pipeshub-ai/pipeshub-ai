"""Which source account each address belongs to, for grants written before the address changed hands.

PipesHub keeps one user per email address, while a source keys an account by its own id. Where a source lets a
deleted account's address go to a new account, the new account has a new id: Microsoft Entra, for one, says "The new
account is assigned a new ID value even though the UPN is the same"
(https://learn.microsoft.com/en-us/troubleshoot/sharepoint/sharing-and-permissions/fix-site-user-id-mismatch).
Linked by email, the new account would read everything PipesHub granted the old one.

So before a listed account is linked (``on_new_app_users``), a PipesHub user last linked to another source id loses
this connector's grants and memberships, and its address is noted as re-used. Afterwards a grant to a re-used
address is written only when it names, by source id, the account that holds the address now; a grant that carries
only the address fails closed, since nothing in it tells the old account from the new one.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import time
import uuid
import weakref
from types import SimpleNamespace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
from app.connectors.core.sync.run_context import get_run_sync_id
from app.core.org_context import bound_org_id, for_org
from app.utils.error_class import log_skipped_part
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import TransactionStore
    from app.models.entities import AppUser
    from app.models.permission import Permission

# Connectors whose linked users are not accounts of a source directory: a personal connector links the person who
# set it up, whoever the source account is, and these storage, database and web connectors link PipesHub's own users.
# Their source user ids may change without the address changing hands.
NOT_SOURCE_ACCOUNTS = frozenset({
    Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_MAIL, Connectors.OUTLOOK_INDIVIDUAL, Connectors.NOTION_PERSONAL,
    Connectors.SLACK, Connectors.DROPBOX_PERSONAL, Connectors.BOX_PERSONAL, Connectors.GITHUB, Connectors.GITLAB_PERSONAL,
    Connectors.JIRA_PERSONAL, Connectors.JIRA_CLOUD_PERSONAL, Connectors.JIRA_DATA_CENTER_PERSONAL,
    Connectors.CONFLUENCE_DATA_CENTER_PERSONAL, Connectors.NEXTCLOUD, Connectors.KNOWLEDGE_BASE,
    Connectors.S3, Connectors.MINIO, Connectors.GCS, Connectors.AZURE_BLOB, Connectors.AZURE_FILES, Connectors.SMB,
    Connectors.CIFS, Connectors.LOCAL_FS, Connectors.LOCAL_REPO, Connectors.WEB, Connectors.RSS,
    Connectors.SNOWFLAKE, Connectors.POSTGRESQL, Connectors.MARIADB, Connectors.DEMO,
    # Box revokes a grant from a change event, and hides a departed owner's tree, by the user's own node: with its
    # accounts in the graph the grant sits on the source account and would stay, so Box keeps its users until those
    # paths read accounts too.
    Connectors.BOX,
    # Its pushes name PipesHub users by address; it has no accounts of its own.
    Connectors.CUSTOM_SOURCE,
})


class SourceAccountModeUnread(RuntimeError):
    """The connector's source-account setting could not be read, so what its accounts hold was left as stored: try again."""


BUCKETS = 256     # the state is split by address so no one config value grows with the directory
# How long a loaded state is trusted before a grant decision checks it again: another instance of the connector may
# have admitted a new account for an address since (a reindex worker beside a sync).
STATE_MAX_AGE_SECONDS = 1.0


def source_accounts_key(connector_id: str, bucket: int | None = None) -> str:
    # Not a sync point: a full resync deletes those, and the grants it writes again by address are what this guards.
    base = f"/services/connectors/{connector_id}/sourceAccounts"
    return base if bucket is None else f"{base}/{bucket:02x}"


def graph_mode_key(connector_id: str) -> str:
    """``{"enabled": true}`` keeps this connector's accounts as SourceAccount nodes (``SourceAccountGraph``). Off when absent."""
    return f"{source_accounts_key(connector_id)}/graph"


def account_node_id(org_id: str, connector_id: str, source_user_id: str) -> str:
    """The SourceAccount node of (org, connector, source id): derived, so every writer names the same node without a read."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pipeshub:sourceAccount:{org_id}:{connector_id}:{source_user_id}"))


def _bucket(address: str) -> int:
    # hashlib, not hash(): the bucket must be the same in every process.
    return hashlib.sha256(address.encode()).digest()[0] % BUCKETS


def _legacy_reused(value: dict) -> dict[str, str]:
    reused = value.get("reused") or {}
    return reused if isinstance(reused, dict) else dict.fromkeys(reused, "")   # no holder kept: fails closed


def _lower(values: dict | None) -> dict:
    return {e.lower(): sid for e, sid in (values or {}).items()}


def _users_by_address(links: list) -> dict[str, set[str]]:
    """The linked PipesHub users (graph node ids) of each address; addresses that differ only in case are one."""
    users: dict[str, set[str]] = {}
    for link in links:
        if getattr(link, "email", None) and link.id:
            users.setdefault(link.email.lower(), set()).add(link.id)
    return users


def _holder_set(value: str | list[str]) -> set[str]:
    return set(value) if isinstance(value, list) else {value}


def _holder_value(accounts: set[str]) -> str | list[str]:
    """What ``reused`` keeps for an address: its one account, or the sorted list of the live accounts listed with it."""
    return next(iter(accounts)) if len(accounts) == 1 else sorted(accounts)


# When dated data showed an account with an address: [first, last] in epoch ms, None where that is unknown.
Span = list[int | None]


def _merged(span: Span | None, other: Span) -> Span:
    """Both spans as one; an unknown end stays unknown."""
    if span is None:
        return list(other)
    return [None if a is None or b is None else pick(a, b) for pick, a, b in zip((min, max), span, other, strict=True)]


def _span(value: object) -> Span:
    return list(value) if isinstance(value, list) and len(value) == 2 else [None, None]


def _follows(span: Span, other: Span) -> bool:
    """Whether an account shown over ``span`` had the address after the one of ``other``: first shown after the other was
    last shown. Of another whose start is unknown only its end tells (it was listed, or noted before times were kept):
    any time after that end will do, whatever was shown before it."""
    (first, last), (other_first, end) = span, other
    if end is None:
        return False
    return (first is not None and first > end) or (other_first is None and last is not None and last > end)


def _shown_after_all_others(units: list[set[str]], spans: dict[str, Span]) -> set[str] | None:
    """The unit (one account, or live accounts listed together) shown after every other one (``_follows``). None
    when their times overlap or do not tell. It depends on the times only, so never on the order the data was read in."""
    whole = []
    for unit in units:
        span: Span | None = None
        for account in unit:
            span = _merged(span, spans.get(account) or [None, None])
        whole.append((unit, span or [None, None]))
    for unit, span in whole:
        if all(_follows(span, other_span) for other, other_span in whole if other is not unit):
            return unit
    return None


_SAVE_ATTEMPTS = 5


class _Conflict(Exception):
    """A bucket changed between this run's read and its save."""


class _NeedsFence(Exception):
    """An address changes hands: the admission starts again holding the grant fence."""


class GrantFence:
    """Grant writes (``shared``: from judging a grant to committing it) against an admission that removes an address's
    old account's grants (``exclusive``). The admission waits for the writes under way, which commit before it removes,
    and holds back new ones until the new holder is saved, so none commits a grant judged before the change after the
    removal. shortcut: one event loop of one process; across processes a write judged before another process admits
    the address can still commit after its removal (STATE_MAX_AGE_SECONDS plus one transaction), until a shared fence
    (a lock in the store) closes that."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._writes = 0
        self._admitting = 0        # admissions waiting or running: new writes wait behind them
        self._admission_running = False
        self._held: contextvars.ContextVar[bool] = contextvars.ContextVar(f"grant_fence_{id(self)}", default=False)
        # Connectors whose sync run's user listing left addresses to judge once it was whole (``SourceAccounts.settle``):
        # judged before the next grant write starts, whichever path writes it.
        self.unsettled: set[SourceAccounts] = set()

    @contextlib.asynccontextmanager
    async def shared(self) -> "AsyncIterator[None]":
        if self._held.get():       # nested in a write this task already counts
            yield
            return
        await settle_listings()
        async with self._cond:
            await self._cond.wait_for(lambda: not self._admitting)
            self._writes += 1
        token = self._held.set(True)
        try:
            yield
        finally:
            self._held.reset(token)
            async with self._cond:
                self._writes -= 1
                self._cond.notify_all()

    @contextlib.asynccontextmanager
    async def exclusive(self) -> "AsyncIterator[None]":
        if self._held.get():
            raise RuntimeError("an admission cannot run inside a grant write: it would wait for itself")
        async with self._cond:
            self._admitting += 1
            try:
                await self._cond.wait_for(lambda: not self._writes and not self._admission_running)
            except BaseException:
                self._admitting -= 1
                self._cond.notify_all()
                raise
            self._admission_running = True
        try:
            yield
        finally:
            async with self._cond:
                self._admission_running = False
                self._admitting -= 1
                self._cond.notify_all()


async def settle_listings(*, connector_id: str | None = None, org_id: str | None = None, hold: bool = False) -> None:
    """Judge the user listings left open (``SourceAccounts.settle``) of ``org_id`` (else the bound org; every org when
    none is bound) and, when given, of ``connector_id``, before a grant write starts. Another org's listing waits for a
    write or listing of its own. ``hold``: save them instead (``hold_open``), for a sync point saved while the listing
    may still go on."""
    fence = grant_fence()
    if fence._held.get():          # inside a grant write: its admission would wait for itself
        return
    org = org_id or bound_org_id()
    for accounts in list(fence.unsettled):
        if (connector_id is None or accounts.connector_id == connector_id) and (org is None or accounts.org_id in (None, org)):
            await (accounts.hold_open() if hold else accounts.settle())


_FENCES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, GrantFence]" = weakref.WeakKeyDictionary()


def grant_fence() -> GrantFence:
    """This event loop's fence (an asyncio primitive serves one loop)."""
    loop = asyncio.get_running_loop()
    fence = _FENCES.get(loop)
    if fence is None:
        fence = _FENCES[loop] = GrantFence()
    return fence


def _mapping(value: object, connector_id: str) -> dict:
    if not isinstance(value, dict):
        raise TypeError(f"the saved account state of connector {connector_id} is not a mapping")
    return value


def _account_id(source_user_id: str | None) -> str | None:
    # ``creator_<id>`` is the stand-in id connector_service links a connector's creator with, not a source account.
    return source_user_id if source_user_id and not source_user_id.startswith("creator_") else None


class SourceAccounts:
    """Per address, in ``BUCKETS`` config values by address hash: ``linked``, the source id this connector last linked
    the address to (it stays after the account is withdrawn); ``shared``, for an address the source lists several live
    accounts with, those accounts; ``reused``, for an address another account held before, the source id that holds it
    now (the sorted ids, where several live accounts hold it); ``other``, for a re-used address, per account holding it,
    a second id its grants name it by (``note_other_ids``); and ``deleted``, a deleted account the source still lists
    with the address, kept until a listing shows that address. A run reads and writes only the buckets of the addresses
    it lists.

    The value at the base key (the marker) says whether the stored links were noted once (``seeded``), whether the
    source's deleted accounts were read (``deletedChecked``, absent for a connector that reads none), which changes
    still have to ask for their full sync (``owesFullSync``, a token each) and a ``version`` that every change replaces, so
    a loaded copy older than STATE_MAX_AGE_SECONDS is read again only when something changed."""

    def __init__(
        self, processor: "DataSourceEntitiesProcessor", connector_id: str, config_service: "ConfigurationService",
        logger: "Logger", deleted_users: "Callable[[], Awaitable[dict[str, str]]] | None" = None,
    ) -> None:
        self.processor = processor
        self.connector_id = connector_id
        self.config_service = config_service
        self.logger = logger
        # Optional: address -> source id of each deleted account the source still lists (Microsoft's deleted items),
        # read once to find addresses an earlier version linked to their new account before this state was kept.
        self.deleted_users = deleted_users
        # Told before an address changes hands: (address, the accounts that hold it from now on, empty for nobody). The
        # processor sets it, for connectors that keep their accounts as nodes (``SourceAccountGraph.hand_over``).
        self.on_hand_over: "Callable[..., Awaitable[None]] | None" = None
        self.loaded = False                   # every bucket read; until a bucket is read, no grant to it is written
        self.loaded_at = 0.0                  # when the marker was last checked
        self.admission_failed = False         # the stored links could not be read this run: no grant is written
        self.deleted_pending = False          # deleted accounts not read yet: an address may still be a moved one
        self._version: object = None
        self._read: set[int] = set()          # buckets loaded since the marker last changed
        self._epoch = 0                       # bumped when the marker changes: a load begun before marks nothing read
        self._linked: dict[int, dict[str, str]] = {}
        self._reused: dict[int, dict[str, str | list[str]]] = {}
        self._shared: dict[int, dict[str, list[str]]] = {}   # the live accounts last listed together with an address
        # The accounts listed with each address in the sync run under way (``get_run_sync_id``), so a listing paged
        # over several calls is judged as one: an address whose accounts fall on different pages is no change of hands.
        self._run: tuple[str | None, dict[str, set[str]]] = (None, {})
        # Whether that run's listing was a full one (a full sync with no gap): only a full listing proves an account
        # is gone. An incremental listing names only what changed, so it never judges an address left open.
        self._run_full = False
        self._pending: set[str] = set()   # addresses of that run whose remembered accounts were not listed yet
        self._link_users: dict[str, set[str]] = {}   # address -> the PipesHub users linked with it, as last read
        self._open: dict[int, dict[str, list[str]]] = {}   # a listing left open, saved: address -> accounts listed so far
        self._withdrawn: dict[int, dict[str, list[str]]] = {}   # address -> its accounts the connector withdrew
        # address -> the accounts that lost it to a new one; only a listing that shows one with it again takes it back
        self._retired: dict[int, dict[str, list[str]]] = {}
        self._other: dict[int, dict[str, dict[str, str]]] = {}   # re-used address -> {holding account: other id}
        # address -> {account: Span}: when a source that names accounts as they were (``before_grants`` times) showed
        # each account with the address, those that lost it too, until a listing says who holds it (``_dated``).
        self._seen: dict[int, dict[str, dict[str, Span]]] = {}
        self._legacy: dict[str, str] = {}     # re-used addresses an earlier version saved in one value
        self._stored: dict[int, dict | None] = {}     # each bucket's value as read, for the compare-and-set
        self._deleted: dict[int, dict[str, str]] = {}  # deleted-account evidence no listing has reconciled yet
        # One read-update-save at a time per connector in this process (a connector may list users in parallel tasks);
        # across processes each bucket is saved by compare-and-set and the run starts over on a conflict.
        self._lock = asyncio.Lock()

    # Flat views, for reading and for tests that set a state directly.
    @property
    def current(self) -> dict[str, str]:
        return {e: sid for part in self._linked.values() for e, sid in part.items()}

    @current.setter
    def current(self, value: dict[str, str]) -> None:
        self._linked = {}
        for e, sid in value.items():
            self._linked.setdefault(_bucket(e.lower()), {})[e.lower()] = sid

    @property
    def reused(self) -> dict[str, str]:
        return {e: sid for part in self._reused.values() for e, sid in part.items()}

    @reused.setter
    def reused(self, value: dict[str, str]) -> None:
        self._reused = {}
        for e, sid in value.items():
            self._reused.setdefault(_bucket(e.lower()), {})[e.lower()] = sid

    async def _get(self, key: str) -> dict:
        """A saved value; a failed read raises, and so does one that is not a mapping: no grant may be judged."""
        return _mapping(await self.config_service.get_config(key, use_cache=False, raise_on_error=True) or {},
                        self.connector_id)

    async def _load(self, buckets: Iterable[int]) -> dict[int, dict[str, str]]:
        """Read these buckets; returns each one's kept deleted-account evidence."""
        deleted: dict[int, dict[str, str]] = {}
        epoch = self._epoch

        async def one(bucket: int) -> None:
            raw = await self.config_service.get_config(
                source_accounts_key(self.connector_id, bucket), use_cache=False, raise_on_error=True)
            stored = _mapping(raw or {}, self.connector_id)
            self._stored[bucket] = raw     # exactly as read: a stored {} is present, and a compare-and-set expecting None (absent) never matches it
            self._linked[bucket], self._reused[bucket] = _lower(stored.get("linked")), _lower(stored.get("reused"))
            self._shared[bucket] = _lower(stored.get("shared"))
            self._open[bucket] = _lower(stored.get("open"))
            self._withdrawn[bucket] = _lower(stored.get("withdrawn"))
            self._retired[bucket] = _lower(stored.get("retired"))
            # Copied: ``note_other_ids`` changes them in place, and ``_stored`` must stay as read for the compare-and-set.
            self._other[bucket] = {e: dict(ids) for e, ids in _lower(stored.get("other")).items() if isinstance(ids, dict)}
            self._seen[bucket] = {
                e: {a: _span(at) for a, at in spans.items()}
                for e, spans in _lower(stored.get("seen")).items() if isinstance(spans, dict)}
            deleted[bucket] = self._deleted[bucket] = _lower(stored.get("deleted"))
            if self._epoch == epoch:   # else read before a change this process has seen: read again when wanted
                self._read.add(bucket)
        await asyncio.gather(*(one(b) for b in set(buckets)))
        return deleted

    def _take_marker(self, marker: dict, fresh: Iterable[int] = ()) -> None:
        # ``saving``: a save that may have stopped between its buckets and its marker, so no loaded copy is current.
        version = object() if marker.get("saving") else marker.get("version")
        if version != self._version:
            # Some bucket changed: only those read after this marker (``fresh``) are current; the rest are read again.
            self._read &= set(fresh)
            self.loaded = len(self._read) == BUCKETS
            self._epoch += 1
        self._version = version
        self.deleted_pending = marker.get("deletedChecked") is False
        self._legacy = {} if marker.get("seeded") else _lower(_legacy_reused(marker))
        self.loaded_at = time.monotonic()

    async def ensure_loaded(self, emails: Iterable[str] | None = None) -> None:
        """Read the buckets of ``emails`` (every bucket when None) before a grant to them is judged in any path (a
        sync, a reindex, a webhook), and read again what is loaded once it is older than STATE_MAX_AGE_SECONDS and
        has changed since. A failed read raises, and so does a run whose stored links could not be read, so the
        caller writes nothing and keeps what is stored."""
        if self.admission_failed:
            raise RuntimeError(f"the stored users of connector {self.connector_id} could not be read this run")
        wanted = set(range(BUCKETS)) if emails is None else {_bucket(e.lower()) for e in emails}
        if not self.loaded_at or time.monotonic() - self.loaded_at > STATE_MAX_AGE_SECONDS:
            self._take_marker(await self._get(source_accounts_key(self.connector_id)))
        if self.loaded:
            return
        missing = wanted - self._read
        if missing:
            async with self._lock:
                await self._load(missing)
        self.loaded = len(self._read) == BUCKETS

    async def recheck(self, permissions: list["Permission"]) -> list["Permission"]:
        """``permissions`` without the user grants the saved state, read again now, refuses: for a write that comes a
        while after its grants were judged (a reindex batch), so an account admitted meanwhile is not handed them."""
        if self.admission_failed:
            raise RuntimeError(f"the stored users of connector {self.connector_id} could not be read this run")
        users = [p for p in permissions if getattr(p.entity_type, "value", p.entity_type) == "USER" and p.email]
        async with self._lock:
            self._take_marker(await self._get(source_accounts_key(self.connector_id)))
            await self._load({_bucket(p.email.lower()) for p in users})
        # Not may_grant: a SharePoint principal's grant carries its site user id, which never equals the Entra object
        # id the address is linked to. What matters here is an admission made meanwhile, which re-used addresses and
        # deleted-account evidence record.
        refused = {id(p) for p in users if not self.admits(p.email, p.external_id)}
        return [p for p in permissions if id(p) not in refused]

    async def _save(self, buckets: Iterable[int], deleted: dict[int, dict[str, str]]) -> None:
        """Save each bucket only if it still holds what this run read (another process may have saved it since)."""
        for bucket in sorted(set(buckets)):
            value = {"linked": dict(self._linked.get(bucket, {})), "reused": dict(self._reused.get(bucket, {}))}
            if deleted.get(bucket):
                value["deleted"] = dict(deleted[bucket])
            if self._shared.get(bucket):
                value["shared"] = dict(self._shared[bucket])
            if self._open.get(bucket):
                value["open"] = dict(self._open[bucket])
            if self._withdrawn.get(bucket):
                value["withdrawn"] = dict(self._withdrawn[bucket])
            if self._retired.get(bucket):
                value["retired"] = dict(self._retired[bucket])
            if self._other.get(bucket):
                value["other"] = {e: dict(ids) for e, ids in self._other[bucket].items()}
            if self._seen.get(bucket):
                value["seen"] = {e: {a: list(at) for a, at in spans.items()} for e, spans in self._seen[bucket].items()}
            if not await self.config_service.compare_and_set_config(
                source_accounts_key(self.connector_id, bucket), self._stored.get(bucket), value,
            ):
                raise _Conflict(bucket)
            self._stored[bucket] = value

    async def _read_deleted(self) -> dict[str, str] | None:
        """The source's deleted accounts by address, or None when the read failed (tried again next run)."""
        try:
            return _lower(await self.deleted_users())
        except Exception as e:
            self.logger.warning(f"Could not read the deleted users of connector {self.connector_id}; trying again next run: {e}")
            return None

    async def _update_marker(
        self, *, changed: bool, deleted_checked: bool | None, fresh: Iterable[int], saving: bool = False,
        seeded: bool = True, open_touched: Iterable[int] = (), owes: str | None = None, asked: Iterable[str] = (),
    ) -> None:
        """Merge this run into the marker by compare-and-set against what is stored now, not what the run read at its
        start: another replica may have written a newer version meanwhile, and writing an older one back would stop
        other processes from reloading. A change writes a new version; otherwise the stored one stands. The flags
        only ever turn on. ``saving`` flags the marker before a run saves its buckets: if the save after them fails,
        the next run still writes a new version, though the buckets then already hold what it would save. ``owes``: the token of
        a change that needs a full sync, kept until a run that asked for it names it in ``asked``; the next listing asks. Only
        tokens the run read or wrote itself: a change noted meanwhile may be saved after the full sync this run asked for."""
        key = source_accounts_key(self.connector_id)
        for _ in range(_SAVE_ATTEMPTS):
            raw = await self.config_service.get_config(key, use_cache=False, raise_on_error=True)
            stored = _mapping(raw or {}, self.connector_id)
            # A token, not a counter: two processes bumping one counter would write one number for different changes.
            if saving:
                noted = {**stored, "version": uuid.uuid4().hex, "saving": True}
            else:
                # shortcut: another run's final save clears a flag set by a run still saving; that run's own final save
                # then publishes, so only both failing at once is missed. Key the flag by run if that shows up.
                # Not ``seeded``: an earlier version's single-value fields stay until a listing moves them to buckets.
                kept = {"seeded": True} if seeded else {k: v for k, v in stored.items() if k != "saving"}
                noted = {**kept,
                         "version": uuid.uuid4().hex if changed or stored.get("saving") else stored.get("version")}
                if deleted_checked is not None or "deletedChecked" in stored:
                    noted["deletedChecked"] = bool(stored.get("deletedChecked")) or bool(deleted_checked)
                # The buckets that hold a listing left open (``hold_open``): the next listing resumes judging them.
                touched = set(open_touched)
                held = (set(stored.get("openBuckets") or ()) - touched) | {b for b in touched if self._open.get(b)}
                if held:
                    noted["openBuckets"] = sorted(held)
            noted.pop("owesFullSync", None)
            if open_requests := (set(stored.get("owesFullSync") or ()) - set(asked)) | ({owes} if owes else set()):
                noted["owesFullSync"] = sorted(open_requests)
            if noted == stored or await self.config_service.compare_and_set_config(key, raw, noted):
                self._take_marker(noted, fresh)
                return
        raise RuntimeError(f"The account state of connector {self.connector_id} kept changing while it was saved")

    async def note_withdrawn(self, users: list) -> None:
        """Before ``users`` are withdrawn, note the account each one is linked to by its address, for a run that
        withdraws without listing first (an incremental delete, a listing with nobody active): a new account taking
        the address later is then still compared with it. A failed read or save raises, so nobody is withdrawn
        unnoted."""
        gone = {u.id: sid for u in users if u.id and (sid := _account_id(getattr(u, "source_user_id", None)))}
        if not gone:
            return
        by_user = {link.id: getattr(link, "email", None) for link in await self.processor.get_app_user_links(self.connector_id)}
        noted = {email.lower(): sid for u in users if (sid := gone.get(u.id))
                 and (email := getattr(u, "email", None) or by_user.get(u.id))}
        if not noted:
            return
        async with self._changing():
            buckets = {_bucket(e) for e in noted}
            for _ in range(_SAVE_ATTEMPTS):
                deleted = await self._load(buckets)
                changed = set()
                for email, sid in noted.items():
                    if self._linked.setdefault(_bucket(email), {}).setdefault(email, sid) == sid:
                        changed.add(_bucket(email))
                    # Positive evidence the account is gone: a listing that leaves it out judges the address at once.
                    part = self._withdrawn.setdefault(_bucket(email), {})
                    if sid not in part.get(email, ()):
                        part[email] = sorted({*part.get(email, ()), sid})
                        changed.add(_bucket(email))
                    # It held the address until now at the latest, so an account shown with it from now on follows it.
                    spans = self._seen_of(email)
                    if sid in self._holders(email) and (sid not in spans or _bucket(email) in changed):
                        now = get_epoch_timestamp_in_ms()
                        first, last = spans.get(sid) or [None, now]
                        self._seen.setdefault(_bucket(email), {})[email] = {
                            **spans, sid: [first, None if last is None else max(last, now)]}
                        changed.add(_bucket(email))
                if changed:
                    await self._update_marker(changed=True, deleted_checked=None, fresh=buckets, saving=True)
                try:
                    await self._save(changed, deleted)
                except _Conflict:
                    continue
                if changed:
                    await self._update_marker(changed=True, deleted_checked=None, fresh=buckets, seeded=False)
                return
            raise RuntimeError(f"The account state of connector {self.connector_id} kept changing while it was saved")

    async def note_unlisted(self, listed: "Iterable[tuple[str, str]]") -> None:
        """After a whole listing, given as ``(source id, address)`` pairs, note as withdrawn (``note_withdrawn``) the
        linked accounts it leaves out, for a source that names accounts as they were (``before_grants`` times): an account
        shown with the address from now on follows them. Once per account, so its end does not move on with every run. An
        address listed with another account is left to that listing. Nobody loses a grant here. A failed read or save raises."""
        ids: set[str] = set()
        addresses: set[str] = set()
        for source_id, address in listed:
            ids.add(source_id)
            addresses.add(address.lower())
        gone = [(link, link.email.lower(), sid) for link in await self.processor.get_app_user_links(self.connector_id)
                if link.email and link.email.lower() not in addresses
                and (sid := _account_id(link.source_user_id)) and sid not in ids]
        if not gone:
            return
        await self.ensure_loaded([email for _, email, _ in gone])
        await self.note_withdrawn([
            link for link, email, sid in gone if sid in self._holders(email) and sid not in self._seen_of(email)])

    @contextlib.asynccontextmanager
    async def _changing(self) -> "AsyncIterator[None]":
        """The lock for one read-update-save. A change that fails before it is saved is in the loaded copy all the same:
        the copy is dropped before the lock is released, so nobody takes the change as made and a retry judges what is
        stored."""
        async with self._lock:
            try:
                yield
            except BaseException:
                self._read.clear()
                self.loaded = False
                raise

    async def note_other_ids(self, ids: Iterable[tuple[str, str, str]]) -> None:
        """``(address, account, other_id)``: the account listed as ``account`` appears on grants as ``other_id``, an id
        from another part of the source's API (Google Drive names a grantee by its permissionId, not its Directory id).
        Kept only for a re-used address that ``account`` holds now, and taken by ``holds`` only while it holds it, so it
        never passes a grant of an earlier account. A failed read or save raises."""
        wanted = [(e.lower(), account, other) for e, account, other in ids if e and account and other]
        if not wanted:
            return
        async with self._changing():
            buckets = {_bucket(e) for e, _, _ in wanted}
            for _ in range(_SAVE_ATTEMPTS):
                deleted = await self._load(buckets)     # fresh: another process may have written
                changed: set[int] = set()
                for email, account, other in wanted:
                    holder = self._holder(email)
                    if holder is None or account not in _holder_set(holder):
                        continue
                    noted = self._other.setdefault(_bucket(email), {}).setdefault(email, {})
                    if noted.get(account) != other:
                        noted[account] = other
                        changed.add(_bucket(email))
                if not changed:
                    return
                await self._update_marker(changed=True, deleted_checked=None, fresh=buckets, saving=True)
                try:
                    await self._save(changed, deleted)
                except _Conflict:
                    continue        # another process saved a bucket meanwhile: read it again and decide again
                # A new version, so other processes read the noted ids again.
                await self._update_marker(changed=True, deleted_checked=None, fresh=buckets, seeded=False)
                return
            raise RuntimeError(f"The account state of connector {self.connector_id} kept changing while it was saved")

    async def before_grants(self, accounts: Iterable[tuple]) -> bool:
        """The check ``before_link`` makes, for accounts a connector grants but does not list (a collaborator outside the
        source's directory, an end user): ``(address, source id)`` pairs from the data the grants come from, passed before
        those grants are written. A source whose data names an account as it was at some time (a past meeting's
        participants) passes ``(address, source id, epoch ms or None)``, None where the time could not be read. Such an
        account holds the address only when it was first shown with it after every other account was last shown with
        it, whatever order the items are read in; where the times overlap or cannot tell, nobody is granted anything
        there (``_dated``). A pair of two is the source saying who holds the address now. A pair that says nothing new
        costs nothing, so a page repeating known accounts reads nothing. Only pass times for an address the source's whole
        listing leaves out: they may take it from the account a listing gave it to. False as ``before_link``: the stored links
        could not be read."""
        fresh: dict[tuple[str, str], SimpleNamespace] = {}
        async with self._lock:      # a change being saved is not known yet: what it says may never be stored
            pass
        for address, source_id, *at in accounts:
            if not address or not (account := _account_id(source_id)):
                continue
            email = address.lower()
            shown = None
            if at:
                time_ms = at[0] if isinstance(at[0], int) and not isinstance(at[0], bool) else None
                shown = [time_ms, time_ms]
            if _bucket(email) in self._read and self._says_nothing_new(email, account, shown):
                continue
            known = fresh.setdefault((email, account), SimpleNamespace(email=email, source_user_id=account, shown=shown))
            if shown is not None:
                known.shown = _merged(known.shown, shown)
        await self._widen(fresh)
        return await self.before_link(list(fresh.values()), asserted=True) if fresh else True

    def _says_nothing_new(self, email: str, account: str, shown: Span | None) -> bool:
        spans = self._seen_of(email)
        if shown is None:
            return account in self._holders(email) | _holder_set(self._holder(email) or []) | self._retired_of(email)
        return account in spans and _merged(spans[account], shown) == spans[account]

    async def _widen(self, fresh: dict[tuple[str, str], SimpleNamespace]) -> None:
        """Save the new times of accounts nothing competes with, and take them out of ``fresh``: they need no judging, so
        no read of the stored links. The marker stays: an older copy of these times only sends a pair here again."""
        wanted = [key for key, pair in fresh.items()
                  if pair.shown is not None and _bucket(key[0]) in self._read and key[1] in self._seen_of(key[0])]
        if not wanted:
            return
        try:
            async with self._changing():
                deleted = await self._load({_bucket(email) for email, _ in wanted})
                alone = [(email, account) for email, account in wanted
                         if set(self._seen_of(email)) == {account} == self._holders(email)
                         and email not in deleted.get(_bucket(email), {}) and not self._withdrawn_of(email)]
                for email, account in alone:
                    self._seen[_bucket(email)][email] = {
                        account: _merged(self._seen_of(email)[account], fresh[email, account].shown)}
                await self._save({_bucket(email) for email, _ in alone}, deleted)
        except _Conflict:
            return      # another process saved a bucket: ``before_link`` reads them again and judges the pairs
        for key in alone:
            del fresh[key]

    def _seen_this_run(self, listed: list[tuple[str, str]]) -> tuple[str | None, dict[str, set[str]]]:
        """The sync run under way and the accounts listed with each address so far in it, these included. Outside a
        run, these only."""
        run = get_run_sync_id()
        if run is None:
            seen: dict[str, set[str]] = {}
        else:
            if self._run[0] != run:
                self._run = (run, {})    # the previous run's accounts go: one run's listing is held at a time
                self._run_full = False
            self._run_full = self._run_full or self._listing_is_full()
            seen = self._run[1]
        for account, email in listed:
            seen.setdefault(email, set()).add(account)
        return run, seen

    def _listing_is_full(self) -> bool:
        """A full sync of this connector is running and has noted no gap. A connector that cannot tell runs none."""
        full_sync_run = getattr(self.processor, "_full_sync_run", None)
        seen = full_sync_run(self.connector_id) if callable(full_sync_run) else None
        return isinstance(seen, FullSyncSeen) and not seen.has_gap

    @property
    def lock(self) -> asyncio.Lock:
        """The connector's one read-update-save at a time in this process; the SourceAccount writer takes it too."""
        return self._lock

    async def before_link(
        self, users: list["AppUser"], write: "Callable[[], Awaitable[None]] | None" = None, *, asserted: bool = False,
    ) -> bool:
        """Before ``users`` are linked, take this connector's grants from any PipesHub user whose address now belongs
        to a different account than the one it was linked to before. False when the stored links could not be read:
        then nobody is linked and no grant is written this run (``ensure_loaded`` raises). ``write`` (the link write)
        runs after a successful check under the same lock, so no other listing of the connector runs in between.
        ``asserted``: each pair is the source saying which account holds the address now, not a page of a listing, so
        a remembered account missing from them is judged at once instead of waiting for the listing to end. Each pair is
        judged alone and is not kept as listed in the run. A pair without a time that names an account which lost the
        address to a new one is not judged at all: a source's grant to an earlier account is no proof it holds the
        address again. A pair with a time is judged by the times (``_dated``), whichever account it names."""
        if self._pending and self._run[0] != get_run_sync_id():
            await self.settle()          # an earlier run's listing ended without a grant written after it
        try:
            return await self._admit(users, fenced=False, write=write, asserted=asserted)
        except _NeedsFence:
            # Taken before this connector's lock, as grant writes take them: a write holding the fence may be waiting
            # for the lock to load a bucket.
            async with grant_fence().exclusive():
                return await self._admit(users, fenced=True, write=write, asserted=asserted)

    async def _admit(
        self, users: list["AppUser"], *, fenced: bool, write: "Callable[[], Awaitable[None]] | None",
        asserted: bool = False,
    ) -> bool:
        async with self._changing():
            for _ in range(_SAVE_ATTEMPTS):
                try:
                    admitted = await self._before_link(users, fenced=fenced, asserted=asserted)
                    # ``write`` (the link itself) runs under the same lock: another admission for one of these addresses
                    # cannot link a different account between this check and that write.
                    # shortcut: one process; across processes the later link write can still name the older account.
                    if admitted and write is not None:
                        await write()
                    return admitted
                except _Conflict as conflict:
                    # Another process saved this bucket meanwhile: read it again and decide again (removing a
                    # grant twice is harmless).
                    self.logger.info("The account state of connector %s changed while it was saved (bucket %s); "
                                     "reading it again", self.connector_id, conflict.args[0])
                    continue
            raise RuntimeError(f"The account state of connector {self.connector_id} kept changing while it was saved")

    async def _before_link(self, users: list["AppUser"], *, fenced: bool, asserted: bool = False) -> bool:
        try:
            marker = await self._get(source_accounts_key(self.connector_id))
            links = await self.processor.get_app_user_links(self.connector_id)
        except Exception as e:
            self.admission_failed = True
            log_skipped_part(self.logger, e, f"Could not read the stored users; no user is linked and no grant written this run: {e}")
            return False
        self.admission_failed = False
        by_address = {link.email.lower(): sid for link in links
                      if getattr(link, "email", None) and (sid := _account_id(link.source_user_id))}
        seeded = bool(marker.get("seeded"))
        read_deleted = None
        if self.deleted_users is not None and not marker.get("deletedChecked"):
            read_deleted = await self._read_deleted()
        # What an earlier version saved in one value: its re-used addresses, deleted evidence and withdrawn accounts.
        legacy = {} if seeded else {"reused": _lower(_legacy_reused(marker)), "deleted": _lower(marker.get("deleted")),
                                    "linked": _lower(marker.get("withdrawnByAddress"))}
        new_deleted = {**legacy.get("deleted", {}), **(read_deleted or {})}
        listed = [(account, u.email.lower()) for u in users if u.email and (account := _account_id(u.source_user_id))]
        touched = {_bucket(email) for _, email in listed} | {_bucket(e) for e in new_deleted}
        if not seeded:
            touched |= {_bucket(e) for part in (by_address, legacy["reused"], legacy["linked"]) for e in part}
        # A listing an earlier process left open (it saved a sync point, then stopped): this run's listing resumes it.
        resumed = set(marker.get("openBuckets") or ()) if get_run_sync_id() is not None else set()
        touched |= resumed
        deleted = await self._load(touched)     # fresh: another process may have written
        changed: set[int] = set()

        def note(part: dict[int, dict[str, str]], email: str, sid: str, *, keep: bool = True) -> None:
            entries = part.setdefault(_bucket(email), {})
            if entries.get(email) != sid and not (keep and email in entries):
                entries[email] = sid
                changed.add(_bucket(email))

        if not seeded:
            # Once: note the account every stored link names (and the withdrawn ones an earlier version kept), so an
            # address whose account is withdrawn before it is listed again is still compared when a new one takes it.
            for email, sid in {**legacy["linked"], **by_address}.items():
                note(self._linked, email, sid)
            for email, sid in legacy["reused"].items():
                note(self._reused, email, sid)
        for email, sid in new_deleted.items():
            note(deleted, email, sid)
        stored_links: dict[str, set[str]] = {}   # addresses that differ only in case are one address here
        for link in links:
            if getattr(link, "email", None) and (sid := _account_id(link.source_user_id)):
                stored_links.setdefault(link.email.lower(), set()).add(sid)
        self._link_users = _users_by_address(links)
        run, seen = self._seen_this_run([] if asserted else listed)
        for bucket in resumed:
            for email, accounts in self._open.get(bucket, {}).items():
                if email not in self._pending:
                    self._pending.add(email)
                    seen.setdefault(email, set()).update(accounts)
                    grant_fence().unsettled.add(self)
        # Asserted pairs from a source that dates them: (account, address) -> when it was shown with it.
        shown: dict[tuple[str, str], Span] = {}
        # Whether data already read has to be read again for its grants to be written; also when an earlier change
        # could not ask for it.
        requests = set(marker.get("owesFullSync") or ())
        owed = bool(requests)
        if asserted:
            pairs: list[tuple[str | None, str]] = list(dict.fromkeys(listed))
            for u in users:
                if u.email and (account := _account_id(u.source_user_id)) and getattr(u, "shown", None) is not None:
                    key = (account, u.email.lower())
                    shown[key] = _merged(shown.get(key), u.shown)
        else:
            pairs = [(None, email) for email in dict.fromkeys(email for _, email in listed)]
        for account, email in pairs:
            at = shown.get((account, email)) if account is not None else None
            # An account that lost the address: only a time (``_dated``) or a listing gives it back.
            if account is not None and account in self._retired_of(email) and at is None:
                continue
            live = {account} if account is not None else seen[email]
            bucket = _bucket(email)
            # Listed, while times gave the address to another account or to nobody: its grants went or were refused, and
            # only a full sync writes them again. One whose listing is under way writes its grants after it.
            if (account is None and email in self._reused.get(bucket, {}) and not live <= _holder_set(self._reused[bucket][email])
                    and set(self._seen_of(email)) - self._withdrawn_of(email) and not self._listing_is_full()):
                owed = True
            if at is not None:
                rewrite = await self._dated(email, account, at, fenced=fenced, changed=changed)
                if rewrite is not None:
                    owed = owed or rewrite
                    continue
            old = deleted.get(bucket, {}).pop(email, None)       # the listing reconciles the deleted evidence
            if old is not None:
                changed.add(bucket)
            # Also compared: the accounts its stored links name (another writer may have rewritten one already) and a
            # deleted account the source still lists with it. A listed id linked to some other address says nothing here.
            holders = self._holders(email)
            reused = self._reused.get(bucket, {})
            # A re-used address whose holders are still listed was judged already: a stored link that still names an
            # account it had before (a second PipesHub user with the address keeps its link) is no new change of hands.
            judged = email in reused and _holder_set(reused[email]) & holders & live
            others = set() if judged else set(stored_links.get(email, ()))
            if old is not None and email not in reused:
                others |= {old}
            # Nothing remembered: shortcut: a change of hands made before this state existed, with the link already
            # naming the new account, is caught only where ``deleted_users`` lists the old account.
            # Positive evidence judges at once, on any listing: the source lists the earlier account as deleted, or the
            # connector withdrew every remembered account (``note_withdrawn``).
            deleted_holder = old is not None and email not in reused and old not in live
            if others - live - holders or deleted_holder:
                moved = True
            elif holders and not holders & live:
                if run is not None and not asserted and holders - self._withdrawn_of(email):
                    # Only absence: a remembered account not withdrawn may be on a later page of this run's listing,
                    # or left out of an incremental one. Judged once the listing is done (``settle``), which an
                    # incremental run never does for a change of hands.
                    self._pending.add(email)
                    grant_fence().unsettled.add(self)
                    continue
                moved = True
            else:
                moved = False
            if moved and not fenced:
                raise _NeedsFence
            await self._judge(email, live, moved=moved, changed=changed, dated=at is not None, by_pair=asserted)
            if at is not None:
                self._seen.setdefault(bucket, {})[email] = {
                    **self._seen_of(email), account: _merged(self._seen_of(email).get(account), at)}
                changed.add(bucket)
            self._pending.discard(email)
        if owed:
            await self.processor.owe_full_sync(self.connector_id)
        before, after = uuid.uuid4().hex, uuid.uuid4().hex
        if changed:
            await self._update_marker(changed=True, deleted_checked=None, fresh=touched, saving=True, owes=before if owed else None)
        await self._save(changed, deleted)
        if owed:
            # Again, after the save: a full sync that started since the first request cleared it, and may have read before
            # the change was saved. At worst one more full sync than needed. When this fails, the marker still says so, by a
            # token written after the save: a run that read the earlier one may have asked, and dropped it, before the save.
            # shortcut: that, and this run ending between the save and the new token, loses the request.
            if changed:
                await self._update_marker(
                    changed=True, deleted_checked=None, fresh=touched, saving=True, owes=after, asked=[before])
            await self.processor.owe_full_sync(self.connector_id)
            requests |= {before, after}
        await self._update_marker(
            changed=bool(changed),
            deleted_checked=None if self.deleted_users is None else read_deleted is not None,
            fresh=touched, open_touched=touched, asked=requests,
        )
        return True

    def _seen_of(self, email: str) -> dict[str, Span]:
        return self._seen.get(_bucket(email), {}).get(email) or {}

    async def _dated(
        self, email: str, account: str, at: Span, *, fenced: bool, changed: set[int]
    ) -> bool | None:
        """Note when ``account`` was shown with ``email``, and judge who holds the address by the times of every account
        shown with it (``_shown_after_all_others``), the live accounts a listing gave together counting as one.

        None when no other account is known: the caller judges the pair as any other. Else whether data read before has to
        be read again for its grants: the first time a holder's address is seen with another account
        its PipesHub user's grants go, since one written by address alone may have been the other's, and an account
        that gets an address nobody held was refused in what was read until now.

        When the times overlap or do not tell (unreadable, or the same), nobody holds the address: every one of these
        accounts is retired, and no grant to it is written until later times settle it or a listing shows who holds it.
        A holder with no time (noted before times were kept, or given by a listing) held it from an unknown time until
        now: that is noted with the first dated pair of the address, whichever account it names, so the order of the pairs
        does not matter. An account shown before now does not take it, one shown later does."""
        bucket = _bucket(email)
        reused = self._reused.setdefault(bucket, {})
        holders = self._holders(email)
        nobody = email in reused and not _holder_set(reused[email])
        before = self._seen_of(email)
        now = get_epoch_timestamp_in_ms()
        spans: dict[str, Span] = {**{a: [None, now] for a in sorted(holders)}, **before}
        spans[account] = _merged(spans.get(account), at)
        others = set(spans) - holders
        if not nobody and (not holders or not others):
            if holders and spans != before:
                self._seen.setdefault(bucket, {})[email] = spans
                changed.add(bucket)
            return None
        units = [{a} for a in spans] if nobody else [holders, *({a} for a in sorted(others))]
        winner = _shown_after_all_others(units, spans)
        # The holders keep it, another account takes it, or nobody holds it; and nobody may hold it already.
        stays = winner == holders and not nobody
        rewrite = False
        if (winner is not None or not nobody) and not (stays and email in reused):
            if not fenced:
                raise _NeedsFence
            # Whoever held it until now may have another address, known only when the content is read again.
            rewrite = nobody or bool(winner)
            if winner and not stays:
                await self._judge(email, winner, moved=True, changed=changed, dated=True, by_pair=True)
            else:
                if not stays:
                    await self._hand_over(email, set(), by_pair=True)
                removed = await self.processor.remove_user_access_to_connector(
                    self.connector_id, email, also=sorted(self._link_users.get(email, ())))
                reused[email] = _holder_value(holders) if stays else []
                self.logger.info(
                    "An address of connector %s was shown with more than one account; removed %d grant(s) (%s)",
                    self.connector_id, removed, "the next full sync writes its holder's again" if stays else
                    "nobody holds it until later times or a listing settle it")
            changed.add(bucket)
        if spans != before:
            self._seen.setdefault(bucket, {})[email] = spans
            changed.add(bucket)
        if winner is None and self._shared.get(bucket, {}).pop(email, None) is not None:
            changed.add(bucket)
        retired = self._retired.setdefault(bucket, {})
        if (still := sorted((self._retired_of(email) | set(spans) | holders) - (winner or set()))) != retired.get(email, []):
            retired[email] = still
            changed.add(bucket)
        self._pending.discard(email)
        return rewrite

    async def _hand_over(self, email: str, live: set[str], *, by_pair: bool) -> None:
        """Before an address goes to ``live`` (empty: to nobody), and before anything of the change is noted. A failure
        raises: nothing is saved then, so what next says who holds the address makes the change again. ``by_pair``: the source
        names ``live`` now (``before_grants``); a listing may be one an earlier run left open, and one of them gone since."""
        if self.on_hand_over is not None:
            await self.on_hand_over(email, live, revive=by_pair)

    def _retired_of(self, email: str) -> set[str]:
        return set(self._retired.get(_bucket(email), {}).get(email) or ())

    def _withdrawn_of(self, email: str) -> set[str]:
        return set(self._withdrawn.get(_bucket(email), {}).get(email) or ())

    def _holders(self, email: str) -> set[str]:
        """The accounts that held the address: the ones this connector last listed with it (several where the source lists
        several live accounts with one address, as Jira Data Center and Salesforce allow). While one of them is still
        listed in a run, the address has not changed hands, whatever else is listed with it."""
        bucket = _bucket(email)
        linked = self._linked.get(bucket, {}).get(email)
        return set(self._shared.get(bucket, {}).get(email) or ()) or ({linked} if linked else set())

    async def _judge(self, email: str, live: set[str], *, moved: bool, changed: set[int], dated: bool = False,
                     by_pair: bool = False) -> None:
        """Note that ``live`` are listed with ``email``; when the address ``moved`` (the caller holds the grant fence),
        first take the earlier accounts' grants from its PipesHub user, fail-closed. Unless ``dated``, the source said
        who holds the address now, so the times it was shown with earlier are settled and go."""
        if moved:
            await self._hand_over(email, live, by_pair=by_pair)
        bucket = _bucket(email)
        if not dated and self._seen.get(bucket, {}).pop(email, None) is not None:
            changed.add(bucket)
        linked, reused = self._linked.setdefault(bucket, {}), self._reused.setdefault(bucket, {})
        shared = self._shared.setdefault(bucket, {})
        if self._open.get(bucket, {}).pop(email, None) is not None:
            changed.add(bucket)
        withdrawn = self._withdrawn.setdefault(bucket, {})
        if email in withdrawn:
            # A change of hands settles them; an account listed again is back.
            still = [] if moved else [sid for sid in withdrawn[email] if sid not in live]
            if still != withdrawn[email]:
                if still:
                    withdrawn[email] = still
                else:
                    withdrawn.pop(email)
                changed.add(bucket)
        holders = self._holders(email)
        retired = self._retired.setdefault(bucket, {})
        lost = holders | _holder_set(reused.get(email, [])) if moved else set()
        if (still_retired := sorted((self._retired_of(email) | lost) - live)) != retired.get(email, []):
            if still_retired:
                retired[email] = still_retired
            else:
                retired.pop(email, None)
            changed.add(bucket)
        if moved:
            # Every linked PipesHub user with the address: a grant naming the address may have reached any of them.
            removed = await self.processor.remove_user_access_to_connector(
                self.connector_id, email, also=sorted(self._link_users.get(email, ())))
            reused[email] = _holder_value(live)
            changed.add(bucket)
            self.logger.info(
                "An address of connector %s belongs to a new account now; removed %d grant(s) of the previous one",
                self.connector_id, removed,
            )
            holders = set(live)
        else:
            holders |= live
            if email in reused and (merged := _holder_value(_holder_set(reused[email]) | live)) != reused[email]:
                reused[email] = merged       # every live account with a re-used address may be named by its grants
                changed.add(bucket)
        noted = self._other.setdefault(bucket, {})
        if email in noted:
            # A second id names its account only while that account holds the address.
            still = {a: o for a, o in noted[email].items() if email in reused and a in _holder_set(reused[email])}
            if still != noted[email]:
                if still:
                    noted[email] = still
                else:
                    noted.pop(email)
                changed.add(bucket)
        account = linked.get(email) if linked.get(email) in holders else min(live)
        if linked.get(email) != account:
            linked[email] = account
            changed.add(bucket)
        together = sorted(holders) if len(holders) > 1 else None
        if shared.get(email) != together:
            if together:
                shared[email] = together
            else:
                shared.pop(email, None)
            changed.add(bucket)

    @property
    def org_id(self) -> str | None:
        org = getattr(self.processor, "org_id", None)
        return org if isinstance(org, str) and org else None

    async def settle(self) -> None:
        """Judge the addresses a sync run's listing left open: one whose remembered accounts were not listed by the end
        of the listing changed hands, and its earlier grants go. The processor calls it before a grant is written, and
        the next listing before it starts; a failed read or save raises, so no grant is written unjudged."""
        fence = grant_fence()
        if not self._pending:
            fence.unsettled.discard(self)
            return
        # Under this connector's own org, whichever path asked (``settle_listings`` never asks across bound orgs).
        own = for_org(self.org_id, job="source_accounts.settle") if self.org_id and bound_org_id() is None else contextlib.nullcontext()
        with own:
            await self._settle_locked(fence)

    async def _settle_locked(self, fence: GrantFence) -> None:
        async with fence.exclusive(), self._changing():
            for _ in range(_SAVE_ATTEMPTS):
                if not self._pending:
                    fence.unsettled.discard(self)
                    return
                try:
                    await self._settle_pending()
                    return
                except _Conflict:
                    continue
            raise RuntimeError(f"The account state of connector {self.connector_id} kept changing while it was saved")

    async def hold_open(self) -> None:
        """Save the listing left open with the accounts listed so far, for a sync point that moves past them: after a
        restart the next listing resumes judging it (``_before_link``) rather than losing it. Not judged here: the
        listing may go on, and an account on a later page keeps its address."""
        if not self._pending:
            return
        async with self._changing():
            for _ in range(_SAVE_ATTEMPTS):
                buckets = {_bucket(e) for e in self._pending}
                deleted = await self._load(buckets)
                changed: set[int] = set()
                for email in self._pending:
                    accounts = sorted(self._run[1].get(email, ()))
                    part = self._open.setdefault(_bucket(email), {})
                    if accounts and part.get(email) != accounts:
                        part[email] = accounts
                        changed.add(_bucket(email))
                if not changed:
                    return
                await self._update_marker(changed=True, deleted_checked=None, fresh=buckets, saving=True)
                try:
                    await self._save(changed, deleted)
                except _Conflict:
                    continue
                await self._update_marker(changed=True, deleted_checked=None, fresh=buckets, open_touched=changed)
                return
            raise RuntimeError(f"The account state of connector {self.connector_id} kept changing while it was saved")

    async def _settle_pending(self) -> None:
        self._link_users = _users_by_address(await self.processor.get_app_user_links(self.connector_id))
        seen = self._run[1]
        touched = {_bucket(e) for e in self._pending}
        deleted = await self._load(touched)
        changed: set[int] = set()
        for email in sorted(self._pending):
            live = seen.get(email, set())
            holders = self._holders(email)
            if not live:
                continue
            if not holders or holders & live:
                await self._judge(email, live, moved=False, changed=changed)
            elif self._run_full or not holders - self._withdrawn_of(email):
                # A full listing without any remembered account, or every one of them withdrawn: a change of hands.
                await self._judge(email, live, moved=True, changed=changed)
            else:
                # Only absence from an incremental listing: an account it did not list may still be there. Kept open,
                # saved with what was listed, for a full listing to judge; the earlier account keeps its grants.
                part = self._open.setdefault(_bucket(email), {})
                if part.get(email) != sorted(live):
                    part[email] = sorted(live)
                    changed.add(_bucket(email))
        if changed:
            await self._update_marker(changed=True, deleted_checked=None, fresh=touched, saving=True)
        await self._save(changed, deleted)
        await self._update_marker(changed=bool(changed), deleted_checked=None, fresh=touched, open_touched=touched)
        self._pending.clear()
        grant_fence().unsettled.discard(self)

    def may_grant(self, email: str, object_id: str | None) -> bool:
        """Whether a grant to ``email`` reaches the account that holds it now. ``object_id`` is the source id the
        grant named, or None when it named none. False until the saved state is read (``ensure_loaded``). For a
        connector whose grants name accounts by the ids it lists users with (Microsoft Graph); the processor checks
        every connector's grants to re-used addresses (``holds``)."""
        email = email.lower()
        bucket = _bucket(email)
        if (not self.loaded and bucket not in self._read) or (self.admission_failed and object_id is not None):
            return False
        if self._holder(email) is not None:
            return self.holds(email, object_id)
        if not self._evidence_allows(email, object_id):
            return False
        if object_id is None and self.deleted_pending:
            # shortcut: until the source's deleted accounts are read, any address may be one an earlier version moved
            # to a new account, so a grant naming no account (a SharePoint principal) waits; one naming its account
            # is judged by id. Narrow to addresses linked before this state once that read is known to fail for good.
            return False
        linked = self._linked.get(bucket, {}).get(email)
        if object_id is not None and linked is not None:
            return linked == object_id
        return True

    def holds(self, email: str, source_id: str | None) -> bool:
        """For a loaded state: whether a grant naming ``email`` and ``source_id`` reaches an account holding the
        address. Only a re-used address is checked; there the grant must name exactly one of the accounts holding it
        now, by the id it is listed with or by the second id noted for it (``note_other_ids``). Where several live
        accounts hold the address, an id resolves to the one it names; a grant naming no account, or an id that is no
        holder's (an earlier account's), fails closed, since nothing in it tells the accounts apart."""
        email = email.lower()
        holder = self._holder(email)
        if holder is None:
            return True
        if source_id is None:
            return False
        holders = _holder_set(holder)
        if source_id in holders:
            return True
        noted = self._other.get(_bucket(email), {}).get(email, {})
        return sum(1 for account, other in noted.items() if account in holders and other == source_id) == 1

    def admits(self, email: str, source_id: str | None) -> bool:
        """For a loaded state: ``holds``, and an address with unreconciled deleted-account evidence takes only a grant
        naming the account it is linked to (``_evidence_allows``)."""
        return self.holds(email, source_id) and self._evidence_allows(email.lower(), source_id)

    def _evidence_allows(self, email: str, source_id: str | None) -> bool:
        """An address a deleted account still holds in the source's deleted accounts, and that no listing has shown
        since, takes only a grant naming the account it is linked to: not the deleted one, not one naming nobody."""
        deleted = self._deleted.get(_bucket(email), {})
        if email not in deleted or email in self._reused.get(_bucket(email), {}):
            return True
        linked = self._linked.get(_bucket(email), {}).get(email)
        # The linked account may be the deleted one itself (not listed again yet): refused until a listing shows it.
        return source_id is not None and source_id == linked and source_id != deleted[email]

    def holder_ids(self, email: str) -> set[str]:
        """For a loaded bucket: the listed ids of the accounts that took over ``email``; empty for an address no other
        account held before."""
        holder = self._holder(email.lower())
        return _holder_set(holder) if holder is not None else set()

    def other_id(self, email: str, account: str) -> str | None:
        """For a loaded bucket: the second id noted for ``account`` at a re-used address (``note_other_ids``)."""
        email = email.lower()
        return self._other.get(_bucket(email), {}).get(email, {}).get(account)

    def _holder(self, email: str) -> str | list[str] | None:
        part = self._reused.get(_bucket(email), {})
        return part[email] if email in part else self._legacy.get(email)


ACCOUNTS = CollectionNames.SOURCE_ACCOUNTS.value
LINKS = CollectionNames.AUTHENTICATED_AS.value
DIRECTORY = "directory"           # a link made because the account's address is the user's (``relink``)
AUTHENTICATOR = "authenticator"   # a link made because the user signed the connector in as the account


class SourceAccountGraph:
    """A connector's source accounts as SourceAccount nodes, one per (connector, source id), linked to the PipesHub user
    that holds the address by an ``authenticatedAs`` edge (``via``: ``directory``). The id is the one ``SourceAccounts``
    keys its addresses by (``_account_id``), so the registry and the graph name each account alike.

    An address that two live accounts of the connector share links nobody: nothing in a sign-in tells which of them is
    the person. A grant naming a known account by its source id is written on the account (``principal``)."""

    def __init__(self, connector_id: str, org_id: str, logger: "Logger") -> None:
        self.connector_id = connector_id
        self.org_id = org_id
        self.logger = logger
        self._known: set[str] = set()     # account node ids read or written by this process

    def node_id(self, source_user_id: str | None) -> str | None:
        sid = _account_id(source_user_id)
        return account_node_id(self.org_id, self.connector_id, sid) if sid else None

    async def principal(self, tx_store: "TransactionStore", source_user_id: str | None) -> tuple[str, str] | None:
        """The account node a grant naming ``source_user_id`` is written on, or None when no such account is stored (the
        caller then resolves the grant as before). A failed read raises: a replace would otherwise drop the grant."""
        node = self.node_id(source_user_id)
        if node is None:
            return None
        if node not in self._known:
            if not await self.stored(tx_store, [node]):
                return None
            self._known.add(node)
        return node, ACCOUNTS

    async def holding(self, tx_store: "TransactionStore", address: str) -> list[str]:
        """The keys of this connector's accounts (any state) whose address is ``address``: what a grant or a membership revoked by
        address was written on. A failed read raises."""
        return [k for a in await tx_store.get_nodes_by_field_in(ACCOUNTS, "email", [address.lower()], raise_on_error=True)
                if (k := a.get("_key") or a.get("id")) == self.node_id(a.get("sourceUserId"))]

    @staticmethod
    async def stored(tx_store: "TransactionStore", nodes: list[str]) -> list[dict]:
        """The stored account documents among ``nodes``. A failed read raises."""
        return await tx_store.get_nodes_by_field_in(ACCOUNTS, "_key", nodes, raise_on_error=True)

    async def upsert(self, tx_store: "TransactionStore", users: list["AppUser"], *, state: str = "listed") -> None:
        """Write the accounts of ``users`` (an id and an address each) in ``state``, keeping each one's earlier addresses,
        then link the addresses they had and have now."""
        now = get_epoch_timestamp_in_ms()
        wanted = {}
        for u in users:
            node = self.node_id(u.source_user_id)
            if node and u.email:
                wanted[node] = u
        if not wanted:
            return
        stored = {d.get("_key") or d.get("id"): d for d in await self.stored(tx_store, list(wanted))}
        docs, addresses = [], set()
        for node, u in wanted.items():
            old = stored.get(node) or {}
            email = u.email.lower()
            previous = list(old.get("previousEmails") or [])
            if old.get("email") and old["email"] != email and old["email"] not in previous:
                previous.append(old["email"])
            addresses |= {email, *previous}
            docs.append({
                "id": node, "orgId": self.org_id, "connectorId": self.connector_id, "sourceUserId": _account_id(u.source_user_id),
                "email": email, "previousEmails": previous, "fullName": u.full_name or None, "isGuest": bool(u.is_guest),
                "state": state, "createdAtTimestamp": old.get("createdAtTimestamp") or now, "updatedAtTimestamp": now,
            })
        await tx_store.batch_upsert_nodes(docs, ACCOUNTS)
        # not added to _known here: the transaction may still roll back, and principal() then has to read the store again
        await self.relink(tx_store, sorted(addresses))

    async def relink(self, tx_store: "TransactionStore", addresses: list[str], user_key: str | None = None) -> None:
        """Link each address's PipesHub user to the one live account of this connector with that address, and to nothing
        when there is none or several, or when the user is deactivated; every other directory link of that user in this connector
        goes. The store makes the choice under locks (``set_directory_link``), so a sync and a user event cannot race it. ``user_key``:
        the user of the one address given, when the caller knows it. Looked up by address, a new account could be taken for the removed
        one that still holds the address until its own event arrives."""
        if not addresses:
            return
        accounts = [a for a in await tx_store.get_nodes_by_field_in(ACCOUNTS, "email", addresses, raise_on_error=True)
                    # the id is derived from (org, connector, source id), so a match is this connector's account in this org
                    if (a.get("_key") or a.get("id")) == self.node_id(a.get("sourceUserId")) and a.get("state") != "withdrawn"]
        if user_key:
            [address] = addresses
            keys = {address: user_key}
        else:
            users = await tx_store.get_users_by_emails(addresses, raise_on_error=True, org_id=self.org_id)
            keys = {address: user.id for address, user in users.items() if user is not None}
        for address in addresses:
            if address not in keys:
                continue
            if sum(a.get("email") == address for a in accounts) > 1:
                self.logger.warning(
                    "Connector %s lists several accounts with one address; their PipesHub user is linked to none of them", self.connector_id,
                )
            await tx_store.set_directory_link(keys[address], self.connector_id, address, self.org_id)

    async def withdraw(self, tx_store: "TransactionStore", users: list["AppUser"]) -> None:
        """Mark the stored accounts of ``users`` withdrawn (kept: they hold the grants, and the addresses they had), then
        link their addresses again: a withdrawn account links nobody."""
        nodes = [n for n in (self.node_id(getattr(u, "source_user_id", None)) for u in users) if n]
        if not nodes:
            return
        stored = await self.stored(tx_store, nodes)
        if not stored:
            return
        now = get_epoch_timestamp_in_ms()
        await tx_store.batch_upsert_nodes(
            [{"id": d.get("_key") or d.get("id"), "state": "withdrawn", "updatedAtTimestamp": now} for d in stored], ACCOUNTS)
        await self.relink(tx_store, sorted({e for d in stored for e in (d.get("email"), *(d.get("previousEmails") or [])) if e}))

    async def hand_over(self, tx_store: "TransactionStore", address: str, live: set[str], *, revive: bool) -> None:
        """``address`` belongs to the accounts ``live`` from now on (none: to nobody). Every other account stored with it links
        nobody any more (``withdrawn``), also one that left the source long ago and was never withdrawn: once the others are
        gone it would be the only one with the address. One of ``live`` that was withdrawn links again only with ``revive``; else
        it stays as stored, and a listing that shows it sets its state. An account that has another address by now, also one
        that got it after it was read here, keeps its state."""
        holders = {self.node_id(sid) for sid in live}
        here = {node: a.get("state") for a in await tx_store.get_nodes_by_field_in(ACCOUNTS, "email", [address], raise_on_error=True)
                if (node := a.get("_key") or a.get("id")) == self.node_id(a.get("sourceUserId"))}
        for node, state in sorted(here.items()):
            if node not in holders and state != "withdrawn":
                await tx_store.set_source_account_state_if(node, "withdrawn", {"email": address})
            elif node in holders and state == "withdrawn" and revive:
                await tx_store.set_source_account_state_if(node, "unlisted", {"email": address, "state": "withdrawn"})
        if here:    # also when the states were written already: a try that failed in between may have left the link
            await self.relink(tx_store, [address])
