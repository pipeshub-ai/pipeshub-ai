"""A copy of the chart with its cluster reads and build hooks answered from values, for tests.

The upgrade checks read the release's live objects with `lookup`, which `helm template` cannot do. Each read is a named
define (pipeshub-ai.live.*), and a build's hooks are named defines too (pipeshub-ai.hooks.*), so a test can hand the
real templates a chosen answer: this module adds a template file that redefines them from `.Values.probe`, and the
test renders the whole chart with `--is-upgrade`, so the checks run exactly where the chart wires them. It replaces the build's _edition.tpl, where the hooks are
defined, so its defines are the only ones.

probe.kafka=true             the release has a Kafka StatefulSet
probe.cluster=true           the render can read a cluster (a real `helm install`, not a plain `helm template`)
probe.noList=true            the reader may get a Deployment but not list them
probe.liveReplicas=N         the app Deployment has N replicas
probe.hpa=true               the release owns an app HorizontalPodAutoscaler (probe.hpaRelease names another release)
probe.ingressRelease=<name>  the app's Ingress exists and belongs to that release
probe.autoscaler=true        this build ships an application autoscaler
probe.secrets.<name>.<key>   the namespace has that Secret key (plain text here)
probe.owned.<name>=true      that Secret carries this release's Helm ownership annotations
probe.keep.<name>=true       that Secret carries helm.sh/resource-policy: keep
probe.external.<name>=true   that Secret carries External Secrets' marks
probe.otherNamespace.<name>=true  its ownership annotations name another namespace
probe.ownerKind.<name>=<kind>    it has an owner of that kind, probe.ownerName.<name> (default the chart's ExternalSecret)
probe.externalSecret=release|keep|theirs  the live ExternalSecret: this release's, that with keep, or someone else's
probe.hookMax=N              this build's pod range is 2 to N (hooks.replicaRange)
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from test_node_logging import CHART, SECRETS

PROBE = r"""
{{- define "pipeshub-ai.live.kafkaStatefulSet" -}}
{{- if (.Values.probe).kafka -}}{{- dict "metadata" (dict "name" "ci-pipeshub-ai-kafka") | toJson -}}{{- else -}}{}{{- end -}}
{{- end -}}
{{- define "pipeshub-ai.live.cluster" -}}{{- if (.Values.probe).noList -}}{{- fail "may not list Deployments" -}}{{- end -}}{{- if (.Values.probe).cluster -}}true{{- end -}}{{- end -}}
{{- define "pipeshub-ai.live.appDeployment" -}}
{{- if hasKey (.Values.probe | default dict) "liveReplicas" -}}{{- dict "spec" (dict "replicas" (.Values.probe.liveReplicas | int)) | toJson -}}{{- else -}}{}{{- end -}}
{{- end -}}
{{- define "pipeshub-ai.live.appHpa" -}}
{{- if (.Values.probe).hpa -}}
{{- dict "metadata" (dict "annotations" (dict "meta.helm.sh/release-name" (.Values.probe.hpaRelease | default .Release.Name) "meta.helm.sh/release-namespace" .Release.Namespace)) | toJson -}}
{{- else -}}{}{{- end -}}
{{- end -}}
{{- define "pipeshub-ai.live.appIngress" -}}
{{- with (.Values.probe).ingressRelease -}}
{{- dict "metadata" (dict "annotations" (dict "meta.helm.sh/release-name" . "meta.helm.sh/release-namespace" $.Release.Namespace)) | toJson -}}
{{- else -}}{}{{- end -}}
{{- end -}}
{{- define "pipeshub-ai.live.secret" -}}
{{- $data := dict -}}
{{- range $key, $value := get (((.root.Values.probe).secrets) | default dict) .name | default dict -}}{{- $_ := set $data $key ($value | toString | b64enc) -}}{{- end -}}
{{- $annotations := dict -}}
{{- if get ((.root.Values.probe).owned | default dict) .name -}}
{{- $_ := set $annotations "meta.helm.sh/release-name" .root.Release.Name -}}
{{- $_ := set $annotations "meta.helm.sh/release-namespace" .root.Release.Namespace -}}
{{- end -}}
{{- if get ((.root.Values.probe).keep | default dict) .name -}}{{- $_ := set $annotations "helm.sh/resource-policy" "keep" -}}{{- end -}}
{{- if get ((.root.Values.probe).external | default dict) .name -}}{{- $_ := set $annotations "reconcile.external-secrets.io/data-hash" "x" -}}{{- end -}}
{{- if get ((.root.Values.probe).otherNamespace | default dict) .name -}}{{- $_ := set $annotations "meta.helm.sh/release-namespace" "elsewhere" -}}{{- end -}}
{{- $owners := list -}}
{{- with get ((.root.Values.probe).ownerKind | default dict) .name -}}
{{- $owner := get (($.root.Values.probe).ownerName | default dict) $.name | default (printf "%s-externalsecret" (include "pipeshub-ai.fullname" $.root)) -}}
{{- $owners = list (dict "apiVersion" "external-secrets.io/v1" "kind" . "name" $owner) -}}
{{- end -}}
{{- dict "data" $data "metadata" (dict "annotations" $annotations "ownerReferences" $owners) | toJson -}}
{{- end -}}
{{- define "pipeshub-ai.live.externalSecret" -}}
{{- $annotations := dict -}}
{{- with (.root.Values.probe).externalSecret -}}
{{- $_ := set $annotations "meta.helm.sh/release-name" $.root.Release.Name -}}
{{- $_ := set $annotations "meta.helm.sh/release-namespace" $.root.Release.Namespace -}}
{{- if eq . "keep" -}}{{- $_ := set $annotations "helm.sh/resource-policy" "keep" -}}{{- end -}}
{{- if eq . "theirs" -}}{{- $annotations = dict -}}{{- end -}}
{{- end -}}
{{- dict "metadata" (dict "annotations" $annotations) | toJson -}}
{{- end -}}
{{- define "pipeshub-ai.hooks.appAutoscaling" -}}{{- if (.Values.probe).autoscaler -}}true{{- end -}}{{- end -}}
{{- define "pipeshub-ai.hooks.replicaRange" -}}
{{- if (.Values.probe).hookMax -}}{{- dict "min" 2 "max" (.Values.probe.hookMax | int) | toJson -}}{{- else -}}{}{{- end -}}
{{- end -}}
"""

# Bitnami's MongoDB subchart refuses an upgrade render without these.
UPGRADE_SECRETS = [*SECRETS, "--set", "mongodb.auth.replicaSetKey=ci-key"]


def empty_hooks(chart: Path, *, except_: tuple[str, ...] = ()) -> str:
    """Defines that answer "" for every build hook of `chart`'s _edition.tpl but those in `except_`, so a copy whose
    subdirectories were removed or whose _edition.tpl was replaced still has a defined hook for every call the templates make."""
    edition = chart / "templates" / "_edition.tpl"
    if not edition.exists():  # a build that ships no hooks
        return ""
    names = re.findall(r'define "(pipeshub-ai\.hooks\.[A-Za-z0-9_.]+)"', edition.read_text(encoding="utf-8"))
    return "".join(f'{{{{- define "{n}" -}}}}{{{{- end -}}}}\n' for n in names if n not in except_)


class probe_chart:
    def __enter__(self) -> Path:
        self._dir = tempfile.TemporaryDirectory()
        chart = Path(self._dir.name) / "pipeshub-ai"
        shutil.copytree(CHART, chart, symlinks=True)
        # The hooks below stand in for whatever the build ships; its own subdirectory of templates would contradict them.
        for sub in (chart / "templates").iterdir():
            if sub.is_dir():
                shutil.rmtree(sub)
        # The build's own _edition.tpl is replaced, not added to: a define in two files is won by whichever Helm loads last,
        # and that is the build's. Every hook it has is answered here, the probed ones from values and the rest with "".
        edition = chart / "templates" / "_edition.tpl"
        if edition.exists():
            probed = tuple(re.findall(r'define "(pipeshub-ai\.hooks\.[A-Za-z0-9_.]+)"', PROBE))
            edition.write_text(PROBE + empty_hooks(chart, except_=probed), encoding="utf-8")
        else:
            # No build hooks to replace: an extra file whose defines Helm loads last (the shallowest, alphabetically first).
            (chart / "templates" / "_a.tpl").write_text(PROBE, encoding="utf-8")
        return chart

    def __exit__(self, *_: object) -> None:
        self._dir.cleanup()


def render(chart: Path, *args: str, upgrade: bool = False) -> subprocess.CompletedProcess[str]:
    secrets = UPGRADE_SECRETS if upgrade else SECRETS
    return subprocess.run(["helm", "template", "ci", str(chart), *secrets, *(["--is-upgrade"] if upgrade else []), *args],
                          capture_output=True, text=True, timeout=120, check=False)
