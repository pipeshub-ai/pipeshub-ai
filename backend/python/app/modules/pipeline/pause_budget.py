"""How often a stage job may send a document to a model provider, and when it waits or ends FAILED.

Rule: a ``(virtual record, revision, stage)`` puts at most ``SENDS`` (3) failed requests on the wire. The 2nd is
sent after a base delay and the 3rd after an exponentially longer one (``backoff_delay``), each as a requeue with a
due time, so a waiting job holds no worker slot. A job whose model call cannot be served ends PAUSED and is requeued;
a provider outage must not fail it, and a document the provider chokes on must not be sent for ever.
``pause_verdict`` is the pure decision; ``pause_store`` keeps the state.

What counts, per ``(virtual record, revision, stage)``:

* ``sends``: every failed request the job put on the wire (charged, uncharged and half-open trials; requests an SDK
  retried inside one call count too). Capped at ``SENDS``.
* ``charged``: failed sends made while the key's breaker was closed and the provider was evidently serving other
  traffic (the caller decides that from the fleet's success rate), so the document is the likely cause. Trials and
  refusals are never charged.
* ``epochs``: recovery epochs used (``recovery_epochs``, default 0: off): see below.
* wall time since the first pause, **minus** the time the key was on hold (the hold ledger), capped at
  ``wall_seconds`` (24 h).

When the sends are used:

* all of them charged: the document is the cause. When at least ``hold_jobs`` distinct jobs on the key did so in the
  hold window, the key is the problem: the job is **parked** (``REDRIVE``) and gets a recovery epoch. Otherwise it ends
  FAILED (``FAIL_CHARGED``).
* some of them uncharged (made while the key was unhealthy): provider-side, **parked** (``PARK``). Nothing is sent
  while the key is open or held; once it is healthy the job gets a recovery epoch.

A recovery epoch is a fresh ``SENDS`` for a job parked by the provider, at most ``recovery_epochs`` per revision and
stage. So the wire requests of a revision and stage are at most ``SENDS`` unless the provider failed the first ones, and
at most ``SENDS * (1 + recovery_epochs)`` in all, until a user's "Reindex failed" starts over.
"""

from __future__ import annotations

import os
import random
from dataclasses import dataclass, replace
from enum import Enum

# The rule, and the largest value any configuration may set.
SENDS = 3
# Failed sends one run may make: after one, the next request waits for the backoff (a requeue).
PER_RUN_SENDS = 1
# Default of fresh budgets a provider-failed job gets once the key is healthy again: none, the rule is strict. Opt in with
# STAGE_PAUSE_RECOVERY_EPOCHS=1 or spendGuard pause.recoveryEpochs=1.
RECOVERY_EPOCHS = 0
# The most an opt-in configuration may allow.
MAX_RECOVERY_EPOCHS = 1
WALL_SECONDS = 24 * 3600
HOLD_JOBS = 3
# Backoff before the next send: base x 4^(k-1) after send k, base 30 s (or twice the failed request's latency).
BACKOFF_BASE_S = 30.0
BACKOFF_BASE_MAX_S = 300.0
BACKOFF_FACTOR = 4.0
BACKOFF_JITTER = 1.5
BACKOFF_MAX_S = 3600.0
# How often a parked job looks at its key again.
PARK_RECHECK_S = 300.0


@dataclass(frozen=True)
class PauseLimits:
    sends: int = SENDS
    recovery_epochs: int = RECOVERY_EPOCHS
    wall_seconds: int = WALL_SECONDS
    hold_jobs: int = HOLD_JOBS

    @classmethod
    def from_env(cls) -> PauseLimits:
        """``STAGE_PAUSE_SENDS`` (at most ``SENDS``) and ``STAGE_PAUSE_WALL_SECONDS``. A malformed value keeps the default."""
        return cls(
            sends=min(_positive_int("STAGE_PAUSE_SENDS", SENDS), SENDS),
            recovery_epochs=min(_nonneg_int("STAGE_PAUSE_RECOVERY_EPOCHS", RECOVERY_EPOCHS), MAX_RECOVERY_EPOCHS),
            wall_seconds=_positive_int("STAGE_PAUSE_WALL_SECONDS", WALL_SECONDS),
        )


    def with_config(self, config: object) -> PauseLimits:
        """These limits with the ``pause`` object of the live ``/services/indexing/spendGuard`` configuration laid over them
        (``sends``, ``wallSeconds``). A missing, malformed or non-positive value keeps the one below; ``sends`` above ``SENDS`` is ``SENDS``."""
        pause = config.get("pause") if isinstance(config, dict) else None
        if not isinstance(pause, dict):
            return self

        def pick(name: str, default: int) -> int:
            value = pause.get(name)
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default

        return replace(
            self,
            sends=min(pick("sends", self.sends), SENDS),
            recovery_epochs=min(_config_nonneg(pause.get("recoveryEpochs"), self.recovery_epochs), MAX_RECOVERY_EPOCHS),
            wall_seconds=pick("wallSeconds", self.wall_seconds),
        )


def _nonneg_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value >= 0 else default


def _config_nonneg(value: object, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class PauseState:
    """The persisted state of one job's pauses (``messaging:pause:{vrid:rev:stage}``): its counters and its last note."""

    since_ms: int
    charged: int = 0
    sends: int = 0
    trials: int = 0
    # The key's hold ledger when the revision first paused; ``wall`` excludes the hold since.
    ledger_at_since: int = 0
    # The key whose hold ledger this wall excludes (``<pk>:<cls>``), learned from the first pause that names one.
    scope: str = ""
    # Recovery epochs used, and the time (Redis ms) before which no further send may be made (the backoff).
    epochs: int = 0
    due_ms: int = 0
    # The revision ended FAILED by this budget: spent until a user's reindex (or a provider hold's redrive) starts it over.
    final: bool = False
    # Which incarnation of the budget this is (it changes when the hash is deleted and created again).
    gen: str = ""
    # What the last pause waited for when it was not the model provider (``PauseNote``); empty means the model, which is
    # also what a budget written before this field existed reads as.
    waited_for: str = ""
    # The output the last pause already had, and the fingerprint it is valid for (``PauseNote``).
    kept_fingerprint: str = ""
    kept_output: str = ""

    def kept_for(self, fingerprint: str) -> str | None:
        """The output the last pause kept, when it is still valid for a run with ``fingerprint``."""
        return self.kept_output if self.kept_output and self.kept_fingerprint == fingerprint else None


@dataclass(frozen=True)
class PauseNote:
    """What one PAUSED outcome knew beyond its counts, kept with the budget so the next wake still knows it.

    A job refused at the wall is refused before it runs, so the reason it fails with can only name the dependency
    if the pause before it stored that. And a stage whose expensive step already succeeded (a model call) before a
    later one paused (a store lookup) keeps that step's output, so the next wake resumes from it instead of paying
    for it again."""

    waited_for: str = ""
    kept_fingerprint: str = ""
    kept_output: str = ""


class Verdict(str, Enum):
    PAUSE = "pause"
    # The charged cap is reached and the fleet-hold rule has not been asked yet: the caller
    # registers the job as capped and asks again with the distinct count.
    CAPPED = "capped"
    REDRIVE = "redrive"
    # The sends are used on provider-side failures: wait for the key to be healthy, then take a recovery epoch.
    PARK = "park"
    FAIL_CHARGED = "fail_charged"
    FAIL_ABSOLUTE = "fail_absolute"
    FAIL_WALL = "fail_wall"

    @property
    def is_fail(self) -> bool:
        return self in (Verdict.FAIL_CHARGED, Verdict.FAIL_ABSOLUTE, Verdict.FAIL_WALL)


@dataclass(frozen=True)
class PauseDecision:
    verdict: Verdict
    state: PauseState
    reason: str | None = None


def wall_seconds_used(state: PauseState, now_ms: int, ledger_now: int) -> float:
    """Wall time since the first pause, net of the time a key hold kept the job waiting."""
    held = min(max(0, ledger_now - state.ledger_at_since), max(0, now_ms - state.since_ms))
    return (now_ms - state.since_ms - held) / 1000.0


@dataclass(frozen=True)
class OutcomeCounts:
    """What one PAUSED outcome adds to its job's budget."""

    sends: int
    charged: int
    trials: int


def outcome_counts(
    *, sent: bool, trial: bool, chargeable: bool, requests: int | None = None, charged: int | None = None
) -> OutcomeCounts:
    """``sent``: the failed call reached the wire. ``requests``: the failed sends behind the outcome (None: one when
    sent). ``trial``: it was a half-open trial (never charged). ``charged``: its chargeable failed sends, each judged on
    its own with trials already left out (None: one when the outcome was a chargeable send that was not a trial)."""
    return OutcomeCounts(
        sends=(requests if requests is not None else 1) if sent else 0,
        charged=charged if charged is not None else (1 if sent and chargeable and not trial else 0),
        trials=1 if sent and trial else 0,
    )


def decide(
    state: PauseState,
    *,
    now_ms: int,
    ledger_now: int,
    limits: PauseLimits = PauseLimits(),
    capped_distinct: int | None = None,
    provider: str | None = None,
    waited_for: str | None = None,
) -> PauseDecision:
    """What to do about a job whose budget, after its latest outcome, is ``state``. ``capped_distinct`` is the number of
    distinct jobs capped on the key within the hold window (this job included) once the caller has registered this one;
    while it is None a job at the charged cap gets ``CAPPED`` so the caller can ask."""
    if wall_seconds_used(state, now_ms, ledger_now) >= limits.wall_seconds:
        return PauseDecision(
            Verdict.FAIL_WALL, state, fail_reason(Verdict.FAIL_WALL, state, limits, provider, waited_for=waited_for)
        )
    if state.charged >= limits.sends:
        if capped_distinct is None:
            return PauseDecision(Verdict.CAPPED, state)
        if capped_distinct >= limits.hold_jobs:
            if state.epochs >= limits.recovery_epochs:
                return PauseDecision(Verdict.FAIL_ABSOLUTE, state, fail_reason(Verdict.FAIL_ABSOLUTE, state, limits, provider))
            return PauseDecision(Verdict.REDRIVE, replace(state, charged=0, sends=0, trials=0, epochs=state.epochs + 1))
        return PauseDecision(Verdict.FAIL_CHARGED, state, fail_reason(Verdict.FAIL_CHARGED, state, limits, provider))
    if state.sends >= limits.sends:
        if state.epochs >= limits.recovery_epochs:
            return PauseDecision(Verdict.FAIL_ABSOLUTE, state, fail_reason(Verdict.FAIL_ABSOLUTE, state, limits, provider))
        return PauseDecision(Verdict.PARK, state)
    return PauseDecision(Verdict.PAUSE, state)


def pause_verdict(
    prior: PauseState | None,
    *,
    sent: bool,
    trial: bool,
    chargeable: bool,
    now_ms: int,
    ledger_now: int,
    limits: PauseLimits = PauseLimits(),
    capped_distinct: int | None = None,
    provider: str | None = None,
    scope: str = "",
    scope_ledger_now: int = 0,
    requests: int | None = None,
    charged: int | None = None,
    waited_for: str | None = None,
) -> PauseDecision:
    """The state after one PAUSED outcome, and what to do about it: ``outcome_counts`` added to ``prior`` (the rule the
    pause store applies atomically), then ``decide``."""
    state = prior or PauseState(since_ms=now_ms, ledger_at_since=ledger_now, scope=scope)
    if scope and not state.scope:
        # The key became known after the first pause: hold time before now is not subtracted retroactively.
        state = replace(state, scope=scope, ledger_at_since=state.ledger_at_since + scope_ledger_now)
    counts = outcome_counts(sent=sent, trial=trial, chargeable=chargeable, requests=requests, charged=charged)
    state = replace(
        state, sends=state.sends + counts.sends, trials=state.trials + counts.trials, charged=state.charged + counts.charged
    )
    return decide(
        state, now_ms=now_ms, ledger_now=ledger_now, limits=limits, capped_distinct=capped_distinct, provider=provider,
        waited_for=waited_for,
    )


def fail_reason(
    verdict: Verdict, state: PauseState, limits: PauseLimits, provider: str | None = None, *, waited_for: str | None = None
) -> str:
    """The reason a revision ends FAILED by budget, as the record shows it. Never empty. ``waited_for`` names a dependency
    other than the model (only the wall limit applies to one: its pauses send nothing)."""
    what = f" ({provider})" if provider else ""
    if verdict is Verdict.FAIL_WALL and waited_for == "model budget":
        return (
            f"The model budget was still spent after {limits.wall_seconds / 3600:g} h of waiting for it. "
            "Raise it or wait for it to reset, then use Reindex failed to try again."
        )
    if verdict is Verdict.FAIL_WALL and waited_for:
        return f"The {waited_for} was unavailable for {limits.wall_seconds / 3600:g} h. Use Reindex failed to try again."
    if verdict is Verdict.FAIL_WALL:
        return f"The model provider{what} was unavailable for {limits.wall_seconds / 3600:g} h. Use Reindex failed to try again."
    if verdict is Verdict.FAIL_ABSOLUTE:
        health = (
            " The provider was not known to be healthy for some of them."
            if state.charged < max(state.sends, limits.sends) else ""
        )
        return (
            f"This document was sent to the model {max(state.sends, limits.sends)} times without success{what}."
            f"{health} Use Reindex failed to try again."
        )
    return (
        f"This document was sent to the model {max(state.charged, limits.sends)} times without success{what} while "
        "the provider was serving other requests, so the document is the likely cause. Use Reindex failed to try again."
    )


def shared_refusal_reason() -> str:
    """What a record is told when it is refused without a send because identical content of its organisation already
    ended FAILED by the budget (the budget is the content's, not the record's)."""
    return (
        f"An identical file in this organisation already failed after {SENDS} sends to the model, so this one was not "
        "sent. Use Reindex failed to try again."
    )


def parked_reason(state: PauseState, limits: PauseLimits, provider: str | None = None) -> str:
    """What a parked job's record shows while it waits for its provider to be healthy."""
    what = f" ({provider})" if provider else ""
    return (
        f"Parked: the model provider{what} failed {max(state.sends, limits.sends)} requests for this document while it was "
        "unhealthy. It is retried automatically when the provider recovers."
    )


def counters_spent(state: PauseState, limits: PauseLimits = PauseLimits()) -> Verdict | None:
    """The caps that need no clock or ledger: judged first, so they hold when the ledger cannot be read. A job whose sends
    are used on provider-side failures with a recovery epoch left is parked, not spent (``is_parked``)."""
    if state.charged >= limits.sends:
        return Verdict.FAIL_CHARGED
    if state.final or (state.sends >= limits.sends and state.epochs >= limits.recovery_epochs):
        # A spent budget stays spent when the configuration later allows an epoch: only a reset starts it over.
        return Verdict.FAIL_ABSOLUTE
    return None


def is_parked(state: PauseState, limits: PauseLimits = PauseLimits()) -> bool:
    """The sends are used on provider-side failures and a recovery epoch is left: no send until the key is healthy."""
    return not state.final and state.charged < limits.sends <= state.sends and state.epochs < limits.recovery_epochs


def budget_spent(state: PauseState, now_ms: int, ledger_now: int, limits: PauseLimits = PauseLimits()) -> Verdict | None:
    """Whether a revision that has paused before has used its budget, judged before it is run again.

    A non-forced re-dispatch of a revision that ended FAILED by budget must not send anything.
    """
    if wall_seconds_used(state, now_ms, ledger_now) >= limits.wall_seconds:
        return Verdict.FAIL_WALL
    return counters_spent(state, limits)


def backoff_delay(
    sends: int, *, retry_after_s: float | None = None, latency_s: float | None = None, rng: random.Random | None = None
) -> float:
    """Seconds before the next send, after ``sends`` failed ones: ``base x 4^(sends-1)`` with jitter in [1, 1.5].

    ``base`` is 30 s, or twice the failed request's latency when that is longer (at most 300 s): a provider that takes
    long to fail is given longer to recover. The provider's own Retry-After is a floor. At most one hour."""
    base = BACKOFF_BASE_S
    if isinstance(latency_s, (int, float)) and not isinstance(latency_s, bool) and 0 < latency_s < float("inf"):
        base = max(base, min(2.0 * float(latency_s), BACKOFF_BASE_MAX_S))
    delay = base * BACKOFF_FACTOR ** max(0, sends - 1)
    delay *= 1.0 + (BACKOFF_JITTER - 1.0) * (rng or random).random()
    floor = retry_after_s if isinstance(retry_after_s, (int, float)) and not isinstance(retry_after_s, bool) and retry_after_s > 0 else 0.0
    return min(max(delay, float(floor)), BACKOFF_MAX_S)
