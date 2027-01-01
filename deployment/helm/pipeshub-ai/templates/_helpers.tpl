{{/*
Expand the name of the chart.
*/}}
{{- define "pipeshub-ai.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "pipeshub-ai.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "pipeshub-ai.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "pipeshub-ai.labels" -}}
helm.sh/chart: {{ include "pipeshub-ai.chart" . }}
{{ include "pipeshub-ai.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- with .Values.global.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
Component-specific labels for main app
*/}}
{{- define "pipeshub-ai.app.labels" -}}
{{ include "pipeshub-ai.labels" . }}
app.kubernetes.io/component: app
{{- end }}

{{/*
Component-specific labels for MongoDB
*/}}
{{- define "pipeshub-ai.mongodb.labels" -}}
{{ include "pipeshub-ai.labels" . }}
app.kubernetes.io/component: mongodb
{{- end }}

{{/*
Component-specific labels for Redis
*/}}
{{- define "pipeshub-ai.redis.labels" -}}
{{ include "pipeshub-ai.labels" . }}
app.kubernetes.io/component: redis
{{- end }}

{{/*
Component-specific labels for Neo4j
*/}}
{{- define "pipeshub-ai.neo4j.labels" -}}
{{ include "pipeshub-ai.labels" . }}
app.kubernetes.io/component: neo4j
{{- end }}

{{/*
Every image the chart renders goes through pipeshub-ai.imageRef, so
global.imageRegistry alone mirrors all of them (ADR-OPS-01 D9). A reference
whose first path segment names a registry (has a "." or ":", or is
"localhost") keeps it; otherwise the registry is global.imageRegistry, else
the image's own `registry` value, else none (Docker Hub). The path is kept, so
a mirror holds quay.io/coreos/etcd as {mirror}/coreos/etcd.
Usage: include "pipeshub-ai.imageRef" (dict "ref" "repo/name:tag" "global" .Values.global)
       include "pipeshub-ai.image" (dict "image" .Values.qdrant.image "global" .Values.global)
*/}}
{{- define "pipeshub-ai.imageRef" -}}
{{- $ref := .ref | toString -}}
{{- $parts := splitList "/" $ref -}}
{{- $first := first $parts -}}
{{- $named := and (gt (len $parts) 1) (or (contains "." $first) (contains ":" $first) (eq $first "localhost")) -}}
{{- $registry := .global.imageRegistry | default .registry | default "" -}}
{{- if and $registry (not $named) -}}
{{- printf "%s/%s" (trimSuffix "/" $registry) $ref -}}
{{- else -}}
{{- $ref -}}
{{- end -}}
{{- end }}

{{/*
An image block's reference: repository, then ":tag" (else defaultTag), then
"@digest". A digest makes the reference immutable whatever the tag says, so a
re-pushed tag cannot change what a pod runs (SEC-D-04); the tag stays for
people reading the manifest.
*/}}
{{- define "pipeshub-ai.image" -}}
{{- $tag := .image.tag | default .defaultTag | default "" | toString -}}
{{- $digest := .image.digest | default "" | toString -}}
{{- if and $digest (not (regexMatch "^sha256:[0-9a-f]{64}$" $digest)) -}}
{{- fail (printf "%s: image digest %q is not sha256:<64 hex>. Copy the digest from the release notes." .image.repository $digest) -}}
{{- end -}}
{{- if not (or $tag $digest) -}}
{{- fail (printf "%s: set the image's tag or digest." .image.repository) -}}
{{- end -}}
{{- $ref := .image.repository -}}
{{- if $tag -}}{{- $ref = printf "%s:%s" $ref $tag -}}{{- end -}}
{{- if $digest -}}{{- $ref = printf "%s@%s" $ref $digest -}}{{- end -}}
{{- include "pipeshub-ai.imageRef" (dict "ref" $ref "registry" (.image.registry | default "") "global" .global) -}}
{{- end }}

{{/*
The application image: image.tag defaults to the chart's appVersion, never a
moving tag. Usage: include "pipeshub-ai.appImage" .
*/}}
{{- define "pipeshub-ai.appImage" -}}
{{- $variant := .Values.image.variant | default "" | toString -}}
{{- if not (has $variant (list "" "slim")) -}}
{{- fail (printf "image.variant %q is not one of \"slim\" or \"\" (the full image)" $variant) -}}
{{- end -}}
{{- $defaultTag := ternary (printf "%s-%s" .Chart.AppVersion $variant) .Chart.AppVersion (ne $variant "") -}}
{{- include "pipeshub-ai.image" (dict "image" .Values.image "global" .Values.global "defaultTag" $defaultTag) -}}
{{- end }}

{{/*
The code-sandbox image: config.sandboxDockerImage, else the sandbox image of
this release. Usage: include "pipeshub-ai.sandboxImage" .
*/}}
{{- define "pipeshub-ai.sandboxImage" -}}
{{- $ref := .Values.config.sandboxDockerImage | default (printf "pipeshubai/pipeshub-sandbox:%s" .Chart.AppVersion) -}}
{{- include "pipeshub-ai.imageRef" (dict "ref" $ref "global" .Values.global) -}}
{{- end }}

{{/*
The registry engine images are pulled from (HARNESS_ENGINE_IMAGE_REGISTRY):
agentHarness.engineImageRegistry, else global.imageRegistry.
*/}}
{{- define "pipeshub-ai.engineImageRegistry" -}}
{{- .Values.agentHarness.engineImageRegistry | default .Values.global.imageRegistry | default "" -}}
{{- end }}

{{/*
The pull secrets of every pod the chart templates itself: global.imagePullSecrets (which the bundled Bitnami charts
read too) and imagePullSecrets, each a name or {name: ...}. Empty when there are none.
*/}}
{{- define "pipeshub-ai.imagePullSecrets" -}}
{{- $names := list -}}
{{- range concat (.Values.global.imagePullSecrets | default list) (.Values.imagePullSecrets | default list) -}}
{{- if kindIs "map" . -}}{{- $names = append $names .name -}}{{- else -}}{{- $names = append $names . -}}{{- end -}}
{{- end -}}
{{- with uniq $names -}}
imagePullSecrets:
{{- range . }}
  - name: {{ . | quote }}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Service account name helper
*/}}
{{- define "pipeshub-ai.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "pipeshub-ai.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Drop null entries. Helm keeps a null when a later values file clears a key,
and a nodeSelector value of null is not a label.
*/}}
{{- define "pipeshub-ai.compactMap" -}}
{{- $clean := dict -}}
{{- range $key, $value := . -}}
{{- if not (kindIs "invalid" $value) -}}
{{- $_ := set $clean $key $value -}}
{{- end -}}
{{- end -}}
{{- if $clean -}}
{{- toYaml $clean -}}
{{- end -}}
{{- end -}}

{{/*
Selector labels
*/}}
{{- define "pipeshub-ai.selectorLabels" -}}
app.kubernetes.io/name: {{ include "pipeshub-ai.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Labels of the parsing pods. Their application name differs from the main Deployment's, so
nothing that selects the main pods (its selectors, its policies) also selects these.
*/}}
{{/*
Name of the parsing Deployment, Service and PDB, and the host in PARSING_SERVICE_URL: the full name with
"-parsing" appended, kept within the 63-character DNS label limit by shortening the full name, not the suffix.
*/}}
{{- define "pipeshub-ai.parsingName" -}}
{{- $name := printf "%s-parsing" (include "pipeshub-ai.fullname" . | trunc 55 | trimSuffix "-") -}}
{{- if eq $name (include "pipeshub-ai.fullname" .) -}}
{{- fail (printf "the parsing workload name %q equals the main application's name; change nameOverride or fullnameOverride" $name) -}}
{{- end -}}
{{- $name -}}
{{- end }}

{{- define "pipeshub-ai.parsingSelectorLabels" -}}
{{- $parsing := printf "%s-parsing" (include "pipeshub-ai.name" . | trunc 55 | trimSuffix "-") -}}
{{- if eq $parsing (include "pipeshub-ai.name" .) -}}
{{- fail (printf "the parsing pods' application name %q equals the main application's name; change nameOverride" $parsing) -}}
{{- end -}}
app.kubernetes.io/name: {{ $parsing }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "pipeshub-ai.parsingLabels" -}}
helm.sh/chart: {{ include "pipeshub-ai.chart" . }}
{{ include "pipeshub-ai.parsingSelectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- /* The name and instance keys are the selector's, set above; they cannot be overridden here. */}}
{{- with omit (default dict .Values.global.commonLabels) "app.kubernetes.io/name" "app.kubernetes.io/instance" }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
Helper functions for secret management
*/}}

{{/*
Determine if we should create secrets (not using external or existing secrets)
*/}}
{{- define "pipeshub-ai.createSecrets" -}}
{{- if and (not .Values.secretManagement.externalSecrets.enabled) (not .Values.secretManagement.existingSecrets.enabled) }}
true
{{- end }}
{{- end }}

{{/*
Get the name of the secret containing application secrets (secretKey, etc.)
*/}}
{{- define "pipeshub-ai.secretName" -}}
{{- if .Values.secretManagement.existingSecrets.enabled }}
{{- .Values.secretManagement.existingSecrets.appSecretName }}
{{- else if .Values.secretManagement.externalSecrets.enabled }}
{{- default (printf "%s-secrets" (include "pipeshub-ai.fullname" .)) .Values.secretManagement.externalSecrets.targetSecretName }}
{{- else }}
{{- printf "%s-secrets" (include "pipeshub-ai.fullname" .) }}
{{- end }}
{{- end }}

{{/*
Get the name of the secret containing MongoDB credentials
*/}}
{{- define "pipeshub-ai.mongodbSecretName" -}}
{{- if .Values.secretManagement.existingSecrets.enabled }}
{{- .Values.secretManagement.existingSecrets.mongodbSecretName | default (include "pipeshub-ai.secretName" .) }}
{{- else }}
{{- include "pipeshub-ai.secretName" . }}
{{- end }}
{{- end }}

{{/*
Get the name of the secret containing Redis credentials
*/}}
{{- define "pipeshub-ai.redisSecretName" -}}
{{- if include "pipeshub-ai.external.redisSecret" . }}
{{- include "pipeshub-ai.external.redisSecret" . }}
{{- else if .Values.secretManagement.existingSecrets.enabled }}
{{- .Values.secretManagement.existingSecrets.redisSecretName | default (include "pipeshub-ai.secretName" .) }}
{{- else }}
{{- include "pipeshub-ai.secretName" . }}
{{- end }}
{{- end }}

{{/*
Get the name of the secret containing Neo4j credentials
*/}}
{{- define "pipeshub-ai.neo4jSecretName" -}}
{{- if .Values.secretManagement.existingSecrets.enabled }}
{{- .Values.secretManagement.existingSecrets.neo4jSecretName | default (include "pipeshub-ai.secretName" .) }}
{{- else }}
{{- include "pipeshub-ai.secretName" . }}
{{- end }}
{{- end }}

{{/*
Get the name of the secret containing ArangoDB credentials
*/}}
{{- define "pipeshub-ai.arangoSecretName" -}}
{{- if .Values.secretManagement.existingSecrets.enabled }}
{{- .Values.secretManagement.existingSecrets.arangoSecretName | default (include "pipeshub-ai.secretName" .) }}
{{- else }}
{{- include "pipeshub-ai.secretName" . }}
{{- end }}
{{- end }}

{{/*
Get the name of the secret containing Qdrant credentials
*/}}
{{- define "pipeshub-ai.qdrantSecretName" -}}
{{- if .Values.secretManagement.existingSecrets.enabled }}
{{- .Values.secretManagement.existingSecrets.qdrantSecretName | default (include "pipeshub-ai.secretName" .) }}
{{- else }}
{{- include "pipeshub-ai.secretName" . }}
{{- end }}
{{- end }}

{{/*
A Secret in the release's namespace as JSON, "{}" when there is none (always under `helm template`).
Usage: include "pipeshub-ai.live.secret" (dict "root" . "name" "x") | fromJson
*/}}
{{- define "pipeshub-ai.live.secret" -}}
{{- lookup "v1" "Secret" .root.Release.Namespace .name | toJson -}}
{{- end -}}

{{/* One key of a live Secret, still base64; "" when the Secret or the key is not there. */}}
{{- define "pipeshub-ai.liveValue" -}}
{{- $secret := include "pipeshub-ai.live.secret" . | fromJson -}}
{{- index ($secret.data | default dict) .key | default "" -}}
{{- end -}}

{{/*
The SECRET_KEY of a release whose Secret the chart writes: secretKey, else the one its Secret already holds (kept
by an upgrade, and by `helm uninstall` for the next install).
*/}}
{{- define "pipeshub-ai.secretKey" -}}
{{- if .Values.secretKey -}}
{{- /* A number in a values file prints as 1.234567e+06, which would be another key. */ -}}
{{- /* typeIs, not kindIs: Helm 3.18.0 reads numbers in the chart's values.yaml as json.Number, a string kind. */ -}}
{{- if not (typeIs "string" .Values.secretKey) -}}
{{- fail "secretKey must be a string: put it in quotes in the values file, or pass it with --set-string" -}}
{{- end -}}
{{- .Values.secretKey -}}
{{- else -}}
{{- include "pipeshub-ai.liveValue" (dict "root" . "name" (printf "%s-secrets" (include "pipeshub-ai.fullname" .)) "key" "secret-key") | b64dec -}}
{{- end -}}
{{- end -}}

{{/*
Refuses to overwrite what the release's Secret holds with a value that loses data. A different secretKey is refused on
an install (which finds the Secret an uninstalled release kept) and on an upgrade, unless secretKeyPrevious or
secretKeyNext names the held key: that is a rotation. The passwords the data volumes were written with are checked on
an install only; on a running release they may be changed on purpose. Nothing is checked without a cluster to read.
*/}}
{{- define "pipeshub-ai.validateKeptSecret" -}}
{{- $name := printf "%s-secrets" (include "pipeshub-ai.fullname" .) -}}
{{- $kept := include "pipeshub-ai.liveValue" (dict "root" . "name" $name "key" "secret-key") -}}
{{- $given := get (.Values.extraSecretData | default dict) "secret-key" | default .Values.secretKey -}}
{{- if and $given $kept (ne ($given | toString | b64enc) $kept) -}}
{{- if not (or (eq (.Values.secretKeyPrevious | toString | b64enc) $kept) (eq (.Values.secretKeyNext | toString | b64enc) $kept)) -}}
{{- fail (printf "Secret %s holds a different secret-key, and replacing it would make the stored credentials unreadable. Leave secretKey empty to keep it, or rotate with secretKeyPrevious (docs/secret-key-rotation.md). Only if the data is to be discarded: delete that Secret and the release's PersistentVolumeClaims." $name) -}}
{{- end -}}
{{- end -}}
{{- if .Release.IsInstall -}}
{{- $given := dict "mongodb-password" (ternary .Values.mongodb.auth.rootPassword "" (.Values.mongodb.auth.enabled | default false)) "neo4j-password" (ternary .Values.neo4j.auth.password "" (.Values.neo4j.enabled | default false)) "arango-password" (ternary .Values.arango.auth.rootPassword "" (.Values.arango.enabled | default false)) -}}
{{- range $key, $value := $given -}}
{{- $held := include "pipeshub-ai.liveValue" (dict "root" $ "name" $name "key" $key) -}}
{{- if and $value $held (ne ($value | toString | b64enc) $held) -}}
{{- fail (printf "Secret %s from an earlier install of this release holds a different %s, which its data volume was written with. Pass the earlier value. Only if the data is to be discarded: delete that Secret and the release's PersistentVolumeClaims." $name $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
What the bundled MongoDB or Redis will really use, read as its subchart reads it (existingSecret names, keys and
passwords go through tpl there, with the subchart's own .Chart and .Values). JSON, "{}" when it is not deployed:
  existingSecret  the Secret you name for it, "" when it writes its own
  ownSecret       the Secret it writes then
  passwordKey     the key of its password (MongoDB: the root one) in whichever of the two it reads
  password        that password when values give it, else ""
  rootUser, users MongoDB's root account, and the accounts it creates with their passwords from values, in the order
                  of the comma-joined mongodb-passwords key
Usage: include "pipeshub-ai.bundledStore" (dict "root" . "store" "mongodb") | fromJson
*/}}
{{- define "pipeshub-ai.bundledStore" -}}
{{- $out := dict -}}
{{- $sub := index .root.Subcharts .store -}}
{{- if $sub -}}
{{- $context := set (merge (dict) $sub) "Template" .root.Template -}}
{{- $settings := get $sub.Values "auth" -}}
{{- $existing := tpl ($settings.existingSecret | default "" | toString) $context -}}
{{- $_ := set $out "existingSecret" $existing -}}
{{- if eq .store "redis" -}}
{{- $key := "redis-password" -}}
{{- if and $existing $settings.existingSecretPasswordKey -}}
{{- $key = tpl ($settings.existingSecretPasswordKey | toString) $context -}}
{{- end -}}
{{- $_ := set $out "ownSecret" (include "common.names.fullname" $sub) -}}
{{- $_ := set $out "passwordKey" $key -}}
{{- /* The parent's global, not the subchart's: the subchart writes a generated password into its own. */ -}}
{{- $_ := set $out "password" (tpl (((.root.Values.global).redis).password | default $settings.password | default "" | toString) $context) -}}
{{- else -}}
{{- $_ := set $out "ownSecret" (include "mongodb.fullname" $sub) -}}
{{- $_ := set $out "passwordKey" "mongodb-root-password" -}}
{{- $_ := set $out "password" (tpl ($settings.rootPassword | default "" | toString) $context) -}}
{{- $_ := set $out "rootUser" ($settings.rootUser | default "root") -}}
{{- /* The subchart renders the joined list once and splits it again, the singular user and password first. */ -}}
{{- $names := concat (compact (list $settings.username)) ($settings.usernames | default list) -}}
{{- $given := concat (compact (list $settings.password)) ($settings.passwords | default list) -}}
{{- $passwordContext := set (merge (dict) $context) "Values" (dict "mongodbPasswords" $given) -}}
{{- $passwords := splitList "," (tpl (join "," $given) $passwordContext) -}}
{{- $users := list -}}
{{- range $i, $name := $names -}}
{{- $password := "" -}}
{{- if lt $i (len $passwords) -}}{{- $password = index $passwords $i -}}{{- end -}}
{{- $users = append $users (dict "name" ($name | toString) "password" $password) -}}
{{- end -}}
{{- $_ := set $out "users" $users -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/* The key of the Redis password in the app's Secret: the one the bundled Redis reads, when it reads that Secret. */}}
{{- define "pipeshub-ai.redisPasswordKey" -}}
{{- $redisStore := include "pipeshub-ai.bundledStore" (dict "root" . "store" "redis") | fromJson -}}
{{- if include "pipeshub-ai.external.redisSecret" . -}}
{{- .Values.redis.external.passwordKey | default "redis-password" -}}
{{- else if and (not (include "pipeshub-ai.createSecrets" .)) (eq ($redisStore.existingSecret | default "") (include "pipeshub-ai.redisSecretName" .)) -}}
{{- $redisStore.passwordKey -}}
{{- else -}}
redis-password
{{- end -}}
{{- end -}}

{{/*
Refuses an upgrade that would delete a Secret still in use: the chart's own app Secret once existingSecrets or
externalSecrets replaces it, and the bundled MongoDB's or Redis's once its existingSecret is set and names that
Secret. Helm spares an object whose live copy is annotated helm.sh/resource-policy=keep. Only a render that reads the
cluster can check: `helm template` and Argo CD see no live Secret.
*/}}
{{- define "pipeshub-ai.validateDroppedSecrets" -}}
{{- if .Release.IsUpgrade -}}
{{- $root := . -}}
{{- if not (include "pipeshub-ai.createSecrets" .) -}}
{{- include "pipeshub-ai.refuseDroppedSecret" (dict "root" . "name" (printf "%s-secrets" (include "pipeshub-ai.fullname" .))) -}}
{{- end -}}
{{- $stores := list (include "pipeshub-ai.bundledStore" (dict "root" . "store" "mongodb") | fromJson) (include "pipeshub-ai.bundledStore" (dict "root" . "store" "redis") | fromJson) -}}
{{- $used := list -}}
{{- range $stores -}}{{- $used = append $used .existingSecret -}}{{- end -}}
{{- if not (include "pipeshub-ai.createSecrets" .) -}}
{{- $used = concat $used (list (include "pipeshub-ai.mongodbSecretName" .) (include "pipeshub-ai.redisSecretName" .)) -}}
{{- end -}}
{{- if not .Values.secretManagement.externalSecrets.enabled -}}
{{- $mounted := list (include "pipeshub-ai.secretName" .) (include "pipeshub-ai.neo4jSecretName" .) (include "pipeshub-ai.arangoSecretName" .) (include "pipeshub-ai.qdrantSecretName" .) -}}
{{- range $name := concat $mounted $used | compact | uniq -}}
{{- include "pipeshub-ai.refuseOwnedSecret" (dict "root" $root "name" $name) -}}
{{- end -}}
{{- end -}}
{{- range $store := $stores -}}
{{- if and $store.existingSecret (has $store.ownSecret $used) -}}
{{- include "pipeshub-ai.refuseDroppedSecret" (dict "root" $root "name" $store.ownSecret) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* A live ExternalSecret as JSON, "{}" when there is none. Usage: (dict "root" . "apiVersion" "x" "name" "y") */}}
{{- define "pipeshub-ai.live.externalSecret" -}}
{{- lookup .apiVersion "ExternalSecret" .root.Release.Namespace .name | toJson -}}
{{- end -}}

{{/*
Fails when the live Secret belongs to this release's ExternalSecret and the render no longer has it: Kubernetes
deletes an owned Secret with its owner. An ExternalSecret of yours, or one annotated to be kept, stays.
Usage: include "pipeshub-ai.refuseOwnedSecret" (dict "root" . "name" "x")
*/}}
{{- define "pipeshub-ai.refuseOwnedSecret" -}}
{{- $root := .root -}}
{{- $name := .name -}}
{{- $chartOwn := printf "%s-externalsecret" (include "pipeshub-ai.fullname" $root) -}}
{{- $metadata := (include "pipeshub-ai.live.secret" . | fromJson).metadata | default dict -}}
{{- range $owner := $metadata.ownerReferences | default list -}}
{{- if and (eq $owner.kind "ExternalSecret") (eq $owner.name $chartOwn) -}}
{{- $liveOwner := include "pipeshub-ai.live.externalSecret" (dict "root" $root "apiVersion" $owner.apiVersion "name" $owner.name) | fromJson -}}
{{- $annotations := ($liveOwner.metadata | default dict).annotations | default dict -}}
{{- if and (eq (index $annotations "meta.helm.sh/release-name" | default "") $root.Release.Name) (eq (index $annotations "meta.helm.sh/release-namespace" | default "") $root.Release.Namespace) (ne (index $annotations "helm.sh/resource-policy" | default "") "keep") -}}
{{- fail (printf "Secret %s belongs to ExternalSecret %s, which this upgrade removes, so Kubernetes would delete the Secret. Save a copy of the Secret first: (umask 077; kubectl get secret %s --namespace %s -o yaml > %s-backup.yaml). Then release it, and upgrade again: kubectl delete externalsecret %s --namespace %s --cascade=orphan. Without --cascade=orphan that command deletes the Secret." $name $owner.name $name $root.Release.Namespace $name $owner.name $root.Release.Namespace) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Fails when this release's Helm wrote the live Secret and would delete it. External Secrets copies the release's
annotations onto the Secrets it writes, so a Secret with an owner or with its marks is not one of Helm's.
Usage: include "pipeshub-ai.refuseDroppedSecret" (dict "root" . "name" "x")
*/}}
{{- define "pipeshub-ai.refuseDroppedSecret" -}}
{{- $metadata := (include "pipeshub-ai.live.secret" . | fromJson).metadata | default dict -}}
{{- $annotations := $metadata.annotations | default dict -}}
{{- $external := $metadata.ownerReferences -}}
{{- range $key, $_ := merge (dict) $annotations ($metadata.labels | default dict) -}}
{{- if hasPrefix "reconcile.external-secrets.io/" $key -}}{{- $external = true -}}{{- end -}}
{{- end -}}
{{- $ours := and (eq (index $annotations "meta.helm.sh/release-name" | default "") .root.Release.Name) (eq (index $annotations "meta.helm.sh/release-namespace" | default "") .root.Release.Namespace) -}}
{{- if and $ours (not $external) (ne (index $annotations "helm.sh/resource-policy" | default "") "keep") -}}
{{- fail (printf "This upgrade stops writing Secret %s, so Helm would delete it. Keep it first, then upgrade again: kubectl annotate secret %s --namespace %s helm.sh/resource-policy=keep" .name .name .root.Release.Namespace) -}}
{{- end -}}
{{- end -}}

{{/*
With existingSecrets or externalSecrets the app's passwords come from your Secret, and the bundled Bitnami MongoDB
and Redis generate their own unless told otherwise. Passes when both read the same Secret and key, when the
password is given to the subchart and no live Secret contradicts it, or when the live Secrets hold the same value.
*/}}
{{- define "pipeshub-ai.validateBundledStoreSecrets" -}}
{{- if not (include "pipeshub-ai.createSecrets" .) -}}
{{- if and .Values.mongodb.enabled .Values.mongodb.auth.enabled -}}
{{- $app := include "pipeshub-ai.mongodbSecretName" . -}}
{{- $mongodbStore := include "pipeshub-ai.bundledStore" (dict "root" . "store" "mongodb") | fromJson -}}
{{- include "pipeshub-ai.checkStorePassword" (dict "root" . "store" "MongoDB" "bundled" $mongodbStore "appSecret" $app "appKey" "mongodb-password" "fix" (printf "Set mongodb.auth.existingSecret=%s. That Secret needs mongodb-root-password (the same value as mongodb-password) and, for a replica set, mongodb-replica-set-key. On an existing release copy the running values from Secret %s into it first: the upgrade deletes that Secret, and members with a new replica set key cannot join" $app $mongodbStore.ownSecret)) -}}
{{- end -}}
{{- if and .Values.redis.enabled .Values.redis.auth.enabled -}}
{{- $app := include "pipeshub-ai.redisSecretName" . -}}
{{- $redisStore := include "pipeshub-ai.bundledStore" (dict "root" . "store" "redis") | fromJson -}}
{{- include "pipeshub-ai.checkStorePassword" (dict "root" . "store" "Redis" "bundled" $redisStore "appSecret" $app "appKey" (include "pipeshub-ai.redisPasswordKey" .) "fix" (printf "Set redis.auth.existingSecret=%s, so Redis reads redis-password from the Secret the app reads. On an existing release put the running password from Secret %s in it first, or restart the app and Redis together" $app $redisStore.ownSecret)) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Compares the password the app logs in with against the one the bundled store holds for that account.
*/}}
{{- define "pipeshub-ai.checkStorePassword" -}}
{{- $bundled := .bundled -}}
{{- $existing := $bundled.existingSecret -}}
{{- $key := $bundled.passwordKey -}}
{{- $password := $bundled.password -}}
{{- $anyGiven := $password -}}
{{- /* MongoDB has accounts: the app logs in with the mongodb-username and mongodb-password its Secret declares. */ -}}
{{- $appUser := "" -}}
{{- $index := -1 -}}
{{- if eq .store "MongoDB" -}}
{{- $appUser = include "pipeshub-ai.liveValue" (dict "root" .root "name" .appSecret "key" "mongodb-username") | b64dec -}}
{{- range $i, $user := $bundled.users -}}
{{- if and (eq $user.name $appUser) (ne $appUser $bundled.rootUser) -}}{{- $index = $i -}}{{- end -}}
{{- if not $appUser -}}{{- $anyGiven = $anyGiven | default $user.password -}}{{- end -}}
{{- end -}}
{{- if ge (int $index) 0 -}}
{{- $key = "mongodb-passwords" -}}
{{- $password = (index $bundled.users (int $index)).password -}}
{{- $anyGiven = $password -}}
{{- end -}}
{{- end -}}
{{- /* An account of your own (neither root nor one the subchart creates) has nothing to do with the store's passwords. */ -}}
{{- if not (and $appUser (ne $appUser $bundled.rootUser) (lt (int $index) 0)) -}}
{{- $appValue := include "pipeshub-ai.liveValue" (dict "root" .root "name" .appSecret "key" .appKey) -}}
{{- $storeValue := "" -}}
{{- if and $password (not $existing) -}}
{{- $storeValue = $password | b64enc -}}
{{- else -}}
{{- $storeValue = include "pipeshub-ai.liveValue" (dict "root" .root "name" ($existing | default $bundled.ownSecret) "key" $key) -}}
{{- if and $storeValue (ge (int $index) 0) -}}
{{- $held := splitList "," ($storeValue | b64dec) -}}
{{- $storeValue = "" -}}
{{- if lt (int $index) (len $held) -}}{{- $storeValue = index $held (int $index) | b64enc -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- if and (eq $existing .appSecret) (or (eq .store "MongoDB") (eq .appKey $key)) -}}
{{- /* One Secret for both: a fresh volume is written from it. A running one keeps what it was written with. */ -}}
{{- if and .root.Release.IsInstall $appUser $appValue $storeValue (ne $appValue $storeValue) -}}
{{- if ge (int $index) 0 -}}
{{- fail (printf "The app logs in to MongoDB as %s, but mongodb-password in Secret %s differs from that user's entry in its mongodb-passwords. Give both the same value." $appUser .appSecret) -}}
{{- end -}}
{{- fail (printf "The app logs in to MongoDB as %s, but mongodb-password and mongodb-root-password differ in Secret %s. Give both the same value, or name an account of your own in mongodb-username." $appUser .appSecret) -}}
{{- end -}}
{{- else -}}
{{- $agree := and $appValue (eq $appValue $storeValue) -}}
{{- $given := and (not $existing) $anyGiven -}}
{{- /* The override covers only a Secret you name for the store, and only when neither value can be read. */ -}}
{{- $trusted := and .root.Values.secretManagement.allowSeparateStoreSecrets $existing (not $appValue) (not $storeValue) -}}
{{- if not (or $agree (and $given (not $appValue)) $trusted) -}}
{{- $override := "" -}}
{{- if and $existing (not $appValue) (not $storeValue) -}}
{{- $override = " If the two Secrets already hold the same password and this render cannot read them (helm template, Argo CD), set secretManagement.allowSeparateStoreSecrets=true" -}}
{{- end -}}
{{- fail (printf "The app reads the %s password from Secret %s, and the bundled %s would not use it. %s.%s" .store .appSecret .store .fix $override) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Qdrant API key for the chart-created Secret: qdrant.apiKey, else the key this
release's Secret already holds, so an upgrade need not pass it again. Never
generated: `helm template` and GitOps renders cannot see the cluster, and a
fresh key per render would put the app and Qdrant on different keys.
*/}}
{{- define "pipeshub-ai.qdrantApiKey" -}}
{{- if .Values.qdrant.apiKey -}}
{{- .Values.qdrant.apiKey -}}
{{- else -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (printf "%s-secrets" (include "pipeshub-ai.fullname" .)) -}}
{{- if and $existing $existing.data (hasKey $existing.data "qdrant-api-key") -}}
{{- index $existing.data "qdrant-api-key" | b64dec -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Pod-template annotation value that changes with the Qdrant key, so a rotation
restarts the app and Qdrant together instead of leaving one on the old key.
Keyed with secretKey (required whenever the chart creates the Secret) so
anyone who can read pod specs cannot brute-force a weak key offline.
*/}}
{{- define "pipeshub-ai.qdrantApiKeyChecksum" -}}
{{- printf "%s:%s" (required "secretKey is required" (include "pipeshub-ai.secretKey" .)) (include "pipeshub-ai.qdrantApiKey" .) | sha256sum | trunc 16 -}}
{{- end -}}

{{/*
Validate required secrets are provided when not using external or existing secrets
This helper is called during template rendering to fail fast with clear error messages
*/}}
{{- define "pipeshub-ai.validateRequiredSecrets" -}}
{{- if not .Values.secretManagement.externalSecrets.enabled }}
  {{- if not .Values.secretManagement.existingSecrets.enabled }}
    {{- if not (include "pipeshub-ai.secretKey" .) }}
      {{- fail "secretKey is required when not using external secrets or existing secrets. Generate with: openssl rand -hex 32" }}
    {{- end }}
    
    {{- include "pipeshub-ai.validateKeptSecret" . }}

    {{- /* Validate MongoDB credentials */ -}}
    {{- if and .Values.mongodb.auth.enabled (not .Values.mongodb.auth.rootPassword) (not (include "pipeshub-ai.external.mongodb" .)) }}
      {{- fail "mongodb.auth.rootPassword is required when MongoDB auth is enabled. Set via --set mongodb.auth.rootPassword=<password>" }}
    {{- end }}
    
    {{- /* Validate Redis credentials */ -}}
    {{- if and .Values.redis.auth.enabled (not .Values.redis.auth.password) (not (include "pipeshub-ai.external.redisSecret" .)) }}
      {{- fail "redis.auth.password is required when Redis auth is enabled. Set via --set redis.auth.password=<password>" }}
    {{- end }}
    
    {{- /* Validate Neo4j credentials */ -}}
    {{- if .Values.neo4j.enabled }}
      {{- if not .Values.neo4j.auth.password }}
        {{- fail "neo4j.auth.password is required when Neo4j is enabled. Set via --set neo4j.auth.password=<password>" }}
      {{- end }}
      {{- if eq .Values.neo4j.auth.password "your_password" }}
        {{- fail "neo4j.auth.password must not use default placeholder 'your_password'. Set a secure password." }}
      {{- end }}
    {{- end }}
    
    {{- /* Validate ArangoDB credentials */ -}}
    {{- if .Values.arango.enabled }}
      {{- if not .Values.arango.auth.rootPassword }}
        {{- fail "arango.auth.rootPassword is required when ArangoDB is enabled. Set via --set arango.auth.rootPassword=<password>" }}
      {{- end }}
      {{- if eq .Values.arango.auth.rootPassword "root" }}
        {{- fail "arango.auth.rootPassword must not use default placeholder 'root'. Set a secure password." }}
      {{- end }}
    {{- end }}

    {{- /* Validate Qdrant API key */ -}}
    {{- if not (include "pipeshub-ai.external.qdrant" .) }}
    {{- $qdrantApiKey := include "pipeshub-ai.qdrantApiKey" . }}
    {{- if not $qdrantApiKey }}
      {{- fail "qdrant.apiKey is required. Set via --set qdrant.apiKey=\"$(openssl rand -hex 32)\" and keep it for later upgrades." }}
    {{- end }}
    {{- if has $qdrantApiKey (list "api_key" "your_qdrant_api_key" "your_qdrant_secret_api_key" "qdrant") }}
      {{- fail (printf "qdrant.apiKey must not use default placeholder '%s'. Set a secure key via --set qdrant.apiKey=\"$(openssl rand -hex 32)\"; see \"Qdrant API key\" in the chart README." $qdrantApiKey) }}
    {{- end }}
    {{- end }}
  {{- end }}
{{- else }}
  {{- if not .Values.secretManagement.externalSecrets.secretStoreRef.name }}
    {{- fail "secretManagement.externalSecrets.secretStoreRef.name is required when externalSecrets is enabled" }}
  {{- end }}
{{- end }}

{{- if .Values.secretManagement.existingSecrets.enabled }}
  {{- if not .Values.secretManagement.existingSecrets.appSecretName }}
    {{- fail "secretManagement.existingSecrets.appSecretName is required when existingSecrets is enabled" }}
  {{- end }}
{{- end }}

{{- include "pipeshub-ai.validateDroppedSecrets" . }}
{{- include "pipeshub-ai.validateBundledStoreSecrets" . }}

{{- /* Validate persistence vs replica count
       The main app Deployment shares ONE PVC across all pods. With a ReadWriteOnce
       volume (the default on EKS gp2/gp3, GKE pd-standard, AKS managed-disk) only
       one pod can attach the volume and the remaining replicas will be stuck Pending
       with "Multi-Attach error". Block the install with a clear message instead.
*/ -}}
{{- /* With replicaRange set, the most pods the controller may run, not replicaCount (unused then). */ -}}
{{- $effectiveReplicas := include "pipeshub-ai.maxReplicas" . | int }}
{{- if and .Values.persistence.enabled (gt $effectiveReplicas 1) }}
  {{- $modes := .Values.persistence.accessModes | default (list) }}
  {{- $hasRWX := has "ReadWriteMany" $modes }}
  {{- if not $hasRWX }}
    {{- fail (printf "persistence requires ReadWriteMany when running >1 replica (effective replicas: %d). The app Deployment shares one PVC across all pods; with ReadWriteOnce (EBS gp2/gp3, GKE pd-standard, AKS managed-disk) only one pod can attach and the rest stay Pending with Multi-Attach error. Fix one of: (a) use an RWX StorageClass (EFS on EKS / Filestore on GKE / Azure Files on AKS) with --set 'persistence.accessModes={ReadWriteMany}' --set persistence.storageClass=<rwx-class>; (b) single replica: --set replicaCount=1 with replicaRange left empty; (c) disable shared persistence: --set persistence.enabled=false." $effectiveReplicas) }}
  {{- end }}
{{- end }}
{{- end }}

{{/*
Validate that SANDBOX_MODE=docker actually has a daemon to reach, and that
SANDBOX_MODE=local carries the dev flag the service would otherwise refuse it
without.

Without one, `run_code` fails at provision with an opaque Docker error in the
middle of a user's conversation. Failing here instead makes the operator
choose how code execution is isolated, at install time, with the options in
front of them.

Also refuses a Docker socket mounted into the application container: that is
the raw daemon API with no policy in between, i.e. root on the node.
*/}}
{{- define "pipeshub-ai.validateSandbox" -}}
{{- if and (eq (include "pipeshub-ai.sandboxMode" .) "local") (ne (include "pipeshub-ai.sandboxAllowLocal" .) "true") }}
  {{- fail "config.sandboxMode is \"local\", which runs generated code as a subprocess of this pod with no container isolation, and the service refuses it unless config.sandboxAllowLocal=true. Set that only on a single-tenant development cluster; otherwise use broker, docker or e2b." }}
{{- end }}
{{- $socketError := "mounts a Docker socket into the application container, which gives it, and any code it runs, root on the node. Use --set sandbox.dind.enabled=true with config.sandboxMode=broker (the daemon then sits in the sandbox-broker pod) or docker (the app then reaches it only through the docker-proxy policy sidecar), or --set config.sandboxMode=e2b." }}
{{- range $mounts := list .Values.extraVolumeMounts .Values.volumeMounts }}
  {{- range $mounts }}
    {{- if kindIs "map" . }}
      {{- $named := list (.mountPath | default "") (.subPath | default "") (.subPathExpr | default "") }}
      {{- if or (eq (toString (.name | default "")) "dind-sock") (include "pipeshub-ai.namesRuntimeSocket" $named) }}
        {{- fail (printf "extraVolumeMounts/volumeMounts %s" $socketError) }}
      {{- end }}
    {{- end }}
  {{- end }}
{{- end }}
{{- range .Values.extraEnv }}
  {{- if and (kindIs "map" .) (eq (toString (.name | default "")) "SANDBOX_MAX_RUN_TIMEOUT_S") }}
    {{- fail "extraEnv sets SANDBOX_MAX_RUN_TIMEOUT_S, which reaches only the app container, so the docker-proxy reaper would keep its own age and remove longer runs mid-way. Set config.sandboxMaxRunTimeoutS instead; it configures both containers." }}
  {{- end }}
{{- end }}
{{- range $volumes := list .Values.extraVolumes .Values.volumes }}
  {{- range $volumes }}
    {{- if and (kindIs "map" .) (kindIs "map" .hostPath) }}
      {{- if or (eq (toString (.hostPath.type | default "")) "Socket") (include "pipeshub-ai.hostPathReachesRuntimeSocket" (toString (.hostPath.path | default ""))) }}
        {{- fail (printf "extraVolumes/volumes %s" $socketError) }}
      {{- end }}
    {{- end }}
  {{- end }}
{{- end }}
{{- if eq (include "pipeshub-ai.sandboxMode" .) "broker" }}
  {{- if not (or .Values.sandbox.dind.enabled .Values.config.dockerHost) }}
    {{- fail "config.sandboxMode is \"broker\" but no Docker daemon is configured for the sandbox broker, so run_code would fail at runtime. Pick one: (a) --set sandbox.dind.enabled=true to run a Docker-in-Docker sidecar in the sandbox-broker pod (needs a PRIVILEGED container - see sandbox.dind in values.yaml; the application pods get no daemon); (b) --set config.dockerHost=tcp://<host>:2375 to use a daemon you run; (c) --set config.sandboxMode=e2b with an E2B_API_KEY to execute off-cluster; (d) --set config.sandboxMode=local --set config.sandboxAllowLocal=true to run generated code as a subprocess of this pod - NO container isolation, acceptable only for single-tenant development clusters; or (e) --set config.sandboxMode=off to turn code execution off." }}
  {{- end }}
{{- end }}
{{- if .Values.sandbox.dind.enabled }}
  {{- $limits := (.Values.sandbox.dind.resources | default dict).limits | default dict }}
  {{- if not (and $limits.memory $limits.cpu) }}
    {{- fail "sandbox.dind.resources.limits.memory and limits.cpu are required: the code sandbox cap is sized from the dind limits, and a container without a limit would be sized from the whole node." }}
  {{- end }}
  {{- $live := .Values.sandbox.dind.liveLimit | default dict }}
  {{- if $live.enabled }}
    {{- $interval := int ($live.exportIntervalSeconds | default 5) }}
    {{- if or (lt $interval 2) (gt $interval 15) }}
      {{- fail "sandbox.dind.liveLimit.exportIntervalSeconds must be 2..15: docker-proxy treats counters older than 20 s as missing." }}
    {{- end }}
    {{- /* The app needs memHard >= memHigh + 0.01 and otherwise drops both to their defaults; an empty one is its default. */}}
    {{- if or $live.memHigh $live.memHard }}
      {{- $high := float64 ($live.memHigh | default "0.90") }}
      {{- $hard := float64 ($live.memHard | default "0.95") }}
      {{- /* Same tolerance as the app: a gap of exactly 0.01 passes despite float rounding (0.94 - 0.93 < 0.01). */}}
      {{- if lt (subf $hard $high) 0.009999999 }}
        {{- fail "sandbox.dind.liveLimit.memHigh must be below memHard by at least 0.01 (empty values are 0.90 and 0.95): runs are held back above memHigh and the limit halves above memHard." }}
      {{- end }}
    {{- end }}
  {{- end }}
{{- end }}
{{- if eq (include "pipeshub-ai.sandboxMode" .) "docker" }}
  {{- if not (or .Values.sandbox.dind.enabled .Values.config.dockerHost) }}
    {{- fail "config.sandboxMode is \"docker\" but no Docker daemon is configured, so run_code would fail at runtime. Pick one: (a) --set sandbox.dind.enabled=true to run a Docker-in-Docker sidecar behind the docker-proxy policy sidecar (needs a PRIVILEGED container - see sandbox.dind in values.yaml); (b) --set config.dockerHost=tcp://<host>:2375 to use a daemon you run, behind the same policy proxy (python -m app.docker_proxy_main); (c) --set config.sandboxMode=e2b with an E2B_API_KEY to execute off-cluster; (d) --set config.sandboxMode=local --set config.sandboxAllowLocal=true to run generated code as a subprocess of this pod - NO container isolation, acceptable only for single-tenant development clusters; or (e) --set config.sandboxMode=off to turn code execution off." }}
  {{- end }}
{{- end }}
{{- include "pipeshub-ai.dindInAppPodCheck" . }}
{{- end }}

{{/*
Refuses a first install that would put the privileged DinD sidecar in the
application pod only because config.sandboxMode was left empty: a container
escape there lands on the node beside the app's secrets. An explicit
sandboxMode=docker is the operator's choice and passes.

An existing release keeps rendering what it runs (ADR-OPS-07), so this fires
only when the render can see the cluster and the release is not on it.
`helm template` and GitOps renderers without cluster access report an install
on every sync and are left alone; so is a render of an installed release that
reads the cluster but is not an upgrade (`helm template --dry-run=server`).
*/}}
{{- define "pipeshub-ai.dindInAppPodCheck" -}}
{{- $unset := eq (.Values.config.sandboxMode | default "" | toString | trim) "" -}}
{{- if and .Release.IsInstall .Values.sandbox.dind.enabled $unset (eq (include "pipeshub-ai.sandboxMode" .) "docker") -}}
{{- /* The release's own Deployment first: whoever may get it but not list Deployments can still render a release that runs. */ -}}
{{- if and (not (include "pipeshub-ai.live.appDeployment" . | fromJson)) (include "pipeshub-ai.live.cluster" .) -}}
{{- fail "sandbox.dind.enabled=true with config.sandboxMode unset would run the PRIVILEGED Docker daemon inside the application pod, next to the app's secrets. A new install must choose: (a) --set hardened=true, the profile for new installs, which runs the daemon in the separate sandbox-broker pod; (b) --set config.sandboxMode=broker for that pod alone; or (c) --set config.sandboxMode=docker to accept the daemon in the application pod. (a) and (b) need an image whose image.capabilities lists sandbox-broker; for an older image use (c), or config.sandboxMode=off to turn code execution off. Nothing was installed." -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Container-runtime sockets on a node. Any of them is as good as the Docker API:
whoever can write to it can start a privileged container. Each is listed once
under /run and expanded to the /var/run spelling as well, because /var/run is
usually a symlink to /run and a hostPath under either reaches the same socket.
*/}}
{{- define "pipeshub-ai.runtimeSocketPaths" -}}
{{- $paths := list -}}
{{- range list "/run/docker.sock" "/run/containerd/containerd.sock" "/run/k3s/containerd/containerd.sock" "/run/crio/crio.sock" "/run/podman/podman.sock" "/run/dockershim.sock" "/run/cri-dockerd.sock" -}}
  {{- $paths = append (append $paths .) (printf "/var%s" .) -}}
{{- end -}}
{{- $paths | toJson -}}
{{- end -}}

{{/*
"true" when any of the given strings names a runtime socket file. Used on mount
paths and subPaths, where only the file name is visible.
*/}}
{{- define "pipeshub-ai.namesRuntimeSocket" -}}
{{- $hit := false -}}
{{- $sockets := include "pipeshub-ai.runtimeSocketPaths" . | fromJsonArray -}}
{{- range $value := . -}}
  {{- range $socket := $sockets -}}
    {{- if and $value (contains (base $socket) (toString $value)) -}}
      {{- $hit = true -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if $hit }}true{{ end -}}
{{- end -}}

{{/*
"true" when a hostPath is a runtime socket or a directory that holds one, so /,
/run and /var/run are caught as well as the socket file itself.
*/}}
{{- define "pipeshub-ai.hostPathReachesRuntimeSocket" -}}
{{- $hit := false -}}
{{- if . -}}
  {{- $path := clean . -}}
  {{- range $socket := include "pipeshub-ai.runtimeSocketPaths" . | fromJsonArray -}}
    {{- if or (eq $path "/") (eq $path $socket) (hasPrefix (printf "%s/" $path) $socket) (contains (base $socket) $path) -}}
      {{- $hit = true -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if $hit }}true{{ end -}}
{{- end -}}

{{/*
Canonical `config.sandboxMode`, validated against what the service accepts.

The runtime loader upper-cases before matching, so DOCKER/Docker/docker all
select the Docker backend there. Comparing the raw value in the chart meant
`sandboxMode: DOCKER` skipped the daemon validation below while the service
still chose Docker — the install succeeded and run_code failed at provision.
Emitting the canonical spelling into the env var keeps both layers reading
the same thing.
*/}}
{{- define "pipeshub-ai.sandboxMode" -}}
{{- $value := .Values.config.sandboxMode -}}
{{- /* YAML 1.1 reads an unquoted `sandboxMode: off` as boolean false, which `default` would treat as unset. */ -}}
{{- if and (kindIs "bool" $value) (not $value) -}}
{{- $value = "off" -}}
{{- end -}}
{{- $raw := $value | default "" | toString -}}
{{- $mode := $raw | trim | lower -}}
{{- $brokerImage := eq (include "pipeshub-ai.imageCan" (dict "root" . "cap" "sandbox-broker")) "true" -}}
{{- if eq $mode "" -}}
{{- /* Unset follows the security profile (ADR-OPS-07): upstream's chart ran docker; hardened runs the broker, when
       the image has one. */ -}}
{{- $mode = ternary "broker" "docker" (and $brokerImage (eq (include "pipeshub-ai.hardened" .) "true")) -}}
{{- end -}}
{{- if not (has $mode (list "local" "docker" "e2b" "broker" "off")) -}}
  {{- fail (printf "config.sandboxMode=%q is not a supported coding sandbox. Use one of: broker, local, docker, e2b, off." $raw) -}}
{{- end -}}
{{- if and (eq $mode "broker") (not $brokerImage) -}}
  {{- fail (printf "config.sandboxMode=broker, but image.capabilities (%q) does not list sandbox-broker: the image is older than the sandbox broker. Use config.sandboxMode=docker, or an image that has it." (.Values.image.capabilities | default "none" | toString)) -}}
{{- end -}}
{{- $mode -}}
{{- end -}}

{{/*
Canonical `config.sandboxAllowLocal`: "true" or "false".

Parsed the way the service parses SANDBOX_ALLOW_LOCAL (1/true/yes/on, any
case), so the install check and the rendered env var cannot disagree. A plain
truthiness test let `--set-string config.sandboxAllowLocal=false` (a
non-empty string) past the check, and the service then refused local anyway.
*/}}
{{- define "pipeshub-ai.sandboxAllowLocal" -}}
{{- $raw := .Values.config.sandboxAllowLocal | default false | toString | trim | lower -}}
{{- ternary "true" "false" (has $raw (list "1" "true" "yes" "on")) -}}
{{- end -}}

{{/*
Effective DOCKER_HOST, or "" when no daemon is configured.

Single source for the precedence so the deployment's env var and the NOTES
description cannot disagree: an explicitly configured daemon wins, otherwise
the docker-proxy sidecar's loopback address if DinD is being deployed. The
proxy binds 127.0.0.1 only, so "localhost" resolving to ::1 first would miss.
*/}}
{{- define "pipeshub-ai.dockerHost" -}}
{{- if .Values.config.dockerHost -}}
{{- .Values.config.dockerHost -}}
{{- else if .Values.sandbox.dind.enabled -}}
{{- printf "tcp://127.0.0.1:%v" .Values.sandbox.dind.port -}}
{{- end -}}
{{- end -}}

{{/*
How run_code actually executes: local | e2b | dind | external.

Deploying the sidecar and USING it are independent — `sandbox.dind.enabled`
creates a privileged container whatever the backend is, while
`config.sandboxMode` and `config.dockerHost` decide what run_code talks to.
Describing one in terms of the other is how the notes came to claim
Docker-in-Docker for an e2b deployment.
*/}}
{{/*
sandbox.capacity.maxTotal when it is a number above 0, else empty: 0 (or
anything not a positive number) means "sized automatically", like "", so it
never turns into the app's 1024 or drops the external-daemon split.
*/}}
{{- define "pipeshub-ai.sandboxMaxTotal" -}}
{{- $raw := .Values.sandbox.capacity.maxTotal -}}
{{- if and $raw (gt (float64 $raw) 0.0) -}}
{{- $total := float64 $raw -}}
{{- if or (ne $total (float64 (int64 $total))) (not (regexMatch "^[0-9]+(\\.0*)?$" (toString $raw | trim))) -}}
{{- fail (printf "sandbox.capacity.maxTotal must be a whole number of sandboxes, got %v" $raw) -}}
{{- end -}}
{{- int64 $total -}}
{{- end -}}
{{- end -}}

{{/*
A Kubernetes quantity as a plain number, so equal amounts written
differently compare equal ("2" and "2000m", "1Gi" and "1024Mi"). Anything
it cannot read is returned unchanged.
*/}}
{{- define "pipeshub-ai.quantity" -}}
{{- $q := toString . | trim -}}
{{- $num := regexFind "^[0-9]+(\\.[0-9]+)?" $q -}}
{{- $suffix := trimPrefix $num $q -}}
{{- $binary := dict "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 -}}
{{- $decimal := dict "" 1.0 "k" 1000.0 "M" 1000000.0 "G" 1000000000.0 "T" 1000000000000.0 "P" 1000000000000000.0 -}}
{{- if not $num -}}
{{- $q -}}
{{- else if eq $suffix "m" -}}
{{- divf (float64 $num) 1000.0 -}}
{{- else if hasKey $binary $suffix -}}
{{- mulf (float64 $num) (index $binary $suffix) -}}
{{- else if hasKey $decimal $suffix -}}
{{- mulf (float64 $num) (index $decimal $suffix) -}}
{{- else -}}
{{- $q -}}
{{- end -}}
{{- end -}}

{{/*
How many pods share one Docker daemon, when each must size its code sandbox
cap to its share of it: the most pods that can run, when there is more than
one, and either config.dockerHost set with sandbox.capacity.maxTotal empty,
or the sandbox broker's daemon (ADR-CAP-02: the broker enforces
sandbox.capacity.maxTotal, or the size of its daemon, on every sandbox, and
each pod takes its share of that). Empty otherwise.
*/}}
{{- define "pipeshub-ai.sandboxCapacityDivisor" -}}
{{- $path := include "pipeshub-ai.sandboxPath" . -}}
{{- if or (hasPrefix "broker" $path) (and (eq $path "external") (not (include "pipeshub-ai.sandboxMaxTotal" .))) -}}
{{- $pods := include "pipeshub-ai.maxReplicas" . | int -}}
{{- if gt $pods 64 -}}
{{- if hasPrefix "broker" $path -}}
{{- fail (printf "%d pods share the sandbox broker's Docker daemon, but the code sandbox splits its capacity at most 64 ways: lower the pod count (replicaRange.max or replicaCount)" $pods) -}}
{{- end -}}
{{- fail (printf "%d pods share one external Docker daemon, but the code sandbox splits its capacity at most 64 ways: lower the pod count (replicaRange.max or replicaCount) or set sandbox.capacity.maxTotal" $pods) -}}
{{- end -}}
{{- if gt $pods 1 -}}
{{- $pods -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The capacity variables the sandbox broker sizes its ceiling with
(ADR-CAP-02), read the way the app reads them: sandbox.capacity.maxTotal and
the sizing knobs, and with the broker's own dind sidecar its limits, as the
app pod's dind path passes them. Empty values are left out (sized).
*/}}
{{- define "pipeshub-ai.brokerCapacityEnv" -}}
{{- if and .Values.sandbox.dind.enabled (not .Values.config.dockerHost) }}
- name: SANDBOX_HOST_MEMORY_BYTES
  valueFrom:
    resourceFieldRef:
      containerName: dind
      resource: limits.memory
      divisor: "1"
- name: SANDBOX_HOST_CPU_MILLIS
  valueFrom:
    resourceFieldRef:
      containerName: dind
      resource: limits.cpu
      divisor: "1m"
- name: SANDBOX_MEMORY_SHARE
  value: {{ .Values.sandbox.capacity.memoryShare | default "0.9" | quote }}
{{- end }}
{{- with (include "pipeshub-ai.sandboxMaxTotal" .) }}
- name: SANDBOX_MAX_TOTAL
  value: {{ . | quote }}
{{- end }}
{{- range $name, $key := dict "SANDBOX_MIN_TOTAL" "minTotal" "SANDBOX_CPU_FACTOR" "cpuFactor" "SANDBOX_HOST_PID_LIMIT" "pidLimit" }}
{{- $value := index $.Values.sandbox.capacity $key }}
{{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "") }}
- name: {{ $name }}
  value: {{ $value | toString | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
The dind container's command when sandbox.dind.liveLimit is on: a loop that
writes the container's own cgroup counters to the socket volume every few
seconds (atomically, through a temp file), where docker-proxy serves them as
GET /_pipeshub/usage, then the image's entrypoint with the container args
unchanged. POSIX sh and busybox only, as in docker:*-dind. The PIPESHUB_*
variables let the chart test run it against fixture files.
*/}}
{{- define "pipeshub-ai.dindExporterScript" -}}
cg="${PIPESHUB_CGROUP_DIR:-/sys/fs/cgroup}"
out="${PIPESHUB_SIDECAR_STATS:-/var/run/dind/pipeshub-sidecar-stats}"
iv="${PIPESHUB_EXPORT_INTERVAL:-5}"
(
  n=0
  while :; do
    n=$((n+1))
    {
      echo "v 1"; echo "seq $n"
      for f in memory.max memory.current cpu.max; do
        if [ -r "$cg/$f" ]; then echo "$f $(cat "$cg/$f")"; fi
      done
      awk '$1=="file"||$1=="shmem"||$1=="anon"{print "memory.stat."$1, $2}' "$cg/memory.stat" 2>/dev/null
      awk '{print "memory.events.local."$1, $2}' "$cg/memory.events.local" 2>/dev/null
      awk '{print "cpu.stat."$1, $2}' "$cg/cpu.stat" 2>/dev/null
      awk '$1=="full"{split($2,a,"=");print "memory.pressure.full.avg10", a[2]}' "$cg/memory.pressure" 2>/dev/null
      awk '$1=="some"{split($2,a,"=");print "cpu.pressure.some.avg10", a[2]}' "$cg/cpu.pressure" 2>/dev/null
      for p in dockerd containerd; do
        pid=$(pidof "$p" 2>/dev/null | cut -d' ' -f1)
        # Optional: a missing process or an unreadable status must not stop the counters being published.
        if [ -n "$pid" ]; then awk -v p="$p" '/^VmRSS:/{print p".rss_kb", $2}' "/proc/$pid/status" 2>/dev/null || true; fi
      done
    } > "$out.tmp" && mv -f "$out.tmp" "$out"
    [ "${PIPESHUB_EXPORT_ONCE:-0}" = 1 ] && exit 0
    sleep "$iv"
  done
) &
if command -v dockerd-entrypoint.sh >/dev/null 2>&1; then exec dockerd-entrypoint.sh "$@"; fi
exec "$@"
{{- end -}}

{{- define "pipeshub-ai.sandboxPath" -}}
{{- $mode := include "pipeshub-ai.sandboxMode" . -}}
{{- if eq $mode "broker" -}}
{{- if .Values.config.dockerHost -}}broker-external{{- else -}}broker-dind{{- end -}}
{{- else if ne $mode "docker" -}}
{{- $mode -}}
{{- else if .Values.config.dockerHost -}}
external
{{- else -}}
dind
{{- end -}}
{{- end -}}

{{/*
Validate the Redis wiring before anything renders.

external.enabled needs either host (standalone, for example ElastiCache with
cluster mode disabled) or clusterEndpoints (Redis Cluster). Mixing them, or
pairing host with a cluster mode, used to render REDIS_HOST empty while
REDIS_MODE=standalone, and the client then connected to localhost.
*/}}
{{- define "pipeshub-ai.validateRedis" -}}
{{- if and .Values.redis.builtin.enabled .Values.redis.external.enabled -}}
  {{- fail "redis.builtin.enabled and redis.external.enabled cannot both be true." -}}
{{- end -}}
{{- $external := .Values.redis.external -}}
{{- $redisMode := .Values.redis.mode | default "standalone" -}}
{{- if $external.enabled -}}
  {{- if and $external.host $external.clusterEndpoints -}}
    {{- fail "redis.external.host and redis.external.clusterEndpoints cannot both be set. Use host for a standalone Redis (ElastiCache with cluster mode disabled) or clusterEndpoints for Redis Cluster." -}}
  {{- end -}}
  {{- if and $external.host (ne $redisMode "standalone") -}}
    {{- fail "redis.external.host requires redis.mode=standalone. A cluster-mode client ignores the host and needs redis.external.clusterEndpoints." -}}
  {{- end -}}
  {{- if and (not $external.host) (not $external.clusterEndpoints) -}}
    {{- fail "redis.external.enabled=true requires redis.external.host (standalone) or redis.external.clusterEndpoints (comma-separated host:port list)." -}}
  {{- end -}}
  {{- if and $external.clusterEndpoints (eq $redisMode "standalone") -}}
    {{- fail "redis.external.enabled=true requires a cluster-capable redis.mode (set redis.mode=cluster, or an EE mode supplied via redis.providerModule). REDIS_MODE=standalone ignores redis.external.clusterEndpoints and would connect to localhost." -}}
  {{- end -}}
  {{- if .Values.redis.enabled -}}
    {{- fail "redis.external.enabled=true also requires redis.enabled=false, otherwise the bundled Redis subchart is deployed and left unused." -}}
  {{- end -}}
{{- else if and (not .Values.redis.enabled) .Values.redis.builtin.enabled -}}
  {{- if ne (.Values.redis.mode | default "standalone") "standalone" -}}
    {{- fail "redis.builtin is a replication deployment, not a Redis Cluster. Use redis.mode=standalone with it. Redis Cluster still requires redis.external.enabled=true and redis.external.clusterEndpoints." -}}
  {{- end -}}
{{- else if and .Values.redis.enabled .Values.redis.builtin.enabled -}}
  {{- fail "redis.enabled and redis.builtin.enabled cannot both be true. Use redis.enabled=true for the Bitnami subchart or redis.enabled=false with redis.builtin.enabled=true for the chart-owned master and replica." -}}
{{- else if not .Values.redis.enabled -}}
  {{- fail "redis.enabled=false requires redis.external.enabled=true with redis.external.host or redis.external.clusterEndpoints, or redis.builtin.enabled=true; otherwise nothing provides Redis." -}}
{{- else if ne (.Values.redis.mode | default "standalone") "standalone" -}}
  {{- /*
    The bundled Bitnami subchart is *replication*, not Redis Cluster. Pointing
    a cluster-mode client at `<release>-redis-master` makes it attempt cluster
    discovery (CLUSTER SLOTS) against a server that has none, so it fails to
    connect -- and with no REDIS_CLUSTER_ENDPOINTS emitted there is nothing
    else for it to talk to. A non-standalone mode only makes sense with an
    external endpoint.
  */ -}}
  {{- fail (printf "redis.mode=%s requires redis.external.enabled=true with redis.external.clusterEndpoints. The bundled Redis subchart is a replication deployment, not a Redis Cluster, so a cluster-mode client cannot connect to it. Use redis.mode=standalone with the bundled chart." (.Values.redis.mode | default "standalone")) -}}
{{- end -}}
{{- end -}}

{{/*
The message broker is Redis Streams, Kafka or PostgreSQL (the app's PIPESHUB_STORE=postgres runtime); anything else (a
typo) is refused. The app reads MESSAGE_BROKER case-insensitively, so the chart accepts any case and renders it
lowercase (pipeshub-ai.brokerType); anything else (a would render no broker and take the other checks' branches silently.
*/}}
{{- define "pipeshub-ai.brokerType" -}}
{{- .Values.messageBroker.type | default "redis" | toString | trim | lower -}}
{{- end -}}

{{- define "pipeshub-ai.validateMessageBroker" -}}
{{- $type := include "pipeshub-ai.brokerType" . -}}
{{- if not (has $type (list "redis" "kafka" "postgres")) -}}
{{- fail (printf "messageBroker.type is %q: use \"redis\" (Redis Streams, the default), \"kafka\" or \"postgres\"." $type) -}}
{{- end -}}
{{- end -}}

{{/*
The last value Redis ends up with for the setting .name, reading .conf (redis.conf text) and then .flags (command-line
flags, each "--name value"), "" when never set. Redis takes the last line, and the bundled subchart appends a role's
configuration and extraFlags after commonConfiguration. Every extraFlags item is split on whitespace, so a flag and its
value may be one item or two. (Redis refuses to start on a "--name=value" flag, so that form sets nothing.)
*/}}
{{- define "pipeshub-ai.redisSetting" -}}
{{- $name := .name -}}
{{- $lines := splitList "\n" (.conf | default "" | toString) -}}
{{- $flags := list -}}
{{- range .flags | default (list) -}}
{{- $flags = concat $flags (regexSplit "\\s+" (trim (toString .)) -1) -}}
{{- end -}}
{{- $value := "" -}}
{{- range $lines -}}
{{- $fields := regexSplit "\\s+" (trim .) -1 -}}
{{- if and (ge (len $fields) 2) (eq (lower (trimAll "\"'" (index $fields 0))) $name) -}}
{{- $value = trimAll "\"'" (index $fields 1) -}}
{{- end -}}
{{- end -}}
{{- range $i, $flag := $flags -}}
{{- if and (lt (add1 $i) (len $flags)) (eq (lower (trimPrefix "--" $flag)) $name) -}}
{{- $value = trimAll "\"'" (index $flags (add1 $i)) -}}
{{- end -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{/*
A Redis memory size ("768mb", "2GB", "1073741824") in bytes, "" when it is not one. Redis reads the unit in any case:
k, m, g are powers of 1000; kb, mb, gb powers of 1024.
*/}}
{{- define "pipeshub-ai.redisBytes" -}}
{{- $v := lower (toString . | trim) -}}
{{- $units := dict "" 1 "b" 1 "k" 1000 "kb" 1024 "m" 1000000 "mb" 1048576 "g" 1000000000 "gb" 1073741824 -}}
{{- if regexMatch "^[0-9]+(b|k|kb|m|mb|g|gb)?$" $v -}}
{{- $num := regexFind "^[0-9]+" $v -}}
{{- mul (atoi $num) (index $units (trimPrefix $num $v)) -}}
{{- end -}}
{{- end -}}

{{/*
The memory limit of a resources block, "" when there is none. A null (`resources: null`, `limits: null`) reaches the
templates as a nil on Helm 3.17 and later (older Helm dropped the key), and `dig` fails on a nil in its path.
*/}}
{{- define "pipeshub-ai.memoryLimit" -}}
{{- $limits := (.resources | default dict).limits | default dict -}}
{{- $limits.memory | default "" -}}
{{- end -}}

{{/*
Refuses a Redis broker's maxmemory (.maxmemory, where it is set: .where) that is missing, zero, not a size, or above
the pod's memory limit (.limit, a Kubernetes quantity; not compared when empty). Without a maxmemory a backlog grows
until the pod is OOM-killed, and replaying the append-only file at start fills it again.
*/}}
{{- define "pipeshub-ai.redisMaxmemoryCheck" -}}
{{- $bytes := include "pipeshub-ai.redisBytes" .maxmemory -}}
{{- if or (not $bytes) (eq $bytes "0") -}}
{{- fail (printf "messageBroker.type=redis keeps queued events in Redis, but %s has maxmemory %q: it needs a size above zero (for example 768mb), or a backlog grows until the pod is OOM-killed. %s" .where (toString .maxmemory) .fix) -}}
{{- end -}}
{{- if .limit -}}
{{- $limit := include "pipeshub-ai.quantity" .limit -}}
{{- if and (regexMatch "^[0-9.e+]+$" $limit) (gt (float64 $bytes) (float64 $limit)) -}}
{{- fail (printf "messageBroker.type=redis keeps queued events in Redis, but %s has maxmemory %s, above its memory limit %s: the pod would be OOM-killed before Redis refuses a write. Lower maxmemory or raise the limit (leave room for the append-only file rewrite). %s" .where (toString .maxmemory) (toString .limit) .fix) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Redis as the message broker holds queued work, so it must refuse writes when full rather than drop entries or be
OOM-killed: maxmemory-policy must be noeviction (any other policy evicts stream entries when memory is full, and an
evicted entry is an event that is never processed, with nothing reporting it), and maxmemory must be above zero and
not above the pod's memory limit. For the bundled subchart this reads what each Redis pod ends up with
(commonConfiguration, then its role's configuration and extraFlags, the last setting wins, any case; no policy line
at all is Redis' own default, noeviction), against the memory limit the subchart renders (its resourcesPreset when
resources is unset); for the chart-owned Redis it is redis.builtin.maxmemory and
.maxmemoryPolicy. An external Redis is the operator's to configure.
*/}}
{{- define "pipeshub-ai.validateRedisBroker" -}}
{{- if eq (include "pipeshub-ai.brokerType" .) "redis" -}}
{{- $fix := "Set maxmemory-policy noeviction and a maxmemory below the container's memory limit. If this upgrade uses --reuse-values, the previous release's chart defaults replace this chart's: use --reset-then-reuse-values (Helm 3.14 or later) or pass your values files." -}}
{{- if .Values.redis.enabled -}}
{{- $redis := .Values.redis -}}
{{- $roles := list (list "master" ($redis.master | default dict)) -}}
{{- if ne (toString $redis.architecture) "standalone" -}}
{{- $roles = append $roles (list "replica" ($redis.replica | default dict)) -}}
{{- end -}}
{{- range $roles -}}
{{- $role := index . 1 -}}
{{- $conf := printf "%s\n%s" ($redis.commonConfiguration | default "" | toString) ($role.configuration | default "" | toString) -}}
{{- /* The subchart renders its configuration as a template, with the Redis chart and its own defaults, which this
chart does not see; so a maxmemory setting written as a template cannot be checked here, and is refused. */ -}}
{{- /* The guard reads the text; the subchart runs it. Any template action beside a maxmemory setting (an if, a comment
or trim marker that joins lines, an action split over lines, a quoted "{{ end }}") can change which setting is active,
so such a configuration is refused as a whole rather than parsed line by line. */ -}}
{{- if and (contains "{{" $conf) (contains "maxmemory" (lower $conf)) -}}
{{- fail (printf "messageBroker.type=redis keeps queued events in Redis, but the Redis configuration has maxmemory settings and a template action (\"{{\"): it sets or can change maxmemory or maxmemory-policy through a template, which this chart cannot evaluate as the Redis subchart will. Write maxmemory and maxmemory-policy as literal values, with no template actions in that configuration. %s" $fix) -}}
{{- end -}}
{{- /* The pod's memory limit: resources when set, else the subchart's resourcesPreset (its default nano; none: no limit). */ -}}
{{- $limit := include "pipeshub-ai.memoryLimit" $role -}}
{{- $preset := toString (hasKey $role "resourcesPreset" | ternary $role.resourcesPreset "nano") -}}
{{- if and (not $role.resources) (ne $preset "none") -}}
{{- $limit = dig "limits" "memory" "" (include "common.resources.preset" (dict "type" $preset) | fromYaml) -}}
{{- end -}}
{{- $policy := include "pipeshub-ai.redisSetting" (dict "conf" $conf "flags" $role.extraFlags "name" "maxmemory-policy") -}}
{{- if and $policy (ne (lower $policy) "noeviction") -}}
{{- fail (printf "messageBroker.type=redis keeps queued events in Redis, but the %s's maxmemory-policy is %q: it must be noeviction (an evicted stream entry is an event that is never processed). %s" (index . 0) $policy $fix) -}}
{{- end -}}
{{- $maxmemory := include "pipeshub-ai.redisSetting" (dict "conf" $conf "flags" $role.extraFlags "name" "maxmemory") -}}
{{- include "pipeshub-ai.redisMaxmemoryCheck" (dict "maxmemory" $maxmemory "limit" $limit "where" (printf "the %s" (index . 0)) "fix" $fix) -}}
{{- end -}}
{{- else if .Values.redis.builtin.enabled -}}
{{- if ne (lower (toString .Values.redis.builtin.maxmemoryPolicy)) "noeviction" -}}
{{- fail (printf "messageBroker.type=redis keeps queued events in Redis, but redis.builtin.maxmemoryPolicy is %q: it must be noeviction (an evicted stream entry is an event that is never processed)." (toString .Values.redis.builtin.maxmemoryPolicy)) -}}
{{- end -}}
{{- include "pipeshub-ai.redisMaxmemoryCheck" (dict "maxmemory" (toString .Values.redis.builtin.maxmemory) "limit" (include "pipeshub-ai.memoryLimit" (.Values.redis.builtin | default dict)) "where" "redis.builtin" "fix" "Set redis.builtin.maxmemory below redis.builtin.resources.limits.memory.") -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The live objects the upgrade checks read with lookup, each as JSON ("{}" when there is none, always on `helm template`).
Named defines so a test can hand a check a chosen answer.
*/}}
{{- define "pipeshub-ai.live.kafkaStatefulSet" -}}
{{- lookup "apps/v1" "StatefulSet" .Release.Namespace (printf "%s-kafka" (include "pipeshub-ai.fullname" .)) | toJson -}}
{{- end -}}

{{- define "pipeshub-ai.live.appDeployment" -}}
{{- lookup "apps/v1" "Deployment" .Release.Namespace (include "pipeshub-ai.fullname" .) | toJson -}}
{{- end -}}

{{/*
"true" when this render can read the cluster. A list lookup answers with an `items` key even when nothing matches or the
namespace does not exist yet; without a cluster, lookup answers an empty map. Deployments, because whoever installs the
chart creates them and renameCheck already lists them on every upgrade.
*/}}
{{- define "pipeshub-ai.live.cluster" -}}
{{- if hasKey (lookup "apps/v1" "Deployment" .Release.Namespace "") "items" -}}true{{- end -}}
{{- end -}}

{{- define "pipeshub-ai.live.appHpa" -}}
{{- lookup "autoscaling/v2" "HorizontalPodAutoscaler" .Release.Namespace (include "pipeshub-ai.fullname" .) | toJson -}}
{{- end -}}

{{- define "pipeshub-ai.live.appIngress" -}}
{{- lookup "networking.k8s.io/v1" "Ingress" .Release.Namespace (include "pipeshub-ai.fullname" .) | toJson -}}
{{- end -}}

{{/*
Refuses moving a release off Kafka while its Kafka StatefulSet (.statefulSet, or empty) exists: events still queued in
Kafka would never be read, and nothing here drains them. .type is messageBroker.type. The cause is the live StatefulSet,
not the values: the usual way to meet this is an upgrade that no longer sets messageBroker.type=kafka (an older
values file, or a preset that now defaults to Redis).
*/}}
{{- define "pipeshub-ai.brokerSwitchCheck" -}}
{{- if and .statefulSet (ne (toString .type) "kafka") -}}
{{- fail (printf "messageBroker.type is %q, but this release runs Kafka (StatefulSet %s): events still queued in Kafka would never be read, and moving an existing release from Kafka to Redis Streams is not supported yet. To keep Kafka, add --set messageBroker.type=kafka to the upgrade (--reuse-values and --reset-then-reuse-values keep a type=kafka the release was installed with; a new values file such as this chart's values-local.yaml needs the flag). Nothing was changed." (toString .type) (.statefulSet.metadata.name | default "kafka")) -}}
{{- end -}}
{{- end -}}

{{/* On an upgrade, the Kafka check against the release's Kafka StatefulSet. lookup reads nothing under `helm template`. */}}
{{- define "pipeshub-ai.brokerUpgradeCheck" -}}
{{- if .Release.IsUpgrade -}}
{{- include "pipeshub-ai.brokerSwitchCheck" (dict "statefulSet" (include "pipeshub-ai.live.kafkaStatefulSet" . | fromJson) "type" (include "pipeshub-ai.brokerType" .)) -}}
{{- end -}}
{{- end -}}

{{/*
"true" when an earlier version of this chart created the app HorizontalPodAutoscaler for this release (it exists, and
Helm's ownership annotations name this release), which an upgrade deletes now this chart renders none.
*/}}
{{- define "pipeshub-ai.appHpaFromRelease" -}}
{{- if .Release.IsUpgrade -}}
{{- $hpa := include "pipeshub-ai.live.appHpa" . | fromJson -}}
{{- if and $hpa (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $hpa) .Release.Name) (eq (dig "metadata" "annotations" "meta.helm.sh/release-namespace" "" $hpa) .Release.Namespace) -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
"true" when this upgrade deletes the Ingress the release has: ingress.enabled is off, and the live one is this release's.
Read only while ingress.hosts is set, so a release that never had an Ingress needs no right to read them.
*/}}
{{- define "pipeshub-ai.ingressDropped" -}}
{{- if and .Release.IsUpgrade (not .Values.ingress.enabled) .Values.ingress.hosts -}}
{{- $ingress := include "pipeshub-ai.live.appIngress" . | fromJson -}}
{{- if and $ingress (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $ingress) .Release.Name) (eq (dig "metadata" "annotations" "meta.helm.sh/release-namespace" "" $ingress) .Release.Namespace) -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The pod count the Deployment renders when replicaRange hands the count to a controller you run (not one this chart
ships): the count the Deployment has now, so a helm upgrade does not reset what that controller chose. "" when there
is no live Deployment to read (a first install, or helm template and GitOps renderers, which read nothing from the
cluster): the Deployment then leaves spec.replicas unset, so a render without the cluster never resets the count
either; a first install starts one pod and the controller scales it into the range.
*/}}
{{- define "pipeshub-ai.appReplicasHeld" -}}
{{- $spec := include "pipeshub-ai.live.appDeployment" . | fromJson | dig "spec" dict -}}
{{- if hasKey $spec "replicas" -}}
{{- $spec.replicas | int -}}
{{- end -}}
{{- end -}}

{{/*
Validate that each store the app is told to use is actually deployed.

The services default DATA_STORE to arangodb and read KV_STORE_TYPE as given,
so a missing graph database or an etcd store with no etcd renders cleanly and
only fails once the pod is crash-looping. An ExternalSecret with no secretKey
mapping likewise renders, and the pod then waits forever on a key that the
synced Secret never gets.
*/}}
{{- define "pipeshub-ai.validateStores" -}}
{{- if and (not .Values.neo4j.enabled) (not .Values.arango.enabled) (not (include "pipeshub-ai.external.neo4j" .)) -}}
  {{- fail "No graph database is enabled. Set neo4j.enabled=true (default) or arango.enabled=true." -}}
{{- end -}}
{{- if and (eq (.Values.config.kvStoreType | default "redis") "etcd") (not .Values.etcd.enabled) -}}
  {{- fail "config.kvStoreType=etcd requires etcd.enabled=true; otherwise the app has no etcd to connect to." -}}
{{- end -}}
{{- if and .Values.neo4j.enabled (gt (int .Values.neo4j.replicaCount) 1) (not (contains "enterprise" (.Values.neo4j.image.tag | toString))) -}}
  {{- fail "neo4j.replicaCount > 1 requires an Enterprise image (image.tag must contain \"enterprise\"). Neo4j Community has no clustering; extra replicas are separate databases and split writes. Keep replicaCount at 1, or switch neo4j.image.tag to an enterprise build you are licensed for." -}}
{{- end -}}
{{- if and .Values.mongodb.enabled .Values.mongodb.builtin.enabled -}}
  {{- fail "mongodb.enabled and mongodb.builtin.enabled cannot both be true. Use mongodb.enabled=true for the Bitnami subchart (existing installs) or mongodb.enabled=false and mongodb.builtin.enabled=true for the chart-owned replica set (new installs)." -}}
{{- end -}}
{{- if and (not .Values.mongodb.enabled) (not .Values.mongodb.builtin.enabled) (not (include "pipeshub-ai.external.mongodb" .)) -}}
  {{- fail "MongoDB is not deployed. Set mongodb.enabled=true (Bitnami subchart) or mongodb.builtin.enabled=true (chart-owned replica set)." -}}
{{- end -}}
{{- /* The subchart's standalone PVC is dropped from the manifest once
architecture is replicaset, and Helm would delete it on upgrade. lookup is
empty under helm template, so this only fires against a live release. */ -}}
{{- if and .Values.mongodb.enabled (eq (.Values.mongodb.architecture | default "standalone") "replicaset") -}}
  {{- range $standaloneClaim := (include "pipeshub-ai.standaloneMongoClaims" . | fromJson).names -}}
    {{- $claim := include "pipeshub-ai.live.mongodbClaim" (dict "root" $ "name" $standaloneClaim) | fromJson -}}
    {{- if $claim -}}
      {{- /* One this release did not create (mongodb.persistence.existingClaim) is not Helm's to delete. */ -}}
      {{- if ne (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $claim) $.Release.Name -}}
        {{- fail (printf "PVC %s holds data from a standalone MongoDB, and a replica set would start on new, empty claims without it. Keep standalone with --set mongodb.architecture=standalone, or copy the data to the replica set yourself." $standaloneClaim) -}}
      {{- end -}}
      {{- fail (printf "PVC %s holds data from a standalone MongoDB, and switching to a replica set would make Helm delete it. Keep standalone with --set mongodb.architecture=standalone, or move the data first: see \"Standalone MongoDB to a replica set\" in the chart README." $standaloneClaim) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if and .Values.secretManagement.externalSecrets.enabled (not .Values.secretManagement.externalSecrets.remoteRefs.secretKey) -}}
  {{- fail "secretManagement.externalSecrets.remoteRefs.secretKey is required when externalSecrets is enabled; the app cannot start without secret-key." -}}
{{- end -}}
{{- end -}}

{{/*
The sandbox broker's in-cluster address (config.sandboxMode=broker).
*/}}
{{- define "pipeshub-ai.sandboxBrokerUrl" -}}
{{- printf "http://%s-sandbox-broker:8095" (include "pipeshub-ai.fullname" .) -}}
{{- end -}}

{{/*
etcd client settings, for every process that reads the KV store.
*/}}
{{- define "pipeshub-ai.etcdEnv" -}}
{{- if .Values.etcd.enabled }}
# ETCD config: TLS with this pod's own client certificate (SEC-D-06), mounted by pipeshub-ai.etcdTlsMount
- name: ETCD_URL
  value: "https://{{ include "pipeshub-ai.fullname" . }}-etcd:2379"
- name: ETCD_HOST
  value: "{{ include "pipeshub-ai.fullname" . }}-etcd"
- name: ETCD_CA_FILE
  value: /run/pipeshub/etcd-tls/ca.crt
- name: ETCD_CERT_FILE
  value: /run/pipeshub/etcd-tls/tls.crt
- name: ETCD_KEY_FILE
  value: /run/pipeshub/etcd-tls/tls.key
{{- end }}
{{- end -}}

{{/*
The volume and mount behind etcdEnv. Call the volume with (dict "root" . "client" "pipeshub-ai" | "sandbox-broker").
*/}}
{{- define "pipeshub-ai.etcdTlsMount" -}}
{{- if .Values.etcd.enabled }}
- name: etcd-tls
  mountPath: /run/pipeshub/etcd-tls
  readOnly: true
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.etcdTlsVolume" -}}
{{- if .root.Values.etcd.enabled }}
- name: etcd-tls
  secret:
    secretName: {{ index (include "pipeshub-ai.etcdTls.names" .root | fromYaml) .client | quote }}
    defaultMode: 0440
{{- end }}
{{- end -}}

{{/*
TLS to the data stores. The CA that signed the stores' server certificates, from storeTls.ca, is mounted at
storeTlsCaPath in every pod that connects to a store; a store with TLS on verifies its server against it.
*/}}
{{- define "pipeshub-ai.storeTlsCaDir" -}}/etc/pipeshub/store-tls{{- end -}}
{{- define "pipeshub-ai.storeTlsCaPath" -}}{{ include "pipeshub-ai.storeTlsCaDir" . }}/ca.crt{{- end -}}

{{- define "pipeshub-ai.storeTlsCaSet" -}}
{{- $ca := (.Values.storeTls | default dict).ca | default dict -}}
{{- if or $ca.secretName $ca.configMapName }}true{{ end -}}
{{- end -}}

{{- define "pipeshub-ai.redisBuiltinTls" -}}
{{- if and .Values.redis.builtin.enabled ((.Values.redis.builtin.tls | default dict).enabled) }}true{{ end -}}
{{- end -}}

{{- define "pipeshub-ai.mongodbBuiltinTls" -}}
{{- if and .Values.mongodb.builtin.enabled ((.Values.mongodb.builtin.tls | default dict).enabled) }}true{{ end -}}
{{- end -}}

{{- define "pipeshub-ai.neo4jTls" -}}
{{- if and .Values.neo4j.enabled ((.Values.neo4j.tls | default dict).enabled) }}true{{ end -}}
{{- end -}}

{{- define "pipeshub-ai.qdrantTls" -}}
{{- if ((.Values.qdrant.tls | default dict).enabled) }}true{{ end -}}
{{- end -}}

{{/* Fails the render on a TLS setting that would start pods unable to connect, or connect without verifying. */}}
{{- define "pipeshub-ai.validateStoreTls" -}}
{{- $ca := (.Values.storeTls | default dict).ca | default dict -}}
{{- if and $ca.secretName $ca.configMapName }}
{{- fail "storeTls.ca: set secretName or configMapName, not both" }}
{{- end }}
{{- if and (include "pipeshub-ai.redisBuiltinTls" .) (eq (toString .Values.redis.clientTls.rejectUnauthorized) "false") }}
{{- fail "redis.clientTls.rejectUnauthorized=false with redis.builtin.tls: the clients always verify the chart's Redis against storeTls.ca" }}
{{- end }}
{{- range $store := list "redis" "mongodb" }}
{{- $builtin := (index $.Values $store).builtin }}
{{- if and $builtin.enabled (($builtin.tls | default dict).enabled) }}
{{- if not $builtin.tls.certSecretName }}
{{- fail (printf "%s.builtin.tls.enabled needs %s.builtin.tls.certSecretName: a kubernetes.io/tls Secret (tls.crt, tls.key) for the server" $store $store) }}
{{- end }}
{{- if not (include "pipeshub-ai.storeTlsCaSet" $) }}
{{- fail (printf "%s.builtin.tls.enabled needs storeTls.ca (secretName or configMapName): the CA the clients verify the server against" $store) }}
{{- end }}
{{- end }}
{{- end }}
{{- range $store := list "neo4j" "qdrant" }}
{{- if eq $store "neo4j" | ternary (include "pipeshub-ai.neo4jTls" $) (include "pipeshub-ai.qdrantTls" $) }}
{{- if not (index $.Values $store).tls.certSecretName }}
{{- fail (printf "%s.tls.enabled needs %s.tls.certSecretName: a kubernetes.io/tls Secret (tls.crt, tls.key) for the server" $store $store) }}
{{- end }}
{{- if not (include "pipeshub-ai.storeTlsCaSet" $) }}
{{- fail (printf "%s.tls.enabled needs storeTls.ca (secretName or configMapName): the CA the clients verify the server against" $store) }}
{{- end }}
{{- $serverKeys := eq $store "neo4j" | ternary (list "NEO4J_server_bolt_tls__level" "NEO4J_dbms_ssl_policy_bolt_" "NEO4J_server_http_enabled") (list "QDRANT__SERVICE__ENABLE_TLS" "QDRANT__SERVICE__VERIFY_HTTPS_CLIENT_CERTIFICATE" "QDRANT__TLS__" "QDRANT__CLUSTER__P2P__ENABLE_TLS") }}
{{- range $key, $_ := ((index $.Values $store).env | default dict) }}
{{- range $serverKeys }}
{{- if hasPrefix (lower .) (lower $key) }}
{{- fail (printf "%s.env sets %s with %s.tls on: the chart sets the server's TLS listener, and a value here would replace it" $store $key $store) }}
{{- end }}
{{- end }}
{{- end }}
{{- $prefix := printf "%s_TLS_" (upper $store) }}
{{- range $.Values.extraEnv }}
{{- if and (kindIs "map" .) (hasPrefix $prefix (toString (.name | default ""))) }}
{{- fail (printf "extraEnv sets %s with %s.tls on: the chart sets the clients' TLS settings, and they always verify the chart's %s against storeTls.ca" .name $store (title $store)) }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.storeTlsMount" -}}
{{- if include "pipeshub-ai.storeTlsCaSet" . }}
- name: store-tls-ca
  mountPath: {{ include "pipeshub-ai.storeTlsCaDir" . }}
  readOnly: true
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.storeTlsVolume" -}}
{{- if include "pipeshub-ai.storeTlsCaSet" . }}
{{- $ca := .Values.storeTls.ca }}
- name: store-tls-ca
  {{- if $ca.secretName }}
  secret:
    secretName: {{ $ca.secretName | quote }}
  {{- else }}
  configMap:
    name: {{ $ca.configMapName | quote }}
  {{- end }}
    items:
      - key: {{ $ca.key | default "ca.crt" | quote }}
        path: ca.crt
    defaultMode: 0444
{{- end }}
{{- end -}}

{{/*
Redis client settings, for every process that reads the KV store or the broker.
*/}}
{{- define "pipeshub-ai.redisEnv" -}}
{{- include "pipeshub-ai.redisEnvFor" (dict "root" . "auth" true) }}
{{- end -}}

{{/*
redisEnv for a sandbox-plane component (ADR-KEY-02, SEC-D-03): the same target, and no password, since the
component derives its own Redis ACL login from its key.
*/}}
{{- define "pipeshub-ai.redisEnvComponent" -}}
{{- include "pipeshub-ai.redisEnvFor" (dict "root" . "auth" false) }}
{{- end -}}

{{- define "pipeshub-ai.redisEnvFor" -}}
{{- $root := .root }}
{{- $auth := .auth }}
# Redis config
{{- /*
  Connection target:
    - in-cluster Redis (Bitnami or chart-owned): <release>-redis-master. That Service
      follows the current master, so the app does not need Sentinel.
    - redis.external.host: a standalone primary (ElastiCache cluster mode disabled).
      Its DNS name follows a failover. redis.mode stays standalone, so Celery uses
      the same endpoint.
    - redis.external.clusterEndpoints: Redis Cluster or MemoryDB. redis.mode=cluster,
      and Celery needs celery.brokerUrl because it cannot speak cluster protocol.
*/}}
{{- include "pipeshub-ai.validateRedis" $root }}
{{- $ext := $root.Values.redis.external }}
{{- $redis := dict "host" (printf "%s-redis-master" $root.Release.Name) "port" "6379" "scheme" "redis" "target" "" }}
{{- if and $ext.enabled $ext.host }}
{{- $_ := set $redis "host" ($ext.host | toString) }}
{{- $_ := set $redis "port" ($ext.port | default 6379 | toString) }}
{{- else if $ext.enabled }}
{{- $_ := set $redis "host" "" }}
{{- end }}
{{- $clientTls := or (and $ext.enabled $root.Values.redis.clientTls.enabled) (include "pipeshub-ai.redisBuiltinTls" $root) }}
{{- if $clientTls }}
{{- $_ := set $redis "scheme" "rediss" }}
{{- end }}
{{- $_ := set $redis "target" (printf "%s:%s" (get $redis "host") (get $redis "port")) }}
{{- if and $ext.enabled (not $ext.host) }}
{{- $_ := set $redis "target" (trim (index (splitList "," (printf "%s," ($ext.clusterEndpoints | toString))) 0)) }}
{{- end }}
{{- if and $ext.enabled $ext.host }}
- name: REDIS_HOST
  value: {{ get $redis "host" | quote }}
- name: REDIS_PORT
  value: {{ get $redis "port" | quote }}
{{- else if $ext.enabled }}
- name: REDIS_HOST
  value: ""
- name: REDIS_PORT
  value: "6379"
- name: REDIS_CLUSTER_ENDPOINTS
  value: {{ $ext.clusterEndpoints | quote }}
- name: REDIS_CLUSTER_NAT_MAP
  value: {{ $ext.natMap | default "" | quote }}
{{- else }}
- name: REDIS_HOST
  value: {{ get $redis "host" | quote }}
- name: REDIS_PORT
  value: "6379"
{{- end }}
{{- if not $auth }}
# A sandbox-plane component logs in as its own ACL user (ADR-KEY-02): it gets no Redis password.
{{- else if $root.Values.redis.auth.enabled }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "pipeshub-ai.redisSecretName" $root }}
      key: {{ include "pipeshub-ai.redisPasswordKey" $root }}
- name: REDIS_URL
  value: "{{ get $redis "scheme" }}://:$(REDIS_PASSWORD)@{{ get $redis "target" }}"
{{- else }}
- name: REDIS_PASSWORD
  value: ""
- name: REDIS_URL
  value: "{{ get $redis "scheme" }}://{{ get $redis "target" }}"
{{- end }}
- name: REDIS_MODE
  value: {{ $root.Values.redis.mode | default "standalone" | quote }}
- name: REDIS_KEY_NAMESPACE
  value: {{ $root.Values.redis.keyNamespace | default "" | quote }}
- name: REDIS_CLUSTER_SCALE_READS
  value: {{ $root.Values.redis.clusterScaleReads | default "master" | quote }}
- name: REDIS_PROVIDER_MODULE
  value: {{ $root.Values.redis.providerModule | default "" | quote }}
- name: REDIS_TLS_ENABLED
  value: {{ or $root.Values.redis.clientTls.enabled (eq (include "pipeshub-ai.redisBuiltinTls" $root) "true") | quote }}
- name: REDIS_TLS_REJECT_UNAUTHORIZED
  value: {{ $root.Values.redis.clientTls.rejectUnauthorized | default true | quote }}
- name: REDIS_TLS_CA_PATH
  value: {{ $root.Values.redis.clientTls.caPath | default (ternary (include "pipeshub-ai.storeTlsCaPath" $root) "" (eq (include "pipeshub-ai.storeTlsCaSet" $root) "true")) | quote }}
{{- end -}}

{{/*
The privileged Docker-in-Docker sidecar: in the sandbox-broker pod with
config.sandboxMode=broker, in the app pod with the legacy docker mode. See
`sandbox.dind` in values.yaml for the privilege trade this makes.
*/}}
{{- define "pipeshub-ai.dindContainer" -}}
- name: dind
  image: {{ include "pipeshub-ai.imageRef" (dict "ref" .Values.sandbox.dind.image "global" .Values.global) | quote }}
  imagePullPolicy: {{ .Values.sandbox.dind.pullPolicy | quote }}
  securityContext:
    # The daemon needs to create namespaces, mount filesystems and
    # manage cgroups, which no unprivileged container can do. This
    # deliberately overrides the pod-level runAsNonRoot.
    privileged: true
    runAsNonRoot: false
    runAsUser: 0
  {{- if .Values.sandbox.dind.liveLimit.enabled }}
  # Starts the loop that writes this container's cgroup counters for
  # docker-proxy (pipeshub-ai.dindExporterScript), then the image's
  # entrypoint with the args below unchanged.
  command: ["/bin/sh", "-c", {{ include "pipeshub-ai.dindExporterScript" . | quote }}, "pipeshub-dind"]
  {{- end }}
  env:
    - name: DOCKER_TLS_CERTDIR
      value: ""
    # For the `docker info` probes below.
    - name: DOCKER_HOST
      value: "unix:///var/run/dind/docker.sock"
    {{- if .Values.sandbox.dind.liveLimit.enabled }}
    - name: PIPESHUB_EXPORT_INTERVAL
      value: {{ .Values.sandbox.dind.liveLimit.exportIntervalSeconds | default 5 | toString | quote }}
    {{- end }}
  # No TCP listener: every container in a pod shares one network
  # namespace, so a loopback port would hand the raw API to the
  # application container too. The socket's volume is mounted only
  # here and in docker-proxy. First arg must be `dockerd`; if it starts
  # with `-`, dockerd-entrypoint.sh adds its default 0.0.0.0:2375 listener.
  args:
    - dockerd
    - "--host=unix:///var/run/dind/docker.sock"
    - "--group={{ .Values.sandbox.dind.socketGroup }}"
  resources:
    {{- toYaml .Values.sandbox.dind.resources | nindent 12 }}
  volumeMounts:
    - name: dind-storage
      mountPath: /var/lib/docker
    - name: dind-sock
      mountPath: /var/run/dind
  livenessProbe:
    exec:
      command: ["docker", "info"]
    initialDelaySeconds: 20
    periodSeconds: 30
    timeoutSeconds: 10
    failureThreshold: 3
  startupProbe:
    # Pulling the sandbox image on a cold cache can take a while;
    # this is what stops a slow first start being read as a crash.
    exec:
      command: ["docker", "info"]
    initialDelaySeconds: 5
    periodSeconds: 5
    timeoutSeconds: 10
    failureThreshold: 30
{{- end -}}

{{/*
/var/lib/docker for the DinD sidecar, and the emptyDir holding its unix socket
(mounted only into `dind` and the one container that talks to the daemon:
`docker-proxy`, in the app pod or the sandbox-broker pod).
*/}}
{{- define "pipeshub-ai.dindVolume" -}}
- name: dind-storage
  {{- if .Values.sandbox.dind.storage.existingClaim }}
  persistentVolumeClaim:
    claimName: {{ .Values.sandbox.dind.storage.existingClaim | quote }}
  {{- else }}
  emptyDir:
    sizeLimit: {{ .Values.sandbox.dind.storage.sizeLimit | quote }}
  {{- end }}
- name: dind-sock
  emptyDir:
    medium: Memory
    sizeLimit: 1Mi
{{- end -}}

{{/*
The Docker API policy proxy sidecar (#3888): the only container besides dind
that mounts the daemon's socket. Called with (dict "root" . "profile" ...):
"broker" in the sandbox-broker pod, which then reaches the daemon only through
it with its own credential (R38IDENT-FU-1); "legacy" in the app pod with the
legacy docker mode. Listens on loopback; admits only that caller's calls.
*/}}
{{- define "pipeshub-ai.dockerProxyContainer" -}}
{{- $root := .root -}}
- name: docker-proxy
  {{- if $root.Values.sandbox.proxy.image }}
  image: {{ include "pipeshub-ai.imageRef" (dict "ref" $root.Values.sandbox.proxy.image "global" $root.Values.global) | quote }}
  {{- else }}
  image: {{ include "pipeshub-ai.appImage" $root | quote }}
  {{- end }}
  imagePullPolicy: {{ $root.Values.image.pullPolicy | default $root.Values.global.imagePullPolicy }}
  # Bypasses the image entrypoint, which drops privileges for the app
  # and needs capabilities this container deliberately does not have.
  command: ["python", "-m", "app.docker_proxy_main"]
  workingDir: /app/python
  securityContext:
    # Not root: the daemon's socket belongs to sandbox.dind.socketGroup, which
    # this container alone runs with (SEC-D-02).
    runAsUser: 1000
    runAsGroup: {{ $root.Values.sandbox.dind.socketGroup }}
    runAsNonRoot: true
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities:
      drop: ["ALL"]
    seccompProfile:
      type: RuntimeDefault
  env:
    # Loopback only (also the proxy's default): the pod IP must not
    # serve it, since the proxy has no client authentication.
    - name: DOCKER_PROXY_HOST
      value: "127.0.0.1"
    - name: DOCKER_PROXY_PORT
      value: {{ $root.Values.sandbox.dind.port | quote }}
    - name: DOCKER_PROXY_UPSTREAM
      value: "unix:///var/run/dind/docker.sock"
    - name: DOCKER_PROXY_LOG_LEVEL
      value: {{ $root.Values.sandbox.proxy.logLevel | quote }}
    {{- if eq .profile "broker" }}
    - name: DOCKER_PROXY_BROKER_TOKEN
      valueFrom:
        secretKeyRef:
          name: {{ include "pipeshub-ai.secretName" $root }}
          key: docker-proxy-broker-token
          # An existing or external secret without it still renders; the proxy then says what to set.
          optional: true
    # The broker's scope, as the broker reads it: this install's sandboxes, volumes and networks only.
    - name: SANDBOX_INSTALL_ID
      value: {{ printf "%s-%s" $root.Release.Namespace $root.Release.Name | quote }}
    - name: SANDBOX_DATA_VOLUME
      value: {{ $root.Values.sandboxBroker.dataVolume | default "pipeshub_sandbox_data" | quote }}
    # The engine images the broker may run have this registry's names: the proxy lets it pull and start no others.
    - name: HARNESS_ENGINE_IMAGE_REGISTRY
      value: {{ include "pipeshub-ai.engineImageRegistry" $root | quote }}
    {{- else }}
    - name: DOCKER_PROXY_TOKEN
      valueFrom:
        secretKeyRef:
          name: {{ include "pipeshub-ai.secretName" $root }}
          key: docker-proxy-token
          optional: true
    {{- with $root.Values.sandbox.proxy.allowedImages }}
    - name: DOCKER_PROXY_ALLOWED_IMAGES
      value: {{ . | quote }}
    {{- end }}
    # The same value the app gets: the reaper removes sandbox
    # containers older than this cap plus a margin.
    - name: SANDBOX_MAX_RUN_TIMEOUT_S
      value: {{ $root.Values.config.sandboxMaxRunTimeoutS | quote }}
    # Labels this release's sandbox containers, so releases sharing a
    # daemon never see or reap each other's.
    - name: DOCKER_PROXY_INSTANCE
      value: {{ printf "%s/%s" $root.Release.Namespace (include "pipeshub-ai.fullname" $root) | quote }}
    - name: DOCKER_PROXY_REAP_UNLABELED
      value: {{ $root.Values.sandbox.proxy.reapUnlabeled | default false | toString | quote }}
    {{- if $root.Values.sandbox.dind.liveLimit.enabled }}
    # Written by the loop in the dind container; served as GET /_pipeshub/usage.
    - name: DOCKER_PROXY_SIDECAR_STATS_FILE
      value: "/var/run/dind/pipeshub-sidecar-stats"
    {{- end }}
    {{- end }}
    # Legacy: the image sandboxes run. Broker: the only image the egress firewall's root helper may run, the one the
    # broker runs it from (R44STOP-FU-3).
    - name: SANDBOX_DOCKER_IMAGE
      value: {{ include "pipeshub-ai.sandboxImage" $root | quote }}
    - name: SANDBOX_EGRESS_NETWORK
      value: {{ $root.Values.config.sandboxEgressNetwork | quote }}
    - name: PYTHONDONTWRITEBYTECODE
      value: "1"
  resources:
    {{- toYaml $root.Values.sandbox.proxy.resources | nindent 12 }}
  volumeMounts:
    - name: dind-sock
      mountPath: /var/run/dind
  # A TCP connect, not /_ping: /_ping is forwarded to dockerd, and a
  # slow daemon should not restart the proxy. The listener is on
  # loopback, so a kubelet tcpSocket probe (pod IP) cannot reach it.
  livenessProbe:
    exec:
      command:
        - python
        - -c
        - "import socket; socket.create_connection(('127.0.0.1', {{ $root.Values.sandbox.dind.port }}), timeout=3).close()"
    initialDelaySeconds: 10
    periodSeconds: 30
    timeoutSeconds: 10
    failureThreshold: 3
{{- end -}}

{{/*
DOCKER_HOST for the sandbox broker: a daemon you run (config.dockerHost; front
it with the same policy proxy, python -m app.docker_proxy_main), else the
docker-proxy sidecar in its pod, the only container there with the DinD
socket (R38IDENT-FU-1), as in Compose.
*/}}
{{- define "pipeshub-ai.brokerDockerHost" -}}
{{- if .Values.config.dockerHost -}}
{{- .Values.config.dockerHost -}}
{{- else if .Values.sandbox.dind.enabled -}}
{{- printf "tcp://127.0.0.1:%v" .Values.sandbox.dind.port -}}
{{- end -}}
{{- end -}}

{{/*
Shell lines that raise the open-file soft limit to the given number, for a
server that keeps the limit it is started with (mongod, Qdrant). Kubernetes has
no field for it: a container gets the node runtime's limit, 1024 soft where
containerd runs under systemd's defaults. Raising the soft limit within the
hard one needs no privilege; a hard limit below the number is the node's to
fix, so it is reported and the server starts on what there is.
*/}}
{{- define "pipeshub-ai.raiseOpenFiles" -}}
want={{ int . }}; hard="$(ulimit -Hn)"; soft="$(ulimit -Sn)"
if [ "$hard" != unlimited ] && [ "$hard" -lt "$want" ]; then
  echo "open files: the hard limit is $hard, below the $want this server needs; raise LimitNOFILE of the node's container runtime" >&2
  want="$hard"
fi
if [ "$soft" != unlimited ] && [ "$soft" -lt "$want" ]; then
  ulimit -Sn "$want"
fi
{{- end -}}

{{/*
The app Deployment's pod range, as JSON {"min", "max", "set", "chart"}: the range "pipeshub-ai.hooks.replicaRange" returns
(the build's hook file), else replicaRange.min and .max, else replicaCount for both. set says the range did not come from
replicaCount, so something outside the Deployment sets the pod count; chart says the range came from the hook, so the
chart ships that controller. Refuses a range given both ways, half a range,
a value that is not a whole number of pods, a minimum below one and a minimum above the maximum.
*/}}
{{- define "pipeshub-ai.replicaRange" -}}
{{- $from := .Values.replicaRange | default dict -}}
{{- $chart := include "pipeshub-ai.hooks.replicaRange" . | fromJson -}}
{{- if hasKey $chart "Error" -}}
{{- fail (printf "pipeshub-ai.hooks.replicaRange must return JSON {\"min\": n, \"max\": n}, or {} for none: %s" $chart.Error) -}}
{{- end -}}
{{- $fromChart := gt (len $chart) 0 -}}
{{- if $chart -}}
{{- range list $from.min $from.max -}}
{{- if and (not (kindIs "invalid" .)) (ne (toString .) "") -}}
{{- fail (printf "replicaRange is set (%v to %v), but this chart already sets the app's pod range (%v to %v): leave replicaRange empty." $from.min $from.max $chart.min $chart.max) -}}
{{- end -}}
{{- end -}}
{{- $from = $chart -}}
{{- end -}}
{{- $min := "" -}}
{{- $max := "" -}}
{{- if not (kindIs "invalid" $from.min) -}}{{- $min = toString $from.min | trim -}}{{- end -}}
{{- if not (kindIs "invalid" $from.max) -}}{{- $max = toString $from.max | trim -}}{{- end -}}
{{- if and (eq $min "") (eq $max "") -}}
{{- dict "min" (int .Values.replicaCount) "max" (int .Values.replicaCount) "set" false "chart" false | toJson -}}
{{- else -}}
{{- if or (eq $min "") (eq $max "") -}}
{{- fail (printf "replicaRange.min (%q) and replicaRange.max (%q) are set together: both, or neither for replicaCount pods." $min $max) -}}
{{- end -}}
{{- if not (and (regexMatch "^[0-9]+$" $min) (regexMatch "^[0-9]+$" $max)) -}}
{{- fail (printf "replicaRange.min (%q) and replicaRange.max (%q) must each be a whole number of pods." $min $max) -}}
{{- end -}}
{{- if lt (atoi $min) 1 -}}
{{- fail (printf "replicaRange.min is %s: at least one pod. To stop the app, leave replicaRange empty and set replicaCount=0." $min) -}}
{{- end -}}
{{- if gt (atoi $min) (atoi $max) -}}
{{- fail (printf "replicaRange.min (%s) is above replicaRange.max (%s)." $min $max) -}}
{{- end -}}
{{- dict "min" (atoi $min) "max" (atoi $max) "set" true "chart" $fromChart | toJson -}}
{{- end -}}
{{- end -}}

{{/*
"true" when the app pod mounts a disk of its own that only one node can attach at a time: a ReadWriteOnce data volume (persistence on, no
ReadWriteMany), or the DinD sidecar's existingClaim while the sidecar runs in the app pod (not broker or off; the chart cannot read that
claim's access mode, so any claim counts), or a persistentVolumeClaim in volumes or extraVolumes (same: any claim counts).
A replacement pod on another node then waits for the disk the old pod holds.
*/}}
{{- define "pipeshub-ai.appHoldsADisk" -}}
{{- $dindClaim := and .Values.sandbox.dind.enabled (not (has (include "pipeshub-ai.sandboxMode" .) (list "broker" "off"))) .Values.sandbox.dind.storage.existingClaim -}}
{{- $extraClaim := false -}}
{{- range $list := list .Values.volumes .Values.extraVolumes -}}
{{- if kindIs "slice" $list -}}
{{- range $list -}}
{{- if and (kindIs "map" .) (hasKey . "persistentVolumeClaim") -}}{{- $extraClaim = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if or $dindClaim $extraClaim (and .Values.persistence.enabled (not (has "ReadWriteMany" (.Values.persistence.accessModes | default list)))) -}}true{{- end -}}
{{- end -}}

{{/*
The app Deployment's rolling-update settings, as JSON: {maxSurge, maxUnavailable, surgeRaised, unavailableZeroed, givenSurge,
givenUnavailable}. A rollout never removes an app pod before its replacement is Ready: maxUnavailable is always 0, and maxSurge is
at least 1 (0, "0", "0%" and an empty value become 1). With maxSurge 0 and maxUnavailable 1 the only Ready pod of a one-pod app is
deleted first, and the site answers 503 until the new pod has started (about 3 minutes). The cost is room for one more app pod
while a rollout runs. surgeRaised and unavailableZeroed say which value was replaced, so NOTES.txt names only that one.

Except when the app pod mounts a disk of its own (pipeshub-ai.appHoldsADisk): a surge pod on another node cannot attach the disk
while the old pod holds it, so it would wait forever and the rollout would never finish. And except when a release of at most one
app pod keeps a data volume (persistence on, even ReadWriteMany): that is how a single pod keeps local blob storage, which the app
allows only while one pod serves (PIPESHUB_APP_MAX_REPLICAS); a forced surge would have two pods serve the same files at once.
The values are then used as given (empty ones take the defaults 1 and 0); maxSurge 0 with maxUnavailable 1 releases the disk (or
the files) first, at the cost of the app being down until the new pod is Ready.
A value is zero when it is a number or a percentage of only zeros, signed or not (0, 0.0, -0.0, "+0", "00%", empty): Helm can load
0.0 as the text "0.0" and -0.0 as "-0", and Kubernetes reads "+0" and "+0%" as zero.
*/}}
{{- define "pipeshub-ai.appRollout" -}}
{{- $given := .Values.rollingUpdate | default dict -}}
{{- $surge := ternary $given.maxSurge 1 (hasKey $given "maxSurge") -}}
{{- $surgeIsZero := or (kindIs "invalid" $surge) (regexMatch "^[-+]?0*(\\.0*)?%?$" (toString $surge)) -}}
{{- $unavailable := ternary $given.maxUnavailable 0 (hasKey $given "maxUnavailable") -}}
{{- $unavailableText := toString $unavailable -}}
{{- $unavailableIsZero := or (eq $unavailableText "<nil>") (regexMatch "^[-+]?0*(\\.0*)?%?$" $unavailableText) -}}
{{- $onePodKeepsFiles := and .Values.persistence.enabled (le (include "pipeshub-ai.maxReplicas" . | int) 1) -}}
{{- $holdsADisk := or (include "pipeshub-ai.appHoldsADisk" .) $onePodKeepsFiles -}}
{{- $out := dict "givenSurge" (ternary "empty" (toString $surge) (or (kindIs "invalid" $surge) (eq (toString $surge) ""))) "givenUnavailable" $unavailableText -}}
{{- if $holdsADisk -}}
{{- $_ := set $out "maxSurge" (ternary 1 $surge (or (kindIs "invalid" $surge) (eq (toString $surge) ""))) -}}
{{- $_ := set $out "maxUnavailable" (ternary 0 $unavailable (or (kindIs "invalid" $unavailable) (eq $unavailableText ""))) -}}
{{- $_ := set $out "surgeRaised" false -}}
{{- $_ := set $out "unavailableZeroed" false -}}
{{- else -}}
{{- $_ := set $out "maxSurge" (ternary 1 $surge $surgeIsZero) -}}
{{- $_ := set $out "maxUnavailable" 0 -}}
{{- $_ := set $out "surgeRaised" $surgeIsZero -}}
{{- $_ := set $out "unavailableZeroed" (not $unavailableIsZero) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/*
Most app pods that can run at once, a rollout included: maxReplicas plus the surge pods the Deployment may add (a percentage
of maxReplicas, rounded up as Kubernetes does). PIPESHUB_APP_MAX_PODS tells the connectors service so: while an old pod
still runs a sync, the new pod's start-up sweep must not take that sync for one a crash left behind.
*/}}
{{- define "pipeshub-ai.appMaxPods" -}}
{{- $max := include "pipeshub-ai.maxReplicas" . | int -}}
{{- $surge := toString (include "pipeshub-ai.appRollout" . | fromJson).maxSurge | trimPrefix "+" -}}
{{- $extra := 1 -}}
{{- if regexMatch "^[0-9]+$" $surge -}}
{{- $extra = atoi $surge -}}
{{- else if regexMatch "^[0-9]+%$" $surge -}}
{{- $extra = div (add (mul (atoi (trimSuffix "%" $surge)) $max) 99) 100 -}}
{{- end -}}
{{- add $max $extra -}}
{{- end -}}

{{/* Fewest app pods this release runs: replicaRange.min when set, otherwise replicaCount. */}}
{{- define "pipeshub-ai.minReplicas" -}}
{{- include "pipeshub-ai.replicaRange" . | fromJson | dig "min" 0 | int -}}
{{- end -}}

{{/* Most app pods this release can run: replicaRange.max when a range is set (replicaCount is unused then), otherwise replicaCount. */}}
{{- define "pipeshub-ai.maxReplicas" -}}
{{- $range := include "pipeshub-ai.replicaRange" . | fromJson -}}
{{- $range.max | int -}}
{{- end -}}

{{/*
The container half of the restricted baseline (SEC-D-10), for containers whose
pod sets runAsNonRoot and the RuntimeDefault seccomp profile.
*/}}
{{- define "pipeshub-ai.restrictedContainer" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities:
    drop:
      - ALL
{{- end }}

{{/*
The Kafka SCRAM login (SEC-D-06), for the broker and its init container. Not KAFKA_-prefixed: the cp-kafka image
writes every KAFKA_ variable into server.properties.
*/}}

{{- define "pipeshub-ai.kafkaLoginEnv" -}}
- name: PIPESHUB_KAFKA_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ include "pipeshub-ai.fullname" . }}-kafka-auth
      key: username
- name: PIPESHUB_KAFKA_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "pipeshub-ai.fullname" . }}-kafka-auth
      key: password
{{- end -}}

{{- /*
R38IDENT-FU-8 (ADR-KEY-02 D8): SECRET_KEY reaches the app as a file in a Secret volume (mode 0400; the pod's fsGroup
may add group read), so it is not in the container's environment, `kubectl describe` or /proc/<pid>/environ.
SECRET_KEY_PREVIOUS / SECRET_KEY_NEXT stay variables: they are set only while a rotation runs, and are optional keys.
*/ -}}
{{- define "pipeshub-ai.secretKeyFilePath" -}}/run/secrets/pipeshub/secret-key{{- end -}}

{{- define "pipeshub-ai.secretKeyAsFile" -}}
{{- if and .Values.secretKeyAsFile (eq (include "pipeshub-ai.imageCan" (dict "root" . "cap" "secret-key-file")) "true") }}true{{ end -}}
{{- end -}}

{{- define "pipeshub-ai.secretKeyMount" -}}
{{- if include "pipeshub-ai.secretKeyAsFile" . }}
- name: secret-key
  mountPath: /run/secrets/pipeshub
  readOnly: true
{{- end }}
{{- end -}}

{{- define "pipeshub-ai.secretKeyVolume" -}}
{{- if include "pipeshub-ai.secretKeyAsFile" . }}
- name: secret-key
  secret:
    secretName: {{ include "pipeshub-ai.secretName" . }}
    defaultMode: 0400
    items:
      - key: secret-key
        path: secret-key
{{- end }}
{{- end -}}

{{/*
The security profile (ADR-OPS-07). `hardened` (PIPESHUB_HARDENED in the app) decides the defaults that would break a
release upgraded from a chart without them: off (the default) renders what that chart rendered, so `helm upgrade` of
an existing release changes no network policy, store identity or wire protocol; true renders the hardened set. The
chart never guesses install from upgrade: `helm template` (GitOps) cannot tell them apart.
"true" or "false", parsed as the services parse PIPESHUB_HARDENED.
*/}}
{{/*
Whether the app image can run a capability (its `ai.pipeshub.capabilities` label, given as image.capabilities):
"true" or "". Empty or "none" is an image older than the label, which has none of them.
Usage: include "pipeshub-ai.imageCan" (dict "root" . "cap" "sandbox-broker")
*/}}
{{- define "pipeshub-ai.imageCan" -}}
{{- $listed := .root.Values.image.capabilities | default "" | toString | replace " " "" | lower -}}
{{- if not (typeIs "string" (.root.Values.image.capabilities | default "")) -}}
{{- fail "image.capabilities must be a comma-separated string, for example auto,live-probes" -}}
{{- end -}}
{{- $caps := splitList "," $listed -}}
{{- if has "auto" $caps -}}
{{- $caps = concat $caps (list "sandbox-broker" "agent-harness") -}}
{{- if include "pipeshub-ai.tagReadsKeyFile" .root -}}{{- $caps = concat $caps (list "external-store-tls" "kafka-env-config") -}}{{- end -}}
{{- if include "pipeshub-ai.tagReadsKeyFile" .root -}}{{- $caps = append $caps "secret-key-file" -}}{{- end -}}
{{- end -}}
{{- if has .cap $caps }}true{{ end -}}
{{- end -}}

{{/*
"true" when the image tag names a release that reads SECRET_KEY_FILE, which releases up to 1.3 do not. A moving or
custom tag, or a digest alone, says nothing, and the variable is read by every image.
*/}}
{{- define "pipeshub-ai.tagReadsKeyFile" -}}
{{- $version := .Values.image.tag | default .Chart.AppVersion | toString | trimSuffix "-slim" | trimPrefix "v" -}}
{{- /* A semantic version with a one-digit major: a date (2024.10.15, 24.12.1) is not a release. */ -}}
{{- $number := "(0|[1-9][0-9]{0,8})" -}}
{{- $part := "(0|[1-9][0-9]{0,8}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)" -}}
{{- $release := printf "^(0|[1-9])\\.%s\\.%s(-%s(\\.%s)*)?$" $number $number $part $part -}}
{{- /* A digest decides what runs, whatever the tag beside it says: then the tag tells nothing. */ -}}
{{- if and (not .Values.image.digest) (regexMatch $release $version) -}}
{{- if semverCompare ">=1.4.0-0" $version }}true{{ end -}}
{{- end -}}
{{- end -}}

{{/*
The parsing pod's stop settings as they stand before the checks in templates/parsing.yaml, as JSON:
  delay, inflight, answer: the PARSING_DRAIN_* value as set (an extraEnv entry wins over parsing.drain), "" when not set
    (empty or null); a blank extraEnv entry is not set.
  overridden: the PARSING_DRAIN_* names an extraEnv entry sets (the chart does not render its own for them).
  unread: an extraEnv entry sets one of them without a value the chart can read (valueFrom).
  window: how long the Service may still route to the pod after it is told to stop. A deleted pod leaves the Service's
    ready endpoints at once while other pods are ready. When it is the only one (one replica, a node drain, the last pod
    of a scale-down) the Service keeps routing to it while it is serving, and so does it for a pod the kubelet stops
    without deleting it (a liveness restart, an eviction for node pressure, a node shutdown, as far as the kubelet's own
    grace period allows): until /health/ready has failed readinessProbe.failureThreshold times, max(periodSeconds,
    timeoutSeconds) apart. The change then takes up to 10 s to reach every node. A pod that stops accepting before the
    window ends refuses requests, which the caller cannot tell from an outage.
  default: the delay when none is set: the window, shortened to what the grace period leaves after the in-flight bound
    (the one set, at least the answer window set plus 10 s, and at least 15 s) and the 30 s after it, but never below the earlier
    default (10 s, or grace - 45 down to 0), so a release that does not set the delay still renders. When a value is
    unread the earlier default is kept: the chart computes the other two from the delay, and only the earlier one is
    known to leave room for what the pod will read.
  unreadNames: the PARSING_DRAIN_* names whose value is unread.
  graceForWindow: the grace period NOTES asks for, after its fix (every PARSING_DRAIN_* extraEnv entry removed, the delay
    and the in-flight bound left for the chart to compute, an answer window kept): window + 30 s + the larger of 15 s and
    the answer window + 10 s, for the larger of the answer window in effect and parsing.drain.answerSeconds, since either
    can be the one kept. Meaningless while the answer window is unread.
*/}}
{{- define "pipeshub-ai.parsingDrainSettings" -}}
{{- $drain := .Values.parsing.drain | default dict -}}
{{- $names := dict "PARSING_DRAIN_DELAY_SECONDS" "delay" "PARSING_DRAIN_INFLIGHT_SECONDS" "inflight" "PARSING_DRAIN_ANSWER_SECONDS" "answer" -}}
{{- $drainSet := dict "delay" (toString $drain.delaySeconds) "inflight" (toString $drain.inflightSeconds) "answer" (toString $drain.answerSeconds) -}}
{{- $overridden := list -}}
{{- $unread := false -}}
{{- $unreadNames := list -}}
{{- range .Values.parsing.extraEnv -}}
{{- $v := toString .value -}}
{{- if and (hasKey $names .name) (not (and (hasKey . "value") (or (eq $v "") (eq $v "<nil>")))) -}}
{{- $_ := set $drainSet (get $names .name) $v -}}
{{- $overridden = append $overridden .name -}}
{{- if not (hasKey . "value") -}}{{- $unread = true -}}{{- $unreadNames = append $unreadNames .name -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- range $key, $v := $drainSet -}}{{- if eq $v "<nil>" -}}{{- $_ := set $drainSet $key "" -}}{{- end -}}{{- end -}}
{{- $probe := (.Values.parsing.healthCheck | default dict).readinessProbe | default dict -}}
{{- /* A probe that hangs fails only at its timeout, so failures are max(period, timeout) apart. */ -}}
{{- $spacing := max (int ($probe.periodSeconds | default 10)) (int ($probe.timeoutSeconds | default 1)) -}}
{{- $window := add (mul $spacing (int ($probe.failureThreshold | default 3))) 10 -}}
{{- /* The in-flight bound the stop sequence needs: the one set, and never less than the answer window + 10 s or 15 s
(templates/parsing.yaml refuses a bound below either). */ -}}
{{- $inflightNeeded := 15 -}}
{{- if regexMatch "^[0-9]+$" $drainSet.inflight -}}
{{- $inflightNeeded = max $inflightNeeded (int $drainSet.inflight) -}}
{{- end -}}
{{- if regexMatch "^[0-9]+$" $drainSet.answer -}}
{{- $inflightNeeded = max $inflightNeeded (add (int $drainSet.answer) 10) -}}
{{- end -}}
{{- $grace := int .Values.parsing.terminationGracePeriodSeconds -}}
{{- $room := sub (sub $grace 30) $inflightNeeded -}}
{{- /* Never below the earlier default (10 s, shortened to grace - 45), so a release that rendered before still renders. */ -}}
{{- $earlier := max 0 (min 10 (sub $grace 45)) -}}
{{- $_ := set $drainSet "overridden" $overridden -}}
{{- $_ := set $drainSet "window" $window -}}
{{- $_ := set $drainSet "unread" $unread -}}
{{- $_ := set $drainSet "default" (ternary $earlier (max $earlier (min $window $room)) $unread) -}}
{{- $_ := set $drainSet "unreadNames" $unreadNames -}}
{{- /* The fix removes the extraEnv entries, so the answer window that remains may be parsing.drain's rather than the one in
effect: the figure covers both. */ -}}
{{- $answerBound := 15 -}}
{{- range list $drainSet.answer (toString $drain.answerSeconds) -}}
{{- if regexMatch "^[0-9]+$" . -}}{{- $answerBound = max $answerBound (add (int .) 10) -}}{{- end -}}
{{- end -}}
{{- $_ := set $drainSet "graceForWindow" (add (add $window 30) $answerBound) -}}
{{- $drainSet | toJson -}}
{{- end -}}

{{/*
The path the parsing pod's liveness probe asks. An explicit parsing.healthCheck.livenessProbe.path always wins. Otherwise
the shallow /health/live, when the image can answer it (capability live-probes), and the deep /health when it cannot:
a chart upgraded ahead of its image would otherwise probe a route the image lacks, get a 404 and restart the pod in a loop.
*/}}
{{- define "pipeshub-ai.parsingLivenessPath" -}}
{{- $explicit := .Values.parsing.healthCheck.livenessProbe.path | default "" | toString | trim -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if eq (include "pipeshub-ai.imageCan" (dict "root" . "cap" "live-probes")) "true" -}}
/health/live
{{- else -}}
/health
{{- end -}}
{{- end -}}

{{/*
The app's liveness probe path. An explicit healthCheck.livenessProbe.path wins. Otherwise the shallow
/api/v1/health/live, but only for an image whose label lists live-probes (image.capabilities): an older image has no
such route and would answer 404 until the pod restarts. The deep /api/v1/health also probes the connectors service
(up to 4.5 s), so under load it can miss the probe's timeout and restart a healthy pod. Readiness follows
pipeshub-ai.appReadinessPath; the startup probe stays deep.
*/}}
{{- define "pipeshub-ai.appLivenessPath" -}}
{{- $explicit := .Values.healthCheck.livenessProbe.path | default "" | toString | trim -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if eq (include "pipeshub-ai.imageCan" (dict "root" . "cap" "live-probes")) "true" -}}
/api/v1/health/live
{{- else -}}
/api/v1/health
{{- end -}}
{{- end -}}

{{/*
The app's readiness probe path. An explicit healthCheck.readinessProbe.path wins. Otherwise /api/v1/health/ready, but
only for an image whose label lists ready-probes (image.capabilities): it answers 503 until this pod's own query,
connectors and indexing services (and the Knowledge Hub read service when it runs) have each answered once, so the
Service sends no traffic to a pod whose Python services are still starting. An older image has no such route and would
never turn ready, so it keeps the deep /api/v1/health, which answers once Node does.
*/}}
{{- define "pipeshub-ai.appReadinessPath" -}}
{{- $explicit := .Values.healthCheck.readinessProbe.path | default "" | toString | trim -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if eq (include "pipeshub-ai.imageCan" (dict "root" . "cap" "ready-probes")) "true" -}}
/api/v1/health/ready
{{- else -}}
/api/v1/health
{{- end -}}
{{- end -}}

{{/* The agent harness switch, off for an image without it (the upstream chart had no harness). */}}
{{- define "pipeshub-ai.agentHarnessEnabled" -}}
{{- and .Values.agentHarness.enabled (eq (include "pipeshub-ai.imageCan" (dict "root" . "cap" "agent-harness")) "true") -}}
{{- end -}}

{{- define "pipeshub-ai.hardened" -}}
{{- $raw := .Values.hardened | default false | toString | trim | lower -}}
{{- ternary "true" "false" (has $raw (list "1" "true" "yes" "on")) -}}
{{- end -}}

{{/*
A per-item switch that follows `hardened` while the operator leaves it unset (null or ""); an explicit value wins.
Called with (dict "value" <the item's value> "root" $). "true" or "" (for `if`).
*/}}
{{- define "pipeshub-ai.followsHardened" -}}
{{- $value := .value -}}
{{- if or (kindIs "invalid" $value) (eq (toString $value) "") -}}
{{- if eq (include "pipeshub-ai.hardened" .root) "true" }}true{{ end -}}
{{- else if has ($value | toString | trim | lower) (list "1" "true" "yes" "on") -}}
true
{{- end -}}
{{- end -}}

{{/*
An IPv6 address (no brackets, no zone) as eight four-digit lowercase hex groups joined by ":", or "" when it is not one
(a group of more than four digits, two "::", too many or too few groups, a bad dotted IPv4 tail). The checks on IPv6
addresses below read this form, so an address the API or the service would drop is refused at render.
*/}}
{{- define "pipeshub-ai.ipv6Expand" -}}
{{- $a := lower (toString .) -}}
{{- $ok := and (regexMatch "^[0-9a-f:.]+$" $a) (contains ":" $a) (not (contains ":::" $a)) (le (len (regexSplit "::" $a -1)) 2) -}}
{{- $tail := list -}}
{{- if and $ok (contains "." $a) -}}
{{- $v4 := regexFind "[^:]*$" $a -}}
{{- if regexMatch "^(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}$" $v4 -}}
{{- $o := splitList "." $v4 -}}
{{- range $o -}}{{- if gt (atoi .) 255 -}}{{- $ok = false -}}{{- end -}}{{- end -}}
{{- $tail = list (printf "%02x%02x" (atoi (index $o 0)) (atoi (index $o 1))) (printf "%02x%02x" (atoi (index $o 2)) (atoi (index $o 3))) -}}
{{- $a = trimSuffix $v4 $a -}}
{{- if not (hasSuffix "::" $a) -}}{{- $a = trimSuffix ":" $a -}}{{- end -}}
{{- else -}}
{{- $ok = false -}}
{{- end -}}
{{- end -}}
{{- if $ok -}}
{{- $halves := regexSplit "::" $a -1 -}}
{{- $left := list -}}
{{- $right := list -}}
{{- if index $halves 0 -}}{{- $left = splitList ":" (index $halves 0) -}}{{- end -}}
{{- if and (eq (len $halves) 2) (index $halves 1) -}}{{- $right = splitList ":" (index $halves 1) -}}{{- end -}}
{{- $right = concat $right $tail -}}
{{- range concat $left $right -}}{{- if not (regexMatch "^[0-9a-f]{1,4}$" .) -}}{{- $ok = false -}}{{- end -}}{{- end -}}
{{- $n := add (len $left) (len $right) -}}
{{- $zeros := list -}}
{{- if eq (len $halves) 2 -}}
{{- if gt $n 7 -}}{{- $ok = false -}}{{- else -}}{{- range until (int (sub 8 $n)) -}}{{- $zeros = append $zeros "0" -}}{{- end -}}{{- end -}}
{{- else if ne $n 8 -}}
{{- $ok = false -}}
{{- end -}}
{{- if $ok -}}
{{- $out := list -}}
{{- range concat $left $zeros $right -}}{{- $out = append $out (trunc -4 (printf "0000%s" .)) -}}{{- end -}}
{{- join ":" $out -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
A CIDR as its address bits and prefix ("0101.../16"), IPv4 or IPv6; "" when it is not one. A bare address is a /32 or
/128. Two CIDRs of one family overlap when their bits agree over the shorter prefix.
*/}}
{{- define "pipeshub-ai.cidrBits" -}}
{{- $parts := splitList "/" (trim (toString .)) -}}
{{- $addr := first $parts -}}
{{- $bits := "" -}}
{{- $max := 0 -}}
{{- if regexMatch "^[0-9]{1,3}(\\.[0-9]{1,3}){3}$" $addr -}}
{{- range (splitList "." $addr) -}}
{{- $bits = printf "%s%08b" $bits (atoi .) -}}
{{- end -}}
{{- $max = 32 -}}
{{- else -}}
{{- $hex := replace ":" "" (include "pipeshub-ai.ipv6Expand" $addr) -}}
{{- if eq (len $hex) 32 -}}
{{- $nibble := dict "0" "0000" "1" "0001" "2" "0010" "3" "0011" "4" "0100" "5" "0101" "6" "0110" "7" "0111" "8" "1000" "9" "1001" "a" "1010" "b" "1011" "c" "1100" "d" "1101" "e" "1110" "f" "1111" -}}
{{- range (splitList "" $hex) -}}
{{- $bits = printf "%s%s" $bits (get $nibble .) -}}
{{- end -}}
{{- $max = 128 -}}
{{- end -}}
{{- end -}}
{{- if and $bits (eq (len $bits) $max) -}}
{{- $prefix := $max -}}
{{- if eq (len $parts) 2 -}}
{{- $prefix = -1 -}}
{{- if regexMatch "^[0-9]{1,3}$" (last $parts) -}}
{{- $prefix = atoi (last $parts) -}}
{{- end -}}
{{- end -}}
{{- if and (ge $prefix 0) (le $prefix $max) (le (len $parts) 2) -}}
{{- printf "%s/%d" $bits $prefix -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
"true" when a NetworkPolicy peer without an ipBlock selects every pod its selectors can reach: each selector it sets has no
matchLabels entries and no matchExpressions ({} or {matchLabels: {}} match everything), and a peer that sets none is the
same. A peer that names a label in either selector does not.
*/}}
{{- define "pipeshub-ai.peerSelectsAll" -}}
{{- $all := true -}}
{{- range $key := list "podSelector" "namespaceSelector" -}}
{{- if hasKey $ $key -}}
{{- $sel := get $ $key -}}
{{- if and (kindIs "map" $sel) (or (not (empty (get $sel "matchLabels"))) (not (empty (get $sel "matchExpressions")))) -}}
{{- $all = false -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $all -}}
{{- end -}}

{{/*
The first networkPolicy.ingress rule (as "networkPolicy.ingress[N]") that admits addresses of the trusted pod network on
the app's port 3001, other than through a selector that names them. A trusted pod network is narrowed to the parsing pods
only by the app's network policy, and such a rule would open it to every address in the range. The rule reaches 3001 when
it lists no ports, or a TCP port entry (an omitted protocol is TCP) with no port, 3001, a range over it (endPort) or a name
other than the app's other ports (a named port matches the selected pod's port of that name: `backend` is 3001, and a name
the chart does not declare may be a sidecar's); a UDP or SCTP entry does not reach the app's TCP port.
It admits the range when it has no `from`, or a peer with only empty selectors, or an ipBlock that overlaps a trusted CIDR
(its `except` is not read) or cannot be read. networkPolicy.ingressControllers peers and, with the route on, httpRoute.proxies
peers, which the app policy admits on 3001, are read the same way. Empty when there is none.
*/}}
{{- define "pipeshub-ai.openAppIngressRule" -}}
{{- $trusted := list -}}
{{- range (splitList "," (include "pipeshub-ai.internalRoutesTrustedCidrs" .)) -}}
{{- with include "pipeshub-ai.cidrBits" . -}}
{{- $trusted = append $trusted . -}}
{{- end -}}
{{- end -}}
{{- /* The app container's other port names (deployment.yaml), which name ports other than 3001. */ -}}
{{- $otherNames := list "main" "connector" "query" "indexing" -}}
{{- if or (not .Values.metrics.enabled) (ne (int .Values.metrics.port) 3001) -}}
{{- $otherNames = append $otherNames "metrics" -}}
{{- end -}}
{{- if or (not .Values.metrics.enabled) (ne (int .Values.metrics.node.port) 3001) -}}
{{- $otherNames = append $otherNames "node-metrics" -}}
{{- end -}}
{{- $found := "" -}}
{{- range $i, $rule := (.Values.networkPolicy.ingress | default list) -}}
{{- if and (not $found) (kindIs "map" $rule) -}}
{{- $onPort := not $rule.ports -}}
{{- range ($rule.ports | default list) -}}
{{- if and (kindIs "map" .) .protocol (ne (upper (toString .protocol)) "TCP") -}}
{{- /* UDP or SCTP: the app serves TCP on 3001 (an omitted protocol is TCP) */ -}}
{{- else if or (not (kindIs "map" .)) (not .port) -}}
{{- $onPort = true -}}
{{- else if not (regexMatch "^[0-9]+$" (toString .port)) -}}
{{- if not (has (toString .port) $otherNames) -}}
{{- $onPort = true -}}
{{- end -}}
{{- else if eq (int .port) 3001 -}}
{{- $onPort = true -}}
{{- else if and .endPort (le (int .port) 3001) (ge (int .endPort) 3001) -}}
{{- $onPort = true -}}
{{- end -}}
{{- end -}}
{{- $open := not $rule.from -}}
{{- range ($rule.from | default list) -}}
{{- if not (kindIs "map" .) -}}
{{- $open = true -}}
{{- else if .ipBlock -}}
{{- $block := include "pipeshub-ai.cidrBits" (toString (dig "cidr" "" .ipBlock)) -}}
{{- if not $block -}}
{{- $open = true -}}
{{- else -}}
{{- $b := splitList "/" $block -}}
{{- range $trusted -}}
{{- $t := splitList "/" . -}}
{{- if eq (len (first $t)) (len (first $b)) -}}
{{- $m := min (atoi (last $t)) (atoi (last $b)) -}}
{{- if eq (substr 0 (int $m) (first $t)) (substr 0 (int $m) (first $b)) -}}
{{- $open = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else if eq (include "pipeshub-ai.peerSelectsAll" .) "true" -}}
{{- $open = true -}}
{{- end -}}
{{- end -}}
{{- if and $onPort $open -}}
{{- $found = printf "networkPolicy.ingress[%d]" $i -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* networkPolicy.ingressControllers, and httpRoute.proxies while the route is on, render as peers on 3001 and 8088: read
them as sources the same way. */ -}}
{{- $peerLists := list (dict "name" "networkPolicy.ingressControllers" "peers" .Values.networkPolicy.ingressControllers) -}}
{{- if (.Values.httpRoute).enabled -}}
{{- $peerLists = append $peerLists (dict "name" "httpRoute.proxies" "peers" .Values.httpRoute.proxies) -}}
{{- end -}}
{{- range $list := $peerLists -}}
{{- range $i, $peer := ($list.peers | default list) -}}
{{- if not $found -}}
{{- if not (kindIs "map" $peer) -}}
{{- $found = printf "%s[%d]" $list.name $i -}}
{{- else if $peer.ipBlock -}}
{{- $block := include "pipeshub-ai.cidrBits" (toString (dig "cidr" "" $peer.ipBlock)) -}}
{{- if not $block -}}
{{- $found = printf "%s[%d]" $list.name $i -}}
{{- else -}}
{{- $b := splitList "/" $block -}}
{{- range $trusted -}}
{{- $t := splitList "/" . -}}
{{- if eq (len (first $t)) (len (first $b)) -}}
{{- $m := min (atoi (last $t)) (atoi (last $b)) -}}
{{- if eq (substr 0 (int $m) (first $t)) (substr 0 (int $m) (first $b)) -}}
{{- $found = printf "%s[%d]" $list.name $i -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else if eq (include "pipeshub-ai.peerSelectsAll" $peer) "true" -}}
{{- $found = printf "%s[%d]" $list.name $i -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $found -}}
{{- end -}}

{{/*
config.internalRoutesTrustedCidrs for the Node guard (INTERNAL_ROUTES_TRUSTED_CIDRS), plus parsing.podCidrs with
parsing.enabled (the pod network the parsing pods call from; a preset can carry it without widening an install that runs
no parsing pods). Each entry is checked by the rule the guard applies (parseTrustedCidrs): an address and a prefix length
of 1 or more, wholly inside 10/8, 172.16/12, 192.168/16, 100.64/10 or fc00::/7. The guard drops an entry that is not, so a
value refused here would otherwise render, and its calls would be refused at runtime. An IPv4-mapped entry
(::ffff:10.244.0.0/112) is rendered as the IPv4 range the guard stores (10.244.0.0/16). (Stricter than the guard in one
way: no leading zeros.) An entry listed twice is rendered once.
*/}}
{{- define "pipeshub-ai.internalRoutesTrustedCidrs" -}}
{{- $out := list -}}
{{- $sources := list (list "config.internalRoutesTrustedCidrs" (.Values.config.internalRoutesTrustedCidrs | default "" | toString)) -}}
{{- if .Values.parsing.enabled -}}
{{- $sources = append $sources (list "parsing.podCidrs" (.Values.parsing.podCidrs | default "" | toString)) -}}
{{- end -}}
{{- range $sources -}}
{{- $key := index . 0 -}}
{{- range (splitList "," (index . 1)) -}}
{{- $c := trim . -}}
{{- if $c -}}
{{- $parts := splitList "/" $c -}}
{{- $ok := false -}}
{{- if and (eq (len $parts) 2) (regexMatch "^[0-9]{1,3}$" (last $parts)) -}}
{{- $addr := first $parts -}}
{{- $bits := atoi (last $parts) -}}
{{- /* An IPv4-mapped entry (::ffff:10.244.0.0/112) is the IPv4 range the Node guard reads: validate and keep that. */ -}}
{{- $x6 := include "pipeshub-ai.ipv6Expand" $addr -}}
{{- if and $x6 (hasPrefix "0000:0000:0000:0000:0000:ffff:" $x6) (ge $bits 96) (le $bits 128) -}}
{{- $g := splitList ":" $x6 -}}
{{- $digits := "0123456789abcdef" -}}
{{- $v4 := list -}}
{{- range (list (index $g 6) (index $g 7)) -}}
{{- $hex := . -}}
{{- $v4 = append $v4 (add (mul 16 (len (first (splitList (substr 0 1 $hex) $digits)))) (len (first (splitList (substr 1 2 $hex) $digits)))) -}}
{{- $v4 = append $v4 (add (mul 16 (len (first (splitList (substr 2 3 $hex) $digits)))) (len (first (splitList (substr 3 4 $hex) $digits)))) -}}
{{- end -}}
{{- $addr = join "." $v4 -}}
{{- $bits = sub $bits 96 -}}
{{- $c = printf "%s/%d" $addr $bits -}}
{{- end -}}
{{- if regexMatch "^(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}$" $addr -}}
{{- $o := splitList "." $addr -}}
{{- $o1 := atoi (index $o 0) -}}
{{- $o2 := atoi (index $o 1) -}}
{{- $o3 := atoi (index $o 2) -}}
{{- $o4 := atoi (index $o 3) -}}
{{- if and (le $o1 255) (le $o2 255) (le $o3 255) (le $o4 255) (le $bits 32) -}}
{{- if or (and (eq $o1 10) (ge $bits 8)) (and (eq $o1 172) (ge $o2 16) (le $o2 31) (ge $bits 12)) (and (eq $o1 192) (eq $o2 168) (ge $bits 16)) (and (eq $o1 100) (ge $o2 64) (le $o2 127) (ge $bits 10)) -}}
{{- $ok = true -}}
{{- end -}}
{{- end -}}
{{- else if and (regexMatch "^f[cd]" (include "pipeshub-ai.ipv6Expand" $addr)) (ge $bits 7) (le $bits 128) -}}
{{- $ok = true -}}
{{- end -}}
{{- end -}}
{{- if not $ok -}}
{{- fail (printf "%s entry %q is not accepted: it must be an address and a prefix length of 1 or more, wholly inside private address space (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10 or fc00::/7), such as 10.244.0.0/16. The Node guard would ignore it." $key $c) -}}
{{- end -}}
{{- if not (has $c $out) -}}
{{- $out = append $out $c -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- join "," $out -}}
{{- end -}}

{{/*
config.internalRoutesTrustedPaths for the Node guard (INTERNAL_ROUTES_TRUSTED_PATHS), by the guard's rule (parseTrustedPaths):
each entry starts with "/", has an /internal/ segment (or ends in /internal), and has no "..", "%", backslash or "//". An
entry ending in "/" is a prefix, any other is that exact path. The guard drops an entry that is not, and a list left
empty trusts no path, so a value refused here would render and then be refused at runtime.
Empty: the paid-result prefix when parsing.enabled (the one family the parsing pods call), else "" and the variable is
not rendered, so a trusted-CIDR peer keeps every internal route as before (the guard warns about that at start).
*/}}
{{- define "pipeshub-ai.internalRoutesTrustedPaths" -}}
{{- $out := list -}}
{{- $raw := .Values.config.internalRoutesTrustedPaths | default "" | toString | trim -}}
{{- if and (not $raw) .Values.parsing.enabled -}}
{{- $raw = "/api/v1/document/internal/paid-results/" -}}
{{- end -}}
{{- range (splitList "," $raw) -}}
{{- $p := trim . -}}
{{- if $p -}}
{{- if not (and (hasPrefix "/" $p) (regexMatch "(?i)/internal(/|$)" $p) (not (regexMatch "(\\.\\.|%|\\\\|//)" $p))) -}}
{{- fail (printf "config.internalRoutesTrustedPaths entry %q is not accepted: it must start with \"/\", contain an /internal/ segment, and contain none of \"..\", \"%%\", a backslash or \"//\" (end it with \"/\" for a prefix). The Node guard would ignore it." $p) -}}
{{- end -}}
{{- $out = append $out $p -}}
{{- end -}}
{{- end -}}
{{- if and $raw (not $out) -}}
{{- fail (printf "config.internalRoutesTrustedPaths is %q, which lists no path: the Node guard reads a set but empty list as \"trust no path\" and an unset one as \"every internal route\", so the chart refuses to pick either. Leave it empty for the default, or list the paths." (.Values.config.internalRoutesTrustedPaths | toString)) -}}
{{- end -}}
{{- join "," $out -}}
{{- end -}}

{{/*
parsing.nodeEndpoint, or the application Service when empty. A custom value is checked by the rule the Python service applies
(PIPESHUB_NODE_ENDPOINT): an http(s) origin, no user information, query, fragment, path or whitespace; a host that is a name
or a canonical dotted IPv4 / bracketed IPv6 (no decimal, hex or octal IP forms) that is not link-local, unspecified or
multicast. The service ignores a value it refuses and the pod would fall back to localhost, so the render refuses it first.
*/}}
{{- define "pipeshub-ai.parsingNodeEndpoint" -}}
{{- $v := (.Values.parsing.nodeEndpoint | default "" | toString | trim) -}}
{{- if not $v -}}
{{- printf "http://%s:3001" (include "pipeshub-ai.fullname" .) -}}
{{- else -}}
{{- $bad := "" -}}
{{- if not (regexMatch "(?i)^https?://[^/?#@\\s]+/?$" $v) -}}{{- $bad = "it must be an http(s) origin without user information, path, query, fragment or whitespace" -}}{{- end -}}
{{- if not $bad -}}
{{- $auth := regexReplaceAll "(?i)^https?://|/$" $v "" -}}
{{- $host := regexReplaceAll ":[0-9]*$" $auth "" -}}
{{- if hasSuffix ":" $auth -}}{{- $bad = "its port is empty" -}}
{{- else if regexMatch ":[0-9]+$" $auth -}}{{- if gt (atoi (regexFind "[0-9]+$" $auth)) 65535 -}}{{- $bad = "its port is out of range" -}}{{- end -}}
{{- end -}}
{{- if and (not $bad) (hasPrefix "[" $host) -}}
{{- $v6 := include "pipeshub-ai.ipv6Expand" (trimAll "[]" $host) -}}
{{- if or (not (regexMatch "^\\[[0-9a-fA-F:.]+\\]$" $host)) (not $v6) -}}{{- $bad = "its IPv6 host is malformed" -}}
{{- else if or (regexMatch "^(fe[89ab]|ff)" $v6) (eq $v6 "0000:0000:0000:0000:0000:0000:0000:0000") (hasPrefix "0000:0000:0000:0000:0000:ffff:" $v6) (eq $v6 "fd00:0ec2:0000:0000:0000:0000:0000:0254") -}}{{- $bad = "its host is a link-local, unspecified, multicast, mapped or metadata address" -}}{{- end -}}
{{- else if not $bad -}}
{{- if or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\\.?$" $host)) (gt (len $host) 253) -}}{{- $bad = "its host is not a valid name or address" -}}
{{- else if regexMatch "^(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}$" $host -}}
{{- $o := splitList "." $host -}}
{{- if or (gt (atoi (index $o 0)) 255) (gt (atoi (index $o 1)) 255) (gt (atoi (index $o 2)) 255) (gt (atoi (index $o 3)) 255) -}}{{- $bad = "its IPv4 host has an octet above 255" -}}
{{- else if or (and (eq (atoi (index $o 0)) 169) (eq (atoi (index $o 1)) 254)) (eq (atoi (index $o 0)) 0) (and (ge (atoi (index $o 0)) 224) (le (atoi (index $o 0)) 239)) -}}{{- $bad = "its host is a link-local, unspecified or multicast address" -}}{{- end -}}
{{- else if regexMatch "(^|\\.)(0[xX][0-9A-Fa-f]*|[0-9]+)\\.?$" $host -}}{{- $bad = "its host is a non-canonical IP address form" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* The reason only: a pasted URL may carry credentials, and helm prints the error. */ -}}
{{- if $bad -}}{{- fail (printf "parsing.nodeEndpoint is not accepted: %s" $bad) -}}{{- end -}}
{{- trimSuffix "/" $v -}}
{{- end -}}
{{- end -}}

{{/* networkPolicy.enabled, following `hardened` when unset (upstream's chart rendered none). */}}
{{- define "pipeshub-ai.networkPolicyEnabled" -}}
{{- include "pipeshub-ai.followsHardened" (dict "value" .Values.networkPolicy.enabled "root" .) -}}
{{- end -}}

{{/* Kafka's SCRAM login (SEC-D-06), following `hardened` when kafka.auth.enabled is unset (upstream's was PLAINTEXT). */}}
{{- define "pipeshub-ai.kafkaAuthEnabled" -}}
{{- include "pipeshub-ai.followsHardened" (dict "value" .Values.kafka.auth.enabled "root" .) -}}
{{- end -}}

{{/*
MongoDB's pods as the mongodb user from the start (SEC-D-10), following `hardened` when mongodb.builtin.nonRoot is
unset. Off: upstream's pods, whose entrypoint starts as root and drops to mongodb itself.
*/}}
{{- define "pipeshub-ai.mongodbNonRoot" -}}
{{- include "pipeshub-ai.followsHardened" (dict "value" .Values.mongodb.builtin.nonRoot "root" .) -}}
{{- end -}}

{{/*
The app's (and the parsing pods' and the sandbox broker's) container securityContext: .Values.securityContext, whose
readOnlyRootFilesystem follows `hardened` while it is unset (upstream's chart had a writable root).
*/}}
{{- define "pipeshub-ai.appSecurityContext" -}}
{{- $ctx := deepCopy .Values.securityContext -}}
{{- if or (not (hasKey $ctx "readOnlyRootFilesystem")) (kindIs "invalid" $ctx.readOnlyRootFilesystem) (eq (toString $ctx.readOnlyRootFilesystem) "") -}}
{{- $_ := set $ctx "readOnlyRootFilesystem" (eq (include "pipeshub-ai.hardened" .) "true") -}}
{{- end -}}
{{- toYaml $ctx -}}
{{- end -}}

{{/*
Whether a store the chart runs has a read-only root filesystem (SEC-D-10): the readOnlyRootFilesystem of the store's
own securityContext when it is set, else storeSecurity.readOnlyRootFilesystem, which follows `hardened` while it is
unset. "true" or "" (for `if`).
Usage: include "pipeshub-ai.storeReadOnlyRoot" (dict "root" $ "securityContext" .Values.neo4j.securityContext)
*/}}
{{- define "pipeshub-ai.storeReadOnlyRoot" -}}
{{- $own := (.securityContext | default dict).readOnlyRootFilesystem -}}
{{- if or (kindIs "invalid" $own) (eq (toString $own) "") -}}
{{- include "pipeshub-ai.followsHardened" (dict "value" ((.root.Values.storeSecurity).readOnlyRootFilesystem) "root" .root) -}}
{{- else -}}
{{- include "pipeshub-ai.followsHardened" (dict "value" $own "root" .root) -}}
{{- end -}}
{{- end -}}

{{/*
A store container's securityContext: the given map (with "restricted", the baseline of pipeshub-ai.restrictedContainer
under it), plus readOnlyRootFilesystem: true when pipeshub-ai.storeReadOnlyRoot says so. Off, the map is rendered as
given, so a release upgraded on the compatibility profile keeps its store pods unchanged.
Usage: include "pipeshub-ai.storeSecurityContext" (dict "root" $ "securityContext" <map> ["restricted" true])
*/}}
{{- define "pipeshub-ai.storeSecurityContext" -}}
{{- $ctx := dict -}}
{{- if .restricted -}}
{{- $ctx = (include "pipeshub-ai.restrictedContainer" .root | fromYaml).securityContext -}}
{{- end -}}
{{- $ctx = mergeOverwrite $ctx (deepCopy (.securityContext | default dict)) -}}
{{- if include "pipeshub-ai.storeReadOnlyRoot" (dict "root" .root "securityContext" $ctx) -}}
{{- $_ := set $ctx "readOnlyRootFilesystem" true -}}
{{- end -}}
{{- /* A null securityContext rendered as null before this helper; {} would change the pod template and roll the store. */ -}}
{{- if and (kindIs "invalid" .securityContext) (not $ctx) -}}
null
{{- else -}}
{{- toYaml $ctx -}}
{{- end -}}
{{- end -}}

{{/* As pipeshub-ai.storeSecurityContext, as a `securityContext:` key, or nothing when the map is empty. */}}
{{- define "pipeshub-ai.storeContainerSecurity" -}}
{{- $ctx := include "pipeshub-ai.storeSecurityContext" . | fromYaml -}}
{{- if $ctx }}
securityContext:
  {{- toYaml $ctx | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Qdrant's pod and container securityContext. Unset, hardened runs the -unprivileged image as uid 1000 (SEC-D-10);
compatibility runs it as root, as upstream's root-running image did, so a volume that image wrote stays writable.
A non-empty pod value is the operator's and wins whole: it names the uid and gid. On hardened, each key the operator
sets in the container value replaces only that key of the restricted defaults, so turning off one setting (such as
readOnlyRootFilesystem) keeps the others; runAsNonRoot is false in those defaults when the container or pod value
names uid 0. On compatibility the container value is used as given.
*/}}
{{- define "pipeshub-ai.qdrantPodSecurityContext" -}}
{{- if .Values.qdrant.podSecurityContext -}}
{{- toYaml .Values.qdrant.podSecurityContext -}}
{{- else if eq (include "pipeshub-ai.hardened" .) "true" -}}
runAsNonRoot: true
runAsUser: 1000
runAsGroup: 1000
fsGroup: 1000
fsGroupChangePolicy: OnRootMismatch
seccompProfile:
  type: RuntimeDefault
{{- else -}}
runAsUser: 0
runAsGroup: 0
fsGroup: 1000
fsGroupChangePolicy: OnRootMismatch
{{- end -}}
{{- end -}}

{{- define "pipeshub-ai.qdrantSecurityContext" -}}
{{- $own := .Values.qdrant.securityContext | default dict -}}
{{- $ctx := dict -}}
{{- if eq (include "pipeshub-ai.hardened" .) "true" -}}
{{- $ctx = dict "allowPrivilegeEscalation" false "capabilities" (dict "drop" (list "ALL")) -}}
{{- $uid := get $own "runAsUser" -}}
{{- if or (kindIs "invalid" $uid) (eq (toString $uid) "") -}}
{{- $uid = get (include "pipeshub-ai.qdrantPodSecurityContext" . | fromYaml) "runAsUser" -}}
{{- end -}}
{{- $root := and (not (kindIs "invalid" $uid)) (ne (toString $uid) "") (eq (int64 $uid) 0) -}}
{{- /* An operator who runs Qdrant as root keeps doing so: runAsNonRoot with uid 0 would never start. false, not left out:
the hardened pod defaults still say true, and a container uid does not lift the pod's runAsNonRoot. */ -}}
{{- $_ := set $ctx "runAsNonRoot" (not $root) -}}
{{- end -}}
{{- range $key, $value := $own -}}
{{- $_ := set $ctx $key $value -}}
{{- end -}}
{{- toYaml $ctx -}}
{{- end -}}

{{/*
The Qdrant container's securityContext: the one above, plus the Localhost seccomp profile of qdrant.ioUring
when one is named and the operator's securityContext names no profile of its own. Only the Qdrant container
gets it; the init container and every other pod keep the runtime's profile.
*/}}
{{- define "pipeshub-ai.qdrantContainerSecurityContext" -}}
{{- $sc := include "pipeshub-ai.qdrantSecurityContext" . | fromYaml | default dict -}}
{{- with ((.Values.qdrant).ioUring).localhostProfile -}}
{{- if not (hasKey $sc "seccompProfile") -}}
{{- $_ := set $sc "seccompProfile" (dict "type" "Localhost" "localhostProfile" (toString .)) -}}
{{- end -}}
{{- end -}}
{{- toYaml $sc -}}
{{- end -}}

{{/*
The Qdrant release ("1.20.2") an image reference or tag names, or "" when it names none
(a digest-only reference, a mirror's own tag). Usage: include "pipeshub-ai.qdrantRelease" ":v1.20.2-unprivileged"
*/}}
{{- define "pipeshub-ai.qdrantRelease" -}}
{{- regexFind ":v?[0-9]+\\.[0-9]+\\.[0-9]+" (toString .) | trimPrefix ":" | trimPrefix "v" -}}
{{- end -}}

{{/*
The latest patch of each Qdrant minor the storage passes through, as published "-unprivileged" images. The
README's "Upgrading Qdrant" loop lists the same images.
*/}}
{{- define "pipeshub-ai.qdrantSteps" -}}
"1.16": "v1.16.3-unprivileged@sha256:9dfabc51ededc48158899a288a19a04de1ab54a11d8c512e1c40eebbd5e2bc92"
"1.17": "v1.17.1-unprivileged@sha256:9ccb41c57d4297b082bfadeeb985359234c0497e6456a11b824a63a0e7a9cf65"
"1.18": "v1.18.3-unprivileged@sha256:affb67e1d6f2f93d7d20b90d238a7d4b974d36351c162e73bda794e4b2e03483"
"1.19": "v1.19.2-unprivileged@sha256:efb96a9425a90d2d5a1a0a474156280df1892dcdf1af3e8515bd2589b1bfd88b"
"1.20": "v1.20.2-unprivileged@sha256:f60765106f26981dabc593d88fe4d0c8138893442c7c59d62257390891b65277"
{{- end -}}

{{/*
Fails the render when the Qdrant release the StatefulSet runs now (.running, an image reference) cannot
open its storage with the release this render asks for (.target, an image tag): an older minor, or more than
one minor newer. Either one being unreadable passes; the init container still checks each volume.
*/}}
{{- define "pipeshub-ai.qdrantStepCheck" -}}
{{- $running := include "pipeshub-ai.qdrantRelease" .running -}}
{{- $target := include "pipeshub-ai.qdrantRelease" (printf ":%s" (toString .target)) -}}
{{- if and $running $target -}}
{{- $r := splitList "." $running -}}
{{- $t := splitList "." $target -}}
{{- $readme := "Qdrant migrates its storage one minor release at a time and cannot downgrade it: deployment/helm/pipeshub-ai/README.md, \"Upgrading Qdrant\"." -}}
{{- if ne (index $r 0) (index $t 0) -}}
{{- fail (printf "qdrant.image.tag: this release runs Qdrant %s and the upgrade asks for Qdrant %s, a different major release. Follow Qdrant's upgrade notes for it. %s" $running $target $readme) -}}
{{- end -}}
{{- $rm := atoi (index $r 1) -}}
{{- $tm := atoi (index $t 1) -}}
{{- if lt $tm $rm -}}
{{- fail (printf "qdrant.image.tag: this release runs Qdrant %s and the upgrade asks for Qdrant %s, an older minor release; its storage cannot be opened by it. Keep qdrant.image at %s or newer. %s" $running $target $running $readme) -}}
{{- end -}}
{{- if gt (sub $tm $rm) 1 -}}
{{- $next := printf "%s.%d" (index $r 0) (add $rm 1) -}}
{{- $step := get (include "pipeshub-ai.qdrantSteps" . | fromYaml) $next | default "" | toString -}}
{{- $how := printf "Upgrade to the latest Qdrant %s first" $next -}}
{{- if $step -}}
{{- $how = printf "Upgrade to Qdrant %s first, with your usual flags plus --set qdrant.image.tag=%s --set qdrant.image.digest=%s, and wait for statefulset rollout" $next (first (splitList "@" $step)) (last (splitList "@" $step)) -}}
{{- end -}}
{{- fail (printf "qdrant.image.tag: this release runs Qdrant %s and the upgrade asks for Qdrant %s, more than one minor release newer. %s. %s Nothing was changed." $running $target $how $readme) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
On an upgrade, the step check against the image the release's Qdrant StatefulSet runs now. lookup reads nothing
under `helm template`, a client-side dry run or a GitOps controller, so those renders pass.
*/}}
{{- define "pipeshub-ai.qdrantUpgradeCheck" -}}
{{- if and .Release.IsUpgrade (((.Values.qdrant).storageGuard).checkRunningImage | toString | ne "false") -}}
{{- $sts := lookup "apps/v1" "StatefulSet" .Release.Namespace (printf "%s-qdrant" (include "pipeshub-ai.fullname" .)) -}}
{{- include "pipeshub-ai.qdrantStatefulSetCheck" (dict "statefulSet" $sts "target" .Values.qdrant.image.tag) -}}
{{- end -}}
{{- end -}}

{{/* The step check for the qdrant container of .statefulSet (a StatefulSet object, or empty). */}}
{{- define "pipeshub-ai.qdrantStatefulSetCheck" -}}
{{- $target := .target -}}
{{- range (dig "spec" "template" "spec" "containers" list (.statefulSet | default dict)) -}}
{{- if eq (toString .name) "qdrant" -}}
{{- include "pipeshub-ai.qdrantStepCheck" (dict "running" .image "target" $target) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The environment every application-image container of this release shares (the
main app pod and the parsing pod): ports, stores, queues, secrets. Lines carry
their final indentation (12 spaces), so include it directly after `env:` on the same line. The caller
adds what is specific to its role after it (the main pod: Node and the agent harness).
*/}}
{{- /* The reranker's key, for the app pods only: search runs there, and the parsing pods (which share appEnv) never call it.
An extraEnv entry of the same name wins. */}}
{{- define "pipeshub-ai.rerankerKeyEnv" }}
{{- $extraNames := list }}
{{- range .Values.extraEnv }}
{{- $extraNames = append $extraNames (tpl (toString (.name | default "")) $) }}
{{- end }}
{{- $secret := (.Values.config.reranker | default dict).apiKeySecret | default dict }}
{{- if and (or $secret.name $secret.key) (not (has "RERANKER_API_KEY" $extraNames)) }}
            - name: RERANKER_API_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ required "config.reranker.apiKeySecret.name is required with its key" $secret.name | quote }}
                  key: {{ required "config.reranker.apiKeySecret.key is required with its name" $secret.key | quote }}
{{- end }}
{{- end }}

{{- define "pipeshub-ai.appEnv" }}
{{- include "pipeshub-ai.outboundEnv" . }}
            # Core environment settings
            - name: PORT
              value: {{ .Values.config.backendPort | quote }}
            # Most app pods this release may run; the app refuses local blob
            # storage above one (each pod would keep its own files).
            - name: PIPESHUB_APP_MAX_REPLICAS
              value: {{ include "pipeshub-ai.maxReplicas" . | quote }}
            - name: PIPESHUB_APP_MAX_PODS
              value: {{ include "pipeshub-ai.appMaxPods" . | quote }}
            - name: NODEJS_PORT
              value: {{ .Values.config.backendPort | quote }}
            - name: NODE_ENV
              value: {{ .Values.config.nodeEnv | quote }}
            - name: LOG_LEVEL
              value: {{ .Values.config.logLevel | quote }}
            - name: LOG_FORMAT
              value: {{ .Values.config.logFormat | default "text" | quote }}
            - name: HIDE_SECRET_CONFIG
              value: {{ .Values.config.hideSecretConfig | quote }}
{{- if ne (toString .Values.telemetry.collection.enabled) "" }}
            - name: TELEMETRY_COLLECTION_FLAG
              value: {{ .Values.telemetry.collection.enabled | quote }}
{{- end }}
{{- if ne (toString (.Values.updateCheck).enabled) "" }}
            - name: UPDATE_CHECK
              value: {{ .Values.updateCheck.enabled | quote }}
{{- end }}
            {{- if ne (toString .Values.config.maxConcurrentParsing) "" }}
            - name: MAX_CONCURRENT_PARSING
              value: {{ .Values.config.maxConcurrentParsing | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.maxConcurrentIndexing) "" }}
            - name: MAX_CONCURRENT_INDEXING
              value: {{ .Values.config.maxConcurrentIndexing | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.maxPendingIndexingTasks) "" }}
            - name: MAX_PENDING_INDEXING_TASKS
              value: {{ .Values.config.maxPendingIndexingTasks | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.queryUvicornWorkers) "" }}
            - name: QUERY_UVICORN_WORKERS
              value: {{ .Values.config.queryUvicornWorkers | quote }}
            {{- end }}
            {{- if ne (toString ((.Values.khRead).workers)) "" }}
            - name: KH_READ_WORKERS
              value: {{ .Values.khRead.workers | quote }}
            {{- end }}
            - name: CONNECTOR_SYNC_STALE_AFTER_SEC
              value: {{ .Values.config.connectorSyncStaleAfterSec | quote }}
            - name: PIPESHUB_AGENT_TRANSPORT
              value: {{ .Values.config.agentTransport | quote }}
            - name: PIPESHUB_ACCESSIBLE_RECORDS_CACHE
              value: {{ .Values.config.accessibleRecordsCache | quote }}
            - name: PIPESHUB_ACCESSIBLE_RECORDS_CACHE_TTL
              value: {{ .Values.config.accessibleRecordsCacheTtl | quote }}
            - name: PIPESHUB_SIGNED_URL_CACHE_SECONDS
              value: {{ .Values.config.signedUrlCacheSeconds | quote }}
            # The security profile (ADR-OPS-07): the services' hardened defaults, or a release's without them.
            - name: PIPESHUB_HARDENED
              value: {{ include "pipeshub-ai.hardened" . | quote }}
            - name: PIPESHUB_AGENT_MAX_TURN_OUTPUT_CHARS
              value: {{ .Values.config.agentMaxTurnOutputChars | quote }}
            {{- /* Only when set: an explicit empty value would mask the same variable from extraEnvFrom. */}}
            {{- if .Values.config.agentMaxTurns }}
            - name: PIPESHUB_AGENT_MAX_TURNS
              value: {{ .Values.config.agentMaxTurns | quote }}
            {{- end }}
            {{- if .Values.config.agentMaxTurnsDeepResearch }}
            - name: PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH
              value: {{ .Values.config.agentMaxTurnsDeepResearch | quote }}
            {{- end }}
            - name: HIGH_ACCURACY_MODE
              value: {{ .Values.config.highAccuracyMode | quote }}
            - name: DISTRIBUTED_INDEXING_CONCURRENCY
              value: {{ .Values.config.distributedIndexingConcurrency | quote }}
            - name: MCP_ALLOW_CUSTOM_STDIO
              value: {{ .Values.config.mcpAllowCustomStdio | toString | lower | quote }}
            {{- /* Only when set: an unset key leaves the app default, so a value supplied through extraEnvFrom still applies. */}}
            {{- if not (kindIs "invalid" .Values.config.mcpAllowPrivateNetworkUrls) }}
            - name: MCP_ALLOW_PRIVATE_NETWORK_URLS
              value: {{ .Values.config.mcpAllowPrivateNetworkUrls | toString | lower | quote }}
            {{- end }}
            {{- if not (kindIs "invalid" .Values.config.apiToolsetsAllowPrivateNetworkUrls) }}
            - name: API_TOOLSETS_ALLOW_PRIVATE_NETWORK_URLS
              value: {{ .Values.config.apiToolsetsAllowPrivateNetworkUrls | toString | lower | quote }}
            {{- end }}
            # Coding sandbox. The service has no default: unset, unknown, or
            # "local" without SANDBOX_ALLOW_LOCAL drops the code tools. "off"
            # reaches it empty for that reason.
            - name: SANDBOX_MODE
              value: {{ ternary "" (include "pipeshub-ai.sandboxMode" .) (eq (include "pipeshub-ai.sandboxMode" .) "off") | quote }}
            - name: SANDBOX_ALLOW_LOCAL
              value: {{ include "pipeshub-ai.sandboxAllowLocal" . | quote }}
            - name: SANDBOX_DOCKER_IMAGE
              value: {{ include "pipeshub-ai.sandboxImage" . | quote }}
            - name: SANDBOX_ALLOW_NETWORK
              value: {{ .Values.config.sandboxAllowNetwork | quote }}
            - name: SANDBOX_EGRESS_NETWORK
              value: {{ .Values.config.sandboxEgressNetwork | quote }}
            {{- with .Values.config.sandboxPipIndexUrl }}
            - name: SANDBOX_PIP_INDEX_URL
              value: {{ . | quote }}
            {{- end }}
            {{- with .Values.config.sandboxNpmRegistry }}
            - name: SANDBOX_NPM_REGISTRY
              value: {{ . | quote }}
            {{- end }}
            - name: SANDBOX_EGRESS_ALLOW_CIDRS
              value: {{ .Values.config.sandboxEgressAllowCidrs | default "" | quote }}
            - name: SANDBOX_EGRESS_DNS_SERVERS
              value: {{ .Values.config.sandboxEgressDnsServers | default "" | quote }}
            - name: SANDBOX_DISK_QUOTA
              value: {{ .Values.config.sandboxDiskQuota | quote }}
            - name: SANDBOX_MAX_RUN_TIMEOUT_S
              value: {{ .Values.config.sandboxMaxRunTimeoutS | quote }}
            {{- if eq (include "pipeshub-ai.sandboxMode" .) "broker" }}
            # Sandboxes are started by the sandbox-broker Deployment, the only
            # pod with a Docker daemon; this pod has none.
            - name: SANDBOX_BROKER_BACKEND
              value: {{ include "pipeshub-ai.sandboxBrokerUrl" . | quote }}
            {{- else if ne (include "pipeshub-ai.sandboxMode" .) "off" }}
            {{- with (include "pipeshub-ai.dockerHost" .) }}
            - name: DOCKER_HOST
              value: {{ . | quote }}
            # SEC-A-04: the app's credential at the docker-proxy sidecar.
            - name: DOCKER_PROXY_TOKEN
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" $ }}
                  key: docker-proxy-token
                  optional: true
            {{- end }}
            {{- end }}
            {{- /* Not docker or local: their sandboxes run in or beside the app, and nothing but a broker would end them. */}}
            {{- if has (include "pipeshub-ai.sandboxMode" .) (list "e2b" "off") }}
            {{- $extraNames := list }}
            {{- range .Values.extraEnv }}
            {{- $extraNames = append $extraNames (tpl (toString (.name | default "")) $) }}
            {{- end }}
            {{- /* An empty value here would mask an address from extraEnvFrom, whose names the chart cannot see. */}}
            {{- if not (or .Values.extraEnvFrom (has "SANDBOX_BROKER_BACKEND" $extraNames)) }}
            # Empty: this release runs no sandbox broker and no sandbox of its own, so nothing waits for one.
            - name: SANDBOX_BROKER_BACKEND
              value: ""
            {{- end }}
            {{- end }}
            {{- with .Values.extraEnv }}
            {{- tpl (toYaml .) $ | nindent 12 }}
            {{- end }}
            {{- if .Values.s3SignatureV4Preload }}
            - name: NODE_OPTIONS
              value: "--require /etc/pipeshub/s3-sigv4/force-sigv4.js"
            {{- end }}
            # What this pod asked for. Limits reach the process as the cgroup; these two let the
            # capacity plan size a pod that sets requests only. Absent requests read as 0 (ignored).
            - name: PIPESHUB_CPU_REQUEST_MILLI
              valueFrom:
                resourceFieldRef:
                  resource: requests.cpu
                  divisor: 1m
            - name: PIPESHUB_MEMORY_REQUEST
              valueFrom:
                resourceFieldRef:
                  resource: requests.memory
            # Resource-governor tuning. Every one defaults to "" and is left out of the
            # environment when empty, so the
            # governor derives it from the pod's CPU/memory limits; set one
            # only to pin it. Mirrors the same list in docker-compose.yml.
            {{- if ne (toString .Values.config.governorHeavyParseSlotsPerCpu) "" }}
            - name: GOVERNOR_HEAVY_PARSE_SLOTS_PER_CPU
              value: {{ .Values.config.governorHeavyParseSlotsPerCpu | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorLightParseSlotsPerCpu) "" }}
            - name: GOVERNOR_LIGHT_PARSE_SLOTS_PER_CPU
              value: {{ .Values.config.governorLightParseSlotsPerCpu | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorLightParseMax) "" }}
            - name: GOVERNOR_LIGHT_PARSE_MAX
              value: {{ .Values.config.governorLightParseMax | quote }}
            {{- end }}
            - name: PARSE_MAX_ORG_SHARE
              value: {{ .Values.config.parseMaxOrgShare | quote }}
            - name: CODE_EDGE_BUILD_RECONCILE_INTERVAL_SECONDS
              value: {{ .Values.config.codeEdgeBuildReconcileIntervalSeconds | quote }}
            - name: CODE_EDGE_FULL_REBUILD_INTERVAL_SECONDS
              value: {{ .Values.config.codeEdgeFullRebuildIntervalSeconds | quote }}
            - name: CODE_EDGE_BUILD_MAX_CONCURRENT
              value: {{ .Values.config.codeEdgeBuildMaxConcurrent | quote }}
            - name: CODE_EDGE_BUILD_MAX_PER_ORG
              value: {{ .Values.config.codeEdgeBuildMaxPerOrg | quote }}
            - name: CODE_EDGE_BUILD_CHUNK_FILES
              value: {{ .Values.config.codeEdgeBuildChunkFiles | quote }}
            - name: CODE_GRAPH_SCRATCH_DIR
              value: {{ if (include "pipeshub-ai.codeGraphScratchSize" . | trim) }}"/data/code-graph-scratch"{{ else }}{{ .Values.config.codeGraphScratchDir | quote }}{{ end }}
            {{- if include "pipeshub-ai.codeGraphScratchSize" . | trim }}
            # The volume's own limit: the node evicts the pod at it, and the pod cannot see it as free space, so the build admits against it.
            - name: CODE_GRAPH_SCRATCH_LIMIT
              value: {{ include "pipeshub-ai.codeGraphScratchSize" . | trim | quote }}
            {{- end }}
            - name: CODE_EDGE_BUILD_MAX_FAILURES
              value: {{ .Values.config.codeEdgeBuildMaxFailures | quote }}
            - name: CODE_GRAPH_ENABLED
              value: {{ .Values.config.codeGraphEnabled | quote }}
            - name: CODE_GRAPH_BACKFILL
              value: {{ .Values.config.codeGraphBackfill | quote }}
            {{- if ne (toString .Values.config.governorIndexHeadroom) "" }}
            - name: GOVERNOR_INDEX_HEADROOM
              value: {{ .Values.config.governorIndexHeadroom | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorIndexMax) "" }}
            - name: GOVERNOR_INDEX_MAX
              value: {{ .Values.config.governorIndexMax | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorIndexHeavyWorkingSetGb) "" }}
            - name: GOVERNOR_INDEX_HEAVY_WORKING_SET_GB
              value: {{ .Values.config.governorIndexHeavyWorkingSetGb | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorIndexLightWorkingSetGb) "" }}
            - name: GOVERNOR_INDEX_LIGHT_WORKING_SET_GB
              value: {{ .Values.config.governorIndexLightWorkingSetGb | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorHeavyParseWorkingSetGb) "" }}
            - name: GOVERNOR_HEAVY_PARSE_WORKING_SET_GB
              value: {{ .Values.config.governorHeavyParseWorkingSetGb | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.governorBaselineMemoryMb) "" }}
            - name: GOVERNOR_BASELINE_MEMORY_MB
              value: {{ .Values.config.governorBaselineMemoryMb | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.parsePoolWorkers) "" }}
            - name: PARSE_POOL_WORKERS
              value: {{ .Values.config.parsePoolWorkers | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.indexingSpoolDir) "" }}
            - name: INDEXING_SPOOL_DIR
              value: {{ .Values.config.indexingSpoolDir | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.indexingSpoolThresholdBytes) "" }}
            - name: INDEXING_SPOOL_THRESHOLD_BYTES
              value: {{ .Values.config.indexingSpoolThresholdBytes | int64 | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.indexingSpoolBudgetBytes) "" }}
            - name: INDEXING_SPOOL_BUDGET_BYTES
              value: {{ .Values.config.indexingSpoolBudgetBytes | int64 | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.githubFullSyncContentSource) "" }}
            - name: GITHUB_FULL_SYNC_CONTENT_SOURCE
              value: {{ .Values.config.githubFullSyncContentSource | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.connectorCacheDir) "" }}
            - name: PIPESHUB_CONNECTOR_CACHE_DIR
              value: {{ .Values.config.connectorCacheDir | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.connectorScratchDir) "" }}
            - name: PIPESHUB_CONNECTOR_SCRATCH_DIR
              value: {{ .Values.config.connectorScratchDir | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.connectorCacheMaxBytes) "" }}
            - name: PIPESHUB_CONNECTOR_CACHE_MAX_BYTES
              value: {{ .Values.config.connectorCacheMaxBytes | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.embeddingServerMaxConcurrency) "" }}
            - name: EMBEDDING_SERVER_MAX_CONCURRENCY
              value: {{ .Values.config.embeddingServerMaxConcurrency | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.embeddingServerQueryReservedSlots) "" }}
            - name: EMBEDDING_SERVER_QUERY_RESERVED_SLOTS
              value: {{ .Values.config.embeddingServerQueryReservedSlots | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.embeddingBatchConcurrency) "" }}
            - name: EMBEDDING_BATCH_CONCURRENCY
              value: {{ .Values.config.embeddingBatchConcurrency | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.indexingLlmMaxConcurrency) "" }}
            - name: INDEXING_LLM_MAX_CONCURRENCY
              value: {{ .Values.config.indexingLlmMaxConcurrency | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.maxConcurrentIndexingLlmCalls) "" }}
            - name: MAX_CONCURRENT_INDEXING_LLM_CALLS
              value: {{ .Values.config.maxConcurrentIndexingLlmCalls | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.indexingLlmAutoConcurrency) "" }}
            - name: INDEXING_LLM_AUTO_CONCURRENCY
              value: {{ .Values.config.indexingLlmAutoConcurrency | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.indexingLlmAutoMax) "" }}
            - name: INDEXING_LLM_AUTO_MAX
              value: {{ .Values.config.indexingLlmAutoMax | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.cpuBudget) "" }}
            - name: PIPESHUB_CPU_BUDGET
              value: {{ .Values.config.cpuBudget | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.memoryBudget) "" }}
            - name: PIPESHUB_MEMORY_BUDGET
              value: {{ .Values.config.memoryBudget | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.capacityProfile) "" }}
            - name: PIPESHUB_CAPACITY_PROFILE
              value: {{ .Values.config.capacityProfile | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.capacityCellCpus) "" }}
            - name: PIPESHUB_CAPACITY_CELL_CPUS
              value: {{ .Values.config.capacityCellCpus | quote }}
            {{- end }}
            {{- if ne (toString .Values.config.cpuOversub) "" }}
            - name: PIPESHUB_CPU_OVERSUB
              value: {{ .Values.config.cpuOversub | quote }}
            {{- end }}
            - name: INDEXING_SPLIT_LEASE_POOLS
              value: {{ .Values.config.indexingSplitLeasePools | quote }}
            - name: INDEXING_CONCURRENCY_KEY_PREFIX
              value: {{ printf "%s:indexing:concurrency" (include "pipeshub-ai.fullname" .) | quote }}
            - name: INDEXING_CONCURRENCY_LEASE_SECONDS
              value: {{ .Values.config.indexingConcurrencyLeaseSeconds | quote }}
            - name: INDEXING_CONCURRENCY_REDIS_TIMEOUT_SECONDS
              value: {{ .Values.config.indexingConcurrencyRedisTimeoutSeconds | quote }}
            - name: INDEXING_CONCURRENCY_REDIS_MAX_CONNECTIONS
              value: {{ .Values.config.indexingConcurrencyRedisMaxConnections | quote }}
            - name: SHUTDOWN_TASK_TIMEOUT
              value: {{ .Values.config.shutdownTaskTimeout | quote }}
            - name: STALE_INDEXING_RECOVERY_STARTUP_GRACE_SECONDS
              value: {{ .Values.config.staleIndexingRecoveryStartupGraceSeconds | quote }}
            - name: STALE_INDEXING_RECOVERY_INTERVAL_SECONDS
              value: {{ .Values.config.staleIndexingRecoveryIntervalSeconds | quote }}
            - name: KV_STORE_TYPE
              value: {{ .Values.config.kvStoreType | quote }}
            - name: ALLOWED_ORIGINS
              value: {{ .Values.config.allowedOrigins | quote }}
            - name: PIPESHUB_BLOCK_PRIVATE_ADDRESSES
              value: {{ .Values.config.blockPrivateAddresses | default "" | quote }}
            - name: PIPESHUB_WEB_FETCH_VIA_PROXY
              value: {{ .Values.config.webFetchViaProxy | default "" | quote }}
            {{- /* Not through `default`, which turns a boolean false into "". Rendered only when set, so an
                   extraEnv or extraEnvFrom entry of the same name is not overridden by an empty one. */}}
            {{- $skillImport := .Values.config.skillImportFromInternet }}
            {{- if and (not (kindIs "invalid" $skillImport)) (ne (toString $skillImport) "") }}
            - name: SKILL_IMPORT_FROM_INTERNET
              value: {{ toString $skillImport | quote }}
            {{- end }}
            - name: PIPESHUB_PRIVATE_AI_MODES
              value: {{ .Values.config.privateAiModes | default false | quote }}
            - name: PIPESHUB_NEXTCLOUD_ALLOW_INSECURE_HTTP
              value: {{ .Values.config.nextcloudAllowInsecureHttp | default "" | quote }}
            - name: SAML_SP_ENTITY_ID
              value: {{ .Values.config.samlSpEntityId | default .Values.config.frontendPublicUrl | default "pipeshub" | quote }}
            
            # Security settings
            {{- if include "pipeshub-ai.secretKeyAsFile" . }}
            # R38IDENT-FU-8 (ADR-KEY-02 D8): the root key as a file only this pod's user reads, never in the environment.
            - name: SECRET_KEY_FILE
              value: {{ include "pipeshub-ai.secretKeyFilePath" . | quote }}
            {{- else }}
            - name: SECRET_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" . }}
                  key: secret-key
            {{- end }}
            # Only while SECRET_KEY is rotated (ADR-KEY-01): absent from the secret, the variable is not set.
            - name: SECRET_KEY_NEXT
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" . }}
                  key: secret-key-next
                  optional: true
            - name: SECRET_KEY_PREVIOUS
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" . }}
                  key: secret-key-previous
                  optional: true
            # What creating the first organisation asks for. Without the key the app generates one and logs it once.
            - name: PIPESHUB_SETUP_TOKEN
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" . }}
                  key: setup-token
                  optional: true
            # ADR-KEY-02: the broker's own key; the app seals the broker's document under it.
            - name: SANDBOX_BROKER_COMPONENT_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" . }}
                  key: sandbox-broker-component-key
                  optional: true
            # Only while the broker's key is rotated: the key it replaced (runbooks.md, "Rotating a component key").
            - name: SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.secretName" . }}
                  key: sandbox-broker-component-key-previous
                  optional: true
            
            # Public endpoints
            - name: CONNECTOR_PUBLIC_BACKEND
              value: {{ .Values.config.connectorPublicBackend | quote }}
            - name: FRONTEND_PUBLIC_URL
              value: {{ .Values.config.frontendPublicUrl | quote }}
            - name: INTERNAL_ROUTES_PUBLIC_ACCESS
              value: {{ .Values.config.internalRoutesPublicAccess | default "" | quote }}
            - name: INTERNAL_ROUTES_TRUSTED_CIDRS
              value: {{ include "pipeshub-ai.internalRoutesTrustedCidrs" . | quote }}
            {{- with include "pipeshub-ai.internalRoutesTrustedPaths" . }}
            - name: INTERNAL_ROUTES_TRUSTED_PATHS
              value: {{ . | quote }}
            {{- end }}
            
            # Internal service URLs
            - name: QUERY_BACKEND
              value: "http://localhost:8000"
            - name: CONNECTOR_BACKEND
              value: "http://localhost:8088"
            - name: INDEXING_BACKEND
              value: "http://localhost:8091"
            - name: EMBEDDING_SERVER_URL
              value: "http://localhost:8002"
            
            {{- include "pipeshub-ai.etcdEnv" . | nindent 12 }}
            
            {{- if .Values.arango.enabled }}
            # ArangoDB config
            - name: ARANGO_URL
              value: "http://{{ include "pipeshub-ai.fullname" . }}-arango:8529"
            - name: ARANGO_DB_NAME
              value: "es"
            - name: ARANGO_USERNAME
              value: "root"
            - name: ARANGO_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.arangoSecretName" . }}
                  key: arango-password
            {{- end }}
            {{- if and .Values.arango.enabled (not .Values.neo4j.enabled) }}
            - name: DATA_STORE
              value: "arangodb"
            {{- end }}
            {{- if .Values.neo4j.enabled }}
            # Neo4j config (app uses Neo4j as graph DB when DATA_STORE=neo4j)
            - name: DATA_STORE
              value: "neo4j"
            - name: NEO4J_URI
              value: "bolt://{{ include "pipeshub-ai.fullname" . }}-neo4j:7687"
            - name: NEO4J_USERNAME
              value: {{ .Values.neo4j.auth.username | quote }}
            - name: NEO4J_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.neo4jSecretName" . }}
                  key: neo4j-password
            - name: NEO4J_DATABASE
              value: {{ .Values.neo4j.auth.database | quote }}
            {{- if include "pipeshub-ai.neo4jTls" . }}
            # bolt:// with these, not bolt+s://: a +s URI trusts only the system store, never storeTls.ca.
            - name: NEO4J_TLS_ENABLED
              value: "true"
            - name: NEO4J_TLS_CA_PATH
              value: {{ include "pipeshub-ai.storeTlsCaPath" . | quote }}
            - name: NEO4J_TLS_REJECT_UNAUTHORIZED
              value: "true"
            {{- end }}
            {{- end }}
            {{- if include "pipeshub-ai.external.neo4j" . }}
            {{- include "pipeshub-ai.external.neo4jEnv" . | nindent 12 }}
            {{- end }}
            
            # Message broker config
            - name: MESSAGE_BROKER
              value: {{ include "pipeshub-ai.brokerType" . | quote }}
            - name: REDIS_STREAMS_MAXLEN
              value: {{ .Values.messageBroker.redisStreamsMaxLen | default "500000" | quote }}
            - name: REDIS_STREAMS_RETENTION_MODE
              value: {{ .Values.messageBroker.redisStreamsRetentionMode | default "after_ack" | quote }}
            - name: FAIR_SCHEDULING_LANE_COUNT
              value: {{ .Values.messageBroker.laneCount | default "8" | quote }}
            - name: FAIR_SCHEDULING_LANE_ASSIGNMENT
              value: {{ .Values.messageBroker.laneAssignment | default "assigned" | quote }}

            {{- if include "pipeshub-ai.external.kafka" . }}
            {{- include "pipeshub-ai.external.kafkaEnv" . | nindent 12 }}
            {{- else if eq (include "pipeshub-ai.brokerType" .) "kafka" }}
            - name: KAFKA_BROKERS
              value: "{{ include "pipeshub-ai.fullname" . }}-kafka:9092"
            {{- if include "pipeshub-ai.kafkaAuthEnabled" . }}
            # The SCRAM login store-auth.yaml generates (SEC-D-06)
            - name: KAFKA_SASL_MECHANISM
              value: scram-sha-512
            - name: KAFKA_USERNAME
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.fullname" . }}-kafka-auth
                  key: username
            - name: KAFKA_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.fullname" . }}-kafka-auth
                  key: password
            {{- end }}
            {{- end }}
            
            {{- include "pipeshub-ai.redisEnv" . | nindent 12 }}
            # Celery has no Redis Cluster transport; required when redis.mode
            # is not "standalone" (fails fast at startup otherwise).
            - name: CELERY_BROKER_URL
              value: {{ .Values.celery.brokerUrl | default "" | quote }}
            - name: CELERY_RESULT_BACKEND
              value: {{ .Values.celery.resultBackend | default "" | quote }}
            
            # MongoDB config
            {{- if include "pipeshub-ai.external.mongodb" . }}
            {{- include "pipeshub-ai.external.mongodbEnv" . | nindent 12 }}
            {{- else }}
            {{- $isReplicaSet := eq (.Values.mongodb.architecture | default "standalone") "replicaset" }}
            {{- $mongoHost := ternary (printf "%s-mongodb-headless" .Release.Name) (printf "%s-mongodb" .Release.Name) $isReplicaSet }}
            {{- $mongoRsParam := ternary (printf "&replicaSet=%s" (.Values.mongodb.replicaSetName | default "rs0")) "" $isReplicaSet }}
            {{- /* An arbiter makes majority writes stall when a data member is down, so only arbiter-free sets get w=majority. */}}
            {{- $hasArbiter := and .Values.mongodb.enabled .Values.mongodb.arbiter.enabled }}
            {{- if and $isReplicaSet (not $hasArbiter) }}
            {{- $mongoRsParam = printf "%s&w=majority" $mongoRsParam }}
            {{- end }}
            {{- if .Values.mongodb.auth.enabled }}
            - name: MONGO_USERNAME
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.mongodbSecretName" . }}
                  key: mongodb-username
            - name: MONGO_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.mongodbSecretName" . }}
                  key: mongodb-password
            {{- if include "pipeshub-ai.mongodbBuiltinTls" . }}
            {{- $mongoRsParam = printf "%s&tls=true&tlsCAFile=%s" $mongoRsParam (include "pipeshub-ai.storeTlsCaPath" .) }}
            {{- end }}
            - name: MONGO_URI
              value: "mongodb://$(MONGO_USERNAME):$(MONGO_PASSWORD)@{{ $mongoHost }}:27017/?authSource=admin{{ $mongoRsParam }}"
            {{- else }}
            {{- if include "pipeshub-ai.mongodbBuiltinTls" . }}
            {{- $mongoRsParam = printf "%s&tls=true&tlsCAFile=%s" $mongoRsParam (include "pipeshub-ai.storeTlsCaPath" .) }}
            {{- end }}
            - name: MONGO_URI
              value: "mongodb://{{ $mongoHost }}:27017/{{ if $mongoRsParam }}?{{ trimPrefix "&" $mongoRsParam }}{{ end }}"
            {{- end }}
            - name: MONGO_DB_NAME
              value: "es"
            # Single source of truth: tied to mongodb.architecture so this env var
            # cannot drift from the rendered MONGO_URI. Overriding architecture
            # alone (e.g. --set mongodb.architecture=standalone) used to leave
            # REPLICA_SET_AVAILABLE=true and crash the API at first transaction.
            - name: REPLICA_SET_AVAILABLE
              value: {{ ternary "true" "false" $isReplicaSet | quote }}
            {{- end }}
            
            # Qdrant config
            {{- if include "pipeshub-ai.external.qdrant" . }}
            {{- include "pipeshub-ai.external.qdrantEnv" . | nindent 12 }}
            {{- else }}
            - name: QDRANT_API_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ include "pipeshub-ai.qdrantSecretName" . }}
                  key: qdrant-api-key
            - name: QDRANT_HOST
              value: "{{ include "pipeshub-ai.fullname" . }}-qdrant"
            - name: QDRANT_GRPC_PORT
              value: "6334"
            - name: QDRANT_PORT
              value: "6333"
            {{- if include "pipeshub-ai.qdrantTls" . }}
            - name: QDRANT_TLS_ENABLED
              value: "true"
            - name: QDRANT_TLS_CA_PATH
              value: {{ include "pipeshub-ai.storeTlsCaPath" . | quote }}
            {{- end }}
            {{- with (((.Values.qdrant).resources).limits).memory }}
            # Qdrant cannot see its own memory limit; the app compares the search
            # index's size with it (docs/deployment/vector-db-sizing.md).
            - name: QDRANT_MEMORY_LIMIT
              value: {{ . | quote }}
            {{- end }}
            {{- end }}

            # Vector DB collection layout. Only read on the first startup that
            # finds nothing persisted; from then on the stored value wins, and a
            # value here that contradicts it fails startup — points already sit
            # in collections a different strategy would not resolve.
            - name: VECTOR_COLLECTION_STRATEGY
              value: {{ .Values.vectorDb.collectionStrategy | default "single" | quote }}
            {{- /* The names Compose passes; an empty value stays unset so the code's default applies. */}}
            {{- $vdb := .Values.vectorDb | default dict }}
            {{- $vmem := $vdb.memory | default dict }}
            {{- $vtune := $vdb.autotune | default dict }}
            {{- $vectorEnv := dict
                  "VECTOR_STORAGE_PRESET" $vdb.storagePreset
                  "VECTOR_QUANTIZATION" $vdb.quantization
                  "VECTOR_BINARY_ENCODING" $vdb.binaryEncoding
                  "VECTOR_BINARY_QUERY_ENCODING" $vdb.binaryQueryEncoding
                  "VECTOR_TURBO_BITS" $vdb.turboBits
                  "VECTOR_MEMORY_ORIGINALS" $vmem.originals
                  "VECTOR_MEMORY_QUANTIZED" $vmem.quantized
                  "VECTOR_MEMORY_HNSW" $vmem.hnsw
                  "VECTOR_MEMORY_PAYLOAD" $vmem.payload
                  "VECTOR_MEMORY_PAYLOAD_INDEXES" $vmem.payloadIndexes
                  "VECTOR_MEMORY_SPARSE_INDEX" $vmem.sparseIndex
                  "VECTOR_STORAGE_AUTOTUNE" $vtune.mode
                  "VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY" $vtune.allowLossy
                  "VECTOR_STORAGE_AUTOTUNE_MIN_INTERVAL_S" $vtune.minIntervalSeconds
                  "VECTOR_STORAGE_RECONCILE_ENABLED" $vdb.reconcileEnabled
                  "VECTOR_DB_MEMORY_CHECK_INTERVAL_S" $vdb.memoryCheckIntervalSeconds
                  "VECTOR_INDEXING_CONCURRENCY" $vdb.indexingConcurrency
                  "VECTOR_SEARCH_CONCURRENCY" $vdb.searchConcurrency
                  "VECTOR_SLOW_CALL_SECONDS" $vdb.slowCallSeconds
                  "VECTOR_SLOW_SEARCH_MS" $vdb.slowSearchMs
                  "VECTOR_SLOW_WRITE_MS" $vdb.slowWriteMs
                  "QDRANT_OVERSAMPLING" $vdb.qdrantOversampling
                  "QDRANT_WAL_CAPACITY_MB" $vdb.qdrantWalCapacityMb
                  "QDRANT_MAX_SEGMENT_SIZE_KB" $vdb.qdrantMaxSegmentSizeKb
                  "QDRANT_DENSE_DATATYPE" $vdb.qdrantDenseDatatype }}
            {{- range $name, $value := $vectorEnv }}
            {{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "") }}
            - name: {{ $name }}
              value: {{ toString $value | quote }}
            {{- end }}
            {{- end }}
            {{- $slow := (.Values.logging | default dict).slowQuery | default dict }}
            {{- $slowQueryEnv := dict
                  "DB_SLOW_QUERY_MS" $slow.ms
                  "DB_SLOW_QUERY_LEVEL" $slow.level
                  "DB_SLOW_QUERY_STATEMENT" $slow.statement
                  "DB_SLOW_QUERY_PARAMETERS" $slow.parameters }}
            {{- range $name, $value := $slowQueryEnv }}
            {{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "") }}
            - name: {{ $name }}
              value: {{ toString $value | quote }}
            {{- end }}
            {{- end }}
            {{- /* extraEnv is rendered earlier (through tpl) and a repeated name keeps the last value, so a name extraEnv sets is left out here; its name is rendered the same way first. */}}
            {{- $extraNames := list }}
            {{- range .Values.extraEnv }}
            {{- $extraNames = append $extraNames (tpl (toString (.name | default "")) $) }}
            {{- end }}
            {{- $reranker := .Values.config.reranker | default dict }}
            {{- $tables := .Values.config.pdfTables | default dict }}
            {{- $composeEnv := dict
                  "HIDE_EMAIL" .Values.config.hideEmail
                  "INVITE_MAILS_PER_HOUR" .Values.config.inviteMailsPerHour
                  "INDEX_MAX_REMOTE_IMAGES" .Values.config.indexMaxRemoteImages
                  "JANITOR_ORG_PURGE_DRY_RUN" .Values.config.janitorOrgPurgeDryRun
                  "JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN" .Values.config.janitorConversationRecordRedactionDryRun
                  "QUERY_MAX_TURNS_PER_WORKER" .Values.config.queryMaxTurnsPerWorker
                  "NODEJS_WORKERS" .Values.config.nodejsWorkers
                  "NEO4J_TRANSACTION_TIMEOUT" .Values.config.neo4jTransactionTimeout
                  "SEARCH_CONTAINER_FILTER" .Values.config.searchContainerFilter
                  "RERANKER_URL" $reranker.url
                  "RERANKER_MODEL" $reranker.model
                  "RERANKER_WIRE_FORMAT" $reranker.wireFormat
                  "PDF_TABLE_EXTRACTION" $tables.extraction
                  "PDF_TABLE_HYBRID_SHADOW" $tables.hybridShadow
                  "PDF_TABLE_MODEL_MAX_TABLES_PER_DOC" $tables.maxTablesPerDoc
                  "PDF_TABLE_MODEL_TIMEOUT_S" $tables.timeoutS
                  "PDF_TABLE_MODEL_DOC_SECONDS" $tables.docSeconds
                  "PIPESHUB_TABLE_SPOOL_DIR" $tables.spoolDir }}
            {{- range $name, $value := $composeEnv }}
            {{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "") (not (has $name $extraNames)) }}
            - name: {{ $name }}
              value: {{ toString $value | quote }}
            {{- end }}
            {{- end }}

            - name: HOME
              value: /home/user
            {{- if .Values.persistence.enabled }}
            # Pushed repository mirrors: their connectors and records outlive the
            # pod, so the files must too (HOME is an emptyDir).
            - name: PIPESHUB_LOCAL_REPO_STORE
              value: /data/pipeshub/local-repos
            # Files kept with Local storage (uploads, record copies, skills) must
            # outlive the pod; under HOME they went with it.
            {{- if not (has "PIPESHUB_LOCAL_STORAGE_DIR" $extraNames) }}
            - name: PIPESHUB_LOCAL_STORAGE_DIR
              value: /data/pipeshub/local-storage
            {{- if and (not (has "PIPESHUB_LOCAL_STORAGE_SHARED" $extraNames)) (has "ReadWriteMany" (.Values.persistence.accessModes | default (list))) }}
            # Every app pod mounts this one volume, so they all see the same Local
            # storage files: the app then accepts Local storage with several
            # replicas, and still warns that folder moves are not coordinated across pods.
            - name: PIPESHUB_LOCAL_STORAGE_SHARED
              value: "true"
            {{- end }}
            {{- end }}
            {{- end }}
            # Chromium is installed into /root during the image build. HOME is
            # /home/user, and that path is an emptyDir, so Playwright would
            # look for a browser that is not there.
            - name: PLAYWRIGHT_BROWSERS_PATH
              value: /root/.cache/ms-playwright

            {{- $trustProxy := .Values.trustProxy | default (ternary "1" "" .Values.ingress.enabled) }}
            {{- /* An explicit 0 or false trusts no proxy: only an unset value falls back to the route's. */}}
            {{- if and (.Values.httpRoute).enabled (not $trustProxy) (or (kindIs "invalid" .Values.trustProxy) (eq (toString .Values.trustProxy) "")) }}
            {{- $trustProxy = .Values.httpRoute.trustProxy }}
            {{- end }}
            {{- if $trustProxy }}
            - name: TRUST_PROXY
              value: {{ $trustProxy | quote }}
            {{- end }}
            - name: MAX_AUTH_REQUESTS_PER_MINUTE
              value: {{ .Values.maxAuthRequestsPerMinute | default 10 | quote }}
            - name: ADDRESS_RATE_LIMIT_PER_MINUTE
              value: {{ .Values.addressRateLimitPerMinute | default 60 | quote }}
            - name: DATA_EXPLORER_ENABLED
              value: {{ (.Values.dataExplorer).enabled | default false | quote }}
            - name: DATA_EXPLORER_SESSION_MAX_MINUTES
              value: {{ (.Values.dataExplorer).sessionMaxMinutes | default 120 | quote }}
            - name: KB_DIRECT_DOWNLOAD_ENABLED
              value: {{ (.Values.kbDirectDownload).enabled | default false | quote }}
{{- end }}

{{/*
Refuses at render time what the Neo4j memory wrapper (files/neo4j-memory-entrypoint.sh) would refuse at pod start: a typo in the
memory limit becomes a failed `helm install`, not a crash-looping pod. The size pattern is the one the wrapper
(SIZE_PATTERN) and its typed reference (tests/support/store_memory/budget.py, SIZE_PATTERN) use; test_neo4j_memory.py fails when the three differ.
A Neo4j size is digits (at most 12) and an optional unit: k, m, g or t in either case (with up to 6 decimals: 1.5g), optionally followed by iB or B, or B alone.
The limit is a Kubernetes quantity (a plain number, a decimal or binary suffix, or a signed exponent).
*/}}
{{- define "pipeshub-ai.neo4jSizePattern" -}}^[0-9]{1,12}((\.[0-9]{1,6})?[kKmMgGtT]([iI]?[bB])?|[bB])?$
{{- end -}}
{{- define "pipeshub-ai.validateNeo4jMemory" -}}
{{- $limit := toString (dig "limits" "memory" "" (.Values.neo4j.resources | default dict)) -}}
{{- if not (regexMatch "^(\\+)?([0-9]+(\\.[0-9]*)?|\\.[0-9]+)([eE][+-]?[0-9]+|[KMGTPE]i|[numkMGTPE])?$" $limit) -}}
{{- fail (printf "neo4j.resources.limits.memory %q is not a memory quantity (for example 4Gi or 4096Mi)" $limit) -}}
{{- end -}}
{{- $env := .Values.neo4j.env | default dict -}}
{{- $heapPinned := or (ne (toString (get $env "NEO4J_server_memory_heap_max__size" | default "")) "") (ne (toString (get $env "NEO4J_dbms_memory_heap_max__size" | default "")) "") -}}
{{- /* the smallest limit the wrapper derives a heap for (budget.py smallest_limit(); test_neo4j_memory.py fails when this differs). A pinned heap is the operator's: the wrapper then warns instead of refusing, and so does the chart. */ -}}
{{- $minMiB := 3977 -}}
{{- $m := regexFindAll "^\\+?([0-9.]+(?:[eE][+-]?[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei|k|K|M|G|T|P|E|m|u|n)?$" $limit -1 -}}
{{- if and $m (not $heapPinned) -}}
{{- $factors := dict "" 1.0 "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 "Ei" 1152921504606846976.0 "k" 1e3 "K" 1e3 "M" 1e6 "G" 1e9 "T" 1e12 "P" 1e15 "E" 1e18 "m" 1e-3 "u" 1e-6 "n" 1e-9 -}}
{{- $num := regexReplaceAll "^\\+?([0-9.]+(?:[eE][+-]?[0-9]+)?).*$" $limit "${1}" -}}
{{- $unit := regexReplaceAll "^\\+?[0-9.]+(?:[eE][+-]?[0-9]+)?(.*)$" $limit "${1}" -}}
{{- if lt (mulf (float64 $num) (get $factors $unit)) (mulf (float64 $minMiB) 1048576.0) -}}
{{- fail (printf "neo4j.resources.limits.memory %q is below the %dMi Neo4j needs: it derives its heap, page cache and transaction memory from the limit and refuses to start in less" $limit (int $minMiB)) -}}
{{- end -}}
{{- end -}}
{{- $pool := toString (get $env "NEO4J_dbms_memory_transaction_total_max" | default "") -}}
{{- if and (ne $pool "") (regexMatch (include "pipeshub-ai.neo4jSizePattern" .) $pool) -}}
{{- /* Neo4j 5.26 takes 0 (no limit) or at least 10 MiB for the global pool; the wrapper refuses anything else at start (the per-transaction cap has no such minimum) */ -}}
{{- $units := dict "" 1.0 "b" 1.0 "k" 1024.0 "kb" 1024.0 "kib" 1024.0 "m" 1048576.0 "mb" 1048576.0 "mib" 1048576.0 "g" 1073741824.0 "gb" 1073741824.0 "gib" 1073741824.0 "t" 1099511627776.0 "tb" 1099511627776.0 "tib" 1099511627776.0 -}}
{{- $poolNum := regexReplaceAll "^([0-9.]+).*$" $pool "${1}" -}}
{{- $poolUnit := lower (regexReplaceAll "^[0-9.]+(.*)$" $pool "${1}") -}}
{{- $poolBytes := mulf (float64 $poolNum) (get $units $poolUnit) -}}
{{- if and (gt $poolBytes 0.0) (lt $poolBytes 10485760.0) -}}
{{- fail (printf "neo4j.env.NEO4J_dbms_memory_transaction_total_max %q is below 10 MiB: Neo4j takes 0 (no limit) or at least 10 MiB for its global transaction pool" $pool) -}}
{{- end -}}
{{- end -}}
{{- range $key := list "NEO4J_db_memory_transaction_max" "NEO4J_dbms_memory_transaction_total_max" -}}
{{- if and (hasKey $env $key) (ne (toString (get $env $key)) "") (not (regexMatch (include "pipeshub-ai.neo4jSizePattern" .) (toString (get $env $key)))) -}}
{{- fail (printf "neo4j.env.%s %q is not a size Neo4j accepts (digits and k, m, g or t, optionally with iB or B: 2g, 1536m, 2GiB)" $key (toString (get $env $key))) -}}
{{- end -}}
{{- end -}}
{{- if and (hasKey $env "JAVA_OPTS") (ne (toString (get $env "JAVA_OPTS")) "") -}}
{{- fail "neo4j.env.JAVA_OPTS replaces every JVM option Neo4j builds, the heap derived from the limit included: put JVM flags in neo4j.env.NEO4J_server_jvm_additional" -}}
{{- end -}}
{{- range $key := list "NEO4J_server_jvm_additional" -}}
{{- range $tok := regexSplit "\\s+" (toString (get $env $key | default "")) -1 -}}
{{- if regexMatch "^(server\\.jvm\\.additional=)?(-X(mx|ms)|-XX:(MaxHeapSize|InitialHeapSize|MaxRAM))" $tok -}}
{{- fail (printf "neo4j.env.%s sets %q: Neo4j appends its own -Xmx and -Xms last, so this would be ignored. Size the heap with neo4j.env.NEO4J_server_memory_heap_max__size and ..._heap_initial__size" $key $tok) -}}
{{- end -}}
{{- $opt := trimPrefix "server.jvm.additional=" $tok -}}
{{- if and (hasPrefix "-XX:MaxDirectMemorySize=" $opt) (not (regexMatch "^[0-9]{1,12}[kKmMgG]?$" (trimPrefix "-XX:MaxDirectMemorySize=" $opt))) -}}
{{- fail (printf "neo4j.env.%s: %q is not a size the JVM reads (whole numbers with k, m or g: 256m; no decimals, no iB)" $key $tok) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $name := list "heap_initial__size" "heap_max__size" "pagecache_size" -}}
{{- range $prefix := list "NEO4J_dbms_memory_" "NEO4J_server_memory_" -}}
{{- $key := print $prefix $name -}}
{{- if and (hasKey $env $key) (ne (toString (get $env $key)) "") (not (regexMatch (include "pipeshub-ai.neo4jSizePattern" .) (toString (get $env $key)))) -}}
{{- fail (printf "neo4j.env.%s %q is not a size Neo4j accepts (digits and k, m, g or t, optionally with iB or B: 2g, 1536m, 2GiB)" $key (toString (get $env $key))) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The size limit of the code graph's scratch volume, or "" when none is asked for. `codeGraph.scratch.size` (a Kubernetes
quantity) wins; else blocks x 3,250 bytes rounded up to Gi. Anything that is not a quantity or a whole number of blocks fails
the render with a message that says which value.
*/}}
{{- define "pipeshub-ai.codeGraphScratchSize" -}}
{{- $scratch := (.Values.codeGraph).scratch | default dict -}}
{{- $size := toString ($scratch.size | default "") -}}
{{- if $size -}}
{{- if not (regexMatch "^[0-9]+(\\.[0-9]+)?(Ki|Mi|Gi|Ti|Pi|Ei|k|M|G|T|P|E)?$" $size) -}}
{{- fail (printf "codeGraph.scratch.size %q is not a Kubernetes quantity (for example 20Gi, 500Mi, 1Ti, 10G; Kubernetes spells kilo with a lowercase k)" $size) -}}
{{- end -}}
{{- $size -}}
{{- else -}}
{{- $raw := $scratch.maxBlocks | default 0 -}}
{{- if not (or (kindIs "string" $raw) (kindIs "float64" $raw) (kindIs "int" $raw) (kindIs "int64" $raw)) -}}
{{- fail (printf "codeGraph.scratch.maxBlocks %v must be a whole number of blocks, not a %s" $raw (kindOf $raw)) -}}
{{- end -}}
{{- if kindIs "string" $raw -}}
{{- /* a value given with --set arrives as a json.Number on Helm 3.18: a string by kind, not by type, so it is made one first */ -}}
{{- $text := toString $raw -}}
{{- if not (regexMatch "^[0-9]+$" $text) -}}
{{- fail (printf "codeGraph.scratch.maxBlocks %q must be a whole number of blocks" $text) -}}
{{- end -}}
{{- /* decimal, whatever the leading zeros: int64 reads 0800000 as an invalid octal number and gives 0 */ -}}
{{- $raw = int64 (regexReplaceAll "^0+(.)" $text "${1}") -}}
{{- end -}}
{{- if or (lt (float64 $raw) (float64 0)) (ne (float64 $raw) (floor (float64 $raw))) -}}
{{- fail (printf "codeGraph.scratch.maxBlocks %v must be a whole number of blocks" $raw) -}}
{{- end -}}
{{- if gt (int64 $raw) 0 -}}
{{- printf "%dGi" (div (add (mul (int64 $raw) 3250) 1073741823) 1073741824) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The spec fields of a PodDisruptionBudget, or a refusal when the budget would allow no voluntary disruption
(a drain, node upgrade or consolidation could then never move the pod) or is not an integer or N%.
Arguments (a dict): pdb (the values map), floor (the lowest replica count the budget will see), path (the values
path of the map, for messages), floorText (where the floor comes from), advice (how to fix a budget that blocks
every drain), hint (extra text for a minAvailable refusal, may be empty), maxOnly (true when the pods take no
minAvailable, so setting one is refused).
The rounding is the disruption controller's: a percentage rounds up, so only 0% blocks maxUnavailable, and a
minAvailable percentage blocks once it rounds up to the floor.
*/}}
{{- define "pipeshub-ai.pdbSpec" -}}
{{- $floor := int64 (default 0 .floor) -}}
{{- if lt $floor 1 -}}{{- $floor = 1 -}}{{- end -}}
{{- if and .maxOnly (not (kindIs "invalid" .pdb.minAvailable)) -}}
{{- fail (printf "%s.minAvailable is not supported here: only %s.maxUnavailable sets this budget. Remove minAvailable (set it to null) and use maxUnavailable." .path .path) -}}
{{- end -}}
{{- $key := "maxUnavailable" -}}
{{- $v := .pdb.maxUnavailable -}}
{{- if not (kindIs "invalid" .pdb.minAvailable) -}}
{{- $key = "minAvailable" -}}
{{- $v = .pdb.minAvailable -}}
{{- else if kindIs "invalid" $v -}}
{{- $v = 1 -}}
{{- end -}}
{{- if typeIs "json.Number" $v -}}
{{- /* Helm 3.18 and later load YAML numbers as json.Number, whose kind is string: read it as the number it is. */ -}}
{{- $v = float64 (toString $v) -}}
{{- end -}}
{{- $n := int64 -1 -}}
{{- $pct := false -}}
{{- if or (kindIs "int" $v) (kindIs "int64" $v) (kindIs "float64" $v) -}}
{{- if and (eq (float64 $v) (floor $v)) (le (float64 $v) 2147483647.0) -}}{{- $n = int64 $v -}}{{- end -}}
{{- else if and (kindIs "string" $v) (regexMatch "^[0-9]{1,3}%$" $v) -}}
{{- $n = atoi (trimSuffix "%" $v) | int64 -}}
{{- $pct = true -}}
{{- if gt $n 100 -}}{{- $n = int64 -1 -}}{{- end -}}
{{- end -}}
{{- if lt $n 0 -}}
{{- fail (printf "%s.%s is %s, which is not an integer or N%% (0 <= N <= 100); an integer must be at most 2147483647" .path $key (toJson $v)) -}}
{{- end -}}
{{- $blocks := false -}}
{{- if ne $key "minAvailable" -}}
{{- $blocks = eq $n 0 -}}
{{- else if $pct -}}
{{- $blocks = ge (div (add (mul $n $floor) 99) 100) $floor -}}
{{- else -}}
{{- $blocks = ge $n $floor -}}
{{- end -}}
{{- if $blocks -}}
{{- fail (printf "%s.%s=%s would allow no voluntary disruption with %d replica(s) (%s), so a node drain or upgrade could never move the pod. %s%s" .path $key (toJson $v) $floor .floorText .advice (ternary (printf " %s" (default "" .hint)) "" (and (eq $key "minAvailable") (ne (default "" .hint) "")))) -}}
{{- end -}}
{{ $key }}: {{ if $pct }}{{ $v | quote }}{{ else }}{{ $n }}{{ end }}
{{- end }}

{{/*
An init container that waits for a quorum of "host:port" targets. It succeeds once a majority of the targets
(n/2 + 1) resolve and accept a TCP connection. A name that does not resolve yet (a StatefulSet pod's DNS name exists
only once its pod has been created, the fresh-install failure) counts as down, so on a fresh install the wait holds,
while one pod that is down or not yet rescheduled for an upgrade or a drain does not hold a restarting broker back:
the ZooKeeper client skips a host it cannot resolve and connects to the next. Each name lookup and each connection
attempt is cut off after a few seconds, so a resolver or a connect that never answers cannot outlast the deadline. After .timeoutSeconds it fails and the pod restarts, which keeps a dependency that never comes up visible.
Uses bash's /dev/tcp in .image, so no extra image has to be pulled or carried into an air-gapped cluster.
Takes: name, image (rendered), pullPolicy, targets (list of "host:port"), timeoutSeconds, resources, securityContext.
*/}}
{{- define "pipeshub-ai.waitForTcpInitContainer" -}}
- name: {{ .name }}
  image: {{ .image | quote }}
  imagePullPolicy: {{ .pullPolicy }}
  command:
    - bash
    - -ec
    - |
      targets=({{ range .targets }}{{ . | quote }} {{ end }})
      need=$(( ${#targets[@]} / 2 + 1 ))
      deadline=$((SECONDS + {{ int .timeoutSeconds }}))
      # One bounded attempt: the command runs in the background and a watchdog ends it.
      bounded() {
        local limit=$(( deadline - SECONDS )); [ "$limit" -gt 3 ] && limit=3; [ "$limit" -lt 1 ] && limit=1
        "$@" >/dev/null 2>&1 &
        local pid=$!
        ( sleep "$limit"; kill "$pid" 2>/dev/null ) 2>/dev/null &
        local dog=$!
        local rc=0; wait "$pid" 2>/dev/null || rc=$?
        kill "$dog" 2>/dev/null || true
        return "$rc"
      }
      connect() { exec 3<>"/dev/tcp/$1/$2"; }
      while :; do
        unresolved=0; up=0
        for target in "${targets[@]}"; do
          host="${target%:*}"; port="${target##*:}"
          if ! bounded getent hosts "$host"; then unresolved=$((unresolved + 1)); continue; fi
          if bounded connect "$host" "$port"; then up=$((up + 1)); fi
          if [ "$up" -ge "$need" ] || [ "$SECONDS" -ge "$deadline" ]; then break; fi
        done
        if [ "$up" -ge "$need" ]; then
          echo "${up} of ${#targets[@]} targets are accepting connections"; break
        fi
        if [ "$SECONDS" -ge "$deadline" ]; then
          echo "timed out: ${unresolved} name(s) unresolved, ${up} of ${#targets[@]} accepting (need ${need})" >&2; exit 1
        fi
        echo "waiting: ${unresolved} name(s) unresolved, ${up} of ${#targets[@]} accepting (need ${need})"; sleep 2
      done
  resources:
    {{- toYaml .resources | nindent 4 }}
  securityContext:
    {{- toYaml .securityContext | nindent 4 }}
{{- end }}

{{/* The ZooKeeper "host:port" list, one per replica, as the brokers connect to it. */}}
{{- define "pipeshub-ai.zookeeperTargets" -}}
{{- range $i := until (int .Values.zookeeper.replicaCount) }}
- {{ include "pipeshub-ai.fullname" $ }}-zookeeper-{{ $i }}.{{ include "pipeshub-ai.fullname" $ }}-zookeeper-headless.{{ $.Release.Namespace }}.svc.cluster.local:2181
{{- end }}
{{- end }}

{{/*
The JVM heap of a Kafka or ZooKeeper container, KAFKA_HEAP_OPTS. The Confluent images default to a fixed heap
(-Xmx1G for the broker, -Xmx512M for ZooKeeper) that equals the chart's memory limit, leaving nothing for metaspace,
thread stacks, direct buffers or the page cache, so the working set sits at the limit and an OOM kill is one burst
away. .opts (kafka.heapOpts / zookeeper.heapOpts) set to anything is used as given; empty, the heap is half the memory
limit, as -Xmx and -Xms alike. The limit is read with pipeshub-ai.quantity (the grammar Kubernetes uses), and one under
256Mi, whose half would be under the 128 MiB a broker or ZooKeeper needs, is refused instead of rendering a heap that
does not fit. Takes: opts, limit (a Kubernetes memory quantity), what (for the error).
*/}}
{{- define "pipeshub-ai.jvmHeapEnv" -}}
{{- if .opts }}
- name: KAFKA_HEAP_OPTS
  value: {{ .opts | quote }}
{{- else if .limit }}
{{- $given := toString .limit | trim }}
{{- /* A YAML number such as 1073741824 reaches a template as 1.073741824e+09. */ -}}
{{- if regexMatch "^[0-9.]+[eE]\\+?[0-9]+$" $given }}{{ $given = printf "%.0f" (float64 $given) }}{{ end }}
{{- $bytes := include "pipeshub-ai.quantity" $given }}
{{- if not (regexMatch "^[0-9]+(\\.[0-9]+)?([eE]\\+?[0-9]+)?$" $bytes) }}
{{- fail (printf "%s.resources.limits.memory %q is not a memory quantity the chart can read (for example 1Gi, 512Mi, 1.5Gi, 1G or 1073741824); set %s.heapOpts to size the heap yourself" .what (toString .limit) .what) }}
{{- end }}
{{- $mib := int64 (floor (divf (float64 $bytes) 1048576.0)) }}
{{- if lt $mib 256 }}
{{- fail (printf "%s.resources.limits.memory %s is too small: the heap is half of it and needs at least 128 MiB, so the limit must be at least 256Mi; raise it or set %s.heapOpts" .what (toString .limit) .what) }}
{{- end }}
- name: KAFKA_HEAP_OPTS
  value: "-Xmx{{ div $mib 2 }}m -Xms{{ div $mib 2 }}m"
{{- end }}
{{- end -}}

{{/*
The app's own drain on stop, in seconds: max(40, shutdownTaskTimeout + 20) + 20, the stop sequence of process_monitor.sh.
shutdownTaskTimeout is read as the monitor reads SHUTDOWN_TASK_TIMEOUT (a float: sign, decimal point, exponent, "_" between
digits, surrounding ASCII blanks, cut to whole seconds); anything else, or a negative value, is its 20 s default.
*/}}
{{- define "pipeshub-ai.appDrainSeconds" -}}
{{- $t := trimAll " \t\n\r\f\v" (toString .Values.config.shutdownTaskTimeout) -}}
{{- $d := "[0-9](_?[0-9])*" -}}
{{- $s := 20 -}}
{{- if regexMatch (printf "^[+-]?(%s([.](%s)?)?|[.]%s)([eE][+-]?%s)?$" $d $d $d $d) $t -}}
{{- $f := float64 (replace "_" "" $t) -}}
{{- if and (ge $f 0.0) (le $f 1e9) -}}{{- $s = int $f -}}{{- else if gt $f 1e9 -}}{{- $s = 1000000000 -}}{{- end -}}
{{- end -}}
{{- add (max 40 (add $s 20)) 20 -}}
{{- end -}}

{{/*
The app's preStop sleep: preStopSleepSeconds, cut to what the grace period leaves after the app's own drain
(pipeshub-ai.appDrainSeconds). A values file that keeps an explicit terminationGracePeriodSeconds from an earlier release
therefore still renders, with the sleep shortened (0 when nothing is left), so the drain is never cut short by the sleep.
NOTES says when it was shortened.
*/}}
{{- define "pipeshub-ai.preStopSleep" -}}
{{- $drain := include "pipeshub-ai.appDrainSeconds" . | int -}}
{{- $room := sub (int .Values.terminationGracePeriodSeconds) $drain -}}
{{- max 0 (min (int .Values.preStopSleepSeconds) $room) -}}
{{- end -}}

{{/*
The paid-call endpoint of the application pods: the Service the parsing pods call, and its port. The endpoint runs in the
application pods of this release only (they alone carry the pod label pipeshub.ai/paid-calls), so a pod of an older
release, rolling beside them, never receives a call.
*/}}
{{- define "pipeshub-ai.paidCallsName" -}}
{{- printf "%s-paid-calls" (include "pipeshub-ai.fullname" . | trunc 52 | trimSuffix "-") -}}
{{- end }}

{{- define "pipeshub-ai.paidCallsPort" -}}8094{{- end }}
{{- define "pipeshub-ai.paidCallsTlsSecret" -}}{{ ((.Values.parsing).paidCalls).tlsSecretName | default "" }}{{- end }}
{{- define "pipeshub-ai.paidCallsScheme" -}}{{ if include "pipeshub-ai.paidCallsTlsSecret" . }}https{{ else }}http{{ end }}{{- end }}
{{- define "pipeshub-ai.paidCallsTlsMount" -}}
{{- if include "pipeshub-ai.paidCallsTlsSecret" . }}
- name: paid-calls-tls
  mountPath: /etc/paid-calls-tls
  readOnly: true
{{- end }}
{{- end }}
{{/*
The hop's TLS files, each side only its own: role "server" (the application pods) gets the certificate and its key, role
"client" (the parsing pods) only the authority it checks the certificate against, never the key.
Call with (dict "root" . "role" "server"|"client").
*/}}
{{- define "pipeshub-ai.paidCallsTlsVolume" -}}
{{- $files := get (dict "server" (list "tls.crt" "tls.key") "client" (list "ca.crt")) .role -}}
{{- if not $files }}{{- fail (printf "pipeshub-ai.paidCallsTlsVolume: role %q is not one of: server, client" .role) }}{{- end }}
{{- if include "pipeshub-ai.paidCallsTlsSecret" .root }}
- name: paid-calls-tls
  secret:
    secretName: {{ include "pipeshub-ai.paidCallsTlsSecret" .root | quote }}
    items:
      {{- range $files }}
      - key: {{ . }}
        path: {{ . }}
      {{- end }}
    defaultMode: 0440
{{- end }}
{{- end }}

{{/* parsing.podMode, validated: only the two values the parsing service accepts. */}}
{{- define "pipeshub-ai.podMode" -}}
{{- $mode := .Values.parsing.podMode | default "remoteLegacy" | toString -}}
{{- if not (has $mode (list "remoteLegacy" "remotePaidCore")) -}}
{{- fail (printf "parsing.podMode=%q is not one of: remoteLegacy, remotePaidCore" $mode) -}}
{{- end -}}
{{- $mode -}}
{{- end }}
