"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The parsing pod's hand-off at shutdown: the chart passes the drain delay and the in-flight bound to the service as
environment, and the grace period always covers both. A grace period that cannot is refused at render, not left to
kill the pod mid-parse. Renders the chart with helm (skipped when helm is not on PATH).
"""

import json
import re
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


# Parsing on, with the guard mode stated: these tests are about the parsing pods, and an empty mode is deny.
ON = ("--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log")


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



# --- Following a drain note -------------------------------------------------------------------------------------------
# The drain notes end with one change for the full window. These helpers apply every change an operator could make that
# complies with the sentence as written (each choice it leaves open, with the smallest and with larger numbers), so a
# test can require that all of them render the full window: advice that is wrong for one reading fails here.

DRAIN_NAMES = {"delay": "PARSING_DRAIN_DELAY_SECONDS", "inflight": "PARSING_DRAIN_INFLIGHT_SECONDS",
               "answer": "PARSING_DRAIN_ANSWER_SECONDS"}
DRAIN_KEYS = {"delay": "delaySeconds", "inflight": "inflightSeconds", "answer": "answerSeconds"}


def plain(name: str, value: int) -> dict[str, Any]:
    return {"name": name, "value": str(value)}


def hidden_entry(name: str) -> dict[str, Any]:
    return {"name": name, "valueFrom": {"configMapKeyRef": {"name": "drain", "key": name}}}


def has_drain_note(text: str) -> bool:
    return "NOTE: parsing" in text or "NOTE: a PARSING_DRAIN_" in text or "NOTE: the parsing stop delay" in text


def window_of(parsing: dict[str, Any]) -> int:
    probe = (parsing.get("healthCheck") or {}).get("readinessProbe", {})
    return max(probe.get("periodSeconds", PROBE_PERIOD), probe.get("timeoutSeconds", 5)) * probe.get(
        "failureThreshold", PROBE_FAILURES) + PROPAGATION


def in_effect(parsing: dict[str, Any], what: str, hidden: dict[str, str]) -> str:
    """The value the pod reads: an extraEnv entry wins over parsing.drain; a valueFrom entry reads the hidden number."""
    for entry in parsing.get("extraEnv", []):
        if entry["name"] == DRAIN_NAMES[what]:
            return hidden[entry["name"]] if "valueFrom" in entry else str(entry.get("value", ""))
    return str(parsing.get("drain", {}).get(DRAIN_KEYS[what], ""))


def compliant_changes(parsing: dict[str, Any], text: str, hidden: dict[str, str]) -> list[dict[str, Any]]:
    """Every change that does what the note's fix sentence says, for each choice the sentence leaves open."""
    flat = " ".join(text.split())
    rule = re.search(r"terminationGracePeriodSeconds to at least (\d+) s \+ 30 s \+", flat)
    if rule is None:
        return []
    window = int(rule.group(1))
    figure = re.search(r"(\d+) s with the values set now", flat)
    grace_now = int(parsing.get("terminationGracePeriodSeconds", 120))
    changes = []
    if "remove every PARSING_DRAIN_* entry from parsing.extraEnv" in flat:
        # The answer window kept can be the one in effect or parsing.drain's own (an extraEnv entry hid it); either may
        # be kept as it is, so the printed figure must hold for both. A new one is held to the rule, not the figure.
        existing = {int(v) for v in (in_effect(parsing, "answer", hidden), str(parsing.get("drain", {}).get("answerSeconds", "")))
                    if v not in ("", "None")}
        kept = {max(5, v) for v in existing}
        answers: list[int | None] = [None, *sorted(kept), max(kept | {5}) + 25]
        if not kept:
            answers.append(5)
        for chosen in answers:
            needed = window + 30 + max(15, chosen + 10 if chosen is not None else 15)
            graces = {max(grace_now, needed), needed + 23}
            if figure and (chosen is None or chosen in kept):
                graces.add(int(figure.group(1)))
            for grace in sorted(graces):
                change = json.loads(json.dumps(parsing))
                change["extraEnv"] = [e for e in change.get("extraEnv", []) if e["name"] not in DRAIN_NAMES.values()]
                change["drain"] = {**change.get("drain", {}), "delaySeconds": "", "inflightSeconds": "",
                                   "answerSeconds": "" if chosen is None else chosen}
                change["terminationGracePeriodSeconds"] = grace
                changes.append(change)
    elif "give any other PARSING_DRAIN_* entry of parsing.extraEnv a plain value" in flat:
        # The earlier sentence: entries kept as plain values, the in-flight bound raised or parsing.drain's left empty.
        base = json.loads(json.dumps(parsing))
        base["extraEnv"] = [
            {"name": e["name"], "value": hidden[e["name"]]} if "valueFrom" in e else e
            for e in base.get("extraEnv", []) if e["name"] != DRAIN_NAMES["delay"]
        ]
        base.setdefault("drain", {})["delaySeconds"] = ""
        answer = in_effect(base, "answer", hidden)
        floor = max(15, int(answer) + 10) if answer not in ("", "None") else 15
        options = []
        raised = json.loads(json.dumps(base))
        for entry in raised["extraEnv"]:
            if entry["name"] == DRAIN_NAMES["inflight"] and int(entry["value"]) < floor:
                entry["value"] = str(floor)
        if raised["drain"].get("inflightSeconds", "") not in ("", None) and int(raised["drain"]["inflightSeconds"]) < floor:
            raised["drain"]["inflightSeconds"] = floor
        options.append(raised)
        if "or leave parsing.drain.inflightSeconds empty" in flat:
            emptied = json.loads(json.dumps(base))
            emptied["drain"]["inflightSeconds"] = ""
            options.append(emptied)
        for option in options:
            bound = in_effect(option, "inflight", hidden)
            needed = window + 30 + (int(bound) if bound not in ("", "None") else floor)
            option["terminationGracePeriodSeconds"] = max(grace_now, needed)
            changes.append(option)
    return changes


def draw_drain_case(rng: Any) -> tuple[dict[str, Any], dict[str, str]]:
    parsing: dict[str, Any] = {"enabled": True, "drain": {}, "extraEnv": [],
                               "terminationGracePeriodSeconds": rng.choice([30, 60, 70, 90, 120, 150, 200, 300])}
    if rng.random() < 0.25:
        parsing["healthCheck"] = {"readinessProbe": {"periodSeconds": rng.choice([5, 10, 15])}}
    hidden: dict[str, str] = {}
    choices = {"delay": ["", 0, 5, 10, 20, 40, 60], "inflight": [15, 20, 40, 60, 80, 100, 150], "answer": [3, 5, 20, 45, 70, 90]}
    for what in ("delay", "inflight", "answer"):
        value = rng.choice(choices[what])
        where = rng.choice(["unset", "values", "values", "plain", "valueFrom"])
        if where == "values":
            parsing["drain"][DRAIN_KEYS[what]] = value
        elif where == "plain":
            parsing["extraEnv"].append(plain(DRAIN_NAMES[what], value))
        elif where == "valueFrom":
            parsing["extraEnv"].append(hidden_entry(DRAIN_NAMES[what]))
            hidden[DRAIN_NAMES[what]] = str(value)
    return parsing, hidden


class NotesChart:
    """A copy of the chart that renders NOTES.txt as a manifest field, so one render gives the pod's env and the notes."""

    def __enter__(self) -> "NotesChart":
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        chart = self.dir / "chart"
        shutil.copytree(CHART, chart)
        text = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
        (chart / "templates" / "NOTES.txt").unlink()
        (chart / "templates" / "_zz_notes.tpl").write_text('{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
        (chart / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")
        self.chart = chart
        return self

    def __exit__(self, *exc: object) -> None:
        self._tmp.cleanup()

    def render(self, parsing: dict[str, Any]) -> tuple[dict[str, str], str] | None:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, dir=self.dir) as handle:
            json.dump({"parsing": parsing}, handle)
        out = subprocess.run(["helm", "template", "ci", str(self.chart), *SECRETS, *ON[2:], "-f", handle.name], capture_output=True, text=True)
        if out.returncode:
            return None
        docs = [d for d in yaml.safe_load_all(out.stdout) if d]
        notes_text = next(d["notes"] for d in docs if "notes" in d and "kind" not in d)
        deployment = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-parsing"))
        container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "parsing")
        return {e["name"]: e.get("value") for e in container["env"]}, notes_text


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
        # The fix clears the in-flight bound for the chart to compute, so the figure needs only the window + 45 s.
        self.assertIn(f"{WINDOW + 45} s with the values set now", text)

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
                spec, env = parsing_pod(*ON[2:], "-f", handle.name)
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
                self.assertIn("remove every PARSING_DRAIN_* entry from parsing.extraEnv", " ".join(text.split()))
                self.assertIn("leave parsing.drain.delaySeconds and parsing.drain.inflightSeconds empty", " ".join(text.split()))
        # 0 stops at once: the widest gap, so it is named too.
        self.assertIn("are refused", notes(*sets("parsing.drain.delaySeconds=0")))
        for args in (
            (), sets(f"parsing.drain.delaySeconds={WINDOW}"),
            ("--set", "parsing.extraEnv[0].name=PARSING_DRAIN_DELAY_SECONDS", "--set-string", "parsing.extraEnv[0].value=40"),
        ):
            with self.subTest(args=args):
                self.assertNotIn("are refused", notes(*args))

    def assert_every_way_to_follow_reaches_the_window(self, cases: list[tuple[dict[str, Any], dict[str, str]]]) -> tuple[int, int]:
        """Render each case; where a drain note shows, apply every change that complies with it (compliant_changes) and
        require each to render with the delay at the full window and no drain note. Returns (cases with a note, pairs)."""
        from concurrent.futures import ThreadPoolExecutor

        with NotesChart() as chart:
            def run(case: tuple[dict[str, Any], dict[str, str]]) -> list[str] | None:
                parsing, hidden = case
                first = chart.render(parsing)
                if first is None or not has_drain_note(first[1]):
                    return None
                problems = []
                changes = compliant_changes(parsing, first[1], hidden)
                if not changes:
                    problems.append(f"no compliant change found for {json.dumps(parsing)}: {first[1]}")
                for change in changes:
                    second = chart.render(change)
                    window = window_of(change)
                    if second is None:
                        problems.append(f"refused: {json.dumps(parsing)} -> {json.dumps(change)}")
                    elif int(second[0]["PARSING_DRAIN_DELAY_SECONDS"]) != window or has_drain_note(second[1]):
                        problems.append(f"short: {json.dumps(parsing)} -> {json.dumps(change)}: {second[0]['PARSING_DRAIN_DELAY_SECONDS']}")
                return [f"pairs:{len(changes)}", *problems]

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = [r for r in pool.map(run, cases) if r is not None]
        pairs = sum(int(r[0].split(":")[1]) for r in results)
        problems = [p for r in results for p in r[1:]]
        self.assertEqual(problems, [], f"{len(problems)} of {pairs} (case, compliant change) pairs failed")
        return len(results), pairs

    def test_every_way_to_follow_a_drain_note_reaches_the_window_in_chosen_cases(self) -> None:
        answer, inflight = "PARSING_DRAIN_ANSWER_SECONDS", "PARSING_DRAIN_INFLIGHT_SECONDS"
        cases = [
            ({"drain": {"delaySeconds": 0}}, {}),
            ({"drain": {"delaySeconds": 10}}, {}),
            ({"drain": {"delaySeconds": 0}, "extraEnv": [plain("PARSING_DRAIN_DELAY_SECONDS", 5)]}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 0}}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 10}, "extraEnv": [plain("PARSING_DRAIN_DELAY_SECONDS", 5)]}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 10}}, {}),
            ({"terminationGracePeriodSeconds": 60, "drain": {"delaySeconds": 10, "inflightSeconds": 20}}, {}),
            ({"drain": {"delaySeconds": 10, "inflightSeconds": 80}}, {}),
            ({"drain": {"delaySeconds": 10, "answerSeconds": 70}}, {}),
            ({"drain": {"delaySeconds": 0, "answerSeconds": 3}}, {}),
            ({"drain": {"delaySeconds": 10}, "extraEnv": [hidden_entry(answer)]}, {answer: "70"}),
            ({"drain": {"delaySeconds": 10}, "extraEnv": [hidden_entry(inflight)]}, {inflight: "80"}),
            ({"drain": {"delaySeconds": ""}, "extraEnv": [hidden_entry(answer)]}, {answer: "70"}),
            ({"terminationGracePeriodSeconds": 70, "drain": {"delaySeconds": 10}, "extraEnv": [hidden_entry(answer)]}, {answer: "70"}),
            ({"drain": {"delaySeconds": 10}, "extraEnv": [hidden_entry(answer)]}, {answer: "90"}),
            ({"drain": {"delaySeconds": 5}, "extraEnv": [hidden_entry(answer)]}, {answer: "75"}),
            # The answer window and the in-flight bound must fit each other too, wherever each lives.
            ({"drain": {"delaySeconds": 10, "inflightSeconds": 20}, "extraEnv": [hidden_entry(answer)]}, {answer: "70"}),
            ({"drain": {"delaySeconds": 10, "answerSeconds": 70}, "extraEnv": [hidden_entry(inflight)]}, {inflight: "20"}),
            ({"drain": {"delaySeconds": 10, "answerSeconds": 70}, "extraEnv": [plain(inflight, 20)]}, {}),
            # parsing.drain's answer window hidden behind a smaller extraEnv one: the figure must hold for either.
            ({"drain": {"delaySeconds": 10, "answerSeconds": 70}, "extraEnv": [plain(answer, 20)]}, {}),
        ]
        cases = [({"enabled": True, "drain": {}, "extraEnv": [], **json.loads(json.dumps(c))}, h) for c, h in cases]
        noted, pairs = self.assert_every_way_to_follow_reaches_the_window(cases)
        self.assertGreaterEqual(noted, 15)
        print(f"chosen: {len(cases)} cases, {noted} with a drain note, {pairs} (case, compliant change) pairs")

    def test_every_way_to_follow_a_drain_note_reaches_the_window_in_drawn_cases(self) -> None:
        # Property, seeded: grace, readiness period, and each drain value unset, in parsing.drain, in a plain extraEnv
        # entry, or in a valueFrom entry whose number only the pod knows.
        import random

        cases = [draw_drain_case(random.Random(seed)) for seed in range(400)]
        noted, pairs = self.assert_every_way_to_follow_reaches_the_window(cases)
        self.assertGreaterEqual(noted, 100, "too few cases showed a drain note")
        print(f"drawn: {len(cases)} cases, {noted} with a drain note, {pairs} (case, compliant change) pairs")

    def test_a_note_names_no_grace_figure_while_a_drain_value_is_unread(self) -> None:
        # The grace the window needs depends on the answer window, which a valueFrom entry hides: the note gives the
        # rule, which the operator applies to the value they write in, and no figure that could be too short.
        args = (
            "--set", "parsing.drain.delaySeconds=10", "--set", "parsing.terminationGracePeriodSeconds=70",
            "--set", "parsing.extraEnv[0].name=PARSING_DRAIN_ANSWER_SECONDS",
            "--set", "parsing.extraEnv[0].valueFrom.configMapKeyRef.name=drain",
            "--set", "parsing.extraEnv[0].valueFrom.configMapKeyRef.key=seconds",
        )
        text = " ".join(notes(*args).split())
        self.assertIn("are refused", text)
        self.assertIn(f"at least {WINDOW} s + 30 s +", text)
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
