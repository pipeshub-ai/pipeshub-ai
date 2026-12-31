"""What the Box connector keeps between runs about its walk.

- ``event_stream_cursor`` (a sync point): the event-stream position. It is written only when no walk is owed. Any
  build that finds none walks, so a build rolled back to walks whenever this one owes a walk. It also names the folder
  and owner filters (``scope_key``) the last walk read under: under others, a walk is owed (``scope-changed``).
- ``event_stream_cursor_v2`` (a sync point): while a walk is owed, why (``reasons``), and the stream position taken when
  the walk started (the anchor). The walk reads Box as it is, so the changes it may have missed all come after the
  anchor, and the event stream replays them once the walk is done. A reason this build does not know (a newer build's)
  is taken as a walk reason: it walks once, then drops it. It also keeps the checkpoint's ``arrivals``, whose save can
  fail: a checkpoint that lacks any of them is not resumed.
- ``box/walk`` (KV, which a platform full sync's prep does not delete, as it deletes every sync point): the walk's
  generation, its anchor, the filters it reads under (``scope_key``), the roots it finished and the items whose write
  at the top failed (``arrivals``: the walk is then done again, sweep included, to place them). Only an unfinished
  walk (``walk-incomplete``) under the same filters resumes its generation, skipping those roots; anything else starts
  a new one, which walks every root itself, so a root a widened filter now takes in is not skipped.
- ``walk_scope`` (a sync point): the Box ids of the users the last walk or run read for, so a user newly in scope is
  found. A prep deletes it, and the platform full sync's own walk then reads for everyone.
- ``event_stream_cursor_v2`` also holds the stream position (``position``) while marks that narrow access are not yet
  applied (``v2-marks``). That reason never walks: this build retries the marks one by one and reads the stream on from
  ``position``. It is there for a build rolled back to, which finds no v1 position and walks (an older build of this
  key takes a reason it does not know as a walk reason).
- ``box/marks`` (KV, which a prep keeps): the changes the event stream named that are not applied yet, by item, group
  or user, each until it is (``events.py``). The stream position moves past a page once its marks are stored, so an item
  that keeps failing never holds the stream.
- ``walk_engine`` (a sync point stored with ``keepOnFullSync``, as ``sweep_asks`` is: a prep keeps it and deleting the
  connector removes it): ``repair_done`` once a walk has completed under this build (``v2-repair``). Until then the
  first run walks, so records an earlier build stored with no parent are placed again before any change is applied
  from events. It is a sync point, not a KV key, so a connector whose walks are settled keeps nothing in KV. Lost
  anyway, it costs one more walk and changes no access.
- ``box/seer_marks`` (KV): users whose root is owed a read (newly in scope, or added to a group), each until its walk
  completes.
- ``sweep_asks`` (a sync point stored with ``keepOnFullSync``, which a prep keeps and deleting the connector removes):
  the count of the consecutive complete platform full syncs in which the sweep's ask about a record failed with an
  error that is not final, by external id, at most ``ASKS_CAP`` records (``SweepAsks``).
- ``box/owner_scope_found`` (KV): under an owner filter (``OwnerScopeState``), the owners its In found, by ID or login,
  the login of each Box ID it names once a run learned it, and the owners not found that the admin was told of. An
  owner found once under a filter stays found under it: one outside the enterprise is found only while a walk meets
  their content, and only by a login can a stored record with no drive be matched to its owner.

Sync points hold flat values only: the graph stores keep primitives and lists of them (``sweep_asks`` keeps its map
as one JSON string).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.sync_point.sync_point import SyncPoint

V1_KEY = "event_stream_cursor"
V2_KEY = "event_stream_cursor_v2"
SCOPE_KEY = "walk_scope"
ENGINE_KEY = "walk_engine"
V2_VERSION = 1
WALK_INCOMPLETE = "walk-incomplete"
GAP = "gap"
V2_REPAIR = "v2-repair"
V2_MARKS = "v2-marks"
# The folder or owner filter differs from the one the last walk read under.
SCOPE_CHANGED = "scope-changed"
KNOWN_REASONS = frozenset({WALK_INCOMPLETE, GAP, V2_REPAIR, V2_MARKS, SCOPE_CHANGED})
# Reasons this build owes no walk for.
NO_WALK_REASONS = frozenset({V2_MARKS})
# Finished roots are written to KV this many at a time; a stop loses at most these (they are walked again).
CHECKPOINT_EVERY = 50
ASKS_KEY = "sweep_asks"
# A record whose sweep ask fails with an error that is not final is spared by at most this many consecutive
# complete platform full syncs; the next one leaves it to the unlink, as base does.
SPARE_RUNS = 3
# At most this many records are counted; a new failure beyond it is not spared (fail closed). 5,000 ids of up to 64
# characters keep the document under 512 KB (``test_box_sweep_asks.py`` measures it).
ASKS_CAP = 5000


@dataclass
class Anchor:
    cursor: str
    taken_at: int

    def as_v1(self, scope_key: Optional[str] = None) -> dict[str, Any]:
        v1: dict[str, Any] = {"cursor": self.cursor, "cursor_updated_at": self.taken_at, "held_attempts": 0}
        if scope_key is not None:
            v1["scope_key"] = scope_key
        return v1


@dataclass
class OwnerScopeState:
    """What runs learned under one owner filter (``key``, ``FolderIdScope.key``): the owner keys its In found, the login
    of each Box ID it names (``logins``), and the not-found owner keys the admin was last told of (``told``)."""

    key: str = ""
    found: frozenset[str] = frozenset()
    logins: dict[str, str] = field(default_factory=dict)
    told: frozenset[str] = frozenset()

    @classmethod
    def from_value(cls, value: Any, key: str) -> "OwnerScopeState":  # noqa: ANN401
        """The state kept for ``key``; an empty one for another filter's, or a value that is not one."""
        if not isinstance(value, dict) or value.get("key") != key:
            return cls(key)
        found, logins, told = value.get("found"), value.get("logins"), value.get("told")
        return cls(
            key,
            frozenset(str(k) for k in found) if isinstance(found, list) else frozenset(),
            {str(i): str(v).lower() for i, v in logins.items() if v} if isinstance(logins, dict) else {},
            frozenset(str(k) for k in told) if isinstance(told, list) else frozenset(),
        )

    def as_value(self) -> dict[str, Any]:
        return {"key": self.key, "found": sorted(self.found), "logins": dict(sorted(self.logins.items())),
                "told": sorted(self.told)}


@dataclass
class OwedWalk:
    """``event_stream_cursor_v2``."""

    reasons: set[str] = field(default_factory=set)
    anchor: Optional[Anchor] = None
    generation: Optional[str] = None
    # The stream position while only ``v2-marks`` is owed (v1's is deleted then).
    position: Optional[Anchor] = None
    # With ``position``: the filters the last walk read under, as v1 keeps them (``scope_key``).
    scope_key: str = ""
    # The checkpoint's ``arrivals``, kept here too: a walk whose checkpoint lacks any of them does not resume it.
    arrivals: list[str] = field(default_factory=list)
    # The checkpoint's ``after_gap``, kept here too: a walk that starts over still stands in for the lost changes.
    after_gap: bool = False

    @classmethod
    def from_doc(cls, doc: Optional[dict]) -> "OwedWalk":
        doc = doc or {}
        reasons = doc.get("reasons") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        anchor = None
        if doc.get("anchor_cursor"):
            anchor = Anchor(str(doc["anchor_cursor"]), int(doc.get("anchor_taken_at") or 0))
        position = None
        if doc.get("position"):
            position = Anchor(str(doc["position"]), int(doc.get("position_updated_at") or 0))
        return cls(
            {str(r) for r in reasons if r}, anchor, doc.get("generation") or None, position,
            str(doc.get("scope_key") or ""), [str(i) for i in doc.get("arrivals") or []], doc.get("after_gap") is True,
        )

    def as_doc(self) -> dict[str, Any]:
        return {
            "version": V2_VERSION,
            "reasons": sorted(self.reasons),
            "generation": self.generation or "",
            "anchor_cursor": self.anchor.cursor if self.anchor else "",
            "anchor_taken_at": self.anchor.taken_at if self.anchor else 0,
            "position": self.position.cursor if self.position else "",
            "position_updated_at": self.position.taken_at if self.position else 0,
            "scope_key": self.scope_key,
            "arrivals": self.arrivals,
            "after_gap": self.after_gap,
        }

    @property
    def unknown_reasons(self) -> set[str]:
        return self.reasons - KNOWN_REASONS

    @property
    def walk_reasons(self) -> set[str]:
        """What this build walks for: every reason but ``v2-marks``, unknown ones included."""
        return self.reasons - NO_WALK_REASONS


@dataclass
class WalkCheckpoint:
    """``box/walk`` in KV."""

    generation: str
    anchor: Optional[Anchor] = None
    completed_roots: list[str] = field(default_factory=list)
    swept: bool = False
    started_at: int = 0
    # The walk stands in for events a gap lost; kept when a later run resumes it.
    after_gap: bool = False
    # The folder and owner filters the walk reads under (BoxScope.key); '' for none.
    scope_key: str = ""
    # Items the walk wrote anew under a stored folder whose grants the run could not vouch for, and then failed to
    # write at the top (``BoxWalk.owed_arrivals``).
    arrivals: list[str] = field(default_factory=list)
    # Folders in finished roots that Box would not list, each owed a read: its owner, then who sees it
    # (``BoxConnector._refused_listings``). A walk that resumes past those roots owes them again.
    refused: dict[str, list[str]] = field(default_factory=dict)
    # Roots finished since the last save (not stored).
    unsaved: int = field(default=0, compare=False)

    @classmethod
    def new(cls, anchor: Optional[Anchor], scope_key: str = "") -> "WalkCheckpoint":
        return cls(uuid.uuid4().hex, anchor, [], False, get_epoch_timestamp_in_ms(), scope_key=scope_key)

    def owed(self) -> OwedWalk:
        """What is owed until this walk is finished."""
        return OwedWalk({WALK_INCOMPLETE}, self.anchor, self.generation, arrivals=self.arrivals, after_gap=self.after_gap)

    @classmethod
    def from_value(cls, value: object) -> Optional["WalkCheckpoint"]:
        if not isinstance(value, dict) or not value.get("generation"):
            return None
        anchor = value.get("anchor")
        return cls(
            str(value["generation"]),
            Anchor(str(anchor["cursor"]), int(anchor.get("taken_at") or 0)) if isinstance(anchor, dict) and anchor.get("cursor") else None,
            [str(r) for r in value.get("completed_roots") or []],
            value.get("swept") is True,
            int(value.get("started_at") or 0),
            value.get("after_gap") is True,
            scope_key=str(value.get("scope_key") or ""),
            arrivals=[str(i) for i in value.get("arrivals") or []],
            refused={str(k): [str(i) for i in v] for k, v in (value.get("refused") or {}).items()},
        )

    def as_value(self) -> dict[str, Any]:
        return {
            "version": V2_VERSION,
            "generation": self.generation,
            "anchor": {"cursor": self.anchor.cursor, "taken_at": self.anchor.taken_at} if self.anchor else None,
            "completed_roots": self.completed_roots,
            "swept": self.swept,
            "started_at": self.started_at,
            "after_gap": self.after_gap,
            "scope_key": self.scope_key,
            "arrivals": self.arrivals,
            "refused": self.refused,
        }


@dataclass
class SweepAsks:
    """``sweep_asks``: external id to the consecutive complete platform full syncs in which the sweep's ask
    about the record failed with an error that is not final."""

    failures: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_doc(cls, doc: Optional[dict[str, Any]]) -> "SweepAsks":
        raw = (doc or {}).get("failures")
        try:
            value = json.loads(raw) if isinstance(raw, str) else {}
        except ValueError:
            value = {}
        return cls({str(k): int(v) for k, v in value.items() if isinstance(v, int)} if isinstance(value, dict) else {})

    def as_doc(self) -> dict[str, Any]:
        return {"keepOnFullSync": True, "failures": json.dumps(self.failures, separators=(",", ":"), sort_keys=True)}


class WalkState:
    """Typed access to the keys above for one connector."""

    def __init__(self, logger: "Logger", sync_point: "SyncPoint", config: "ConfigurationService", connector_id: str) -> None:
        self.logger = logger
        self.sync_point = sync_point
        self.config = config
        self.path = f"/services/connectors/{connector_id}/box/walk"
        self.marks_path = f"/services/connectors/{connector_id}/box/seer_marks"
        self.found_owners_path = f"/services/connectors/{connector_id}/box/owner_scope_found"

    async def read_owed(self) -> OwedWalk:
        """Raises when the store cannot be read: no walk owed and "could not tell" must not look alike."""
        return OwedWalk.from_doc(await self.sync_point.read_sync_point(V2_KEY))

    async def owe(self, owed: OwedWalk) -> None:
        """A walk is owed: say why, and take the v1 position away so an older build walks too. v1 goes first: the two
        writes commit apart, and a v1 position left beside the v2 record would let an older build resume without the
        walk."""
        await self.sync_point.delete_sync_point(V1_KEY)
        await self.sync_point.update_sync_point(V2_KEY, owed.as_doc())

    async def settle(self, anchor: Anchor, scope_key: str = "", *, marks_pending: bool = False) -> None:
        """The walk is done: the stream goes on from its anchor, and no walk is owed. While marks that narrow access are
        pending, the position goes to the v2 key under ``v2-marks`` instead, and v1's stays deleted."""
        await self.save_position(anchor, held_attempts=0, marks_pending=marks_pending, scope_key=scope_key)

    async def save_position(
        self, position: Anchor, *, held_attempts: int, marks_pending: bool, scope_key: Optional[str] = None,
    ) -> None:
        """Where the event stream goes on from, outside a walk. v1's key only when nothing narrowing is pending. The
        filters the last walk read under (``scope_key``) are written when given; the store merges, so otherwise the
        saved ones are kept."""
        if marks_pending:
            # v1 first, as in ``owe``: an older build that finds a v1 position never applies the pending marks.
            await self.sync_point.delete_sync_point(V1_KEY)
            await self.sync_point.update_sync_point(
                V2_KEY, OwedWalk({V2_MARKS}, position=position, scope_key=scope_key or "").as_doc(),
            )
            return
        await self.sync_point.update_sync_point(
            V1_KEY, {**position.as_v1(scope_key), "held_attempts": held_attempts},
        )
        await self.sync_point.delete_sync_point(V2_KEY)

    async def repair_done(self) -> Optional[bool]:
        """Whether a walk completed under this build; None when it cannot be read."""
        try:
            doc = await self.sync_point.read_sync_point(ENGINE_KEY)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.walk.repair_read_failed", e, include_error_text=False)
            return None
        return bool(doc) and doc.get("repair_done") is True

    async def note_repair_done(self) -> None:
        try:
            await self.sync_point.update_sync_point(
                ENGINE_KEY, {"keepOnFullSync": True, "version": V2_VERSION, "repair_done": True,
                             "at": get_epoch_timestamp_in_ms()},
            )
        except Exception as e:
            # The next run walks once more; nothing is lost.
            error_class.log_failure(self.logger, "box.walk.repair_write_failed", e, include_error_text=False)

    async def read_checkpoint(self) -> Optional[WalkCheckpoint]:
        """The unfinished walk's checkpoint; None when there is none or it cannot be read (a new walk then walks
        every root, which costs calls but is never wrong)."""
        try:
            value = await self.config.get_config(self.path, use_cache=False, keep_in_cache=False, raise_on_error=True)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.walk.checkpoint_read_failed", e, include_error_text=False)
            return None
        return WalkCheckpoint.from_value(value)

    async def save_checkpoint(self, checkpoint: WalkCheckpoint) -> bool:
        try:
            value = checkpoint.as_value()
            saved = await self.config.update_config(self.path, lambda _current: value, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.walk.checkpoint_write_failed", e, include_error_text=False)
            saved = False
        if saved:
            checkpoint.unsaved = 0
        else:
            self.logger.warning("box.walk.checkpoint_not_saved", extra={"roots_done": len(checkpoint.completed_roots)})
        return bool(saved)

    async def drop_checkpoint(self) -> None:
        try:
            await self.config.delete_config(self.path)
        except Exception as e:
            # A stale checkpoint is ignored by a walk that finds the cursor settled.
            error_class.log_failure(self.logger, "box.walk.checkpoint_delete_failed", e, include_error_text=False)

    async def read_scope(self) -> Optional[set[str]]:
        """The users the last walk or run read for; None when none was kept (or it cannot be read)."""
        try:
            doc = await self.sync_point.read_sync_point(SCOPE_KEY)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.walk.scope_read_failed", e, include_error_text=False)
            return None
        if not doc or "in_scope" not in doc:
            return None
        return {str(i) for i in doc.get("in_scope") or []}

    async def save_scope(self, box_ids: set[str]) -> None:
        try:
            await self.sync_point.update_sync_point(SCOPE_KEY, {"in_scope": sorted(box_ids)})
        except Exception as e:
            error_class.log_failure(self.logger, "box.walk.scope_write_failed", e, include_error_text=False)

    async def read_marks(self) -> Optional[dict[str, str]]:
        """Box id to why its root is owed a read; None when the store cannot be read (none is run then)."""
        try:
            value = await self.config.get_config(self.marks_path, use_cache=False, keep_in_cache=False, raise_on_error=True)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.walk.marks_read_failed", e, include_error_text=False)
            return None
        return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}

    async def save_marks(self, marks: dict[str, str], *, had_any: bool) -> bool:
        """Whether the store now holds ``marks``."""
        try:
            if marks:
                saved = await self.config.update_config(self.marks_path, lambda _current: marks, keep_in_cache=False)
            elif had_any:
                saved = await self.config.delete_config(self.marks_path)
            else:
                return True
        except Exception as e:
            error_class.log_failure(self.logger, "box.walk.marks_write_failed", e, include_error_text=False)
            return False
        if saved is False:
            self.logger.warning("box.walk.marks_write_refused")
            return False
        return True

    async def read_asks(self) -> SweepAsks:
        """Raises when the store cannot be read: a sweep that cannot tell how often an ask failed spares nothing on a
        guess, it fails (and the full sync with it)."""
        return SweepAsks.from_doc(await self.sync_point.read_sync_point(ASKS_KEY))

    async def save_asks(self, asks: SweepAsks) -> bool:
        try:
            await self.sync_point.update_sync_point(ASKS_KEY, asks.as_doc())
        except Exception as e:
            error_class.log_failure(self.logger, "box.sweep.asks_write_failed", e, include_error_text=False)
            return False
        return True

    async def read_owner_scope(self, owners_key: str) -> OwnerScopeState:
        """What runs learned under this owner filter; nothing when that was another filter, or it cannot be read (an
        owner not found then removes nothing, and a Box ID with no login known leaves a record with no drive unsure)."""
        try:
            value = await self.config.get_config(
                self.found_owners_path, use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.scope.found_owners_read_failed", e, include_error_text=False)
            return OwnerScopeState(owners_key)
        return OwnerScopeState.from_value(value, owners_key)

    async def save_owner_scope(self, state: OwnerScopeState) -> bool:
        try:
            value = state.as_value()
            return bool(await self.config.update_config(self.found_owners_path, lambda _current: value, keep_in_cache=False))
        except Exception as e:
            error_class.log_failure(self.logger, "box.scope.found_owners_write_failed", e, include_error_text=False)
            return False
