"""The run row stays small however long a run goes on, so a save never reaches the job's progress limit."""
import json

from app.migrations.store_migrate.run import FAILURES, HISTORY, MAX_PROGRESS, Run


def test_the_run_row_stays_under_4_kib_after_1000_transitions() -> None:
    run = Run(1, {"version": 1, "scope": "install", "mode": "online", "state": "planned", "gen": 7,
                  "leader": {"host": "h" * 64, "pid": 12345, "since": 1.0}})
    for i in range(1000):
        run.note("transition", src="following", dst="verified_pre", at=float(i))
        run.note("failure", state="drained", error="FeedHeldBack", at=float(i))
    assert len(run.progress["history"]) == HISTORY
    assert len(run.progress["failures"]) == FAILURES
    assert run.progress["history"][-1]["at"] == 999.0
    assert len(json.dumps(run.progress)) <= 4096 < MAX_PROGRESS
