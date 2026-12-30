"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

The app Deployment runs replicaCount pods. replicaRange hands the count to a controller outside the chart: a helm
upgrade then renders the count the Deployment has, and a render without the cluster leaves spec.replicas unset, so
neither resets the count that controller chose. What depends on the pod count follows the range, not replicaCount:
the disruption budget from its min; the ReadWriteMany check, PIPESHUB_APP_MAX_REPLICAS and the code sandbox's share
of an external Docker daemon from its max. A build of the chart can set the range in its
templates instead (pipeshub-ai.hooks.replicaRange in _edition.tpl, {} here); the chart never renders a value as a
template.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from chart_probe import empty_hooks, probe_chart, render as probe_render
from test_node_logging import CHART, SECRETS

APP = "ci-pipeshub-ai"
PRESETS = {"values.yaml": "default", "values-local.yaml": "local", "values-cloud.yaml": "cloud", "values-eks.yaml": "eks",
           "values-gke.yaml": "gke", "values-aks.yaml": "aks"}


def render(*args: str, chart: Path = CHART) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(chart), *SECRETS, *args], capture_output=True, text=True,
                          timeout=120, check=False)


class chart_with_edition_range:
    """A copy of the chart whose _edition.tpl returns {"min": 2, "max": probe.max}, or {} while probe.max is unset,
    and, with probe.broken set, text that is not JSON."""

    def __enter__(self) -> Path:
        self._dir = tempfile.TemporaryDirectory()
        chart = Path(self._dir.name) / "pipeshub-ai"
        shutil.copytree(CHART, chart, symlinks=True)
        stub_hooks = ("pipeshub-ai.hooks.replicaRange", "pipeshub-ai.hooks.appAutoscaling")
        others = empty_hooks(chart, except_=stub_hooks)  # every other hook the build's _edition.tpl has, read before it is replaced
        (chart / "templates" / "_edition.tpl").write_text(others +
            '{{- define "pipeshub-ai.hooks.replicaRange" -}}{{- $p := .Values.probe | default dict -}}'
            '{{- if $p.broken -}}two to six{{- else if $p.max -}}{{- dict "min" 2 "max" $p.max | toJson -}}'
            '{{- else -}}{}{{- end -}}{{- end -}}\n{{- define "pipeshub-ai.hooks.appAutoscaling" -}}{{- end -}}\n', encoding="utf-8")
        return chart

    def __exit__(self, *_: object) -> None:
        self._dir.cleanup()


def docs(*args: str, chart: Path = CHART) -> list[dict[str, Any]]:
    done = render(*args, chart=chart)
    assert done.returncode == 0, done.stderr
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def yaml_docs(done: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    assert done.returncode == 0, done.stderr
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def app(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    return next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)


def env(deployment: dict[str, Any], name: str) -> Any:
    container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai")
    return next(e.get("value") for e in container["env"] if e["name"] == name)


def preset_args(preset: str) -> list[str]:
    return [] if preset == "values.yaml" else ["-f", str(CHART / preset)]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ReplicaRange(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_every_preset_runs_replica_count_pods_and_names_itself(self) -> None:
        for preset, name in PRESETS.items():
            with self.subTest(preset=preset):
                values = yaml.safe_load((CHART / preset).read_text())
                self.assertEqual(values["preset"], name)
                self.assertNotIn("autoscaling", values)
                rendered = docs(*preset_args(preset))
                deployment = app(rendered)
                self.assertEqual(deployment["spec"]["replicas"], values["replicaCount"])
                self.assertEqual(env(deployment, "PIPESHUB_APP_MAX_REPLICAS"), str(values["replicaCount"]))
                self.assertFalse([d for d in rendered if d["kind"] == "HorizontalPodAutoscaler"])

    def test_a_range_of_your_own_keeps_the_count_the_deployment_has(self) -> None:
        """Handing the count to a controller you run must not reset it: 3 pods stay 3 on the upgrade that sets the range."""
        args = ("--set", "replicaCount=1", "--set-string", "replicaRange.min=2", "--set-string", "replicaRange.max=5")
        with probe_chart() as chart:
            live = app(yaml_docs(probe_render(chart, *args, "--set", "probe.liveReplicas=3", upgrade=True)))
            first = app(yaml_docs(probe_render(chart, *args)))
        self.assertEqual(live["spec"]["replicas"], 3)
        # A first install, or helm template / Argo CD / Flux (no cluster to read): no count at all, so a GitOps sync
        # does not set the pods back to replicaCount under the controller.
        self.assertNotIn("replicas", first["spec"])
        self.assertEqual(env(live, "PIPESHUB_APP_MAX_REPLICAS"), "5")
        # A live Deployment scaled to zero keeps zero.
        with probe_chart() as chart:
            zero = app(yaml_docs(probe_render(chart, *args, "--set", "probe.liveReplicas=0", upgrade=True)))
        self.assertEqual(zero["spec"]["replicas"], 0)

    def test_replica_count_is_unused_with_a_range(self) -> None:
        """With a range, only the range sizes the release: a replicaCount above max does not raise the external
        daemon cap's count or PIPESHUB_APP_MAX_REPLICAS, and one below min does not lower the ReadWriteMany check."""
        deployment = app(docs("--set", "replicaCount=9", "--set-string", "replicaRange.min=1", "--set-string", "replicaRange.max=2"))
        self.assertEqual(env(deployment, "PIPESHUB_APP_MAX_REPLICAS"), "2")
        self.assertNotIn("replicas", deployment["spec"])

    def test_a_value_is_never_rendered_as_a_template(self) -> None:
        # Rendered, these would be the valid range 2 to 4; as values they are text, and refused.
        done = render("--set-json", 'replicaRange.min="{{ 2 }}"', "--set-json", 'replicaRange.max="{{ 4 }}"')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("whole number of pods", done.stderr)

    def test_a_range_the_chart_sets_leaves_the_pod_count_to_its_controller(self) -> None:
        with chart_with_edition_range() as chart:
            on = app(docs("--set", "replicaCount=2", "--set", "probe.max=8", chart=chart))
            self.assertNotIn("replicas", on["spec"])
            self.assertEqual(env(on, "PIPESHUB_APP_MAX_REPLICAS"), "8")
            # {} is no range: replicaCount pods, and replicaRange applies.
            off = app(docs("--set", "replicaCount=3", chart=chart))
            self.assertEqual(off["spec"]["replicas"], 3)
            both = render("--set", "probe.max=4", "--set-string", "replicaRange.min=2", "--set-string", "replicaRange.max=4", chart=chart)
            self.assertNotEqual(both.returncode, 0)
            self.assertIn("leave replicaRange empty", both.stderr)
            bad = render("--set", "probe.broken=true", chart=chart)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("must return JSON", bad.stderr)

    def test_the_read_write_many_check_follows_the_range_ceiling(self) -> None:
        """The controller may run up to max pods on the one volume: a 1..3 range on ReadWriteOnce is refused (the
        extra pods would stay Pending on Multi-Attach), a 1..1 range is not."""
        rwo = ["--set", "persistence.accessModes={ReadWriteOnce}", "--set", "replicaCount=1"]
        self.assertEqual(render(*rwo).returncode, 0)
        for low in ("1", "2"):
            with self.subTest(min=low):
                done = render(*rwo, "--set-string", f"replicaRange.min={low}", "--set-string", "replicaRange.max=3")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("effective replicas: 3", done.stderr)
        # The local preset (replicaCount 1, ReadWriteOnce; SECRETS sets ReadWriteMany, so put the preset's back).
        local = render("-f", str(CHART / "values-local.yaml"), "--set", "persistence.accessModes={ReadWriteOnce}",
                       "--set-string", "replicaRange.min=1", "--set-string", "replicaRange.max=3")
        self.assertNotEqual(local.returncode, 0)
        self.assertIn("ReadWriteMany", local.stderr)
        self.assertEqual(render(*rwo, "--set-string", "replicaRange.min=1", "--set-string", "replicaRange.max=1").returncode, 0)

    def test_an_unusable_range_is_refused(self) -> None:
        cases = {
            ("replicaRange.min=2",): "are set together",
            ("replicaRange.max=2",): "are set together",
            ("replicaRange.min=two", "replicaRange.max=3"): "whole number of pods",
            ("replicaRange.min=1.5", "replicaRange.max=3"): "whole number of pods",
            ("replicaRange.min=0", "replicaRange.max=3"): "at least one pod",
            ("replicaRange.min=4", "replicaRange.max=3"): "is above replicaRange.max",
        }
        for settings, message in cases.items():
            with self.subTest(settings=settings):
                args = [a for s in settings for a in ("--set-json", f"{s.split('=')[0]}={json.dumps(s.split('=')[1])}")]
                done = render(*args)
                self.assertNotEqual(done.returncode, 0, done.stdout[-300:])
                self.assertIn(message, done.stderr)


def notes(*args: str, chart: Path = CHART, upgrade: bool = False) -> str:
    """NOTES.txt as an install prints it (helm template skips it): a copy of the chart renders it as a manifest field."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "chart"
        shutil.copytree(chart, copy, symlinks=True)
        text = (copy / "templates" / "NOTES.txt").read_text(encoding="utf-8")
        (copy / "templates" / "NOTES.txt").unlink()
        (copy / "templates" / "_zz_notes.tpl").write_text('{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
        (copy / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")
        done = probe_render(copy, *args, "--show-only", "templates/zz-notes.yaml", upgrade=upgrade)
        assert done.returncode == 0, done.stderr
    return yaml.safe_load(done.stdout)["notes"]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class AutoscalerLossIsCalledOut(unittest.TestCase):
    """A build without an application autoscaler must say so when an upgrade takes one away: the HorizontalPodAutoscaler
    an earlier chart created (read from the cluster) or autoscaling.* values (set by the user)."""

    ON = ("--set", "autoscaling.enabled=true", "--set", "autoscaling.minReplicas=2", "--set", "autoscaling.maxReplicas=6")
    HPA = ("--set", "probe.hpa=true")

    def warned(self, text: str) -> bool:
        return "WARNING: this chart does not autoscale the application" in text

    def test_a_release_that_has_the_chart_hpa_is_told_it_goes(self) -> None:
        """The common path: the HPA came from the chart's own defaults, so no autoscaling.* value is set."""
        with probe_chart() as chart:
            text = notes(*self.HPA, chart=chart, upgrade=True)
        self.assertTrue(self.warned(text), text)
        for phrase in ("deletes the HorizontalPodAutoscaler", "replicaCount pods", "replicaRange.min and replicaRange.max",
                       "helm template"):
            self.assertIn(phrase, text)
        self.assertNotIn("values are set, and ignored", text)

    def test_a_release_that_drops_the_hpa_and_sets_a_range_is_told_the_count_it_keeps(self) -> None:
        """The upgrade the README gives: the chart HPA goes and replicaRange is set in the same upgrade, so the Deployment
        keeps its live pod count; replicaCount is unused and the notes must not say the app runs it."""
        with probe_chart() as chart:
            text = notes(*self.HPA, "--set-string", "replicaRange.min=1", "--set-string", "replicaRange.max=1",
                         chart=chart, upgrade=True)
        self.assertTrue(self.warned(text), text)
        self.assertIn("deletes the HorizontalPodAutoscaler", text)
        self.assertNotIn("runs replicaCount pods", text)
        self.assertNotIn("set\nreplicaRange.min and replicaRange.max", text)
        self.assertIn("replicaRange is set, so replicaCount is unused", text)

    def test_values_the_chart_ignores_are_called_out(self) -> None:
        with probe_chart() as chart:
            text = notes(*self.ON, chart=chart)
        self.assertTrue(self.warned(text), text)
        self.assertIn("values are set, and ignored", text)
        self.assertNotIn("deletes the HorizontalPodAutoscaler", text)

    def test_nothing_to_say_without_an_autoscaler_or_values(self) -> None:
        with probe_chart() as chart:
            self.assertFalse(self.warned(notes(chart=chart, upgrade=True)))
            self.assertFalse(self.warned(notes("--set", "autoscaling.enabled=false", chart=chart, upgrade=True)))
            # Not an HPA this release owns (another release's, or one an operator made): the upgrade leaves it alone.
            self.assertFalse(self.warned(notes(*self.HPA, "--set", "probe.hpaRelease=other", chart=chart, upgrade=True)))
            # An install has nothing to lose.
            self.assertFalse(self.warned(notes(*self.HPA, chart=chart)))

    def test_a_build_with_its_own_autoscaler_does_not_warn(self) -> None:
        with probe_chart() as chart:
            self.assertFalse(self.warned(notes(*self.ON, *self.HPA, "--set", "probe.autoscaler=true", chart=chart, upgrade=True)))

    def test_the_build_as_shipped_follows_its_hook(self) -> None:
        """Whichever build this is, the notes warn about autoscaling.* exactly when its hook says it has no autoscaler."""
        text = notes(*self.ON)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "chart"
            shutil.copytree(CHART, copy, symlinks=True)
            (copy / "templates" / "zz-hook.yaml").write_text('hook: {{ include "pipeshub-ai.hooks.appAutoscaling" . | quote }}\n', encoding="utf-8")
            done = render(*self.ON, "--show-only", "templates/zz-hook.yaml", chart=copy)
        self.assertEqual(done.returncode, 0, done.stderr)
        has_autoscaler = yaml.safe_load(done.stdout)["hook"] == "true"
        self.assertEqual(self.warned(text), not has_autoscaler, text)
        # The hook is not a free-standing claim: it is "true" exactly when this build's chart renders an application
        # HorizontalPodAutoscaler for autoscaling.enabled=true, so a wrong hook (either way) fails here.
        renders_hpa = any(d["kind"] == "HorizontalPodAutoscaler" for d in docs(*self.ON))
        self.assertEqual(has_autoscaler, renders_hpa, "hooks.appAutoscaling disagrees with what the chart renders")



@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class IngressLossIsCalledOut(unittest.TestCase):
    """values-cloud.yaml used to turn the Ingress on: an upgrade that takes it away must say so."""

    HOST = ("-f", str(CHART / "values-cloud.yaml"), "--set", "ingress.hosts[0].host=p.example.com",
            "--set", "ingress.hosts[0].paths[0].path=/")
    OURS = ("--set", "probe.ingressRelease=ci")

    def warned(self, *args: str, upgrade: bool = True) -> bool:
        with probe_chart() as chart:
            return "this upgrade deletes the release's Ingress" in notes(*args, chart=chart, upgrade=upgrade)

    def test_an_upgrade_that_drops_the_ingress_says_so(self) -> None:
        self.assertTrue(self.warned(*self.HOST, *self.OURS))

    def test_nothing_to_say_when_no_ingress_is_lost(self) -> None:
        self.assertFalse(self.warned(*self.HOST, *self.OURS, "--set", "ingress.enabled=true"))
        self.assertFalse(self.warned(*self.HOST))
        # Someone else's Ingress of that name: the upgrade leaves it alone.
        self.assertFalse(self.warned(*self.HOST, "--set", "probe.ingressRelease=other"))
        self.assertFalse(self.warned(*self.HOST, *self.OURS, upgrade=False))


class ChartProbeWithoutBuildHooks(unittest.TestCase):
    """A chart without an _edition.tpl (a build that ships no hooks) still gets its probe: an extra template file whose
    defines Helm loads last, and no hooks to answer."""

    def test_the_probe_is_added_beside_the_templates_when_there_is_no_edition_file(self) -> None:
        import chart_probe

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "pipeshub-ai"
            shutil.copytree(CHART, bare, symlinks=True)
            (bare / "templates" / "_edition.tpl").unlink()
            self.assertEqual(empty_hooks(bare), "")
            real = chart_probe.CHART
            chart_probe.CHART = bare
            try:
                with probe_chart() as chart:
                    self.assertFalse((chart / "templates" / "_edition.tpl").exists())
                    self.assertEqual((chart / "templates" / "_a.tpl").read_text(encoding="utf-8"), chart_probe.PROBE)
            finally:
                chart_probe.CHART = real


if __name__ == "__main__":
    unittest.main()
