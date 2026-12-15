"""A copy of the chart with its cluster reads answered from values, for tests.

The upgrade check reads the release's live Kafka StatefulSet with `lookup`, which `helm template` cannot do. The read
is a named define (pipeshub-ai.live.kafkaStatefulSet), so a test can hand the real templates a chosen answer: this
module adds a template file that redefines it from `.Values.probe`, and the test renders the whole chart with
`--is-upgrade`, so the check runs exactly where the chart wires it. The extra file's path sorts last in Helm's load
order, so its define wins.

probe.kafka=true   the release has a Kafka StatefulSet
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from test_node_logging import CHART, SECRETS

PROBE = r"""
{{- define "pipeshub-ai.live.kafkaStatefulSet" -}}
{{- if (.Values.probe).kafka -}}{{- dict "metadata" (dict "name" "ci-pipeshub-ai-kafka") | toJson -}}{{- else -}}{}{{- end -}}
{{- end -}}
"""

# Bitnami's MongoDB subchart refuses an upgrade render without this.
UPGRADE_SECRETS = [*SECRETS, "--set", "mongodb.auth.replicaSetKey=ci-key"]


class probe_chart:
    def __enter__(self) -> Path:
        self._dir = tempfile.TemporaryDirectory()
        chart = Path(self._dir.name) / "pipeshub-ai"
        shutil.copytree(CHART, chart, symlinks=True)
        (chart / "templates" / "_a.tpl").write_text(PROBE, encoding="utf-8")
        return chart

    def __exit__(self, *_: object) -> None:
        self._dir.cleanup()


def render(chart: Path, *args: str, upgrade: bool = False) -> subprocess.CompletedProcess[str]:
    secrets = UPGRADE_SECRETS if upgrade else SECRETS
    return subprocess.run(["helm", "template", "ci", str(chart), *secrets, *(["--is-upgrade"] if upgrade else []), *args],
                          capture_output=True, text=True, timeout=120, check=False)
