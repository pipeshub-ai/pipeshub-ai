"""``pause_verdict``: the bounded pause budget (3 sends, a recovery epoch for provider-side failures, 24 h net of holds)."""

import itertools

import pytest

from app.modules.pipeline.pause_budget import (
    RECOVERY_EPOCHS,
    SENDS,
    PauseLimits,
    PauseState,
    Verdict,
    budget_spent,
    counters_spent,
    fail_reason,
    is_parked,
    parked_reason,
    pause_verdict,
    wall_seconds_used,
)

HOUR_MS = 3_600_000
LIMITS = PauseLimits()
OPT_IN = PauseLimits(recovery_epochs=1)
T0 = 1_000_000_000


def _oracle(
    charged: int, sends: int, epochs: int, allowed: int, *, trial: bool, chargeable: bool, sent: bool, wall_ms: int
) -> tuple[Verdict, int, int]:
    """The rules as the design states them, written out independently of the implementation."""
    sends += 1 if sent else 0
    charged += 1 if (sent and chargeable and not trial) else 0
    if wall_ms >= 24 * HOUR_MS:
        return Verdict.FAIL_WALL, sends, charged
    if charged >= 3:
        return Verdict.CAPPED, sends, charged
    if sends >= 3:
        return (Verdict.PARK if epochs < allowed else Verdict.FAIL_ABSOLUTE), sends, charged
    return Verdict.PAUSE, sends, charged


@pytest.mark.parametrize("allowed", [0, 1], ids=["strict", "opt-in"])
@pytest.mark.parametrize("trial", [False, True], ids=["send", "trial"])
@pytest.mark.parametrize("chargeable", [False, True], ids=["unrated", "rate>=95%"])
@pytest.mark.parametrize("sent", [True, False], ids=["sent", "refused"])
def test_pause_verdict_table(allowed: int, trial: bool, chargeable: bool, sent: bool) -> None:
    """Every charged count 0..4, sends 0..5, epochs 0..1 and wall time around the limit: the charged cap asks the hold rule
    at 3 charged, 3 sends park (or fail with no epoch left), 24 h net of the hold ledger fails. Trials and refusals are never
    charged, and trials count toward the 3."""
    for charged, sends, epochs, (wall_ms, held_ms) in itertools.product(
        range(0, 5),
        range(0, 6),
        range(0, 2),
        [(HOUR_MS, 0), (24 * HOUR_MS - 1, 0), (24 * HOUR_MS, 0), (49 * HOUR_MS, 48 * HOUR_MS), (49 * HOUR_MS, 24 * HOUR_MS)],
    ):
        prior = PauseState(since_ms=T0, charged=charged, sends=sends, trials=0, ledger_at_since=500, epochs=epochs)
        decision = pause_verdict(
            prior, sent=sent, trial=trial, chargeable=chargeable,
            now_ms=T0 + wall_ms, ledger_now=500 + held_ms, limits=PauseLimits(recovery_epochs=allowed),
        )
        expected, exp_sends, exp_charged = _oracle(
            charged, sends, epochs, allowed, trial=trial, chargeable=chargeable, sent=sent, wall_ms=wall_ms - held_ms
        )
        assert decision.verdict is expected, (charged, sends, epochs, wall_ms, held_ms)
        assert decision.state.sends == exp_sends
        assert decision.state.charged == exp_charged
        assert decision.state.trials == prior.trials + (1 if sent and trial else 0)
        assert decision.verdict.is_fail == (expected in (Verdict.FAIL_WALL, Verdict.FAIL_ABSOLUTE))
        if decision.verdict.is_fail:
            assert decision.reason and decision.reason.strip(), "a failure always says why"


def test_a_first_pause_starts_the_clock_and_records_the_ledger() -> None:
    decision = pause_verdict(
        None, sent=True, trial=False, chargeable=True, now_ms=T0, ledger_now=777, limits=LIMITS
    )
    assert decision.verdict is Verdict.PAUSE
    assert decision.state == PauseState(since_ms=T0, charged=1, sends=1, trials=0, ledger_at_since=777)


def test_the_third_charged_send_asks_the_fleet_whether_the_key_is_the_problem() -> None:
    prior = PauseState(since_ms=T0, charged=2, sends=2)
    asked = pause_verdict(prior, sent=True, trial=False, chargeable=True, now_ms=T0 + 1000, ledger_now=0)
    assert asked.verdict is Verdict.CAPPED


@pytest.mark.parametrize(("distinct", "verdict"), [(0, Verdict.FAIL_CHARGED), (1, Verdict.FAIL_CHARGED), (2, Verdict.FAIL_CHARGED), (3, Verdict.REDRIVE), (9, Verdict.REDRIVE)])
def test_with_the_opt_in_epoch_the_fleet_hold_rule_fires_at_the_third_distinct_capped_job(distinct: int, verdict: Verdict) -> None:
    """Fewer than 3 distinct capped jobs: the document is the problem and the job FAILs (3 charged sends).
    The 3rd: the key is, and the job is parked and redriven, not failed, with a recovery epoch (fresh sends)."""
    prior = PauseState(since_ms=T0, charged=2, sends=2, trials=1)
    decision = pause_verdict(
        prior, sent=True, trial=False, chargeable=True, now_ms=T0 + 1000, ledger_now=0, capped_distinct=distinct,
        limits=OPT_IN,
    )
    assert decision.verdict is verdict
    if verdict is Verdict.FAIL_CHARGED:
        assert "Reindex failed" in (decision.reason or "")
        assert decision.state.charged == 3
    else:
        assert (decision.state.charged, decision.state.sends, decision.state.trials) == (0, 0, 0)
        assert decision.state.epochs == 1


def test_a_trial_is_never_charged_and_a_refusal_is_not_a_send() -> None:
    prior = PauseState(since_ms=T0, charged=2, sends=1)
    trial = pause_verdict(prior, sent=True, trial=True, chargeable=True, now_ms=T0 + 1, ledger_now=0)
    assert (trial.verdict, trial.state.charged, trial.state.sends, trial.state.trials) == (Verdict.PAUSE, 2, 2, 1)
    refusal = pause_verdict(prior, sent=False, trial=False, chargeable=True, now_ms=T0 + 1, ledger_now=0)
    assert (refusal.verdict, refusal.state.charged, refusal.state.sends) == (Verdict.PAUSE, 2, 1)


def test_by_default_the_third_send_ends_the_job_whoever_was_at_fault() -> None:
    """Strict rule: no park, no recovery epoch; the fleet hold cannot buy a charged job more sends either."""
    for charged, distinct in ((0, None), (1, None), (2, 9)):
        prior = PauseState(since_ms=T0, charged=charged, sends=2)
        decision = pause_verdict(
            prior, sent=True, trial=False, chargeable=False, now_ms=T0 + 1, ledger_now=0, capped_distinct=distinct
        )
        assert decision.verdict is Verdict.FAIL_ABSOLUTE and decision.verdict.is_fail
        assert "3 times" in (decision.reason or "") and "Reindex failed" in (decision.reason or "")
    held = pause_verdict(
        PauseState(since_ms=T0, charged=2, sends=2), sent=True, trial=False, chargeable=True, now_ms=T0 + 1,
        ledger_now=0, capped_distinct=9,
    )
    assert held.verdict is Verdict.FAIL_ABSOLUTE


def test_with_the_opt_in_epoch_the_third_uncharged_send_parks_and_a_second_exhaustion_fails() -> None:
    prior = PauseState(since_ms=T0, charged=0, sends=2)
    decision = pause_verdict(prior, sent=True, trial=False, chargeable=False, now_ms=T0 + 1, ledger_now=0, limits=OPT_IN)
    assert decision.verdict is Verdict.PARK and not decision.verdict.is_fail
    assert "Parked" in parked_reason(decision.state, OPT_IN)
    spent = pause_verdict(
        PauseState(since_ms=T0, charged=0, sends=2, epochs=1), sent=True, trial=False, chargeable=False,
        now_ms=T0 + 1, ledger_now=0, limits=OPT_IN,
    )
    assert spent.verdict is Verdict.FAIL_ABSOLUTE
    assert "3 times" in (spent.reason or "") and "Reindex failed" in (spent.reason or "")


def test_the_recovery_epoch_is_off_by_default_and_never_more_than_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert RECOVERY_EPOCHS == 0 and PauseLimits().recovery_epochs == 0 and PauseLimits.from_env().recovery_epochs == 0
    monkeypatch.setenv("STAGE_PAUSE_RECOVERY_EPOCHS", "1")
    assert PauseLimits.from_env().recovery_epochs == 1
    monkeypatch.setenv("STAGE_PAUSE_RECOVERY_EPOCHS", "5")
    assert PauseLimits.from_env().recovery_epochs == 1
    monkeypatch.setenv("STAGE_PAUSE_RECOVERY_EPOCHS", "junk")
    assert PauseLimits.from_env().recovery_epochs == 0
    assert PauseLimits().with_config({"pause": {"recoveryEpochs": 1}}).recovery_epochs == 1
    assert PauseLimits().with_config({"pause": {"recoveryEpochs": 9}}).recovery_epochs == 1
    assert PauseLimits().with_config({"pause": {"recoveryEpochs": "yes"}}).recovery_epochs == 0


def test_the_wall_is_net_of_the_hold_ledger() -> None:
    """A job that slept through a 48 h hold has the hold subtracted: it does not FAIL on wake."""
    prior = PauseState(since_ms=T0, charged=0, sends=1, ledger_at_since=1_000)
    now = T0 + 50 * HOUR_MS
    held = wall_seconds_used(prior, now, 1_000 + 48 * HOUR_MS)
    assert held == pytest.approx(2 * 3600)
    assert pause_verdict(prior, sent=False, trial=False, chargeable=False, now_ms=now, ledger_now=1_000 + 48 * HOUR_MS).verdict is Verdict.PAUSE
    assert pause_verdict(prior, sent=False, trial=False, chargeable=False, now_ms=now, ledger_now=1_000).verdict is Verdict.FAIL_WALL


def test_the_ledger_can_never_subtract_more_than_the_time_that_passed() -> None:
    prior = PauseState(since_ms=T0, ledger_at_since=0)
    assert wall_seconds_used(prior, T0 + 1000, 10**12) == 0
    assert wall_seconds_used(prior, T0 + 1000, -5) == 1.0


def test_a_budget_spent_is_judged_before_the_job_runs_again() -> None:
    assert budget_spent(PauseState(since_ms=T0, charged=3, sends=3), T0 + 5, 0) is Verdict.FAIL_CHARGED
    assert budget_spent(PauseState(since_ms=T0, charged=0, sends=3), T0 + 5, 0) is Verdict.FAIL_ABSOLUTE
    assert budget_spent(PauseState(since_ms=T0), T0 + 25 * HOUR_MS, 0) is Verdict.FAIL_WALL
    assert budget_spent(PauseState(since_ms=T0, charged=2, sends=2), T0 + 5, 0) is None
    parked = PauseState(since_ms=T0, charged=1, sends=3)
    assert is_parked(parked, OPT_IN) and counters_spent(parked, OPT_IN) is None
    assert not is_parked(parked) and counters_spent(parked) is Verdict.FAIL_ABSOLUTE, "a parked job is not spent: it waits for its key"
    assert not is_parked(PauseState(since_ms=T0, charged=3, sends=3), OPT_IN)


def test_a_wall_failure_names_what_the_job_waited_for() -> None:
    prior = PauseState(since_ms=T0)
    late = T0 + 25 * HOUR_MS
    store = pause_verdict(prior, sent=False, trial=False, chargeable=False, now_ms=late, ledger_now=0,
                          waited_for="vector or graph database")
    assert store.verdict is Verdict.FAIL_WALL
    assert store.reason.startswith("The vector or graph database was unavailable for 24 h")
    model = pause_verdict(prior, sent=False, trial=False, chargeable=False, now_ms=late, ledger_now=0, provider="openai")
    assert model.reason.startswith("The model provider (openai) was unavailable for 24 h")


def test_limits_come_from_the_environment_and_ignore_nonsense(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE_PAUSE_SENDS", "2")
    monkeypatch.setenv("STAGE_PAUSE_WALL_SECONDS", "3600")
    limits = PauseLimits.from_env()
    assert (limits.sends, limits.wall_seconds) == (2, 3600)
    monkeypatch.setenv("STAGE_PAUSE_SENDS", "many")
    monkeypatch.setenv("STAGE_PAUSE_WALL_SECONDS", "-1")
    limits = PauseLimits.from_env()
    assert (limits.sends, limits.wall_seconds) == (3, 86400)
    for above in ("4", "20", "1000000"):
        monkeypatch.setenv("STAGE_PAUSE_SENDS", above)
        assert PauseLimits.from_env().sends == SENDS == 3, "3 is the most any configuration may allow"


# ---- live configuration ------------------------------------------------------------------------------------


def test_the_live_configuration_overrides_the_defaults_and_ignores_nonsense() -> None:
    base = PauseLimits()
    live = base.with_config({"pause": {"sends": 2, "absoluteSends": 12, "wallSeconds": 7200}})
    assert (live.sends, live.wall_seconds) == (2, 7200), "absoluteSends is no longer read"
    assert base.with_config({"pause": {"sends": 20}}).sends == 3, "a live value above 3 is 3"
    assert PauseLimits().sends == 3
    odd = base.with_config({"pause": {"sends": "many", "absoluteSends": 0, "wallSeconds": True}})
    assert odd == base
    assert base.with_config(None) == base and base.with_config({"pause": 3}) == base


async def test_the_judge_reads_its_limits_live_and_survives_a_failing_read() -> None:
    from app.modules.pipeline.pause_judge import PauseJudge, spend_limits_source
    from app.modules.pipeline.pause_store import PauseStore

    calls = {"n": 0}

    class Config:
        cfg: object = {"pause": {"sends": 2}}

        async def get_config(self, key: str, **_: object) -> object:
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("store down")
            return self.cfg

    config = Config()
    judge = PauseJudge(PauseStore(), limits_source=spend_limits_source(config))
    assert (await judge.limits()).sends == 2
    config.cfg = {"pause": {"sends": 1}}
    assert (await judge.limits()).sends == 1
    assert (await judge.limits()).sends == 1, "a failing read keeps the last known limits"


def test_sends_are_requests_on_the_wire() -> None:
    """One PAUSED outcome that took three requests (SDK retries, a gateway 429 retry) is three sends."""
    prior = PauseState(since_ms=T0, sends=0)
    decision = pause_verdict(prior, sent=True, trial=False, chargeable=False, now_ms=T0 + 1, ledger_now=0, requests=2)
    assert decision.state.sends == 2
    assert pause_verdict(prior, sent=True, trial=False, chargeable=False, now_ms=T0 + 1, ledger_now=0).state.sends == 1
    assert pause_verdict(prior, sent=False, trial=False, chargeable=False, now_ms=T0 + 1, ledger_now=0, requests=3).state.sends == 0
    atcap = pause_verdict(PauseState(since_ms=T0, sends=2, epochs=1), sent=True, trial=False, chargeable=False, now_ms=T0 + 1, ledger_now=0, requests=2)
    assert atcap.verdict is Verdict.FAIL_ABSOLUTE and atcap.state.sends == 4


def test_every_failure_reason_is_non_empty_and_names_the_way_out() -> None:
    state = PauseState(since_ms=T0, charged=3, sends=3)
    for verdict in (Verdict.FAIL_CHARGED, Verdict.FAIL_ABSOLUTE, Verdict.FAIL_WALL):
        reason = fail_reason(verdict, state, LIMITS, None)
        assert reason.strip() and "Reindex failed" in reason
