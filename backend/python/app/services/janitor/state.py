"""Each janitor task's saved progress, at ``/services/janitor/<name>/state``.

The JSON shape is shared with the Node janitor (``src/libs/services/janitor/state.ts``) and read by
``GET /api/v1/configurationManager/platform/janitor``. Keys under the prefix are stored unencrypted
(``encrypted_store.UNENCRYPTED_PREFIXES``): they hold counts, timestamps and item ids, never a secret.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import ConfigConflict

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService

STATE_PREFIX = "/services/janitor/"
DAY_MS = 24 * 60 * 60 * 1000
MAX_ATTEMPTS = 5
ATTEMPTS_RESET_MS = 7 * DAY_MS
ATTEMPTS_CAP = 1000


class JanitorStateError(Exception):
    """The state could not be saved; the tick stops so no work runs past an unsaved cursor."""


def state_key(name: str) -> str:
    return f"{STATE_PREFIX}{name}/state"


def _int_or_none(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return int(raw)


@dataclass
class TaskState:
    cursor: dict[str, Any] = field(default_factory=dict)
    last_run_at: int | None = None
    last_finished_at: int | None = None
    last_outcome: str = ""
    last_counts: dict[str, int] = field(default_factory=dict)
    dry_run: bool = False
    enabled: bool = True
    consecutive_failures: int = 0
    next_at: int | None = None
    backlog: int | None = None
    attempts: dict[str, dict] = field(default_factory=dict)
    service: str = "python"

    @classmethod
    def from_dict(cls, raw: object) -> TaskState:
        if not isinstance(raw, dict):
            return cls()
        counts = raw.get("lastCounts")
        attempts = raw.get("attempts")
        return cls(
            cursor=dict(raw["cursor"]) if isinstance(raw.get("cursor"), dict) else {},
            last_run_at=_int_or_none(raw.get("lastRunAt")),
            last_finished_at=_int_or_none(raw.get("lastFinishedAt")),
            last_outcome=str(raw.get("lastOutcome") or ""),
            last_counts={str(k): int(v) for k, v in counts.items() if _int_or_none(v) is not None}
            if isinstance(counts, dict) else {},
            dry_run=raw.get("dryRun") is True,
            enabled=raw.get("enabled") is not False,
            consecutive_failures=_int_or_none(raw.get("consecutiveFailures")) or 0,
            next_at=_int_or_none(raw.get("nextAt")),
            backlog=_int_or_none(raw.get("backlog")),
            attempts={
                str(item): {"n": int(entry["n"]), "first": int(entry["first"])}
                for item, entry in attempts.items()
                if isinstance(entry, dict) and _int_or_none(entry.get("n")) is not None
                and _int_or_none(entry.get("first")) is not None
            } if isinstance(attempts, dict) else {},
            service=str(raw.get("service") or "python"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "cursor": self.cursor,
            "lastRunAt": self.last_run_at,
            "lastFinishedAt": self.last_finished_at,
            "lastOutcome": self.last_outcome,
            "lastCounts": self.last_counts,
            "dryRun": self.dry_run,
            "enabled": self.enabled,
            "consecutiveFailures": self.consecutive_failures,
            "nextAt": self.next_at,
            "backlog": self.backlog,
            "attempts": self.attempts,
        }


async def load_state(raw_config: ConfigurationService, name: str) -> TaskState:
    """A task's state; empty when none is saved. A failed read raises: the tick is skipped."""
    raw = await raw_config.get_config(state_key(name), use_cache=False, raise_on_error=True)
    return TaskState.from_dict(raw)


async def save_state(raw_config: ConfigurationService, name: str, state: TaskState) -> None:
    try:
        saved = await raw_config.update_config(state_key(name), lambda _current: state.to_dict())
    except (ConnectionError, ConfigConflict) as e:
        raise JanitorStateError(f"could not save the state of janitor task {name}") from e
    if not saved:
        raise JanitorStateError(f"could not save the state of janitor task {name}")


class AttemptLedger:
    """Failed attempts per item, kept in the task's state.

    An item that failed ``max_attempts`` times is ``blocked`` until ``reset_after_ms`` after its first
    failure, then tried again from zero, so one item that always fails is skipped and counted instead of
    holding the cursor. Items are task-defined ids (``"org:<id>"``), never secrets or emails.
    """

    def __init__(
        self,
        state: TaskState,
        *,
        now_ms: int,
        max_attempts: int = MAX_ATTEMPTS,
        reset_after_ms: int = ATTEMPTS_RESET_MS,
        cap: int = ATTEMPTS_CAP,
        logger: Logger | None = None,
    ) -> None:
        self._entries = state.attempts
        self.now_ms = now_ms
        self.max_attempts = max_attempts
        self.reset_after_ms = reset_after_ms
        self.cap = cap
        self.logger = logger
        self._warned_cap = False
        for item in [i for i, e in self._entries.items() if self._expired(e)]:
            del self._entries[item]

    def _expired(self, entry: dict) -> bool:
        return self.now_ms - entry["first"] >= self.reset_after_ms

    def attempts(self, item: str) -> int:
        entry = self._entries.get(item)
        return 0 if entry is None or self._expired(entry) else entry["n"]

    def blocked(self, item: str) -> bool:
        return self.attempts(item) >= self.max_attempts

    def fail(self, item: str) -> None:
        entry = self._entries.get(item)
        if entry is not None and not self._expired(entry):
            entry["n"] += 1
            return
        self._entries.pop(item, None)
        while len(self._entries) >= self.cap:
            oldest = min(self._entries, key=lambda i: self._entries[i]["first"])
            del self._entries[oldest]
            if not self._warned_cap and self.logger is not None:
                self._warned_cap = True
                self.logger.warning("Janitor attempt ledger is full (%d items); dropping the oldest", self.cap)
        self._entries[item] = {"n": 1, "first": self.now_ms}

    def ok(self, item: str) -> None:
        self._entries.pop(item, None)

    def __len__(self) -> int:
        return len(self._entries)
