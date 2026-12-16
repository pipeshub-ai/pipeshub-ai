"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_parsing_liveness_probes.py'

The parsing pod's probes. Liveness asks the shallow ``/health/live`` only when the image can answer it, because an
image without the route answers 404 and the kubelet restarts the pod in a loop (the chart can be upgraded ahead of
its image, or run with a pinned older image).

- the liveness path follows ``image.capabilities``: without ``live-probes`` the deep ``/health``, with it
  ``/health/live``. An explicit path wins either way. Startup stays ``/health`` and readiness stays ``/health/ready``.
- once the default capability list names ``live-probes``, a live path without the capability is refused.
  Pending until then.

Renders the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import shutil
import unittest
from typing import Any

from test_netpol import notes
from test_node_logging import CHART
from test_security_profile import DEFAULT, containers, render, workload

# The guard mode is stated: an empty one is deny, which needs the pod network listed.
PARSING = ["--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log"]
WITHOUT = ["--set", "image.capabilities=sandbox-broker\\,secret-key-file\\,agent-harness"]
WITH = ["--set", "image.capabilities=sandbox-broker\\,live-probes"]
LEGACY = ["--set", "image.capabilities=none"]


def probes(*args: str) -> dict[str, str]:
    """The path each parsing probe asks."""
    docs = render(CHART, *DEFAULT, *PARSING, *args)
    (pod,) = containers(workload(docs, "-parsing")).values()
    return {name: pod[f"{name}Probe"]["httpGet"]["path"] for name in ("startup", "readiness", "liveness")}


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ParsingProbes(unittest.TestCase):
    def test_liveness_path_follows_the_image_capability(self) -> None:
        """an image that lacks the route keeps the deep liveness path; one that has it gets the shallow path."""
        self.assertEqual(probes(*WITHOUT), {"startup": "/health", "readiness": "/health/ready", "liveness": "/health"})
        self.assertEqual(probes(*LEGACY)["liveness"], "/health")
        self.assertEqual(probes(*WITH), {"startup": "/health", "readiness": "/health/ready", "liveness": "/health/live"})
        self.assertEqual(probes()["liveness"], "/health", "the chart's default capability list does not name live-probes yet")

    def test_an_explicit_liveness_path_wins_either_way(self) -> None:
        explicit: Any = "parsing.healthCheck.livenessProbe.path"
        self.assertEqual(probes(*WITH, "--set", f"{explicit}=/health")["liveness"], "/health")
        self.assertEqual(probes(*WITHOUT, "--set", f"{explicit}=/health/live")["liveness"], "/health/live")

    def test_notes_say_why_liveness_is_deep_and_warn_about_a_live_path_without_the_capability(self) -> None:
        deep = notes(*DEFAULT, *PARSING, *WITHOUT)
        self.assertIn("asks the deep /health", " ".join(deep.split()))
        self.assertIn("live-probes", deep)
        live_without = notes(*DEFAULT, *PARSING, *WITHOUT, "--set", "parsing.healthCheck.livenessProbe.path=/health/live")
        self.assertIn("restarts in a loop", " ".join(live_without.split()))
        quiet = notes(*DEFAULT, *PARSING, *WITH)
        self.assertNotIn("liveness probe", quiet)
        self.assertNotIn("parsing liveness probe", notes(*DEFAULT, *WITHOUT), "no parsing, no parsing probe notes")

    @unittest.skip("enabled by the capability PR that adds live-probes to the default image.capabilities")
    def test_a_live_path_needs_the_capability(self) -> None:
        """from that release the render refuses a live path when image.capabilities lacks live-probes."""
        with self.assertRaises(Exception) as caught:
            render(CHART, *DEFAULT, *PARSING, *WITHOUT, "--set", "parsing.healthCheck.livenessProbe.path=/health/live")
        self.assertIn("image.capabilities", str(getattr(caught.exception, "stderr", caught.exception)))


if __name__ == "__main__":
    unittest.main()
