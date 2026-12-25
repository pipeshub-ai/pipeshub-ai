{{/* Forward proxy and private CA for outbound calls. Empty values render nothing. */}}
{{- define "pipeshub-ai.outboundEnv" -}}
{{- with .Values.outboundProxy.httpProxy }}
            - name: PIPESHUB_HTTP_PROXY
              value: {{ . | quote }}
{{- end }}
{{- with .Values.outboundProxy.httpsProxy }}
            - name: PIPESHUB_HTTPS_PROXY
              value: {{ . | quote }}
{{- end }}
{{- with .Values.outboundProxy.noProxy }}
            - name: PIPESHUB_NO_PROXY
              value: {{ . | quote }}
{{- end }}
{{- with .Values.outboundProxy.proxyResolvedHosts }}
            - name: PIPESHUB_PROXY_ALLOWED_HOSTS
              value: {{ . | quote }}
{{- end }}
{{- if .Values.caBundle.configMapName }}
            - name: PIPESHUB_CA_CERT_FILE
              value: /etc/pipeshub/outbound-ca/ca.crt
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.outboundCaMount" -}}
{{- if .Values.caBundle.configMapName }}
- name: outbound-ca
  mountPath: /etc/pipeshub/outbound-ca
  readOnly: true
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.outboundCaVolume" -}}
{{- if .Values.caBundle.configMapName }}
- name: outbound-ca
  configMap:
    name: {{ .Values.caBundle.configMapName }}
    items:
      - key: {{ .Values.caBundle.key }}
        path: ca.crt
{{- end }}
{{- end -}}
