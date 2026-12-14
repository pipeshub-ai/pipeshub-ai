"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The app's liveness probe asks the shallow /api/v1/health/live only when the image says it has the
route (`live-probes` in image.capabilities); otherwise it asks the deep /api/v1/health, as it always
did, so an image without the route is never probed on it. An explicit healthCheck.livenessProbe.path
wins either way. Readiness and the startup probe stay on the deep route.
"""

import shutil
import subprocess
import unittest

from test_netpol import notes
from test_node_logging import CHART, app_container, render
from test_security_profile import DEFAULT

DEEP = "/api/v1/health"
LIVE = "/api/v1/health/live"
DEFAULT_CAPS = ("sandbox-broker", "secret-key-file", "agent-harness")


SINGLE = tuple(DEFAULT)


def caps(*names: str) -> str:
    """An image.capabilities --set argument (helm needs the commas escaped)."""
    return "image.capabilities=" + "\\,".join(names)


def probe_paths(*args: str) -> dict[str, str]:
    container = app_container(render(*args))
    return {
        name: container[name]["httpGet"]["path"]
        for name in ("startupProbe", "readinessProbe", "livenessProbe")
    }


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class AppProbes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_liveness_path_follows_the_image_capability(self) -> None:
        deep = {"startupProbe": DEEP, "readinessProbe": DEEP, "livenessProbe": DEEP}
        # The chart's default capabilities do not list live-probes: nothing changes by itself.
        self.assertEqual(probe_paths(), deep)
        self.assertEqual(probe_paths("--set", caps("none")), deep)
        # An image that lists it: only liveness moves.
        self.assertEqual(
            probe_paths("--set", caps(*DEFAULT_CAPS, "live-probes")), {**deep, "livenessProbe": LIVE}
        )

    def test_an_explicit_liveness_path_wins_either_way(self) -> None:
        for names in (DEFAULT_CAPS, (*DEFAULT_CAPS, "live-probes")):
            for path in (LIVE, DEEP):
                with self.subTest(capabilities=names, path=path):
                    paths = probe_paths(
                        "--set", caps(*names), "--set", f"healthCheck.livenessProbe.path={path}"
                    )
                    self.assertEqual(paths["livenessProbe"], path)
                    self.assertEqual(paths["readinessProbe"], DEEP)
                    self.assertEqual(paths["startupProbe"], DEEP)

    def test_a_padded_or_empty_path_is_normalised(self) -> None:
        """Surrounding spaces are trimmed; an empty, blank or null path falls back to the capability rule."""
        padded = probe_paths("--set-string", f"healthCheck.livenessProbe.path= {LIVE} ")
        self.assertEqual(padded["livenessProbe"], LIVE)
        for value in ("", "  "):
            self.assertEqual(
                probe_paths("--set-string", f"healthCheck.livenessProbe.path={value}")["livenessProbe"], DEEP
            )
        self.assertEqual(
            probe_paths("--set", caps(*DEFAULT_CAPS, "live-probes"), "--set-string", "healthCheck.livenessProbe.path=  ")[
                "livenessProbe"
            ],
            LIVE,
        )

    def test_notes_say_why_liveness_is_deep_and_warn_about_a_live_path_without_the_capability(self) -> None:
        flat = lambda text: " ".join(text.split())  # noqa: E731
        without = caps(*DEFAULT_CAPS)
        deep = flat(notes(*SINGLE, "--set", without))
        self.assertIn("app liveness probe asks the deep /api/v1/health", deep)
        explicit = flat(notes(*SINGLE, "--set", without, "--set", f"healthCheck.livenessProbe.path={LIVE}"))
        self.assertIn("restarts in a loop", explicit)
        self.assertNotIn("asks the deep", explicit)
        # An explicit deep path is a choice, and an image that has the route needs no note.
        self.assertNotIn("live-probes", flat(notes(*SINGLE, "--set", without, "--set", f"healthCheck.livenessProbe.path={DEEP}")))
        self.assertNotIn("app liveness probe", flat(notes(*SINGLE, "--set", caps(*DEFAULT_CAPS, "live-probes"))))

    @unittest.skip("enabled by the release that adds live-probes to the default image.capabilities")
    def test_a_live_path_needs_the_capability(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            probe_paths("--set", f"healthCheck.livenessProbe.path={LIVE}")
        self.assertIn("image.capabilities", raised.exception.stderr)

    def test_liveness_timing_tolerates_a_starved_node(self) -> None:
        probe = app_container(render())["livenessProbe"]
        self.assertEqual(
            {k: probe[k] for k in ("initialDelaySeconds", "periodSeconds", "timeoutSeconds", "failureThreshold")},
            {"initialDelaySeconds": 120, "periodSeconds": 15, "timeoutSeconds": 10, "failureThreshold": 10},
        )  # see test_rollout_availability.py


if __name__ == "__main__":
    unittest.main()
