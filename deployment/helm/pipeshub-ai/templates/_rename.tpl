{{/*
Refuse to rename a release that is already installed.

Every resource name derives from fullname, which `fullnameOverride`, `nameOverride` and the chart name feed. Change one
on `helm upgrade` and the chart renders new names: the StatefulSets and their volume claim templates, the PVCs and the
Secrets no longer match the installed ones, so Helm creates empty replacements and deletes the old resources, and the
data looks lost.

The decision is kept apart from lookup so a test can drive it. `.found` is the list of Deployments and StatefulSets the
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
guards `helm upgrade` against a live cluster. It reads the app Deployment and the chart's own store StatefulSets,
matched by the release's own annotation, so another release in the namespace is never mistaken for this one.
*/}}
{{- define "pipeshub-ai.renameCheck" -}}
{{- if and .Release.IsUpgrade (not (.Values.allowRename | default false)) -}}
{{- $found := list -}}
{{- $roles := list "kafka" "zookeeper" "neo4j" "qdrant" -}}
{{- range (lookup "apps/v1" "Deployment" .Release.Namespace "").items | default list -}}
{{- if and (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" .) $.Release.Name) (eq (dig "metadata" "labels" "app.kubernetes.io/component" "" .) "app") -}}
{{- $found = append $found (dict "name" .metadata.name "role" "app") -}}
{{- end -}}
{{- end -}}
{{- range (lookup "apps/v1" "StatefulSet" .Release.Namespace "").items | default list -}}
{{- $sts := . -}}
{{- if eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $sts) $.Release.Name -}}
{{- range $roles -}}
{{- if hasSuffix (printf "-%s" .) $sts.metadata.name -}}{{- $found = append $found (dict "name" $sts.metadata.name "role" .) -}}{{- end -}}
{{- end -}}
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
