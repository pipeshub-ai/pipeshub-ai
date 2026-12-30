{{/*
Build hooks: the few things a build of this chart may set differently. This file holds the chart's defaults; the
templates call each hook by its literal name.
*/}}

{{/*
The app Deployment's pod range from the chart itself, as JSON {"min": n, "max": n}, or {} for none. While it is {},
replicaRange.min and .max apply. "pipeshub-ai.replicaRange" reads it.
*/}}
{{- define "pipeshub-ai.hooks.replicaRange" -}}
{}
{{- end -}}

{{/*
"true" when this build of the chart runs an application autoscaler of its own, else "". NOTES.txt warns about
autoscaling.* values when it is not "true": nothing in the chart reads them.
*/}}
{{- define "pipeshub-ai.hooks.appAutoscaling" -}}
{{- end -}}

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
