{{/*
Stores the chart runs no alternative for. They reach the pods through envFrom, listed before extraEnvFrom, so that a
value from extraEnv or extraEnvFrom still wins: an env entry beats envFrom, and a later envFrom source beats an earlier
one. An env entry here would instead override a value an operator already passes through extraEnvFrom.
*/}}

{{- define "pipeshub-ai.storeDefaultsName" -}}
{{- include "pipeshub-ai.fullname" . }}-store-defaults
{{- end -}}

{{- define "pipeshub-ai.appEnvFrom" -}}
- configMapRef:
    name: {{ include "pipeshub-ai.storeDefaultsName" . }}
{{- with .Values.extraEnvFrom }}
{{ toYaml . }}
{{- end }}
{{- end -}}
