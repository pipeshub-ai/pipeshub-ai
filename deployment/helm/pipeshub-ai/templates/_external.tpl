{{/*
Stores you run yourself: MongoDB, Neo4j, Qdrant and Kafka (<store>.external), and PostgreSQL as the only store
(postgresql.external). Redis has redis.external. Every block is off by default. Credentials are read from a Secret
you create; the chart renders no password for these stores.
Each "is it external" define answers "true" or "", and reads through parentheses so a values file without the block
(helm upgrade --reuse-values) means off.
*/}}
{{- define "pipeshub-ai.external.mongodb" -}}{{ if ((.Values.mongodb).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.neo4j" -}}{{ if ((.Values.neo4j).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.qdrant" -}}{{ if ((.Values.qdrant).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.kafka" -}}{{ if ((.Values.kafka).external).enabled }}true{{ end }}{{- end -}}
{{- define "pipeshub-ai.external.postgres" -}}{{ if ((.Values.postgresql).external).enabled }}true{{ end }}{{- end -}}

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
Usage: (dict "root" . "cap" "postgres-only" "setting" "postgresql.external")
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

{{- define "pipeshub-ai.live.pgPlacement" -}}
{{- lookup "apps/v1" "Deployment" .Release.Namespace (printf "%s-pg-placement" (include "pipeshub-ai.fullname" .)) | toJson -}}
{{- end -}}

{{- define "pipeshub-ai.external.validate" -}}
{{- $pg := include "pipeshub-ai.external.postgres" . -}}
{{- $broker := include "pipeshub-ai.brokerType" . -}}
{{- if and (eq $broker "postgres") (not $pg) -}}
{{- fail "messageBroker.type=postgres needs postgresql.external.enabled=true: this chart runs no PostgreSQL of its own. Set it (chart README, \"External stores\"), or use messageBroker.type=redis." -}}
{{- end -}}
{{- if and .Release.IsUpgrade (not $pg) (include "pipeshub-ai.live.pgPlacement" . | fromJson) -}}
{{- fail "This release keeps its data in PostgreSQL (postgresql.external); turning that off would start it on empty stores, and nothing here copies the data back. Keep postgresql.external.enabled=true." -}}
{{- end -}}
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
{{- if $pg -}}
  {{- if ne $broker "postgres" -}}
    {{- fail "postgresql.external.enabled=true makes PostgreSQL the only store: also set messageBroker.type=postgres." -}}
  {{- end -}}
  {{- if or .Values.mongodb.enabled .Values.mongodb.builtin.enabled .Values.redis.enabled .Values.redis.builtin.enabled .Values.redis.external.enabled .Values.neo4j.enabled .Values.arango.enabled .Values.etcd.enabled (include "pipeshub-ai.external.mongodb" .) (include "pipeshub-ai.external.neo4j" .) (include "pipeshub-ai.external.qdrant" .) (include "pipeshub-ai.external.kafka" .) -}}
    {{- fail "postgresql.external.enabled=true uses no other store: set mongodb.enabled, mongodb.builtin.enabled, redis.enabled, redis.builtin.enabled, redis.external.enabled, neo4j.enabled, arango.enabled, etcd.enabled and every <store>.external.enabled to false." -}}
  {{- end -}}
  {{- if eq (include "pipeshub-ai.sandboxMode" .) "broker" -}}
    {{- fail "config.sandboxMode=broker keeps the broker's settings in Redis or etcd, which postgresql.external.enabled does not run: use docker, e2b or off." -}}
  {{- end -}}
  {{- include "pipeshub-ai.external.needsImage" (dict "root" . "cap" "postgres-only" "setting" "postgresql.external") -}}
  {{- $p := .Values.postgresql.external -}}
  {{- $_ := required "postgresql.external.host is required" $p.host -}}
  {{- include "pipeshub-ai.external.checkHost" (dict "name" "postgresql.external.host" "value" $p.host) -}}
  {{- include "pipeshub-ai.external.checkHost" (dict "name" "postgresql.external.pooler.host" "value" (($p.pooler).host | default "")) -}}
  {{- $_ := required "postgresql.external.existingSecret is required: a Secret holding the role passwords (chart README, \"External stores\")" $p.existingSecret -}}
  {{- if not (include "pipeshub-ai.storeTlsCaSet" .) -}}
    {{- fail "postgresql.external needs storeTls.ca (secretName or configMapName): the CA bundle the server's certificate is verified against." -}}
  {{- end -}}
  {{- $_ := required "postgresql.migrate.image.repository is required: build the image from backend/db/Dockerfile and push it to your registry" ((.Values.postgresql.migrate).image).repository -}}
  {{- if .Values.postgresql.bootstrap.enabled -}}
    {{- $_ := required "postgresql.bootstrap.adminUsername is required (or set postgresql.bootstrap.enabled=false and create the roles yourself)" .Values.postgresql.bootstrap.adminUsername -}}
    {{- $_ := required "postgresql.bootstrap.existingSecret is required: a Secret holding the administrator password (key admin-password)" .Values.postgresql.bootstrap.existingSecret -}}
  {{- end -}}
  {{- if .Release.IsUpgrade -}}
    {{- $live := include "pipeshub-ai.live.appDeployment" . | fromJson -}}
    {{- if and $live (not (contains "\"DOC_STORE\",\"value\":\"postgres\"" (toJson $live))) -}}
      {{- fail "postgresql.external is for a new install: this release already runs other stores, and nothing here copies their data. Install a new release for PostgreSQL." -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- /* The Bitnami standalone claim is part of the manifest, so turning the subchart off deletes it with the data. */ -}}
{{- if and .Release.IsUpgrade (not .Values.mongodb.enabled) (or $pg (include "pipeshub-ai.external.mongodb" .)) -}}
  {{- $claim := include "pipeshub-ai.live.mongodbClaim" . | fromJson -}}
  {{- if and $claim (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $claim) .Release.Name) (ne (dig "metadata" "annotations" "helm.sh/resource-policy" "" $claim) "keep") -}}
    {{- fail (printf "Turning the bundled MongoDB off would delete PVC %s-mongodb and its data. Keep it first: kubectl -n %s annotate pvc %s-mongodb helm.sh/resource-policy=keep" .Release.Name .Release.Namespace .Release.Name) -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/* Where and how the migration job and maintenance pods run, as the app's pods do. */}}
{{- define "pipeshub-ai.external.podPlacement" -}}
{{- $selector := include "pipeshub-ai.compactMap" (.Values.nodeSelector | default dict) -}}
{{- if $selector }}
nodeSelector:
  {{- $selector | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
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

{{/*
The query string of every PostgreSQL URL. Always verify-full with the CA file: Node's driver and libpq read the other
modes differently.
*/}}
{{- define "pipeshub-ai.external.pgQuery" -}}
{{- printf "?sslmode=verify-full&sslrootcert=%s" (include "pipeshub-ai.storeTlsCaPath" .) -}}
{{- end -}}

{{/*
A PostgreSQL URL whose password is the container's own .var, expanded by the kubelet from the env entry before it.
Usage: (dict "root" . "user" "pipeshub_jobs" "var" "PG_JOBS_PASSWORD" "pooled" true)
*/}}
{{- define "pipeshub-ai.external.pgUrl" -}}
{{- $p := .root.Values.postgresql.external -}}
{{- $host := $p.host -}}
{{- $port := $p.port | default 5432 -}}
{{- if and .pooled ($p.pooler).host }}{{ $host = $p.pooler.host }}{{ $port = $p.pooler.port | default 6432 }}{{ end -}}
{{- printf "%s://%s:$(%s)@%s:%v/%s%s" (.scheme | default "postgresql") (urlquery .user) .var $host (int $port) ($p.database | default "pipeshub") (include "pipeshub-ai.external.pgQuery" .root) -}}
{{- end -}}

{{- define "pipeshub-ai.external.postgresEnv" -}}
{{- $p := .Values.postgresql.external -}}
# PostgreSQL is the only store. Passwords come from your Secret and must be URL-safe.
- name: DOC_STORE
  value: "postgres"
- name: DATA_STORE
  value: "postgres"
- name: VECTOR_DB_TYPE
  value: "pgvector"
- name: MESSAGE_BROKER
  value: "postgres"
- name: REDIS_MODE
  value: "postgres"
- name: CRAWL_SCHEDULER
  value: "postgres"
{{- range $role := list "node" "connectors" "indexing" "query" "kv" "jobs" }}
{{ include "pipeshub-ai.external.secretEnv" (dict "name" (printf "PG_%s_PASSWORD" (upper $role)) "secret" $p.existingSecret "key" (printf "%s-password" $role)) }}
{{- end }}
{{- $urls := list
      (list "PG_NODE_URL" "pipeshub_node_login" "PG_NODE_PASSWORD")
      (list "PG_JOBS_URL" "pipeshub_jobs" "PG_JOBS_PASSWORD")
      (list "PGVECTOR_JOBS_DSN" "pipeshub_jobs" "PG_JOBS_PASSWORD")
      (list "PG_CORE_QUERY_URL" "pipeshub_query_login" "PG_QUERY_PASSWORD")
      (list "PG_CORE_INDEXING_URL" "pipeshub_indexing_login" "PG_INDEXING_PASSWORD")
      (list "PG_CORE_CONNECTORS_URL" "pipeshub_connectors_login" "PG_CONNECTORS_PASSWORD")
      (list "PG_CORE_KH_READ_URL" "pipeshub_connectors_login" "PG_CONNECTORS_PASSWORD")
      (list "PG_CORE_URL" "pipeshub_kv_login" "PG_KV_PASSWORD") }}
{{- range $urls }}
- name: {{ index . 0 }}
  value: {{ include "pipeshub-ai.external.pgUrl" (dict "root" $ "user" (index . 1) "var" (index . 2) "pooled" true) | quote }}
{{- end }}
- name: PG_RUNTIME_SERVICE
  value: "kv"
{{- if ($p.pooler).host }}
# LISTEN needs a session, so it bypasses the transaction pooler.
- name: PG_LISTEN_URL
  value: {{ include "pipeshub-ai.external.pgUrl" (dict "root" . "user" "pipeshub_kv_login" "var" "PG_KV_PASSWORD") | quote }}
- name: PG_POOLER
  value: "pgbouncer_txn"
{{- if $p.pooler.preparedStatements }}
- name: PG_POOLER_PREPARED
  value: "1"
{{- end }}
{{- else }}
- name: PG_POOLER
  value: "none"
{{- end }}
{{- end -}}
