{{/*
Refuse to rename a release that is already installed.

Every resource name derives from fullname, which `fullnameOverride`, `nameOverride` and the chart name feed. Change one
on `helm upgrade` and the chart renders new names: the StatefulSets and their volume claim templates, the PVCs and the
Secrets no longer match the installed ones, so Helm creates empty replacements and deletes the old resources, and the
data looks lost.

The decision is kept apart from lookup so a test can drive it. `.found` is the list of workloads and volume claims the
release owns now ({"name": ..., "role": ...}, role being "app" or a store suffix); `.fullname` is what this render
produces. It prints the fullnames the installed resources carry when they differ from `.fullname`, else nothing.
*/}}
{{- define "pipeshub-ai.renameCheck.olds" -}}
{{- $olds := list -}}
{{- range .found -}}
{{- $old := .name -}}
{{- if ne .role "app" -}}{{- $old = trimSuffix (printf "-%s" .role) .name -}}{{- end -}}
{{- if and (ne $old $.fullname) (not (has $old $olds)) -}}{{- $olds = append $olds $old -}}{{- end -}}
{{- end -}}
{{- join "," $olds -}}
{{- end -}}

{{/*
The installed resources of this release, read live. lookup returns nothing under `helm template`, a client-side dry run
or a GitOps controller that renders without the cluster, so there the check is a no-op and those renders pass; it
guards `helm upgrade` against a live cluster (client dry-runs are not checked; `--dry-run=server` is). It reads the app
Deployment (its pod template carries app.kubernetes.io/component=main; the Deployment's own labels carry no component and
its selector is immutable, so the pod template is the label to match), the arango and etcd Deployments, the chart's own
store StatefulSets (component kafka, zookeeper, neo4j or qdrant), and the volume claims this chart itself creates (the
app's, arango's and etcd's). The claims hold the data, and they outlive their workloads: a release whose Deployments and
StatefulSets are gone but whose claims remain is still refused. Each object is matched by the release's own annotation,
so another release in the namespace is never mistaken for this one, and a claim also by this chart's helm.sh/chart
label, so a subchart's claim (Bitnami MongoDB's standalone `<release>-mongodb`) is not read as the app's. Roles come
from labels, not name suffixes, so a release whose name ends in a store name is not misread.
*/}}
{{- define "pipeshub-ai.renameCheck" -}}
{{- if and .Release.IsUpgrade (not (.Values.allowRename | default false)) -}}
{{- $found := list -}}
{{- $roles := list "kafka" "zookeeper" "neo4j" "qdrant" -}}
{{- $deploymentRoles := list "arango" "etcd" -}}
{{- range (lookup "apps/v1" "Deployment" .Release.Namespace "").items | default list -}}
{{- $component := dig "spec" "template" "metadata" "labels" "app.kubernetes.io/component" "" . -}}
{{- if eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" .) $.Release.Name -}}
{{- if eq $component "main" -}}
{{- $found = append $found (dict "name" .metadata.name "role" "app") -}}
{{- else if has $component $deploymentRoles -}}
{{- $found = append $found (dict "name" .metadata.name "role" $component) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $chartLabel := printf "%s-" .Chart.Name -}}
{{- range (lookup "v1" "PersistentVolumeClaim" .Release.Namespace "").items | default list -}}
{{- $component := dig "metadata" "labels" "app.kubernetes.io/component" "" . -}}
{{- if and (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" .) $.Release.Name) (hasPrefix $chartLabel (dig "metadata" "labels" "helm.sh/chart" "" .)) -}}
{{- if not $component -}}
{{- $found = append $found (dict "name" .metadata.name "role" "app") -}}
{{- else if has $component $deploymentRoles -}}
{{- $found = append $found (dict "name" .metadata.name "role" $component) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range (lookup "apps/v1" "StatefulSet" .Release.Namespace "").items | default list -}}
{{- $sts := . -}}
{{- $role := dig "metadata" "labels" "app.kubernetes.io/component" "" $sts -}}
{{- if and (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $sts) $.Release.Name) (has $role $roles) -}}
{{- $found = append $found (dict "name" $sts.metadata.name "role" $role) -}}
{{- end -}}
{{- end -}}
{{- include "pipeshub-ai.renameCheck.fail" (dict "olds" (include "pipeshub-ai.renameCheck.olds" (dict "found" $found "fullname" (include "pipeshub-ai.fullname" .))) "fullname" (include "pipeshub-ai.fullname" .) "release" .Release.Name) -}}
{{- end -}}
{{- end -}}

{{/* Fails when .olds (comma-separated installed fullnames) is not empty. */}}
{{- define "pipeshub-ai.renameCheck.fail" -}}
{{- if .olds -}}
{{- fail (printf "release %q is installed with the resource name prefix %q, but this render would use %q (fullnameOverride, nameOverride or the chart name changed). Renaming makes Helm create empty StatefulSets and PVCs under the new names and delete the old ones, so the stores' data would be orphaned. Nothing was changed. To keep the data, set fullnameOverride (and nameOverride) back so the prefix is %q. To rename on purpose after you have migrated or backed up the data, set allowRename=true for that one upgrade." .release .olds .fullname .olds) -}}
{{- end -}}
{{- end -}}
