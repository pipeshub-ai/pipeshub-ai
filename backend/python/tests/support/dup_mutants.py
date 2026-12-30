"""Negative controls of the follower runtime (the design's mutants), runnable one by one.

    python -m tests.support.dup_mutants --list
    python -m tests.support.dup_mutants M31 M33          # apply, run the named tests, expect a failure, restore
    python -m tests.support.dup_mutants --all

Each mutant is a textual patch of one product file. The runner copies the file aside, applies the patch,
runs the tests that must catch it with pytest, and restores the file in a ``finally``. It exits non-zero
when a mutant survives (its tests still pass) or a patch no longer applies. Run it on a clean checkout: it
rewrites product files for the length of one pytest run.
"""

import argparse
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
P = "app/modules/pipeline"
CONF = "tests/unit/modules/pipeline/test_followers_conformance.py"
FOL = "tests/unit/modules/pipeline/test_followers.py"
WRK = "tests/unit/modules/pipeline/test_worker.py"
COST = "tests/unit/modules/pipeline/test_followers_cost.py"


@dataclass(frozen=True)
class Mutant:
    id: str
    what: str
    file: str
    edits: tuple[tuple[str, str], ...]
    tests: tuple[str, ...]


MUTANTS: tuple[Mutant, ...] = (
    Mutant("M6", "a STALE (superseded) state is settled as SKIPPED instead of redriven", f"{P}/followers.py",
           (("if status is ProgressStatus.SKIPPED and state.superseded:\n            return SettleResult.REDRIVE", "if False:\n            return SettleResult.REDRIVE"),),
           (f"{FOL}::test_superseded_is_decided_from_the_flag_never_the_reason_text",)),
    Mutant("M10", "the hook and the sweep cover classify only", f"{P}/followers.py",
           (('FOLLOWER_STAGES: tuple[str, ...] = ("classify", "entities")', 'FOLLOWER_STAGES: tuple[str, ...] = ("classify",)'),),
           (f"{CONF}::test_follower_stages_cover_classify_and_entities",)),
    Mutant("M11", "the hook runs after the bound-record early return", f"{P}/worker.py",
           (("            if terminal:\n                await self._publish_followers(job, attempt)\n            return True", "            return True"),),
           (f"{WRK}::test_the_hook_runs_when_no_bound_record_is_left", f"{WRK}::test_the_terminal_cas_writes_followers_due_and_one_follower_job_is_published")),
    Mutant("M13", "the settle clears the marker before writing the output", f"{P}/followers.py",
           (("        if not await self._write(job, copy_id, stage, state):\n            return await self._orphan(copy_id, rev)\n        return await self._finish(copy_id, rev, stage, self._outcome_fields(stage, ProgressStatus.COMPLETED, None))",
             "        done = await self._finish(copy_id, rev, stage, self._outcome_fields(stage, ProgressStatus.COMPLETED, None))\n        if not await self._write(job, copy_id, stage, state):\n            return await self._orphan(copy_id, rev)\n        return done"),),
           (f"{FOL}::test_the_write_comes_before_the_clear",)),
    Mutant("M16", "the settle re-resolves per copy", f"{P}/followers.py",
           (("        if stage == \"classify\":\n            snapshot = _read_key(output, RESOLUTION_SNAPSHOT_KEY)", "        if stage == \"classify\":\n            _ = await io.resolve_snapshot(job, copy_id, output)\n            snapshot = _read_key(output, RESOLUTION_SNAPSHOT_KEY)"),),
           (f"{FOL}::test_completed_output_is_written_then_marker_and_due_time_removed", COST)),
    Mutant("M17", "the redrive is bound to every owed copy", f"{P}/followers.py",
           (("        representative = await self._picker.pick(rows, job.rev)\n        if representative is None:\n            return\n        outcome = await self._redriver.redrive_for_followers(job.virtual_record_id, job.rev, job.stage, representative, org_id=job.org_id)",
             "        outcome = FollowerRedrive.REFUSED\n        for row in rows:\n            outcome = await self._redriver.redrive_for_followers(job.virtual_record_id, job.rev, job.stage, Representative(str(row['id']), 'c'), org_id=job.org_id)"),),
           (f"{CONF}::test_a_superseded_state_redrives_exactly_one_representative_from_the_follower",)),
    Mutant("M18", "the hook publishes nothing (it would settle inline)", f"{P}/followers.py",
           (('        job = FollowerJob(org_id=org_id, virtual_record_id=virtual_record_id, rev=rev, stage=stage, row=True, attempt=attempt)\n        try:', '        return\n        job = FollowerJob(org_id=org_id, virtual_record_id=virtual_record_id, rev=rev, stage=stage, row=True, attempt=attempt)\n        try:'),),
           (f"{WRK}::test_the_terminal_cas_writes_followers_due_and_one_follower_job_is_published",)),
    Mutant("M22", "no publish from on_message_abandoned", f"{P}/worker.py",
           (("            if failed:\n                await self._publish_followers(job, state.attempt)\n", ""),),
           (f"{WRK}::test_a_dead_lettered_job_publishes_a_follower_job",)),
    Mutant("M24", "superseded is read from the reason text", f"{P}/followers.py",
           (("if status is ProgressStatus.SKIPPED and state.superseded:", 'if status is ProgressStatus.SKIPPED and "superseded" in (state.reason or ""):'),),
           (f"{FOL}::test_superseded_is_decided_from_the_flag_never_the_reason_text",)),
    Mutant("M25", "the follower leaves a superseded revision to the sweep (no redrive)", f"{P}/followers.py",
           (("        if not rows:\n            return\n        if state is None and not await self._redriver", "        return\n        if state is None and not await self._redriver"),),
           (f"{CONF}::test_a_superseded_state_redrives_exactly_one_representative_from_the_follower",)),
    Mutant("M26", "no followersDue on the stage-state row", f"{P}/worker.py",
           (('return {"followers_due": True, "followers_after_key": None, "published_at_ms": None}', 'return {"followers_after_key": None, "published_at_ms": None}'),),
           (f"{WRK}::test_the_terminal_cas_writes_followers_due_and_one_follower_job_is_published",)),
    Mutant("M27", "the classification output is a nested envelope", f"{P}/stages/classify.py",
           (("    return json.dumps({**json.loads(metadata.model_dump_json()), RESOLUTION_SNAPSHOT_KEY: snapshot})", "    return json.dumps({'v': 2, 'metadata': json.loads(metadata.model_dump_json()), RESOLUTION_SNAPSHOT_KEY: snapshot})"),),
           (f"{FOL}::test_a_v2_output_parses_as_v1_with_the_current_semantic_metadata",)),
    Mutant("M28", "Coordinator.sweep does not republish followers", f"{P}/coordinator.py",
           (("        if self._followers is not None:\n            # A follower chain", "        if False:\n            # A follower chain"),),
           (f"{WRK}::test_the_coordinator_sweep_republishes_a_standing_followers_due_with_its_key", f"{CONF}::test_an_accepted_follower_message_that_is_lost_is_republished_from_followers_due")),
    Mutant("M29", "the follower is registered as a stage", f"{P}/runtime.py",
           (("    registry.register(EntitiesStage())\n", "    registry.register(EntitiesStage())\n    registry.register(type('FollowerStage', (EntitiesStage,), {'name': 'pipeline-followers'})())\n"),),
           (f"{CONF}::test_the_pipeline_runtime_registers_no_follower_stage",)),
    Mutant("M31", "followersDue is cleared at publish", f"{P}/followers.py",
           (("patch=StageStatePatch(published_at_ms=self._clock_ms()),", "patch=StageStatePatch(published_at_ms=self._clock_ms(), followers_due=False),"),),
           (f"{WRK}::test_publishing_does_not_clear_followers_due", f"{CONF}::test_an_accepted_follower_message_that_is_lost_is_republished_from_followers_due")),
    Mutant("M32", "the chain-end clear is not fenced on the attempt and key it read", f"{P}/followers.py",
           (("        _ = await self._states.followers_cas(\n            job.state_key, expected_attempt=state.attempt, expected_after_key=row_key, after_key=None, clear_due=True\n        )",
             "        _ = await self._states.cas(\n            job.state_key, expected=state.status, new=state.status,\n            patch=StageStatePatch(followers_due=False, followers_after_key=None),\n        )"),),
           (f"{CONF}::test_a_second_terminal_attempt_during_a_chain_keeps_its_flag",)),
    Mutant("M33", "the follower acks past a copy without writing its due time", f"{P}/followers.py",
           (("            _ = await self._graph.set_owed_due_time(copy_id, rev, stage, self._clock_ms() + DUPLICATE_RECONCILE_GRACE_MS)", "            pass"),),
           (f"{CONF}::test_a_settle_that_raises_once_leaves_a_due_time_and_the_others_settle", f"{CONF}::test_a_poison_copy_never_blocks_the_others")),
    Mutant("M34", "a republished follower restarts from the empty key", f"{P}/followers.py",
           (('            after = max(after, row_key or "")', "            after = after"),),
           (f"{COST}::test_a_republished_follower_resumes_without_rereading_settled_pages",)),
    Mutant("M36", "a continuation reads the attempt afresh instead of carrying it", f"{P}/followers.py",
           (("state.attempt != job.attempt:", "False:"),),
           (f"{CONF}::test_a_continuation_of_an_old_attempt_is_a_no_op",)),
    Mutant("M38", "a follower that cannot settle a copy fails its delivery (the r4 rule)", f"{P}/followers.py",
           (("            self.counters[\"settle_failed\"] += 1", "            raise"),),
           (f"{CONF}::test_a_poison_copy_never_blocks_the_others",)),
    Mutant("M40", "a due-time removal is not fenced on the value the settle read", f"{P}/followers.py",
           (("keep_marker=keep_marker,\n            expected_due_ms=expected_due_ms, fence_due=fence_due", "keep_marker=keep_marker"),),
           (f"{CONF}::test_a_due_time_a_follower_wrote_survives_a_settle_that_read_the_state_earlier",)),
    Mutant("M41", "a null read of the due time means unfenced (the removal only fences when a due time was read)", f"{P}/followers.py",
           (("keep_marker=True, fence_due=True, expected_due_ms=_due_of(row, stage)", "keep_marker=True, fence_due=_due_of(row, stage) is not None, expected_due_ms=_due_of(row, stage)"),
            ("copy_id, rev, stage, due, fence_due=True, expected_due_ms=_due_of(row, stage)", "copy_id, rev, stage, due, fence_due=_due_of(row, stage) is not None, expected_due_ms=_due_of(row, stage)")),
           (f"{CONF}::test_a_due_time_written_after_a_read_that_found_none_survives",)),
)


def run(mutant: Mutant) -> bool:
    """True when the mutant is killed (some named test failed)."""
    path = ROOT / mutant.file
    original = path.read_text()
    patched = original
    for old, new in mutant.edits:
        if old not in patched:
            print(f"{mutant.id}: PATCH DOES NOT APPLY to {mutant.file}")
            return False
        patched = patched.replace(old, new, 1)
    command = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *mutant.tests]
    # The selected tests must pass on the unmodified source: a stale node id, or a test that was already failing, is not a kill.
    baseline = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
    if baseline.returncode != 0:
        print(f"{mutant.id}: INVALID, the named tests do not pass on the unmodified source (pytest exit {baseline.returncode})")
        print((baseline.stdout + baseline.stderr)[-2000:])
        return False
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(path, Path(tmp) / "backup")
        try:
            path.write_text(patched)
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        finally:
            shutil.copy(Path(tmp) / "backup", path)
    # Exit 1 is "tests failed". 2 (interrupted or a usage or collection error), 3 (internal error), 4 (usage) and 5 (nothing collected) ran no assertion.
    if result.returncode not in (0, 1):
        print(f"{mutant.id}: INVALID, pytest did not run the tests (exit {result.returncode})")
        print((result.stdout + result.stderr)[-2000:])
        return False
    killed = result.returncode == 1
    print(f"{mutant.id}: {'killed' if killed else 'SURVIVED'}  ({mutant.what})")
    return killed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()
    # A terminated run must still restore the product file it patched.
    signal.signal(signal.SIGTERM, lambda *_a: sys.exit(143))
    if args.list:
        for m in MUTANTS:
            print(f"{m.id}\t{m.what}\t{', '.join(m.tests)}")
        return 0
    chosen = [m for m in MUTANTS if args.all or m.id in args.ids]
    results = [run(m) for m in chosen]
    return 0 if chosen and all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
