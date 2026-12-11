"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The parsing pod's hand-off at shutdown: the chart passes the drain delay and the in-flight bound to the service as
environment, and the grace period always covers both. A grace period that cannot is refused at render, not left to
kill the pod mid-parse. Renders the chart with helm (skipped when helm is not on PATH).
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_parsing_probes import CHART, SECRETS


def parsing_pod(*args: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(pod spec, the parsing container's env as a dict) from a render with the given extra helm arguments."""
    out = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, *args], check=True, capture_output=True, text=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-parsing"))
    spec = deployment["spec"]["template"]["spec"]
    container = next(c for c in spec["containers"] if c["name"] == "parsing")
    return spec, {e["name"]: e.get("value") for e in container["env"]}


def render_error(*args: str) -> str:
    result = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, *args], capture_output=True, text=True,
    )
    assert result.returncode != 0, "the render was accepted"
    return result.stderr


ON = ("--set", "parsing.enabled=true")


def notes(*args: str) -> str:
    """NOTES.txt as an install prints it. `helm template` skips it and `helm install --dry-run` needs a cluster, so a
    copy of the chart renders it as a manifest field."""
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "chart"
        shutil.copytree(CHART, chart)
        text = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
        (chart / "templates" / "NOTES.txt").unlink()
        (chart / "templates" / "_zz_notes.tpl").write_text('{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
        (chart / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")
        out = subprocess.run(
            ["helm", "template", "ci", str(chart), *SECRETS, *ON, *args, "--show-only", "templates/zz-notes.yaml"],
            check=True, capture_output=True, text=True,
        ).stdout
    return yaml.safe_load(out)["notes"]


def sets(*pairs: str) -> list[str]:
    return [arg for pair in pairs for arg in ("--set", pair)]


def times(*args: str) -> tuple[int, int, int, int]:
    """(grace, delay, inflight bound, answer window) of a render."""
    spec, env = parsing_pod(*ON, *args)
    return (
        spec["terminationGracePeriodSeconds"], int(env["PARSING_DRAIN_DELAY_SECONDS"]),
        int(env["PARSING_DRAIN_INFLIGHT_SECONDS"]), int(env["PARSING_DRAIN_ANSWER_SECONDS"]),
    )


# The service's own constants: the join of cut parses after the answer (UNWIND_JOIN_SECONDS), the wait for a cut parse
# to unwind inside the answer (CANCEL_CLEANUP_WAIT_S, 5 s) and Docling's stop, which follows the service's exit.
UNWIND_JOIN, CANCEL_CLEANUP, DOCLING_STOP = 20, 10, 10  # CANCEL_CLEANUP: the cancel wait (5) plus the bound margin (5)
# How long the endpoint change takes to reach every node, on top of the readiness probe's own window.
PROPAGATION = 10
# The default readiness probe (values.yaml): a pod the kubelet stops without deleting it leaves the Service's endpoints only
# after this many failed probes, this far apart.
PROBE_PERIOD, PROBE_FAILURES = 10, 3
WINDOW = PROBE_PERIOD * PROBE_FAILURES + PROPAGATION


def not_set_delay(grace: int, window: int = WINDOW) -> int:
    """The delay the chart picks when none is set: the routing window, shortened to fit the grace period."""
    return max(0, min(window, grace - 45))


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ParsingDrain(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def assert_sequence_fits(self, grace: int, delay: int, inflight: int, answer: int) -> None:
        self.assertGreaterEqual(answer, 5)
        self.assertLessEqual(answer + CANCEL_CLEANUP, inflight, "the answer must go out before uvicorn cancels")
        self.assertLessEqual(delay + inflight + UNWIND_JOIN + DOCLING_STOP, grace)

    def test_default_render_has_the_three_times_inside_the_grace_period(self) -> None:
        grace, delay, inflight, answer = times()
        self.assertEqual(delay, WINDOW)
        self.assert_sequence_fits(grace, delay, inflight, answer)

    def test_the_default_delay_covers_the_readiness_probe_window(self) -> None:
        # A pod the kubelet stops without deleting it (a liveness restart, a node-pressure eviction, a node shutdown)
        # stays in the Service's endpoints until its readiness probe has failed failureThreshold times. The pod must
        # still accept until then, plus the time the endpoint change takes to spread, or those requests are refused.
        for period, failures, grace in ((10, 3, 120), (5, 2, 120), (15, 4, 300), (5, 1, 120)):
            with self.subTest(period=period, failures=failures, grace=grace):
                got = times(*sets(
                    f"parsing.healthCheck.readinessProbe.periodSeconds={period}",
                    f"parsing.healthCheck.readinessProbe.failureThreshold={failures}",
                    f"parsing.terminationGracePeriodSeconds={grace}",
                ))
                self.assertEqual(got[1], period * failures + PROPAGATION)
                self.assert_sequence_fits(*got)
        # A probe that hangs fails at its timeout: with a timeout longer than the period, failures are a timeout apart.
        got = times(*sets(
            "parsing.healthCheck.readinessProbe.periodSeconds=5",
            "parsing.healthCheck.readinessProbe.timeoutSeconds=8",
            "parsing.healthCheck.readinessProbe.failureThreshold=3",
        ))
        self.assertEqual(got[1], 8 * 3 + PROPAGATION)

    def test_an_in_flight_bound_or_answer_window_you_set_still_renders_without_a_delay(self) -> None:
        # A release that set only these rendered with the earlier 10 s delay; the not-set delay gives way to them, never
        # below 10 s, so it renders as before and takes the probe window only where the grace period has room.
        for pairs, delay in (
            (["parsing.drain.inflightSeconds=80"], 10),
            (["parsing.drain.answerSeconds=70"], 10),
            (["parsing.drain.inflightSeconds=50"], WINDOW),
            (["parsing.drain.inflightSeconds=60"], 30),
            (["parsing.drain.answerSeconds=40", "parsing.drain.inflightSeconds=55"], 35),
        ):
            with self.subTest(pairs=pairs):
                got = times(*sets(*pairs))
                self.assertEqual(got[1], delay)
                self.assert_sequence_fits(*got)
        for name, value, delay in (("PARSING_DRAIN_INFLIGHT_SECONDS", "80", 10), ("PARSING_DRAIN_ANSWER_SECONDS", "45", 35)):
            with self.subTest(name=name):
                _, env = parsing_pod(*ON, "--set", f"parsing.extraEnv[0].name={name}", "--set-string", f"parsing.extraEnv[0].value={value}")
                self.assertEqual(env["PARSING_DRAIN_DELAY_SECONDS"], str(delay))
        text = notes(*sets("parsing.drain.inflightSeconds=80"))
        self.assertIn("the delay was shortened to 10 s", text)
        self.assertIn(f"{WINDOW + 30 + 80} s with the values set now", text)

    def test_a_drain_value_the_chart_cannot_read_keeps_the_earlier_delay(self) -> None:
        # An extraEnv entry with valueFrom hides its value from the chart, which then computes the other two from the
        # delay. With the earlier 10 s they leave room for the value the pod reads (an answer window up to 70 s, say); a
        # longer delay would shrink the computed in-flight bound below it and the service would refuse to start.
        def value_from(name: str) -> tuple[str, ...]:
            return (
                "--set", f"parsing.extraEnv[0].name={name}",
                "--set", "parsing.extraEnv[0].valueFrom.configMapKeyRef.name=drain",
                "--set", "parsing.extraEnv[0].valueFrom.configMapKeyRef.key=seconds",
            )

        for name in ("PARSING_DRAIN_ANSWER_SECONDS", "PARSING_DRAIN_INFLIGHT_SECONDS", "PARSING_DRAIN_DELAY_SECONDS"):
            with self.subTest(name=name):
                spec, env = parsing_pod(*ON, *value_from(name))
                container = next(c for c in spec["containers"] if c["name"] == "parsing")
                self.assertEqual([e["name"] for e in container["env"]].count(name), 1)
                if name != "PARSING_DRAIN_DELAY_SECONDS":
                    self.assertEqual(env["PARSING_DRAIN_DELAY_SECONDS"], "10")
                if name != "PARSING_DRAIN_INFLIGHT_SECONDS":
                    self.assertEqual(env["PARSING_DRAIN_INFLIGHT_SECONDS"], "80")
                if name != "PARSING_DRAIN_ANSWER_SECONDS":
                    self.assertEqual(env["PARSING_DRAIN_ANSWER_SECONDS"], "70")
                text = notes(*value_from(name))
                self.assertIn("takes its value from valueFrom", text)
                self.assertNotIn("does not hold", text)

    def test_a_longer_delay_does_not_shorten_the_time_a_running_parse_gets(self) -> None:
        # The answer goes out at delay + answer window after the stop signal; the parse runs through the delay too.
        for grace in (120, 300):
            with self.subTest(grace=grace):
                _, delay, _, answer = times(*sets(f"parsing.terminationGracePeriodSeconds={grace}"))
                _, old_delay, _, old_answer = times(*sets(
                    f"parsing.terminationGracePeriodSeconds={grace}", "parsing.drain.delaySeconds=10"))
                self.assertEqual(delay + answer, old_delay + old_answer)

    def test_the_times_follow_a_changed_grace_period_and_delay(self) -> None:
        for grace, delay in ((60, 10), (300, 10), (200, 30)):
            with self.subTest(grace=grace, delay=delay):
                got = times(*sets(f"parsing.terminationGracePeriodSeconds={grace}", f"parsing.drain.delaySeconds={delay}"))
                self.assert_sequence_fits(*got)

    def test_delay_zero_is_the_earlier_behaviour(self) -> None:
        spec, env = parsing_pod(*ON, *sets("parsing.drain.delaySeconds=0"))
        self.assertEqual(env["PARSING_DRAIN_DELAY_SECONDS"], "0")
        self.assertNotIn("PARSING_DRAIN_INFLIGHT_SECONDS", env)
        self.assertEqual(env["PARSING_DRAIN_ANSWER_SECONDS"], str(spec["terminationGracePeriodSeconds"] - 20))

    def test_explicit_values_are_passed_through(self) -> None:
        _, env = parsing_pod(*ON, *sets(
            "parsing.drain.delaySeconds=5", "parsing.drain.inflightSeconds=80", "parsing.drain.answerSeconds=60"))
        self.assertEqual(
            (env["PARSING_DRAIN_DELAY_SECONDS"], env["PARSING_DRAIN_INFLIGHT_SECONDS"], env["PARSING_DRAIN_ANSWER_SECONDS"]),
            ("5", "80", "60"),
        )

    def test_each_variable_is_rendered_once_with_or_without_an_extra_env_entry(self) -> None:
        def names(*args: str) -> list[str]:
            spec, _ = parsing_pod(*ON, *args)
            return [e["name"] for e in next(c for c in spec["containers"] if c["name"] == "parsing")["env"]]

        for name in ("PARSING_DRAIN_DELAY_SECONDS", "PARSING_DRAIN_INFLIGHT_SECONDS", "PARSING_DRAIN_ANSWER_SECONDS"):
            with self.subTest(name=name):
                self.assertEqual(names().count(name), 1)
                value = "9" if name == "PARSING_DRAIN_DELAY_SECONDS" else "30" if name == "PARSING_DRAIN_ANSWER_SECONDS" else "70"
                args = ("--set", f"parsing.extraEnv[0].name={name}", "--set-string", f"parsing.extraEnv[0].value={value}")
                self.assertEqual(names(*args).count(name), 1)
                self.assertEqual(parsing_pod(*ON, *args)[1][name], value)

    def test_a_grace_period_that_cannot_hold_the_sequence_is_refused(self) -> None:
        for pairs in (
            ["parsing.terminationGracePeriodSeconds=100", "parsing.drain.delaySeconds=20", "parsing.drain.inflightSeconds=100"],
            ["parsing.terminationGracePeriodSeconds=15", "parsing.drain.delaySeconds=5"],
            ["parsing.terminationGracePeriodSeconds=120", "parsing.drain.inflightSeconds=100"],  # 10 + 100 + 30 > 120
            ["parsing.drain.answerSeconds=75"],  # the answer window does not fit inside the bound
        ):
            with self.subTest(pairs=pairs):
                self.assertIn("stop sequence", render_error(*ON, *sets(*pairs)))

    def test_the_grace_check_covers_a_value_set_through_extra_env(self) -> None:
        for name, value in (
            ("PARSING_DRAIN_DELAY_SECONDS", "500"), ("PARSING_DRAIN_INFLIGHT_SECONDS", "500"),
            ("PARSING_DRAIN_ANSWER_SECONDS", "500"),
        ):
            with self.subTest(name=name):
                err = render_error(
                    *ON, "--set", f"parsing.extraEnv[0].name={name}", "--set-string", f"parsing.extraEnv[0].value={value}")
                self.assertIn("stop sequence", err)

    def test_values_that_are_not_whole_non_negative_seconds_are_refused(self) -> None:
        for pair, fragment in (
            ("parsing.drain.delaySeconds=-5", "delaySeconds"),
            ("parsing.drain.delaySeconds=2.5", "delaySeconds"),
            ("parsing.drain.inflightSeconds=-1", "inflightSeconds"),
            ("parsing.drain.answerSeconds=1.5", "answerSeconds"),
        ):
            with self.subTest(pair=pair):
                self.assertIn(fragment, render_error(*ON, *sets(pair)))
        self.assertIn("delaySeconds", render_error(*ON, "--set-string", "parsing.drain.delaySeconds=10s"))

    def test_an_upgrade_that_does_not_set_the_drain_values_always_renders(self) -> None:
        # An older values file: no `drain` block at all, whatever grace period it has. The delay shrinks to fit, down
        # to 0 (the earlier behaviour: no bound, answer window grace - 20), and the sequence always fits.
        for grace in (3, 10, 20, 44, 45, 50, 55, 60, 120, 300):
            with self.subTest(grace=grace):
                spec, env = parsing_pod(*ON, *sets(f"parsing.terminationGracePeriodSeconds={grace}"))
                delay = int(env["PARSING_DRAIN_DELAY_SECONDS"])
                self.assertEqual(delay, not_set_delay(grace))
                if delay:
                    self.assert_sequence_fits(grace, delay, int(env["PARSING_DRAIN_INFLIGHT_SECONDS"]), int(env["PARSING_DRAIN_ANSWER_SECONDS"]))
                else:
                    self.assertNotIn("PARSING_DRAIN_INFLIGHT_SECONDS", env)
                    self.assertEqual(env["PARSING_DRAIN_ANSWER_SECONDS"], str(max(5, grace - 20)))

    def test_an_older_values_file_without_a_drain_block_renders(self) -> None:
        import json
        import tempfile

        for grace in (30, 120):
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
                json.dump({"parsing": {"enabled": True, "terminationGracePeriodSeconds": grace}}, handle)
            with self.subTest(grace=grace):
                spec, env = parsing_pod("-f", handle.name)
                self.assertEqual(spec["terminationGracePeriodSeconds"], grace)
                self.assertEqual(env["PARSING_DRAIN_DELAY_SECONDS"], str(not_set_delay(grace)))

    def test_notes_say_when_the_delay_was_shortened_and_only_then(self) -> None:
        self.assertIn("the delay was shortened", notes(*sets("parsing.terminationGracePeriodSeconds=30")))
        # 60 s holds the old 10 s delay but not the probe window (40 s needs 85 s).
        text = notes(*sets("parsing.terminationGracePeriodSeconds=60"))
        self.assertIn("the delay was shortened", text)
        self.assertIn(f"shortened to {not_set_delay(60)} s", text)
        self.assertIn(f"{WINDOW + 45} s with the values set now", text)
        self.assertNotIn("the delay was shortened", notes())
        self.assertNotIn(
            "the delay was shortened",
            notes(*sets("parsing.terminationGracePeriodSeconds=30", "parsing.drain.delaySeconds=0")),
        )

    def test_a_null_drain_block_means_not_set(self) -> None:
        # `parsing.drain: null` deletes the block; the chart and NOTES must not fail on the missing map.
        _, env = parsing_pod(*ON, *sets("parsing.drain=null"))
        self.assertEqual(env["PARSING_DRAIN_DELAY_SECONDS"], str(WINDOW))
        self.assertIn(
            "the delay was shortened", notes(*sets("parsing.drain=null", "parsing.terminationGracePeriodSeconds=30")))

    def test_a_blank_extra_env_drain_entry_is_not_set_and_not_rendered(self) -> None:
        # A blank PARSING_DRAIN_ANSWER_SECONDS must not reach the pod: the service would read its 60 s default, which falls
        # after the in-flight bound at this grace period.
        for name in ("PARSING_DRAIN_ANSWER_SECONDS", "PARSING_DRAIN_INFLIGHT_SECONDS", "PARSING_DRAIN_DELAY_SECONDS"):
            with self.subTest(name=name):
                spec, env = parsing_pod(
                    *ON, *sets("parsing.terminationGracePeriodSeconds=90"),
                    "--set", f"parsing.extraEnv[0].name={name}", "--set-string", "parsing.extraEnv[0].value=",
                )
                container = next(c for c in spec["containers"] if c["name"] == "parsing")
                self.assertEqual([e["name"] for e in container["env"]].count(name), 1)
                self.assertTrue(env[name], f"{name} rendered blank")
                self.assert_sequence_fits(
                    90, int(env["PARSING_DRAIN_DELAY_SECONDS"]), int(env["PARSING_DRAIN_INFLIGHT_SECONDS"]),
                    int(env["PARSING_DRAIN_ANSWER_SECONDS"]),
                )

    def test_an_explicit_answer_window_is_checked_when_the_delay_is_zero_too(self) -> None:
        for pairs in (
            ["parsing.drain.delaySeconds=0", "parsing.drain.answerSeconds=500"],
            ["parsing.drain.delaySeconds=0", "parsing.drain.answerSeconds=101"],
        ):
            with self.subTest(pairs=pairs):
                self.assertIn("answer window", render_error(*ON, *sets(*pairs)))
        # 100 s at grace 120 is what the earlier chart allowed (grace - 20): still accepted.
        _, env = parsing_pod(*ON, *sets("parsing.drain.delaySeconds=0", "parsing.drain.answerSeconds=100"))
        self.assertEqual(env["PARSING_DRAIN_ANSWER_SECONDS"], "100")

    def test_notes_do_not_claim_a_shortening_when_extra_env_sets_the_delay(self) -> None:
        text = notes(
            *sets("parsing.terminationGracePeriodSeconds=50"),
            "--set", "parsing.extraEnv[0].name=PARSING_DRAIN_DELAY_SECONDS", "--set-string", "parsing.extraEnv[0].value=2",
        )
        self.assertNotIn("the delay was shortened", text)

    def test_notes_warn_when_a_delay_you_set_ends_before_the_pod_leaves_rotation(self) -> None:
        for args in (
            sets("parsing.drain.delaySeconds=10"),
            ("--set", "parsing.extraEnv[0].name=PARSING_DRAIN_DELAY_SECONDS", "--set-string", "parsing.extraEnv[0].value=10"),
        ):
            with self.subTest(args=args):
                text = notes(*args)
                self.assertIn("are refused", text)
                self.assertIn(f"{WINDOW} s", text)
                # The correction covers both places the delay can come from: an extraEnv entry wins over parsing.drain.
                self.assertIn("remove the PARSING_DRAIN_DELAY_SECONDS entry of parsing.extraEnv", " ".join(text.split()))
                self.assertIn("leave parsing.drain.delaySeconds empty", " ".join(text.split()))
        # 0 stops at once: the widest gap, so it is named too.
        self.assertIn("are refused", notes(*sets("parsing.drain.delaySeconds=0")))
        for args in (
            (), sets(f"parsing.drain.delaySeconds={WINDOW}"),
            ("--set", "parsing.extraEnv[0].name=PARSING_DRAIN_DELAY_SECONDS", "--set-string", "parsing.extraEnv[0].value=40"),
        ):
            with self.subTest(args=args):
                self.assertNotIn("are refused", notes(*args))

    def test_the_routing_note_advice_renders_the_full_window_when_followed(self) -> None:
        # An operator who does what the drain notes say, render after render, reaches the full window and no note. Each
        # step is taken only when a note asks for it, so advice that is wrong or missing fails here: an extraEnv entry
        # removed leaves parsing.drain.delaySeconds behind it, a grace period too short for the window shrinks an empty
        # delay, and a value the chart cannot read (valueFrom) is only sized once it is a plain value.
        import json
        import re

        def render(parsing: dict[str, Any]) -> tuple[dict[str, str], str]:
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
                json.dump({"parsing": parsing}, handle)
            return parsing_pod("-f", handle.name)[1], notes("-f", handle.name)

        def follow(parsing: dict[str, Any], text: str, pod_reads: dict[str, str]) -> None:
            """Do what the fix sentence says, with the numbers the operator has: the ones the pod reads."""
            flat_text = " ".join(text.split())
            self.assertIn("remove the PARSING_DRAIN_DELAY_SECONDS entry of parsing.extraEnv if there is one", flat_text)
            self.assertIn("give any other PARSING_DRAIN_* entry of parsing.extraEnv a plain value instead of valueFrom", flat_text)
            rule = re.search(r"terminationGracePeriodSeconds to at least (\d+) s \+ 30 s \+ the in-flight bound", " ".join(text.split()))
            self.assertIsNotNone(rule, text)
            extra = [e for e in parsing.get("extraEnv", []) if e["name"] != "PARSING_DRAIN_DELAY_SECONDS"]
            parsing["extraEnv"] = [{"name": e["name"], "value": pod_reads[e["name"]]} if "valueFrom" in e else e for e in extra]
            parsing["drain"]["delaySeconds"] = ""
            def where(name: str, key: str) -> tuple[str, Any]:
                entry = next((e for e in parsing["extraEnv"] if e["name"] == name), None)
                return (str(entry["value"]), entry) if entry else (str(parsing["drain"].get(key, "")), None)

            answer, answer_entry = where("PARSING_DRAIN_ANSWER_SECONDS", "answerSeconds")
            inflight, inflight_entry = where("PARSING_DRAIN_INFLIGHT_SECONDS", "inflightSeconds")
            floor = max(15, int(answer) + 10) if answer else 15
            flat = " ".join(text.split())
            if inflight and int(inflight) < floor and "in-flight bound you set at least" in flat:
                inflight = str(floor)
                if inflight_entry:
                    inflight_entry["value"] = inflight
                else:
                    parsing["drain"]["inflightSeconds"] = floor
            bound = int(inflight) if inflight else floor
            needed = int(rule.group(1)) + 30 + max(15, bound)
            figure = re.search(r"(\d+) s with the values set now", text)
            if figure:
                self.assertEqual(int(figure.group(1)), needed, "the figure must match the rule")
            parsing["terminationGracePeriodSeconds"] = max(parsing.get("terminationGracePeriodSeconds", 120), needed)

        def delay_entry(value: str) -> dict[str, Any]:
            return {"name": "PARSING_DRAIN_DELAY_SECONDS", "value": value}

        def hidden(name: str) -> dict[str, Any]:
            return {"name": name, "valueFrom": {"configMapKeyRef": {"name": "drain", "key": name}}}

        answer, inflight = "PARSING_DRAIN_ANSWER_SECONDS", "PARSING_DRAIN_INFLIGHT_SECONDS"
        cases = (
            ({"drain": {"delaySeconds": 0}}, {}),
            ({"drain": {"delaySeconds": 10}}, {}),
            ({"drain": {"delaySeconds": 0}, "extraEnv": [delay_entry("5")]}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 0}}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 10}, "extraEnv": [delay_entry("5")]}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 10}}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 10, "inflightSeconds": 20}}, {}),
            ({"drain": {"delaySeconds": 10, "inflightSeconds": 80}}, {}),
            ({"drain": {"delaySeconds": 10, "answerSeconds": 70}}, {}),
            ({"drain": {"delaySeconds": 10}, "extraEnv": [hidden(answer)]}, {answer: "70"}),
            ({"drain": {"delaySeconds": 10}, "extraEnv": [hidden(inflight)]}, {inflight: "80"}),
            ({"drain": {"delaySeconds": ""}, "extraEnv": [hidden(answer)]}, {answer: "70"}),
            # A value larger than the current grace holds: the grace has to grow in the same change.
            ({"terminationGracePeriodSeconds": 70, "drain": {"delaySeconds": 10}, "extraEnv": [hidden(answer)]}, {answer: "70"}),
            ({"drain": {"delaySeconds": 10}, "extraEnv": [hidden(answer)]}, {answer: "90"}),
            ({"drain": {"delaySeconds": 5}, "extraEnv": [hidden(answer)]}, {answer: "75"}),
            # The answer window and the in-flight bound must fit each other too, whatever the grace.
            ({"drain": {"delaySeconds": 10, "inflightSeconds": 20}, "extraEnv": [hidden(answer)]}, {answer: "70"}),
            ({"drain": {"delaySeconds": 10, "answerSeconds": 70}, "extraEnv": [hidden(inflight)]}, {inflight: "20"}),
        )
        for case, pod_reads in cases:
            with self.subTest(case=case):
                parsing = {"enabled": True, **json.loads(json.dumps(case))}
                env, text = render(parsing)
                # One change, then one render: the advice must not depend on a render that could be refused.
                follow(parsing, text, pod_reads)
                env, text = render(parsing)
                self.assertEqual(int(env["PARSING_DRAIN_DELAY_SECONDS"]), WINDOW, text)
                self.assertNotIn("NOTE: parsing pods stop accepting too early", text)
                self.assertNotIn("are refused", text)
                self.assertNotIn("takes its value from valueFrom", text)

    def test_any_drain_note_followed_once_renders_the_full_window(self) -> None:
        # Property: for value sets drawn at random (seeded), wherever each drain value lives (parsing.drain, a plain
        # extraEnv entry, or an extraEnv valueFrom whose number only the pod knows), a release that renders and shows a
        # drain note reaches the full window with no note after one change that does what the note says, with the
        # smallest numbers it allows. This is the proof that the advice meets every check parsing.yaml makes.
        import json
        import random
        import re
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "chart"
            shutil.copytree(CHART, chart)
            text = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
            (chart / "templates" / "NOTES.txt").unlink()
            (chart / "templates" / "_zz_notes.tpl").write_text(
                '{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
            (chart / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")

            def render(parsing: dict[str, Any]) -> tuple[dict[str, str], str] | None:
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, dir=tmp) as handle:
                    json.dump({"parsing": parsing}, handle)
                out = subprocess.run(
                    ["helm", "template", "ci", str(chart), *SECRETS, "-f", handle.name], capture_output=True, text=True)
                if out.returncode:
                    return None
                docs = [d for d in yaml.safe_load_all(out.stdout) if d]
                notes_text = next(d["notes"] for d in docs if "notes" in d and "kind" not in d)
                deployment = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-parsing"))
                container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "parsing")
                return {e["name"]: e.get("value") for e in container["env"]}, " ".join(notes_text.split())

            names = {"delay": "PARSING_DRAIN_DELAY_SECONDS", "inflight": "PARSING_DRAIN_INFLIGHT_SECONDS",
                     "answer": "PARSING_DRAIN_ANSWER_SECONDS"}
            keys = {"delay": "delaySeconds", "inflight": "inflightSeconds", "answer": "answerSeconds"}
            choices = {"delay": ["", 0, 5, 10, 20, 40, 60], "inflight": [15, 20, 40, 60, 80, 100, 150],
                       "answer": [3, 5, 20, 45, 70, 90]}

            def draw(rng: random.Random) -> tuple[dict[str, Any], dict[str, str]]:
                parsing: dict[str, Any] = {"enabled": True, "drain": {}, "extraEnv": [],
                                           "terminationGracePeriodSeconds": rng.choice([30, 60, 70, 90, 120, 150, 200, 300])}
                if rng.random() < 0.25:
                    parsing["healthCheck"] = {"readinessProbe": {"periodSeconds": rng.choice([5, 10, 15])}}
                hidden: dict[str, str] = {}
                for what in ("delay", "inflight", "answer"):
                    value = rng.choice(choices[what])
                    where = rng.choice(["unset", "values", "values", "plain", "valueFrom"])
                    if where == "values":
                        parsing["drain"][keys[what]] = value
                    elif where == "plain":
                        parsing["extraEnv"].append({"name": names[what], "value": str(value)})
                    elif where == "valueFrom":
                        parsing["extraEnv"].append({"name": names[what], "valueFrom": {"configMapKeyRef": {"name": "d", "key": what}}})
                        hidden[names[what]] = str(value)
                return parsing, hidden

            def current(parsing: dict[str, Any], what: str) -> str:
                for entry in parsing["extraEnv"]:
                    if entry["name"] == names[what]:
                        return str(entry.get("value", ""))
                return str(parsing["drain"].get(keys[what], ""))

            def put(parsing: dict[str, Any], what: str, value: int) -> None:
                for entry in parsing["extraEnv"]:
                    if entry["name"] == names[what]:
                        entry["value"] = str(value)
                        return
                parsing["drain"][keys[what]] = value

            def follow(parsing: dict[str, Any], text: str, hidden: dict[str, str]) -> None:
                """Do what the note says, with the numbers the pod reads and the smallest values the note allows."""
                if "remove the PARSING_DRAIN_DELAY_SECONDS entry of parsing.extraEnv" in text:
                    parsing["extraEnv"] = [e for e in parsing["extraEnv"] if e["name"] != names["delay"]]
                if "leave parsing.drain.delaySeconds empty" in text:
                    parsing["drain"]["delaySeconds"] = ""
                if "a plain value" in text:
                    parsing["extraEnv"] = [{"name": e["name"], "value": hidden[e["name"]]} if "valueFrom" in e else e
                                           for e in parsing["extraEnv"]]
                answer = current(parsing, "answer")
                if answer and "answer window you set at 5 s or more" in text and int(answer) < 5:
                    put(parsing, "answer", 5)
                    answer = "5"
                floor = max(15, int(answer) + 10) if answer else 15
                inflight = current(parsing, "inflight")
                if inflight and "in-flight bound you set at least" in text and int(inflight) < floor:
                    put(parsing, "inflight", floor)
                    inflight = str(floor)
                rule = re.search(r"terminationGracePeriodSeconds to at least (\d+) s \+ 30 s \+ the in-flight bound", text)
                if rule:
                    bound = int(inflight) if inflight else floor
                    parsing["terminationGracePeriodSeconds"] = max(
                        parsing["terminationGracePeriodSeconds"], int(rule.group(1)) + 30 + bound)

            def run_case(seed: int) -> tuple[str, str] | None:
                rng = random.Random(seed)
                parsing, hidden = draw(rng)
                first = render(parsing)
                if first is None:
                    return None
                _, text = first
                if "NOTE: parsing" not in text and "NOTE: a PARSING_DRAIN_" not in text and "are refused" not in text:
                    return ("no note", "")
                period = (parsing.get("healthCheck") or {}).get("readinessProbe", {}).get("periodSeconds", 10)
                window = max(period, 5) * 3 + 10
                before = json.dumps(parsing)
                follow(parsing, text, hidden)
                second = render(parsing)
                if second is None:
                    return ("refused", f"{before} -> {json.dumps(parsing)}")
                env, after = second
                if int(env["PARSING_DRAIN_DELAY_SECONDS"]) != window or "NOTE: parsing" in after \
                        or "NOTE: a PARSING_DRAIN_" in after or "are refused" in after:
                    return ("short", f"{before} -> {json.dumps(parsing)}: delay {env['PARSING_DRAIN_DELAY_SECONDS']}")
                return ("ok", "")

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(run_case, range(400)))
        rendered = [r for r in results if r is not None]
        followed = [r for r in rendered if r[0] != "no note"]
        failures = [r for r in followed if r[0] != "ok"]
        self.assertGreaterEqual(len(followed), 100, "too few cases exercised a drain note")
        self.assertEqual(failures, [], f"{len(failures)} of {len(followed)} followed notes did not reach the window")
        print(f"property: {len(results)} drawn, {len(rendered)} rendered, {len(followed)} with a drain note followed")

    def test_a_note_names_no_grace_figure_while_a_drain_value_is_unread(self) -> None:
        # The grace the window needs depends on the in-flight bound, which a valueFrom entry hides: the note gives the
        # rule, which the operator applies to the value they write in, and no figure that could be too short.
        args = (
            "--set", "parsing.drain.delaySeconds=10", "--set", "parsing.terminationGracePeriodSeconds=70",
            "--set", "parsing.extraEnv[0].name=PARSING_DRAIN_ANSWER_SECONDS",
            "--set", "parsing.extraEnv[0].valueFrom.configMapKeyRef.name=drain",
            "--set", "parsing.extraEnv[0].valueFrom.configMapKeyRef.key=seconds",
        )
        text = notes(*args)
        self.assertIn("are refused", text)
        self.assertIn(f"at least {WINDOW} s + 30 s + the in-flight bound", " ".join(text.split()))
        self.assertNotIn("with the values set now", text)

    def test_values_you_set_that_do_not_fit_are_refused_not_shortened(self) -> None:
        for pairs in (
            ["parsing.terminationGracePeriodSeconds=30", "parsing.drain.delaySeconds=10"],
            ["parsing.terminationGracePeriodSeconds=60", "parsing.drain.inflightSeconds=100"],
        ):
            with self.subTest(pairs=pairs):
                self.assertIn("stop sequence", render_error(*ON, *sets(*pairs)))

    def test_null_inflight_and_answer_mean_computed(self) -> None:
        self.assertEqual(
            times(*sets("parsing.drain.inflightSeconds=null", "parsing.drain.answerSeconds=null")), times(),
        )


if __name__ == "__main__":
    unittest.main()
