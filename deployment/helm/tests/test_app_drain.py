"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_app_drain.py'

An app pod removed by a node drain or an eviction must not refuse requests. The Service and the load balancer keep
routing to it for a few seconds after it is told to stop, and at SIGTERM the process monitor stops the query service (search) while Node still accepts, so those requests
failed with a 503 while the other pod was healthy. The chart therefore sleeps in a preStop hook (the pod keeps serving) before
SIGTERM, holds that sleep and the app's own drain (about 280 s) in the grace period, and keeps a disruption budget that
lets one of two pods leave at a time.
"""

import shutil
import subprocess
import unittest

import yaml

from test_node_logging import APP, CHART, SECRETS, app_container, render
from test_parsing_drain import notes

# The app's own drain on stop: shutdownTaskTimeout 240 plus the process monitor's stop sequence.
APP_DRAIN_SECONDS = 280


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class AppDrain(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_app_keeps_serving_before_sigterm_so_endpoints_drain_first(self) -> None:
        command = app_container(render())["lifecycle"]["preStop"]["exec"]["command"]
        self.assertEqual(command[0], "sleep")
        self.assertGreaterEqual(int(command[1]), 15)

    def test_grace_period_holds_the_sleep_and_the_apps_drain(self) -> None:
        deployment = render()
        sleep = int(app_container(deployment)["lifecycle"]["preStop"]["exec"]["command"][1])
        grace = deployment["spec"]["template"]["spec"]["terminationGracePeriodSeconds"]
        self.assertGreaterEqual(grace, sleep + APP_DRAIN_SECONDS)

    def test_an_explicit_older_grace_period_shortens_the_sleep_to_fit_the_drain(self) -> None:
        deployment = render("--set", "terminationGracePeriodSeconds=295")
        sleep = int(app_container(deployment)["lifecycle"]["preStop"]["exec"]["command"][1])
        self.assertEqual(sleep, 295 - APP_DRAIN_SECONDS)

    def test_a_grace_period_with_no_room_renders_no_sleep(self) -> None:
        self.assertNotIn("lifecycle", app_container(render("--set", "terminationGracePeriodSeconds=280")))

    def sleep_at(self, timeout: str, grace: int) -> int:
        deployment = render("--set-string", f"config.shutdownTaskTimeout={timeout}", "--set", f"terminationGracePeriodSeconds={grace}")
        return int(app_container(deployment)["lifecycle"]["preStop"]["exec"]["command"][1])

    def test_the_drain_reads_the_timeout_as_the_process_monitor_does(self) -> None:
        """process_monitor.sh reads SHUTDOWN_TASK_TIMEOUT as a float (decimal point, exponent, "_" between digits, blanks), so
        a string such as "240.5" is a 280 s drain there; Helm's int alone makes it 0, which would leave the sleep 20 s too long."""
        for timeout in ("240.5", "2.4e2", "2_40", " 240 "):
            with self.subTest(timeout=timeout):
                self.assertEqual(self.sleep_at(timeout, 295), 295 - APP_DRAIN_SECONDS)

    def test_an_unreadable_or_negative_timeout_is_the_monitors_20_s_default(self) -> None:
        # The monitor falls back to 20 s, so its drain is max(40, 20 + 20) + 20 = 60 s.
        # The monitor trims ASCII blanks only, so a no-break space makes the value unreadable there too.
        for timeout in ("soon", "-5", "inf", "\u00a0240"):
            with self.subTest(timeout=timeout):
                self.assertEqual(self.sleep_at(timeout, 70), 10)

    def test_notes_name_the_grace_period_that_fits_the_asked_sleep(self) -> None:
        text = notes("--set", "preStopSleepSeconds=60")
        self.assertIn("WARNING: terminationGracePeriodSeconds (330)", text)
        self.assertIn("at least 340", text)
        text = notes("--set", "config.shutdownTaskTimeout=300")
        self.assertIn("at least 360", text)
        self.assertNotIn("WARNING: terminationGracePeriodSeconds", notes())

    def test_sleep_can_be_turned_off(self) -> None:
        self.assertNotIn("lifecycle", app_container(render("--set", "preStopSleepSeconds=0")))

    def test_two_app_pods_have_a_budget_that_lets_one_leave(self) -> None:
        out = subprocess.run(
            ["helm", "template", "ci", str(CHART), *SECRETS, "--set", "replicaCount=2"],
            check=True, capture_output=True, text=True,
        ).stdout
        docs = [d for d in yaml.safe_load_all(out) if d]
        budgets = [
            d for d in docs
            if d["kind"] == "PodDisruptionBudget"
            and d["spec"]["selector"]["matchLabels"].get("app.kubernetes.io/component") == "main"
        ]
        self.assertEqual(len(budgets), 1)
        self.assertEqual(budgets[0]["spec"]["maxUnavailable"], 1)
        self.assertNotIn("minAvailable", budgets[0]["spec"])
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
        self.assertEqual(deployment["spec"]["replicas"], 2)


PROCESS_MONITOR = CHART.parents[1] / "process_monitor.sh"


class StopOrder(unittest.TestCase):
    def test_the_monitor_stops_the_query_service_before_node(self) -> None:
        """Why the app needs the sleep: the query service (search) is stopped at SIGTERM while Node still accepts."""
        cleanup = PROCESS_MONITOR.read_text().split("cleanup() {", 1)[1].split("\n}", 1)[0]
        self.assertLess(cleanup.index('stop_and_wait "$AGENT_HARNESS_WORKER_PID" "$QUERY_PID"'), cleanup.index('kill "$NODEJS_PID"'))


if __name__ == "__main__":
    unittest.main()
