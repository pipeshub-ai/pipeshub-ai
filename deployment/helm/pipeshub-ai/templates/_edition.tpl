{{/*
Build hooks: the few things a build of this chart may set differently. This file holds the chart's defaults; the
templates call each hook by its literal name.
*/}}

{{/*
More entries for the app container's env list, as YAML list items, or "" for none.
*/}}
{{- define "pipeshub-ai.hooks.appContainerEnv" -}}
{{- end -}}

{{/*
More volumes for the app pod, as YAML list items, or "" for none.
*/}}
{{- define "pipeshub-ai.hooks.appVolumes" -}}
{{- end -}}

{{/*
More volume mounts for the app container, as YAML list items, or "" for none.
*/}}
{{- define "pipeshub-ai.hooks.appVolumeMounts" -}}
{{- end -}}
