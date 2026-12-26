{{/* Forward proxy and private CA for outbound calls. Empty values render nothing. A missing block counts as
     empty: `helm upgrade --reuse-values` keeps the stored values, which may predate both. */}}
{{- define "pipeshub-ai.outboundEnv" -}}
{{- $proxy := .Values.outboundProxy | default dict }}
{{- $ca := .Values.caBundle | default dict }}
{{- with $proxy.httpProxy }}
            - name: PIPESHUB_HTTP_PROXY
              value: {{ . | quote }}
{{- end }}
{{- with $proxy.httpsProxy }}
            - name: PIPESHUB_HTTPS_PROXY
              value: {{ . | quote }}
{{- end }}
{{- with $proxy.noProxy }}
            - name: PIPESHUB_NO_PROXY
              value: {{ . | quote }}
{{- end }}
{{- with $proxy.proxyResolvedHosts }}
            - name: PIPESHUB_PROXY_ALLOWED_HOSTS
              value: {{ . | quote }}
{{- end }}
{{- if $ca.configMapName }}
            - name: PIPESHUB_CA_CERT_FILE
              value: /etc/pipeshub/outbound-ca/ca.crt
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.outboundCaMount" -}}
{{- $ca := .Values.caBundle | default dict }}
{{- if $ca.configMapName }}
- name: outbound-ca
  mountPath: /etc/pipeshub/outbound-ca
  readOnly: true
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.outboundCaVolume" -}}
{{- $ca := .Values.caBundle | default dict }}
{{- if $ca.configMapName }}
- name: outbound-ca
  configMap:
    name: {{ $ca.configMapName | quote }}
    items:
      - key: {{ $ca.key | default "ca.crt" | quote }}
        path: ca.crt
{{- end }}
{{- end -}}
