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
store StatefulSets (component kafka, zookeeper, neo4j or qdrant), and the volume claims of all of them. The claims hold
the data and outlive their workloads: a release whose Deployments and StatefulSets are gone but whose claims remain is
still refused. Workloads and the claims the chart creates itself (the app's, arango's, etcd's) are matched by the
release's own annotation, so another release in the namespace is never mistaken for this one. A StatefulSet's claims
carry no annotation: the StatefulSet controller copies its selector labels onto them, so they are matched by the
release's instance label and a store component. Neither test reads the chart's name, which a rename may change; a
subchart's claim (Bitnami MongoDB's `<release>-mongodb`, which carries this release's annotation and instance label) is
left out by its chart label; a subchart StatefulSet's claims carry no chart label, and their components are none of the
chart's store roles. The name label is not read: `nameOverride=redis` gives the chart's own claims that name. Roles come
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
{{- /* Chart.yaml's dependencies, every one, enabled or not: .Chart.Dependencies drops the disabled ones, whose claims
an earlier install may have left. A test pins this list to Chart.yaml. */ -}}
{{- $subcharts := list "mongodb" "redis" -}}
{{- range (lookup "v1" "PersistentVolumeClaim" .Release.Namespace "").items | default list -}}
{{- $claim := . -}}
{{- $labels := dig "metadata" "labels" dict $claim -}}
{{- $component := get $labels "app.kubernetes.io/component" -}}
{{- $fromSubchart := false -}}
{{- range $subcharts -}}
{{- if hasPrefix (printf "%s-" .) (get $labels "helm.sh/chart") -}}{{- $fromSubchart = true -}}{{- end -}}
{{- end -}}
{{- if not $fromSubchart -}}
{{- if eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $claim) $.Release.Name -}}
{{- if not $component -}}
{{- $found = append $found (dict "name" $claim.metadata.name "role" "app") -}}
{{- else if has $component $deploymentRoles -}}
{{- $found = append $found (dict "name" $claim.metadata.name "role" $component) -}}
{{- end -}}
{{- else if and (eq (get $labels "app.kubernetes.io/instance") $.Release.Name) (has $component $roles) -}}
{{- /* <template>-<statefulset>-<ordinal>; the chart's claim template names hold no dash. */ -}}
{{- $sts := regexReplaceAll "-[0-9]+$" (regexReplaceAll "^[^-]+-" $claim.metadata.name "") "" -}}
{{- $found = append $found (dict "name" $sts "role" $component) -}}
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
{{- $fullname := include "pipeshub-ai.fullname" . -}}
{{- include "pipeshub-ai.renameCheck.fail" (dict "olds" (include "pipeshub-ai.renameCheck.olds" (dict "found" $found "fullname" $fullname)) "app" (include "pipeshub-ai.renameCheck.appOld" (dict "found" $found "fullname" $fullname)) "fullname" $fullname "release" .Release.Name) -}}
{{- end -}}
{{- end -}}

{{/* The fullname the running app Deployment or its volume claim carries, when it differs from .fullname; else "". */}}
{{- define "pipeshub-ai.renameCheck.appOld" -}}
{{- $old := "" -}}
{{- range .found -}}
{{- if and (eq .role "app") (ne .name $.fullname) (not $old) -}}{{- $old = .name -}}{{- end -}}
{{- end -}}
{{- $old -}}
{{- end -}}

{{/*
Fails when .olds (comma-separated installed fullnames) is not empty. .app is the app's old fullname, if it changed:
.olds can list several prefixes and the store ones do not name the app's Secret, so only .app is used to name it.
*/}}
{{- define "pipeshub-ai.renameCheck.fail" -}}
{{- if .olds -}}
{{- $from := "the Secret the running app Deployment reads SECRET_KEY from" -}}
{{- if .app -}}{{- $from = printf "%s (Secret %s-secrets when the chart wrote it)" $from .app -}}{{- end -}}
{{- fail (printf "release %q is installed with the resource name prefix %q, but this render would use %q (fullnameOverride, nameOverride or the chart name changed). Renaming makes Helm create empty StatefulSets and PVCs under the new names and delete the old ones, so the stores' data would be orphaned. Nothing was changed. To keep the data, set fullnameOverride (and nameOverride) back so the prefix is %q. To rename on purpose after you have migrated or backed up the data, set allowRename=true for that one upgrade, and first copy secretKey from %s to pass it: the rename deletes or replaces the chart's Secret, and without the key the stored credentials cannot be read." .release .olds .fullname .olds $from) -}}
{{- end -}}
{{- end -}}
