"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

rollout_gap.py is what kind_smoke.sh uses to judge a rolling update. These tests run its sampler against a fake
kubectl and its judge against recorded series, so a sampler that miscounts, polls too slowly, or reads the wrong
container fails here, not only in a kind cluster.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import rollout_gap
import yaml
from test_node_logging import CHART

HERE = Path(__file__).resolve().parent
TOOL = str(HERE / "rollout_gap.py")


def pod(uid: str, ready: bool = True, terminating: bool = False, app: int = 0, dind: int = 0) -> dict:
    meta = {"uid": uid, "name": uid}
    if terminating:
        meta["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    return {
        "metadata": meta,
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            # kubelet orders by name: dind comes first, which is what a [0] read would pick up.
            "containerStatuses": [
                {"name": "dind", "restartCount": dind},
                {"name": "pipeshub-ai", "restartCount": app},
            ],
        },
    }


def row(t: int, ready: int, restarts: dict | None = None, terminating: int = 0) -> dict:
    return {"t": t, "ready": ready, "terminating": terminating, "restarts": restarts or {"a": 0, "b": 0}}


def series(*readies: int) -> list:
    return [row(i * 2, r) for i, r in enumerate(readies)]


class Judge(unittest.TestCase):
    def test_a_rollout_that_keeps_a_pod_ready_passes(self) -> None:
        self.assertEqual(rollout_gap.judge(series(2, 2, 1, 1, 1, 2, 2, 2, 2, 2), 3)[0], 0)

    def test_a_pass_reports_the_sampled_guarantee_and_its_widest_gap(self) -> None:
        rows = [row(t, 2) for t in (0, 2, 4, 9, 11, 13, 15, 17, 19, 21)]
        code, message = rollout_gap.judge(rows, 3)
        self.assertEqual(code, 0, message)
        self.assertIn("at every poll, widest poll gap 5 s", message)

    def test_no_poll_at_all_is_not_observed_even_with_min_samples_zero(self) -> None:
        code, message = rollout_gap.judge([], 0)
        self.assertEqual(code, 2, message)

    def test_polls_too_far_apart_are_not_observed(self) -> None:
        rows = [row(t, 2) for t in range(0, 500, 50)]   # each poll Ready, 50 s apart: an outage could fit between two
        code, message = rollout_gap.judge(rows, 3)
        self.assertEqual(code, 2, message)
        self.assertIn("50 s apart", message)
        self.assertEqual(rollout_gap.judge([row(t, 2) for t in range(0, 40, 4)], 3)[0], 0)

    def test_a_single_poll_with_a_non_finite_or_boolean_time_is_malformed(self) -> None:
        for t in (float("nan"), float("inf"), True):
            with self.subTest(t=t):
                code, message = rollout_gap.judge([{"t": t, "ready": 1, "terminating": 0, "restarts": {}}], 1)
                self.assertEqual(code, 2, message)

    def test_an_integer_time_too_large_for_a_float_is_malformed_not_a_crash(self) -> None:
        rows = [row(t, 2) for t in range(0, 20, 2)]
        rows[5]["t"] = 10 ** 400   # valid JSON; float(t) overflows
        code, message = rollout_gap.judge(rows, 3)
        self.assertEqual(code, 2, message)
        self.assertEqual(rollout_gap.judge([row(1_766_000_000 + t, 2) for t in range(0, 20, 2)], 3)[0], 0)

    def test_a_backward_or_nan_poll_gap_is_not_observed(self) -> None:
        rows = [row(t, 2) for t in range(0, 20, 2)]
        rows[5]["t"] = -40   # the wall clock stepped back between two polls: the real interval is unknown
        code, message = rollout_gap.judge(rows, 3)
        self.assertEqual(code, 2, message)
        self.assertIn("backward", message)
        rows = [row(t, 2) for t in range(0, 20, 2)]
        rows[5]["t"] = float("nan")
        self.assertEqual(rollout_gap.judge(rows, 3)[0], 2)

    def test_no_ready_pod_in_a_poll_is_a_gap(self) -> None:
        code, message = rollout_gap.judge(series(2, 1, 0, 0, 1, 2), 3)
        self.assertEqual(code, 1)
        self.assertIn("2 with none", message)

    def test_a_run_that_never_saw_a_ready_pod_is_not_observed_not_passed(self) -> None:
        for n in (3, 10, 100):
            with self.subTest(n=n):
                self.assertEqual(rollout_gap.judge(series(*([0] * n)), 3)[0], 2)

    def test_rows_missing_fields_or_with_wrong_types_are_malformed_not_a_crash(self) -> None:
        bad_rows = [
            {"t": 1, "ready": 1},
            {"t": 1, "ready": 1, "terminating": 0},
            {"t": 1, "ready": 1, "terminating": 0, "restarts": []},
            {"t": 1, "ready": 1, "terminating": 0, "restarts": {"a": "3"}},
            {"t": 1, "ready": "2", "terminating": 0, "restarts": {}},
            {"t": 1, "ready": -1, "terminating": 0, "restarts": {}},
            {"t": "x", "ready": 1, "terminating": 0, "restarts": {}},
            {"t": 1, "ready": True, "terminating": 0, "restarts": {}},
        ]
        for bad in bad_rows:
            with self.subTest(row=bad):
                self.assertEqual(rollout_gap.judge([bad] * 10)[0], 2)

    def test_the_cli_exits_2_not_1_for_rows_without_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text('{"t": 1, "ready": 1}\n' * 10)
            done = subprocess.run([sys.executable, TOOL, "check", str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("Traceback", done.stderr)

    def test_the_default_floor_is_ten_polls(self) -> None:
        self.assertEqual(rollout_gap.DEFAULT_MIN_SAMPLES, 10)
        self.assertEqual(rollout_gap.judge(series(*([2] * 9)))[0], 2)
        self.assertEqual(rollout_gap.judge(series(*([2] * 10)))[0], 0)

    def test_a_settle_cap_row_is_reported_and_not_judged_as_a_poll(self) -> None:
        rows = series(*([2] * 10)) + [{"t": 99, "settle_cap": True}]
        code, message = rollout_gap.judge(rows)
        self.assertEqual(code, 0)
        self.assertIn("settle cap", message)

    def test_too_few_polls_error_and_malformed_input_are_not_a_pass_and_not_a_gap(self) -> None:
        self.assertEqual(rollout_gap.judge(series(2, 2), 3)[0], 2)
        self.assertEqual(rollout_gap.judge(series(2, 2, 2) + [{"t": 9, "err": "boom"}], 3)[0], 2)
        self.assertEqual(rollout_gap.judge(series(2, 2, 2) + [{"t": 9}], 3)[0], 2)
        self.assertEqual(rollout_gap.judge(series(2, 2, 2) + ["x"], 3)[0], 2)

    def test_a_restart_of_an_old_pod_that_is_gone_by_the_end_fails(self) -> None:
        rows = [row(0, 2), row(2, 2), row(4, 1, {"a": 1, "b": 0}), row(6, 1, {"b": 0, "c": 0}), row(8, 2, {"b": 0, "c": 0})]
        code, message = rollout_gap.judge(rows, 3)
        self.assertEqual(code, 1)
        self.assertIn("restarted", message)

    def test_a_pod_the_upgrade_created_that_restarts_fails_and_a_clean_one_does_not(self) -> None:
        clean = [row(0, 2), row(2, 2, {"a": 0, "b": 0, "c": 0}), row(4, 2, {"a": 0, "b": 0, "c": 0})]
        self.assertEqual(rollout_gap.judge(clean, 3)[0], 0)
        bad = clean + [row(6, 2, {"a": 0, "b": 0, "c": 1})]
        self.assertEqual(rollout_gap.judge(bad, 3)[0], 1)

    def test_restarts_the_first_poll_already_had_are_not_counted(self) -> None:
        rows = [row(i, 2, {"a": 3, "b": 1}) for i in range(5)]
        self.assertEqual(rollout_gap.judge(rows, 3)[0], 0)

    def test_check_exit_codes_through_the_cli(self) -> None:
        def run(text: str) -> int:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "s.jsonl"
                path.write_text(text)
                return subprocess.run([sys.executable, TOOL, "check", str(path), "--min-samples", "3"],
                                      capture_output=True).returncode
        good = "".join(json.dumps(r) + "\n" for r in series(2, 2, 1, 2))
        gap = "".join(json.dumps(r) + "\n" for r in series(2, 0, 2, 2))
        self.assertEqual(run(good), 0)
        self.assertEqual(run(gap), 1)
        self.assertEqual(run("1 2\n2\n3 1\n"), 2)  # malformed is not a finding
        self.assertEqual(run(""), 2)


FAKE_KUBECTL = """#!/usr/bin/env python3
import os, sys
d = os.environ["FAKE_DIR"]
open(os.path.join(d, "args"), "a").write(" ".join(sys.argv[1:]) + "\\n")
# One poll is a namespace-wide read (OOMs) then a selector read: both answer the same poll's pods, so a namespace read
# belongs to the poll whose selector read comes next.
selector_reads = sum(1 for line in open(os.path.join(d, "args")).read().splitlines() if " -l " in f" {line} ")
n = selector_reads if " -l " in " " + " ".join(sys.argv[1:]) + " " else selector_reads + 1
if os.environ.get("STOP_DURING_READ") and not os.path.exists(os.environ["STOP_DURING_READ"]):
    open(os.environ["STOP_DURING_READ"], "w").close()  # the rollout finishes while this poll is still reading
if os.path.exists(os.path.join(d, "fail")):
    sys.stderr.write("the server is unavailable"); sys.exit(1)
names = sorted(f for f in os.listdir(d) if f.startswith("pods."))
name = names[min(n - 1, len(names) - 1)]
# A namespace-wide read (no -l) answers all.<i> when the test wrote one, else the same pods as the selector.
if " -l " not in " " + " ".join(sys.argv[1:]) + " " and os.path.exists(os.path.join(d, "all" + name[4:])):
    name = "all" + name[4:]
print(open(os.path.join(d, name)).read())
"""


class Sampler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        kubectl = self.dir / "kubectl"
        kubectl.write_text(FAKE_KUBECTL)
        kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
        self.addCleanup(self.tmp.cleanup)

    def pods(self, index: int, *pods: dict) -> None:
        (self.dir / f"pods.{index}").write_text(json.dumps({"items": list(pods)}))

    def sample(self, *extra: str) -> list:
        out, stop = self.dir / "out.jsonl", self.dir / "stop"
        stop.write_text("")
        env = {**os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}", "FAKE_DIR": str(self.dir)}
        subprocess.run([sys.executable, TOOL, "sample", "ns", "app=x,rel=y", str(out), str(stop),
                        "--interval", "0.01", *extra], env=env, check=True, timeout=60)
        return [json.loads(line) for line in out.read_text().splitlines()]

    def test_counts_ready_pods_excluding_terminating_and_reads_the_app_container(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True), pod("c", ready=False), pod("d", app=2, dind=7))
        first = self.sample("--settle", "0")[0]
        self.assertEqual((first["ready"], first["terminating"]), (2, 1))
        self.assertEqual(first["restarts"], {"a": 0, "b": 0, "c": 0, "d": 2})  # d's dind restarts (7) are not the app's

    def test_a_pod_without_the_app_container_is_an_error_not_an_empty_restart_map(self) -> None:
        odd = pod("a")
        odd["status"]["containerStatuses"] = [{"name": "dind", "restartCount": 0}]
        self.pods(0, odd)
        row = self.sample("--settle", "0")[0]
        self.assertIn("pipeshub-ai", row["err"])

    def test_a_pod_still_starting_with_no_container_statuses_yet_is_not_an_error(self) -> None:
        young = pod("a", ready=False)
        young["status"]["containerStatuses"] = []
        self.pods(0, pod("b"), young)
        self.assertNotIn("err", self.sample("--settle", "0")[0])

    def test_a_pod_recreated_under_the_same_name_that_then_restarts_is_caught(self) -> None:
        old = pod("old-uid", app=3)
        old["metadata"]["name"] = "app-0"
        new = pod("new-uid", app=1)
        new["metadata"]["name"] = "app-0"
        peer = pod("peer")
        self.pods(0, old, peer)
        self.pods(1, old, peer)
        self.pods(2, new, peer)
        env = {"PATH": os.environ["PATH"], "FAKE_DIR": os.environ.get("FAKE_DIR")}
        os.environ["PATH"], os.environ["FAKE_DIR"] = f"{self.dir}:{os.environ['PATH']}", str(self.dir)
        try:
            rows = [rollout_gap.observe("ns", "x") for _ in range(3)]
        finally:
            os.environ["PATH"] = env["PATH"]
            if env["FAKE_DIR"] is None:
                del os.environ["FAKE_DIR"]
            else:
                os.environ["FAKE_DIR"] = env["FAKE_DIR"]
        self.assertEqual([r["restarts"]["old-uid"] if "old-uid" in r["restarts"] else r["restarts"]["new-uid"] for r in rows], [3, 3, 1])
        code, message = rollout_gap.judge(rows + rows[-1:] * 10)
        self.assertEqual(code, 1, message)

    def test_error_polls_stop_the_sampler_early_and_the_run_is_not_observed(self) -> None:
        (self.dir / "fail").write_text("")
        self.pods(0, pod("a"))
        start = __import__("time").time()
        rows = self.sample("--settle", "300")
        self.assertLess(__import__("time").time() - start, 30)
        self.assertEqual(len(rows), rollout_gap.ERROR_POLLS_TO_STOP)
        self.assertFalse(any("settle_cap" in r for r in rows))
        self.assertEqual(rollout_gap.judge(rows, 1)[0], 2)

    def test_a_stuck_terminating_pod_writes_the_settle_cap_row(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True))
        rows = self.sample("--settle", "0.05")
        self.assertTrue(rows[-1].get("settle_cap"))

    def test_an_oom_of_a_pod_outside_the_selector_is_recorded(self) -> None:
        # A store pod OOMKilled mid-rollout: the selector reads the app pods, the namespace-wide read sees the store pod.
        store = {"metadata": {"uid": "s", "name": "qdrant-0", "labels": {"app": "qdrant"}}, "status": {"containerStatuses": [
            {"name": "qdrant", "restartCount": 1, "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": INSIDE}}}]}}
        self.pods(0, pod("a"))
        (self.dir / "all.0").write_text(json.dumps({"items": [pod("a"), store]}))
        self.assertEqual(list(self.sample("--settle", "0")[0]["ooms"]), ["s/qdrant"])
        calls = (self.dir / "args").read_text().splitlines()
        self.assertTrue(any(" -l " not in f" {c} " and c.startswith("get pods") for c in calls), calls)

    def test_an_init_container_oom_is_recorded_too(self) -> None:
        victim = pod("a")
        victim["status"]["initContainerStatuses"] = [{"name": "model-cache", "restartCount": 1,
                                                      "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": INSIDE}}}]
        self.pods(0, victim, pod("b"))
        self.assertEqual(list(self.sample("--settle", "0")[0]["ooms"]), ["a/model-cache"])

    def test_oom_terminations_of_every_container_are_recorded_by_pod_and_container(self) -> None:
        # An app pod's DinD container, which the app-only restart count never looks at.
        victim = pod("a", dind=2)
        victim["status"]["containerStatuses"][0]["lastState"] = {"terminated": {"reason": "OOMKilled", "finishedAt": INSIDE}}
        self.pods(0, victim, pod("b"))
        ooms = self.sample("--settle", "0")[0]["ooms"]
        self.assertEqual(list(ooms), ["a/dind"])
        self.assertEqual(ooms["a/dind"]["finishedAt"], INSIDE)
        self.assertEqual(ooms["a/dind"]["restartCount"], 2)

    def test_selector_and_namespace_are_passed_to_kubectl(self) -> None:
        self.pods(0, pod("a"))
        self.sample()
        args = next(line for line in (self.dir / "args").read_text().splitlines() if " -l " in f" {line} ")
        self.assertIn("-n ns", args)
        self.assertIn("-l app=x,rel=y", args)

    def test_a_kubectl_failure_or_an_empty_selector_is_an_error_row_not_zero(self) -> None:
        (self.dir / "fail").write_text("")
        self.pods(0, pod("a"))
        self.assertIn("err", self.sample("--settle", "0")[0])
        (self.dir / "fail").unlink()
        (self.dir / "args").unlink()
        self.pods(0)
        rows = [r for r in self.sample("--settle", "0") if "settle_cap" not in r]
        self.assertEqual(len(rows), 1)  # only this run's rows: the earlier run's file was replaced
        self.assertIn("err", rows[0])
        self.assertIn("no pods", rows[0]["err"])

    def test_keeps_sampling_until_no_pod_is_terminating(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True))
        self.pods(1, pod("a"), pod("b", terminating=True))
        self.pods(2, pod("a"), pod("c"))
        rows = self.sample()
        self.assertEqual([r["terminating"] for r in rows], [1, 1, 0])

    def test_a_poll_that_began_before_the_rollout_ended_does_not_end_sampling(self) -> None:
        """Its answer can predate the end of the rollout by as long as its reads took, so one more poll is taken."""
        self.pods(0, pod("a"), pod("b"))
        out, stop = self.dir / "out.jsonl", self.dir / "stop"
        env = {**os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}", "FAKE_DIR": str(self.dir),
               "STOP_DURING_READ": str(stop)}
        subprocess.run([sys.executable, TOOL, "sample", "ns", "app=x,rel=y", str(out), str(stop), "--interval", "0.01"],
                       env=env, check=True, timeout=60)
        self.assertEqual(len(out.read_text().splitlines()), 2)

    def test_the_smoke_passes_a_gap_that_fits_a_slow_poll(self) -> None:
        """Between two app observations come the interval, the next poll's namespace read and its selector read: a healthy
        poll that answers inside both timeouts never exceeds the bound, and the smoke passes the same bound."""
        self.assertEqual(rollout_gap.DEFAULT_MAX_GAP,
                         rollout_gap.DEFAULT_INTERVAL + rollout_gap.NAMESPACE_TIMEOUT_S + rollout_gap.SELECTOR_TIMEOUT_S)
        smoke = (HERE / "kind_smoke.sh").read_text()
        self.assertIn('--max-gap "$max_gap"', smoke)
        self.assertIn(f"print({rollout_gap.NAMESPACE_TIMEOUT_S + rollout_gap.SELECTOR_TIMEOUT_S} + float(sys.argv[1]))", smoke)

    def test_a_poll_is_stamped_when_the_app_pods_were_read_and_the_namespace_read_is_bounded(self) -> None:
        """t is when the selector read answered (what the row says about the app), not when the poll began."""
        self.pods(0, pod("a"), pod("b"))
        args = self.dir / "args"
        import time as _time
        before = _time.time()
        rows = self.sample()
        self.assertGreaterEqual(rows[0]["t"], int(before))
        self.assertLess(rollout_gap.NAMESPACE_TIMEOUT_S, 60)
        text = (HERE / "rollout_gap.py").read_text()
        observe = text.split("def observe(", 1)[1].split("\ndef ", 1)[0]
        self.assertLess(observe.index('"-l", selector'), observe.index("now = "), "t must be taken after the selector read")
        self.assertIn("timeout=NAMESPACE_TIMEOUT_S", observe)
        self.assertTrue(args.exists())

    def test_a_stuck_terminating_pod_cannot_hang_the_run(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True))
        rows = self.sample("--settle", "0.1")
        self.assertTrue(rows)

    def test_default_interval_is_short_enough_to_see_a_window(self) -> None:
        self.assertLessEqual(rollout_gap.DEFAULT_INTERVAL, 5)
        self.assertIn('ROLLOUT_POLL_INTERVAL:-2}', (HERE / "kind_smoke.sh").read_text())


START = "2026-01-01T12:00:00Z"
BEFORE, INSIDE = "2026-01-01T11:00:00Z", "2026-01-01T12:00:30Z"


def oom_pod(uid: str, finished: str, restarts: int = 1, container: str = "qdrant") -> dict:
    return {"metadata": {"uid": uid, "name": uid}, "status": {"containerStatuses": [{
        "name": container, "restartCount": restarts,
        "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": finished}}}]}}


def eviction(stamp: str) -> dict:
    return {"reason": "Evicted", "lastTimestamp": stamp, "involvedObject": {"name": "p"}}


class Window(unittest.TestCase):
    """Eviction and OOM checks look at the rollout window only: history from the install is not a finding."""

    state = {"start": START, "pods": {"store": {"qdrant": 1}, "app": {"pipeshub-ai": 0}}}

    def test_an_install_time_oom_that_recovered_passes(self) -> None:
        self.assertEqual(rollout_gap.window_findings(self.state, [], [oom_pod("store", BEFORE)]), [])

    def test_an_oom_inside_the_window_fails_for_any_pod_store_pods_included(self) -> None:
        found = rollout_gap.window_findings(self.state, [], [oom_pod("store", INSIDE, restarts=2)])
        self.assertEqual(len(found), 1)
        self.assertIn("qdrant", found[0])

    def test_an_init_container_oom_inside_the_window_fails(self) -> None:
        p = {"metadata": {"uid": "app", "name": "app"}, "status": {"containerStatuses": [], "initContainerStatuses": [{
            "name": "model-cache", "restartCount": 1, "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": INSIDE}}}]}}
        found = rollout_gap.window_findings(self.state, [], [p])
        self.assertEqual(len(found), 1)
        self.assertIn("model-cache", found[0])

    def test_a_restart_count_that_grew_after_an_oom_fails_even_if_the_stamp_is_old(self) -> None:
        self.assertEqual(len(rollout_gap.window_findings(self.state, [], [oom_pod("store", BEFORE, restarts=2)])), 1)

    def test_a_pod_new_in_the_window_that_is_oomkilled_fails(self) -> None:
        self.assertEqual(len(rollout_gap.window_findings(self.state, [], [oom_pod("fresh", BEFORE, restarts=0)])), 1)

    def test_a_termination_without_a_time_is_not_waved_through(self) -> None:
        pod = oom_pod("store", BEFORE)
        del pod["status"]["containerStatuses"][0]["lastState"]["terminated"]["finishedAt"]
        self.assertEqual(len(rollout_gap.window_findings(self.state, [], [pod])), 1)

    def test_an_eviction_before_the_window_passes_and_inside_it_fails(self) -> None:
        self.assertEqual(rollout_gap.window_findings(self.state, [eviction(BEFORE)], []), [])
        self.assertEqual(len(rollout_gap.window_findings(self.state, [eviction(INSIDE)], [])), 1)

    def test_other_events_and_other_terminations_are_ignored(self) -> None:
        pod = oom_pod("store", INSIDE)
        pod["status"]["containerStatuses"][0]["lastState"]["terminated"]["reason"] = "Completed"
        self.assertEqual(rollout_gap.window_findings(self.state, [{"reason": "Killing", "lastTimestamp": INSIDE}], [pod]), [])


class WindowCli(unittest.TestCase):
    """snapshot and window-check against a fake kubectl: the exit codes the smoke acts on."""

    def run_tool(self, d: Path, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "FAKE_DIR": str(d)}
        return subprocess.run([sys.executable, TOOL, *args], env=env, capture_output=True, text=True, timeout=60)

    def setup_dir(self, tmp: str, events: list, pods: list) -> Path:
        d = Path(tmp)
        (d / "kubectl").write_text(
            "#!/usr/bin/env bash\n"
            'if [[ -e "$FAKE_DIR/fail" ]]; then echo down >&2; exit 1; fi\n'
            'case "$*" in *"get events"*) cat "$FAKE_DIR/events.json";; *) cat "$FAKE_DIR/pods.json";; esac\n')
        (d / "kubectl").chmod(0o755)
        (d / "events.json").write_text(json.dumps({"items": events}))
        (d / "pods.json").write_text(json.dumps({"items": pods}))
        return d

    def test_snapshot_then_window_check_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_oom = oom_pod("store", BEFORE)
            d = self.setup_dir(tmp, [eviction(BEFORE)], [old_oom, pod("app")])
            snap = d / "snap.json"
            self.assertEqual(self.run_tool(d, "snapshot", "ns", str(snap)).returncode, 0)
            state = json.loads(snap.read_text())
            self.assertEqual(state["pods"]["store"], {"qdrant": 1})
            self.assertEqual(self.run_tool(d, "window-check", "ns", str(snap)).returncode, 0)  # history only
            # An OOM now, after the snapshot: the pod's restart count grew and the termination is recent.
            now = "2999-01-01T00:00:00Z"
            (d / "pods.json").write_text(json.dumps({"items": [oom_pod("store", now, restarts=2), pod("app")]}))
            done = self.run_tool(d, "window-check", "ns", str(snap))
            self.assertEqual(done.returncode, 1)
            self.assertIn("OOMKilled", done.stderr)
            (d / "pods.json").write_text(json.dumps({"items": [pod("app")]}))
            (d / "events.json").write_text(json.dumps({"items": [eviction(now)]}))
            self.assertEqual(self.run_tool(d, "window-check", "ns", str(snap)).returncode, 1)

    def test_an_oom_seen_by_the_sampler_counts_after_the_pod_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self.setup_dir(tmp, [], [pod("app")])
            snap, samples = d / "snap.json", d / "samples.jsonl"
            self.assertEqual(self.run_tool(d, "snapshot", "ns", str(snap)).returncode, 0)
            start_state = json.loads(snap.read_text())
            gone = {"pod": "dind-pod", "container": "dind", "uid": "gone", "restartCount": 1, "finishedAt": "2999-01-01T00:00:00Z"}
            samples.write_text(json.dumps({"t": 1, "ready": 1, "terminating": 0, "restarts": {}, "ooms": {"gone/dind": gone}}) + "\n")
            # The pod is no longer listed: only the sampler's record can fail the step.
            done = self.run_tool(d, "window-check", "ns", str(snap), str(samples))
            self.assertEqual(done.returncode, 1, start_state)
            self.assertIn("dind", done.stderr)
            self.assertEqual(self.run_tool(d, "window-check", "ns", str(snap)).returncode, 0)  # the final list alone is blind to it
            # An OOM that was already history before the window is still not a finding.
            old = {**gone, "finishedAt": BEFORE}
            samples.write_text(json.dumps({"t": 1, "ready": 1, "terminating": 0, "restarts": {}, "ooms": {"gone/dind": old}}) + "\n")
            (d / "pods.json").write_text(json.dumps({"items": [pod("app"), {"metadata": {"uid": "gone", "name": "dind-pod"}, "status": {}}]}))
            state = json.loads(snap.read_text())
            state["pods"]["gone"] = {"dind": 1}
            snap.write_text(json.dumps(state))
            self.assertEqual(self.run_tool(d, "window-check", "ns", str(snap), str(samples)).returncode, 0)

    def test_a_kubectl_failure_is_not_observed_not_a_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self.setup_dir(tmp, [], [pod("app")])
            snap = d / "snap.json"
            self.assertEqual(self.run_tool(d, "snapshot", "ns", str(snap)).returncode, 0)
            (d / "fail").write_text("")
            self.assertEqual(self.run_tool(d, "window-check", "ns", str(snap)).returncode, 2)
            self.assertEqual(self.run_tool(d, "snapshot", "ns", str(d / "other.json")).returncode, 2)


class SmokeStep(unittest.TestCase):
    """What the shell does with the tool: the parts a unit test of the tool cannot reach."""

    script = (HERE / "kind_smoke.sh").read_text()
    step = script.split("rollout_keeps_ready() {", 1)[1].split("\n}\n", 1)[0]

    def test_the_background_workers_are_reaped_on_any_exit_before_work_is_removed(self) -> None:
        # An interrupted upgrade skips the step's own stop: the EXIT trap must stop the sampler and the monitor, or they outlive
        # the cluster (their stop file is under WORK, which the trap removes).
        cleanup = self.script.split("cleanup() {", 1)[1].split("\n}", 1)[0]
        self.assertIn('kill "$pid"', cleanup)
        self.assertLess(cleanup.index('kill "$pid"'), cleanup.index('rm -rf "$WORK"'))
        step = self.script.split("rollout_keeps_ready() {", 1)[1]
        self.assertIn('BG_PIDS+=("$sampler")', step)
        self.assertIn('BG_PIDS+=("$monitor")', step)

    def test_the_step_runs_on_two_nodes_with_scaled_down_requests(self) -> None:
        self.assertIn('"$KIND_NODES" -lt 2 ]]; then KIND_NODES=2', self.script)
        scale = self.script.split("ROLLOUT_SCALE_ARGS=(", 1)[1].split("\n)", 1)[0]
        for part in ("replicaCount=2", "persistence.enabled=false", "requests.cpu=200m",
                     "resources.requests.memory=512Mi", "resources.limits.memory=3Gi"):
            self.assertIn(part, scale)
        # The chart decides the app's rollout strategy (surge-first); the smoke does not override it.
        self.assertNotIn("--set rollingUpdate.", scale)

    def test_the_free_disk_step_runs_only_on_the_rollout_leg_and_before_kind(self) -> None:
        workflow = yaml.safe_load((HERE.parents[2] / ".github/workflows/helm-chart.yml").read_text())
        steps = workflow["jobs"]["install"]["steps"] if "install" in workflow["jobs"] else next(
            j for j in workflow["jobs"].values() if any("kind_smoke" in str(s.get("run", "")) for s in j["steps"]))["steps"]
        names = [s.get("name") for s in steps]
        free = steps[names.index("Free runner disk")]
        self.assertEqual(free["if"], "matrix.variant == 'arangodb-redis'")
        self.assertIn("/usr/share/dotnet", free["run"])
        self.assertLess(names.index("Free runner disk"), names.index("Install kind"))
        smoke = next(s for s in steps if "kind_smoke.sh" in str(s.get("run", "")))
        self.assertEqual(smoke["env"]["SMOKE_ROLLOUT"], "${{ matrix.variant == 'arangodb-redis' && '1' || '' }}")

    def test_the_workflow_asks_one_variant_for_it(self) -> None:
        workflow = (HERE.parents[2] / ".github/workflows/helm-chart.yml").read_text()
        self.assertIn("SMOKE_ROLLOUT: ${{ matrix.variant == 'arangodb-redis' && '1' || '' }}", workflow)


class ScaledRenders(unittest.TestCase):
    """The smoke's 2-replica upgrade must render on the variant that runs it (it was refused: RWO volume)."""

    def test_arangodb_redis_renders_two_replicas_with_the_variants_own_args(self) -> None:
        if not shutil.which("helm"):
            self.skipTest("helm is not on PATH")
        script = (HERE / "kind_smoke.sh").read_text()
        variant = script.split("arangodb-redis)", 1)[1].split(";;", 1)[0]
        pairs = re.findall(r'--set "?([\w.\[\]-]+)=([^"\s]*)', variant)
        variant_args = [x for k, v in pairs for x in ("--set", f"{k}={'x' if v.startswith('$(') else v}")]
        scale = script.split("ROLLOUT_SCALE_ARGS=(", 1)[1].split("\n)", 1)[0]
        scale_args = [t for line in scale.splitlines() if not line.strip().startswith("#") for t in line.split()]
        out = subprocess.run(
            ["helm", "template", "ci", str(CHART), "-f", str(CHART / "values-local.yaml"),
             "--set", "secretKey=x", "--set", "mongodb.auth.rootPassword=x", "--set", "mongodb.auth.usernames[0]=p",
             "--set", "mongodb.auth.passwords[0]=p", "--set", "mongodb.auth.databases[0]=p",
             "--set", "redis.auth.password=x", "--set", "neo4j.auth.password=x", "--set", "qdrant.apiKey=x",
             *variant_args, *scale_args],
            capture_output=True, text=True,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        app = next(d for d in yaml.safe_load_all(out.stdout)
                   if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai")
        self.assertEqual(app["spec"]["replicas"], 2)
        # The chart rolls a diskless app surge-first whatever the values ask (pipeshub-ai.appRollout).
        self.assertEqual(app["spec"]["strategy"]["rollingUpdate"], {"maxSurge": 1, "maxUnavailable": 0})


FAKE_HELM = """#!/usr/bin/env bash
echo "helm $*" >> "$FAKE_DIR/calls"
n=$(grep -c '^helm upgrade' "$FAKE_DIR/calls")
[[ "$n" == "$HELM_FAIL_ON" ]] && exit 1
[[ "$n" == 2 ]] && sleep 0.5
exit 0
"""

FAKE_KUBECTL_SMOKE = """#!/usr/bin/env bash
echo "kubectl $*" >> "$FAKE_DIR/calls"
case "$*" in
  "rollout status"*) [[ -n "$STATUS_FAIL" ]] && [[ "$(grep -c '^kubectl rollout status' "$FAKE_DIR/calls")" == "$STATUS_FAIL" ]] && exit 1; exit 0 ;;
esac
exec "$FAKE_DIR/pods" "$@"
"""

# A tool that stands in for rollout_gap.py: `sample` waits for the stop file, `check` answers CHECK_RC.
FAKE_TOOL = """#!/usr/bin/env python3
import os, sys, time
open(os.path.join(os.environ["FAKE_DIR"], "calls"), "a").write("tool " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "snapshot":
    open(sys.argv[3], "w").write("{}")
    sys.exit(int(os.environ.get("SNAPSHOT_RC", "0")))
if sys.argv[1] == "sample":
    time.sleep(float(os.environ.get("BASELINE_DELAY", "0")))
    if not os.environ.get("NO_BASELINE"):
        open(sys.argv[4], "w").write('{"t": 1, "ready": 2, "terminating": 0, "restarts": {}}\\n')
        open(os.path.join(os.environ["FAKE_DIR"], "calls"), "a").write("baseline written\\n")
    while not os.path.exists(sys.argv[5]):
        time.sleep(0.05)
    sys.exit(int(os.environ.get("SAMPLE_RC", "0")))
if sys.argv[1] == "window-check":
    sys.exit(int(os.environ.get("WINDOW_RC", "0")))
sys.exit(int(os.environ.get("CHECK_RC", "0")))
"""


class SmokeBehaviour(unittest.TestCase):
    """Runs the real rollout_keeps_ready function against fake helm, kubectl and tool."""

    script = (HERE / "kind_smoke.sh").read_text()
    body = "rollout_keeps_ready() {" + script.split("rollout_keeps_ready() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    scale = "ROLLOUT_SCALE_ARGS=(" + script.split("ROLLOUT_SCALE_ARGS=(", 1)[1].split("\n)", 1)[0] + "\n)\n"

    def run_step(self, tool: str | None = None, **env: str) -> tuple:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name, text in (("helm", FAKE_HELM), ("kubectl", FAKE_KUBECTL_SMOKE), ("faketool", FAKE_TOOL)):
                (d / name).write_text(text)
                (d / name).chmod(0o755)
            (d / "calls").write_text("")
            ready = json.dumps({"items": [pod("a"), pod("b")]})
            (d / "pods").write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{ready}\nEOF\n")
            (d / "pods").chmod(0o755)
            (d / "work").mkdir()
            program = (
                "set -uo pipefail\n"
                'die() { echo "DIE: $*" >&2; exit 1; }\nLOG_PREFIX=t\nRELEASE=app\nNAMESPACE=ns\nCHART=chart\n'
                'HELM_TIMEOUT=1m\nWORK="$FAKE_DIR/work"\n' + self.scale + self.body + "rollout_keeps_ready\n"
            )
            run_env = {
                **os.environ, "PATH": f"{d}:{os.environ['PATH']}", "FAKE_DIR": str(d), 
                "ROLLOUT_POLL_INTERVAL": "0.02", "ROLLOUT_MIN_POLLS": "3",
                "ROLLOUT_GAP_TOOL": str(d / "faketool") if tool == "fake" else TOOL, **env,
            }
            proc = subprocess.run(["bash", "-c", program], env=run_env, capture_output=True, text=True, timeout=120)
            return proc, (d / "calls").read_text().splitlines()

    def test_a_clean_rollout_with_the_real_tool_passes_and_waits_for_the_rollout_twice(self) -> None:
        proc, calls = self.run_step()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("rollout_keeps_ready ok", proc.stdout)
        statuses = [i for i, c in enumerate(calls) if c.startswith("kubectl rollout status")]
        upgrades = [i for i, c in enumerate(calls) if c.startswith("helm upgrade")]
        self.assertEqual(len(upgrades), 2)
        self.assertEqual(len(statuses), 2)
        self.assertGreater(statuses[1], upgrades[1])  # the window is not cut at `helm --wait`
        self.assertIn("replicaCount=2", calls[upgrades[0]])
        self.assertNotIn("rollingUpdate.", calls[upgrades[0]])
        self.assertNotIn("replicaCount", calls[upgrades[1]])

    def test_a_second_rollout_status_that_fails_fails_the_step(self) -> None:
        proc, _ = self.run_step("fake", STATUS_FAIL="2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("did not complete", proc.stderr)

    def test_a_failed_upgrade_fails_the_step_even_when_the_samples_look_fine(self) -> None:
        proc, calls = self.run_step("fake", HELM_FAIL_ON="2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("did not complete", proc.stderr)

    def test_a_crashed_sampler_fails_the_step(self) -> None:
        proc, _ = self.run_step("fake", SAMPLE_RC="3")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("sampler failed", proc.stderr)

    def test_the_verdict_exit_code_decides(self) -> None:
        for rc in ("1", "2"):
            with self.subTest(rc=rc):
                proc, _ = self.run_step("fake", CHECK_RC=rc)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"exit {rc}", proc.stderr)
        self.assertEqual(self.run_step("fake")[0].returncode, 0)

    def test_the_window_check_decides_and_runs_after_a_snapshot_taken_before_the_upgrade(self) -> None:
        proc, calls = self.run_step("fake", WINDOW_RC="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("evicted or OOMKilled during the rollout", proc.stderr)
        tools = [c.split()[1] for c in calls if c.startswith("tool ")]
        self.assertLess(tools.index("snapshot"), tools.index("sample"))
        self.assertLess(tools.index("sample"), tools.index("window-check"))
        self.assertEqual(self.run_step("fake", WINDOW_RC="0")[0].returncode, 0)

    def test_the_upgrade_waits_for_the_samplers_baseline_poll(self) -> None:
        proc, calls = self.run_step("fake", BASELINE_DELAY="1.5")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        upgrades = [i for i, c in enumerate(calls) if c.startswith("helm upgrade")]
        self.assertLess(calls.index("baseline written"), upgrades[1])

    def test_no_baseline_poll_means_no_upgrade(self) -> None:
        proc, calls = self.run_step("fake", NO_BASELINE="1", ROLLOUT_BASELINE_TIMEOUT="2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("baseline", proc.stderr)
        self.assertEqual(len([c for c in calls if c.startswith("helm upgrade")]), 1)  # only the scale-up

    def test_a_failed_snapshot_fails_the_step(self) -> None:
        proc, _ = self.run_step("fake", SNAPSHOT_RC="2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("snapshot", proc.stderr)

    def test_the_check_gets_the_polls_floor_the_step_sets_and_the_sampler_the_interval(self) -> None:
        _, calls = self.run_step("fake", ROLLOUT_MIN_POLLS="7", ROLLOUT_POLL_INTERVAL="0.5")
        self.assertTrue(any(c.startswith("tool check ") and c.endswith("--min-samples 7 --max-gap 45.5") for c in calls), calls)
        self.assertTrue(any(c.startswith("tool sample ") and c.endswith("--interval 0.5") for c in calls), calls)

    def test_the_step_prints_disk_and_memory(self) -> None:
        proc, _ = self.run_step("fake")
        self.assertIn("rollout peak", proc.stdout)


if __name__ == "__main__":
    unittest.main()
