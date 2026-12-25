{{/*
Stores you run yourself: MongoDB, Neo4j, Qdrant and Kafka (<store>.external). Redis has redis.external. Every block is off by default. Credentials are read from a Secret
you create; the chart renders no password for these stores.
Each "is it external" define answers "true" or "", and reads through parentheses so a values file without the block
(helm upgrade --reuse-values) means off.
*/}}
{{- define "pipeshub-ai.external.mongodb" -}}{{ if ((.Values.mongodb).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.neo4j" -}}{{ if ((.Values.neo4j).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.qdrant" -}}{{ if ((.Values.qdrant).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.kafka" -}}{{ if ((.Values.kafka).external).enabled }}true{{ end }}{{- end -}}

{{- define "pipeshub-ai.external.redisSecret" -}}
{{- if and ((.Values.redis).external).enabled .Values.redis.external.existingSecret }}{{ .Values.redis.external.existingSecret }}{{ end -}}
{{- end -}}

{{/* The release's live objects, as JSON ("{}" when there is none, always under `helm template`). Defines so a test can answer. */}}
{{- define "pipeshub-ai.live.mongodbClaim" -}}
{{- lookup "v1" "PersistentVolumeClaim" .Release.Namespace (printf "%s-mongodb" .Release.Name) | toJson -}}
{{- end -}}

{{/*
Refuses an app image that lacks what a setting needs: image.capabilities must list .cap, and a release tag up to 1.3.0
is refused whatever it lists, since no such release has it.
Usage: (dict "root" . "cap" "external-store-tls" "setting" "qdrant.external.tls.enabled")
*/}}
{{- define "pipeshub-ai.external.needsImage" -}}
{{- $image := .root.Values.image -}}
{{- $release := regexFind "^v?[0-9]+\\.[0-9]+\\.[0-9]+" ($image.tag | default .root.Chart.AppVersion | toString) | trimPrefix "v" -}}
{{- if or (and $release (semverCompare "<= 1.3.0" $release)) (ne (include "pipeshub-ai.imageCan" (dict "root" .root "cap" .cap)) "true") -}}
{{- fail (printf "%s needs an application image newer than release 1.3.0 whose ai.pipeshub.capabilities label lists %s: set image.tag to such a build and add %s to image.capabilities (chart README, \"External stores\")." .setting .cap .cap) -}}
{{- end -}}
{{- end -}}

{{/* A host name alone: the chart adds the scheme and the port. Usage: (dict "name" "x.host" "value" $host) */}}
{{- define "pipeshub-ai.external.checkHost" -}}
{{- $host := toString .value -}}
{{- if or (regexMatch "[/@?#\\s]" $host) (and (contains ":" $host) (not (regexMatch "^\\[[0-9a-fA-F:.]+\\]$" $host))) -}}
{{- fail (printf "%s is %q: give the host name alone, without a scheme, port or path." .name $host) -}}
{{- end -}}
{{- end -}}

{{/*
The extraEnv entries with a plain value, as a JSON map. Read with field access: a quoted variable name in a template
reads as the chart setting it (tests/test_compose_env_parity.py).
*/}}
{{- define "pipeshub-ai.external.extraEnvMap" -}}
{{- $map := dict -}}
{{- range .Values.extraEnv -}}
{{- if kindIs "map" . -}}{{- $_ := set $map (toString .name) (.value | default "" | toString) -}}{{- end -}}
{{- end -}}
{{- toJson $map -}}
{{- end -}}

{{- define "pipeshub-ai.external.validate" -}}
{{- $broker := include "pipeshub-ai.brokerType" . -}}
{{- if include "pipeshub-ai.external.redisSecret" . -}}
  {{- if not .Values.redis.auth.enabled -}}
    {{- fail "redis.external.existingSecret needs redis.auth.enabled=true: with authentication off the password is not used." -}}
  {{- end -}}
  {{- if .Values.redis.auth.password -}}
    {{- fail "Set redis.external.existingSecret or redis.auth.password, not both." -}}
  {{- end -}}
{{- end -}}
{{- $mode := .Values.redis.mode | default "standalone" -}}
{{- $extra := include "pipeshub-ai.external.extraEnvMap" . | fromJson -}}
{{- if ne $mode "standalone" -}}
  {{- $db := $extra.REDIS_DB -}}
  {{- if and $db (ne $db "0") -}}
    {{- fail (printf "extraEnv sets REDIS_DB, which works only with redis.mode=standalone, and the app refuses to start (redis.mode is %q)." $mode) -}}
  {{- end -}}
{{- end -}}
{{- if eq (lower ($extra.VECTOR_DB_TYPE | default "")) "redis" -}}
  {{- if ne ($extra.VECTOR_REDIS_MODE | default $mode) "standalone" -}}
    {{- fail "VECTOR_DB_TYPE=redis needs a standalone Redis: set extraEnv VECTOR_REDIS_MODE=standalone with REDIS_VECTOR_HOST, or use another vector store." -}}
  {{- end -}}
{{- end -}}
{{- if include "pipeshub-ai.external.mongodb" . -}}
  {{- if or .Values.mongodb.enabled .Values.mongodb.builtin.enabled -}}
    {{- fail "mongodb.external.enabled=true also requires mongodb.enabled=false and mongodb.builtin.enabled=false." -}}
  {{- end -}}
  {{- $_ := required "mongodb.external.existingSecret is required: a Secret holding the connection URI (key mongodb.external.uriKey)" .Values.mongodb.external.existingSecret -}}
{{- end -}}
{{- if include "pipeshub-ai.external.neo4j" . -}}
  {{- if or .Values.neo4j.enabled .Values.arango.enabled -}}
    {{- fail "neo4j.external.enabled=true also requires neo4j.enabled=false and arango.enabled=false." -}}
  {{- end -}}
  {{- $_ := required "neo4j.external.uri is required, e.g. neo4j+s://<host>:7687" .Values.neo4j.external.uri -}}
  {{- if not (regexMatch "^(neo4j|bolt)(\\+s|\\+ssc)?://" (toString .Values.neo4j.external.uri)) -}}
    {{- fail "neo4j.external.uri must start with neo4j://, neo4j+s://, bolt:// or bolt+s://." -}}
  {{- end -}}
  {{- $_ := required "neo4j.external.existingSecret is required: a Secret holding the password (key neo4j.external.passwordKey)" .Values.neo4j.external.existingSecret -}}
  {{- if (.Values.neo4j.external.tls).enabled -}}
    {{- include "pipeshub-ai.external.needsImage" (dict "root" . "cap" "external-store-tls" "setting" "neo4j.external.tls.enabled") -}}
    {{- if regexMatch "^(neo4j|bolt)\\+s" (toString .Values.neo4j.external.uri) -}}
      {{- fail "neo4j.external.tls.enabled is for a bolt:// or neo4j:// URI verified against storeTls.ca; a +s URI already uses TLS with the public CAs, so turn one of them off." -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if include "pipeshub-ai.external.qdrant" . -}}
  {{- $_ := required "qdrant.external.host is required" .Values.qdrant.external.host -}}
  {{- include "pipeshub-ai.external.checkHost" (dict "name" "qdrant.external.host" "value" .Values.qdrant.external.host) -}}
  {{- if (.Values.qdrant.external.tls).enabled -}}
    {{- include "pipeshub-ai.external.needsImage" (dict "root" . "cap" "external-store-tls" "setting" "qdrant.external.tls.enabled") -}}
  {{- end -}}
  {{- $_ := required "qdrant.external.existingSecret is required: a Secret holding the API key (key qdrant.external.apiKeyKey)" .Values.qdrant.external.existingSecret -}}
{{- end -}}
{{- if include "pipeshub-ai.external.kafka" . -}}
  {{- if ne $broker "kafka" -}}
    {{- fail "kafka.external.enabled=true requires messageBroker.type=kafka." -}}
  {{- end -}}
  {{- $_ := required "kafka.external.brokers is required: a comma-separated host:port list" .Values.kafka.external.brokers -}}
  {{- $sasl := .Values.kafka.external.saslMechanism | default "scram-sha-512" | toString -}}
  {{- if and (eq $sasl "none") (eq (include "pipeshub-ai.hardened" .) "true") -}}
    {{- fail "kafka.external.saslMechanism=none with hardened=true: the app refuses a Kafka without authentication." -}}
  {{- end -}}
  {{- if ne $sasl "none" -}}
    {{- if not (has $sasl (list "plain" "scram-sha-256" "scram-sha-512")) -}}
      {{- fail "kafka.external.saslMechanism must be plain, scram-sha-256, scram-sha-512, or none for brokers without authentication." -}}
    {{- end -}}
    {{- $_ := required "kafka.external.existingSecret is required: a Secret holding the username and password (kafka.external.usernameKey, passwordKey)" .Values.kafka.external.existingSecret -}}
  {{- end -}}
  {{- /* The app keeps the broker list it first stored (only the login follows the environment), so it would stay on the deleted Kafka. */ -}}
  {{- if and .Release.IsUpgrade (include "pipeshub-ai.live.kafkaStatefulSet" . | fromJson) -}}
    {{- fail "kafka.external.enabled=true on a release that runs the chart's Kafka is not supported: the app keeps the broker list it stored, and queued events would be left behind. Keep the chart's Kafka, or install anew." -}}
  {{- end -}}
{{- end -}}
{{- /* The Bitnami standalone claim is part of the manifest, so turning the subchart off deletes it with the data. */ -}}
{{- if and .Release.IsUpgrade (not .Values.mongodb.enabled) (include "pipeshub-ai.external.mongodb" .) -}}
  {{- $claim := include "pipeshub-ai.live.mongodbClaim" . | fromJson -}}
  {{- if and $claim (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $claim) .Release.Name) (ne (dig "metadata" "annotations" "helm.sh/resource-policy" "" $claim) "keep") -}}
    {{- fail (printf "Turning the bundled MongoDB off would delete PVC %s-mongodb and its data. Keep it first: kubectl -n %s annotate pvc %s-mongodb helm.sh/resource-policy=keep" .Release.Name .Release.Namespace .Release.Name) -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{- define "pipeshub-ai.external.secretEnv" -}}
- name: {{ .name }}
  valueFrom:
    secretKeyRef:
      name: {{ .secret | quote }}
      key: {{ .key | quote }}
{{- end -}}

{{- define "pipeshub-ai.external.mongodbEnv" -}}
{{- $m := .Values.mongodb.external -}}
# External MongoDB: the URI, credentials included, comes from your Secret.
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "MONGO_URI" "secret" $m.existingSecret "key" ($m.uriKey | default "mongodb-uri")) }}
- name: MONGO_DB_NAME
  value: {{ $m.database | default "es" | quote }}
- name: REPLICA_SET_AVAILABLE
  value: {{ ternary "false" "true" (eq (toString $m.replicaSet) "false") | quote }}
{{- end -}}

{{- define "pipeshub-ai.external.neo4jEnv" -}}
{{- $n := .Values.neo4j.external -}}
# External Neo4j
- name: DATA_STORE
  value: "neo4j"
- name: NEO4J_URI
  value: {{ $n.uri | quote }}
- name: NEO4J_USERNAME
  value: {{ $n.username | default "neo4j" | quote }}
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "NEO4J_PASSWORD" "secret" $n.existingSecret "key" ($n.passwordKey | default "neo4j-password")) }}
- name: NEO4J_DATABASE
  value: {{ $n.database | default "neo4j" | quote }}
{{- if ($n.tls).enabled }}
- name: NEO4J_TLS_ENABLED
  value: "true"
{{- if include "pipeshub-ai.storeTlsCaSet" . }}
- name: NEO4J_TLS_CA_PATH
  value: {{ include "pipeshub-ai.storeTlsCaPath" . | quote }}
{{- end }}
- name: NEO4J_TLS_REJECT_UNAUTHORIZED
  value: "true"
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.external.qdrantEnv" -}}
{{- $q := .Values.qdrant.external -}}
# External Qdrant
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "QDRANT_API_KEY" "secret" $q.existingSecret "key" ($q.apiKeyKey | default "qdrant-api-key")) }}
- name: QDRANT_HOST
  value: {{ $q.host | quote }}
- name: QDRANT_GRPC_PORT
  value: {{ $q.grpcPort | default 6334 | quote }}
- name: QDRANT_PORT
  value: {{ $q.port | default 6333 | quote }}
{{- if ($q.tls).enabled }}
- name: QDRANT_TLS_ENABLED
  value: "true"
{{- if include "pipeshub-ai.storeTlsCaSet" . }}
- name: QDRANT_TLS_CA_PATH
  value: {{ include "pipeshub-ai.storeTlsCaPath" . | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.external.kafkaEnv" -}}
{{- $k := .Values.kafka.external -}}
# External Kafka. TLS verifies against the public CAs only.
- name: KAFKA_BROKERS
  value: {{ $k.brokers | quote }}
- name: KAFKA_SSL
  value: {{ ternary "false" "true" (eq (toString $k.ssl) "false") | quote }}
{{- $sasl := $k.saslMechanism | default "scram-sha-512" }}
{{- if ne $sasl "none" }}
- name: KAFKA_SASL_MECHANISM
  value: {{ $sasl | quote }}
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "KAFKA_USERNAME" "secret" $k.existingSecret "key" ($k.usernameKey | default "username")) }}
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "KAFKA_PASSWORD" "secret" $k.existingSecret "key" ($k.passwordKey | default "password")) }}
{{- end }}
{{- end -}}
