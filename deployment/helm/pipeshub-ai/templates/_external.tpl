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

{{/*
TLS to an external Qdrant and Neo4j is on unless tls.enabled says false: an unset block (--reuse-values) is on, so that
a password or API key is never sent in the clear by omission. A neo4j+s:// URI brings its own TLS.
*/}}
{{- define "pipeshub-ai.external.qdrantTls" -}}
{{- if ne (toString (dig "tls" "enabled" true (.Values.qdrant.external | default dict))) "false" }}true{{ end -}}
{{- end -}}
{{- define "pipeshub-ai.external.neo4jTls" -}}
{{- $n := .Values.neo4j.external | default dict -}}
{{- if and (ne (toString (dig "tls" "enabled" true $n)) "false") (not (regexMatch "^(neo4j|bolt)\\+s" (toString $n.uri))) }}true{{ end -}}
{{- end -}}

{{- define "pipeshub-ai.external.redisSecret" -}}
{{- if and ((.Values.redis).external).enabled .Values.redis.external.existingSecret }}{{ .Values.redis.external.existingSecret }}{{ end -}}
{{- end -}}

{{/* The release's live objects, as JSON ("{}" when there is none, always under `helm template`). Defines so a test can answer. */}}
{{- define "pipeshub-ai.live.mongodbClaim" -}}
{{- lookup "v1" "PersistentVolumeClaim" .root.Release.Namespace .name | toJson -}}
{{- end -}}

{{/*
The claims that can hold a standalone MongoDB's data, as {"names": [...]}: what the release's running MongoDB
Deployment mounts, and what the current values would name it. The first survives an override left out of an upgrade,
the second a workload that is gone.
*/}}
{{- define "pipeshub-ai.standaloneMongoClaims" -}}
{{- $names := list -}}
{{- /* A first install runs nothing yet, and needs no right to list workloads. */ -}}
{{- $running := list -}}
{{- if .Release.IsUpgrade -}}{{- $running = (include "pipeshub-ai.live.objects" (dict "root" . "kind" "Deployment") | fromJson).items -}}{{- end -}}
{{- /* Only a standalone Deployment's data volume: replica set members are StatefulSets, and either may mount more. */ -}}
{{- /* The subchart's own value, which the chart does not set. */ -}}
{{- $data := list "datadir" (dig "name" "datadir" (.Values.mongodb.persistence | default dict)) -}}
{{- $paths := list "/bitnami/mongodb" (dig "mountPath" "/bitnami/mongodb" (.Values.mongodb.persistence | default dict)) -}}
{{- range $running -}}
  {{- $labels := .metadata.labels | default dict -}}
  {{- if and (eq (index $labels "app.kubernetes.io/instance" | default "") $.Release.Name) (eq (index $labels "app.kubernetes.io/component" | default "") "mongodb") -}}
    {{- /* What the running container mounts as its data says so whatever these values name the volume. */ -}}
    {{- $mounted := list -}}
    {{- range dig "template" "spec" "containers" list .spec -}}
      {{- if eq .name "mongodb" -}}
        {{- range .volumeMounts | default list -}}{{- if has .mountPath $paths -}}{{- $mounted = append $mounted .name -}}{{- end -}}{{- end -}}
      {{- end -}}
    {{- end -}}
    {{- range dig "template" "spec" "volumes" list .spec -}}
      {{- if and .persistentVolumeClaim (or (has .name $data) (has .name $mounted)) -}}{{- $names = append $names .persistentVolumeClaim.claimName -}}{{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- dict "names" (uniq (append $names (include "pipeshub-ai.mongodbName" .))) | toJson -}}
{{- end -}}

{{/* The name the MongoDB subchart gives its objects, the standalone claim included (its common.names.fullname). */}}
{{- define "pipeshub-ai.mongodbName" -}}
{{- $bundled := .Values.mongodb -}}
{{- if $bundled.fullnameOverride -}}
{{- $bundled.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default "mongodb" $bundled.nameOverride -}}
{{- $release := regexReplaceAll "(-?[^a-z\\d\\-])+-?" (lower .Release.Name) "-" -}}
{{- if contains $name $release -}}
{{- $release | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" $release $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "pipeshub-ai.live.configMap" -}}
{{- lookup "v1" "ConfigMap" .root.Release.Namespace .name | toJson -}}
{{- end -}}

{{/* The extraEnvFrom sources that could give the app .name, as {"sources": [...]}: a prefix must leave a key to ask for. */}}
{{- define "pipeshub-ai.brokerRedisSources" -}}
{{- $sources := list -}}
{{- $name := .name -}}
{{- range .root.Values.extraEnvFrom -}}
  {{- $prefix := .prefix | default "" -}}
  {{- if and (hasPrefix $prefix $name) (ne $prefix $name) -}}
    {{- $key := trimPrefix $prefix $name -}}
    {{- with .configMapRef -}}{{- $sources = append $sources (dict "kind" "ConfigMap" "from" "configMapKeyRef" "name" .name "key" $key) -}}{{- end -}}
    {{- with .secretRef -}}{{- $sources = append $sources (dict "kind" "Secret" "from" "secretKeyRef" "name" .name "key" $key) -}}{{- end -}}
  {{- end -}}
{{- end -}}
{{- dict "sources" $sources | toJson -}}
{{- end -}}

{{/*
Where the app keeps its configuration in Redis, for the sandbox broker: REDIS_DB and REDIS_KV_PREFIX as the app gets
them from extraEnv or extraEnvFrom. Single keys only: the broker must not receive whatever else those sources hold.
One source that can carry a name is referenced (optional: without the key the store-defaults value stays). With
several, none is chosen: the render is refused only if the cluster shows that one holds the name.
*/}}
{{- define "pipeshub-ai.brokerRedisLocation" -}}
{{- $root := . -}}
{{- $extraEnv := (include "pipeshub-ai.external.renderedExtraEnv" . | fromJson).entries -}}
{{- range $name := list "REDIS_DB" "REDIS_KV_PREFIX" -}}
  {{- $entry := dict -}}
  {{- range $extraEnv -}}
    {{- if eq (toString .name) $name -}}{{- $entry = . -}}{{- end -}}
  {{- end -}}
  {{- /* Kubernetes expands $(OTHER) from the app's own list, which the broker does not have; $$( is a literal. */ -}}
  {{- if regexMatch "(^|[^$])([$][$])*[$][(]" (toString ($entry.value | default "")) -}}
    {{- fail (printf "extraEnv sets %s with a $(...) reference, which the sandbox broker cannot resolve: write the value out." $name) -}}
  {{- end -}}
  {{- /* The broker is another pod, with other containers: these read something else there. */ -}}
  {{- $from := $entry.valueFrom | default dict -}}
  {{- if or (hasKey $from "fieldRef") (hasKey $from "resourceFieldRef") -}}
    {{- fail (printf "extraEnv sets %s from a fieldRef or resourceFieldRef, which the sandbox broker would read from its own pod: write the value out, or use a configMapKeyRef or secretKeyRef." $name) -}}
  {{- end -}}
  {{- if not $entry -}}
    {{- $sources := (include "pipeshub-ai.brokerRedisSources" (dict "root" $root "name" $name) | fromJson).sources -}}
    {{- if eq (len $sources) 1 -}}
      {{- $chosen := first $sources -}}
      {{- $entry = dict "name" $name "valueFrom" (dict $chosen.from (dict "name" $chosen.name "key" $chosen.key "optional" true)) -}}
    {{- else -}}
      {{- /* With several, none is chosen. Refused only where the cluster shows that one holds the key. */ -}}
      {{- $readable := include "pipeshub-ai.live.rootCA" $root | fromJson -}}
      {{- range (ternary $sources list (not (empty $readable))) -}}
        {{- $live := ternary "pipeshub-ai.live.secret" "pipeshub-ai.live.configMap" (eq .kind "Secret") -}}
        {{- $data := (include $live (dict "root" $root "name" .name) | fromJson).data | default dict -}}
        {{- if hasKey $data .key -}}
          {{- fail (printf "%s %s in extraEnvFrom holds %s, and with several sources the sandbox broker must be told the value: set %s in extraEnv." .kind .name $name $name) -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
  {{- with $entry }}
{{ toYaml (list .) }}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Refuses an app image that lacks what a setting needs: image.capabilities must list .cap, and a release tag up to 1.3.0
is refused whatever it lists, since no such release has it.
Usage: (dict "root" . "cap" "external-store-tls" "setting" "qdrant.external.tls.enabled")
*/}}
{{/* The release the image tag names, "" for one that names none. */}}
{{- define "pipeshub-ai.external.release" -}}
{{- regexFind "^v?[0-9]+\\.[0-9]+\\.[0-9]+" (.Values.image.tag | default .Chart.AppVersion | toString) | trimPrefix "v" -}}
{{- end -}}

{{/*
The app Deployment this release runs, under whatever name: an upgrade that also renames the release must not hide it.
*/}}
{{- define "pipeshub-ai.external.liveApp" -}}
{{- $app := include "pipeshub-ai.live.appDeployment" . | fromJson -}}
{{- if and (not $app) .Release.IsUpgrade -}}
  {{- range (include "pipeshub-ai.live.objects" (dict "root" . "kind" "Deployment") | fromJson).items -}}
    {{- $labels := .metadata.labels | default dict -}}
    {{- if and (eq (index $labels "app.kubernetes.io/instance" | default "") $.Release.Name) (eq (index $labels "app.kubernetes.io/component" | default "") "main") -}}
      {{- $app = . -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- toJson $app -}}
{{- end -}}

{{/* The environment of the live app, the last entry of each name, as Kubernetes takes it. */}}
{{- define "pipeshub-ai.external.liveAppEnv" -}}
{{- $env := dict -}}
{{- range dig "spec" "template" "spec" "containers" list (include "pipeshub-ai.external.liveApp" . | fromJson) -}}
  {{- range .env | default list -}}{{- $_ := set $env (toString .name) . -}}{{- end -}}
{{- end -}}
{{- toJson $env -}}
{{- end -}}

{{- define "pipeshub-ai.external.needsImage" -}}
{{- $release := include "pipeshub-ai.external.release" .root -}}
{{- if or (and $release (semverCompare "<= 1.3.0" $release)) (ne (include "pipeshub-ai.imageCan" (dict "root" .root "cap" .cap)) "true") -}}
{{- fail (printf "%s needs an application image newer than release 1.3.0 whose ai.pipeshub.capabilities label lists %s: set image.tag to such a build and add %s to image.capabilities (chart README, \"External stores\").%s" .setting .cap .cap (.off | default "")) -}}
{{- end -}}
{{- end -}}

{{- define "pipeshub-ai.live.objects" -}}
{{- toJson (dict "items" ((lookup "apps/v1" .kind .root.Release.Namespace "").items | default list)) -}}
{{- end -}}

{{/* The release namespace's volume claims, as {"items": [...]}. */}}
{{- define "pipeshub-ai.live.claims" -}}
{{- toJson (dict "items" ((lookup "v1" "PersistentVolumeClaim" .Release.Namespace "").items | default list)) -}}
{{- end -}}

{{/* The release namespace's StatefulSets and Deployments, as {"items": [...]}. */}}
{{- define "pipeshub-ai.live.workloads" -}}
{{- $sets := (include "pipeshub-ai.live.objects" (dict "root" . "kind" "StatefulSet") | fromJson).items -}}
{{- $deployments := (include "pipeshub-ai.live.objects" (dict "root" . "kind" "Deployment") | fromJson).items -}}
{{- toJson (dict "items" (concat $sets $deployments)) -}}
{{- end -}}

{{/*
Non-empty when the cluster can be read: "{}" under `helm template` and a client-side dry run. Every namespace holds
this ConfigMap; a namespace that does not exist yet has no Secrets to check either.
*/}}
{{- define "pipeshub-ai.live.rootCA" -}}
{{- lookup "v1" "ConfigMap" .Release.Namespace "kube-root-ca.crt" | toJson -}}
{{- end -}}

{{/* The stores this render takes from outside the chart, recorded on the app Deployment for the next upgrade. */}}
{{- define "pipeshub-ai.external.recorded" -}}
{{- $stores := list -}}
{{- range $store := list "mongodb" "redis" "neo4j" "qdrant" -}}
  {{- if ((index $.Values $store).external | default dict).enabled -}}{{- $stores = append $stores $store -}}{{- end -}}
{{- end -}}
{{- if include "pipeshub-ai.external.kafka" . -}}{{- $stores = append $stores "kafka" -}}{{- end -}}
{{- join "," $stores -}}
{{- end -}}

{{/*
A data-moved confirmation is for one switch in one direction. --reuse-values and a shared values file keep it, so one
that does not match the direction is refused, and going back to the chart's own store needs its own.
*/}}
{{- define "pipeshub-ai.external.confirmationCheck" -}}
{{- $recorded := list -}}
{{- if .Release.IsUpgrade -}}
  {{- $app := include "pipeshub-ai.external.liveApp" . | fromJson -}}
  {{- $recorded = splitList "," (dig "metadata" "annotations" "pipeshub.ai/external-stores" "" $app) -}}
{{- end -}}
{{- /* The app keeps the broker list it first stored, so it would go on using the Kafka it left. */ -}}
{{- if and (has "kafka" $recorded) (not (include "pipeshub-ai.external.kafka" .)) -}}
  {{- fail "This release uses an external Kafka, and these values turn kafka.external off: events still queued there would be left behind. That move is not supported: keep kafka.external, or install anew on empty stores. Nothing was changed." -}}
{{- end -}}
{{- range $store := list "mongodb" "redis" "neo4j" "qdrant" -}}
  {{- $external := (index $.Values $store).external | default dict -}}
  {{- if $external.enabled -}}
    {{- if $external.dataMovedBack -}}
      {{- fail (printf "%s.external.dataMovedBack=true is set while %s.external.enabled is: it confirms going back to the chart's own store only. Add --set %s.external.dataMovedBack=false. Nothing was changed." $store $store $store) -}}
    {{- end -}}
  {{- else -}}
    {{- if $external.dataMoved -}}
      {{- fail (printf "%s.external.dataMoved=true is set while %s.external.enabled is not: it confirms one move out. Add --set %s.external.dataMoved=false (to go back to the chart's own store, also %s.external.dataMovedBack=true). Nothing was changed." $store $store $store $store) -}}
    {{- end -}}
    {{- if and (has $store $recorded) (not $external.dataMovedBack) -}}
      {{- fail (printf "This release uses an external store for %s, and these values turn %s.external off: the app would start on the chart's own store, empty or holding the data from before the move, and what was written since is not copied back. Copy it first, then add --set %s.external.dataMovedBack=true. To return to the revision before the move, run helm rollback %s. Nothing was changed." $store $store $store $.Release.Name) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
The live workloads of one bundled store, as {"items": [...]}: this release's, by the component the chart labels them
with, or by the subchart that made them (helm.sh/chart), whatever nameOverride or fullnameOverride named them.
.components lists the former, .subchart is "" for a store the chart templates itself.
*/}}
{{- define "pipeshub-ai.external.storeWorkloads" -}}
{{- $found := list -}}
{{- $live := (include "pipeshub-ai.live.workloads" .root | fromJson).items | default list -}}
{{- /* Redis alone can be a DaemonSet (redis.master.kind). Listed only for an external Redis: no other upgrade needs it. */ -}}
{{- if and (eq .subchart "redis") ((.root.Values.redis).external).enabled -}}
  {{- $live = concat $live ((include "pipeshub-ai.live.objects" (dict "root" .root "kind" "DaemonSet") | fromJson).items | default list) -}}
{{- end -}}
{{- range $live -}}
  {{- $labels := .metadata.labels | default dict -}}
  {{- $fromSubchart := and $.subchart (regexMatch (printf "^%s-[0-9]" $.subchart) (index $labels "helm.sh/chart" | default "")) -}}
  {{- if and (eq (index $labels "app.kubernetes.io/instance" | default "") $.root.Release.Name) (or (has (index $labels "app.kubernetes.io/component" | default "") $.components) $fromSubchart) -}}
    {{- $found = append $found . -}}
  {{- end -}}
{{- end -}}
{{- dict "items" $found | toJson -}}
{{- end -}}

{{/*
Refuses, on an upgrade that turns a bundled store off, a StatefulSet of it that deletes its claims with itself, and a
claim that it or one of its pods still owns. Kubernetes drops that owner after the policy is set to Retain only for a
pod that is running and ready, in its own time: not at zero replicas. Takes what storeWorkloads takes and .name.
*/}}
{{- define "pipeshub-ai.external.retentionCheck" -}}
{{- $root := .root -}}
{{- range (include "pipeshub-ai.external.storeWorkloads" . | fromJson).items -}}
  {{- if eq (dig "persistentVolumeClaimRetentionPolicy" "whenDeleted" "" .spec) "Delete" -}}
    {{- fail (printf "Turning the bundled %s off deletes StatefulSet %s, which deletes its volume claims and their data. Nothing was changed. First run: kubectl -n %s patch statefulset %s -p '{\"spec\":{\"persistentVolumeClaimRetentionPolicy\":{\"whenDeleted\":\"Retain\",\"whenScaled\":\"Retain\"}}}'" $.name .metadata.name $root.Release.Namespace .metadata.name) -}}
  {{- end -}}
  {{- if eq (.kind | default "") "StatefulSet" -}}
    {{- $set := .metadata.name -}}
    {{- $owned := list -}}
    {{- range (include "pipeshub-ai.live.claims" $root | fromJson).items -}}
      {{- $claim := .metadata.name -}}
      {{- range .metadata.ownerReferences | default list -}}
        {{- if or (and (eq .kind "StatefulSet") (eq .name $set)) (and (eq .kind "Pod") (regexMatch (printf "^%s-[0-9]+$" $set) .name)) -}}
          {{- $owned = append $owned $claim -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
    {{- if $owned -}}
      {{- $commands := list -}}
      {{- range uniq $owned -}}
        {{- $commands = append $commands (printf "kubectl -n %s patch pvc %s --type=merge -p '{\"metadata\":{\"ownerReferences\":null}}'" $root.Release.Namespace .) -}}
      {{- end -}}
      {{- fail (printf "Turning the bundled %s off deletes StatefulSet %s, which still owns volume claims: they would be deleted with it. Nothing was changed. Remove the owner first: %s" $.name $set (join " ; " $commands)) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Refuses, on an upgrade, a claim of a bundled store that is off and is not annotated to stay: Helm deletes what the
release rendered and no longer does. Whether the running revision rendered it cannot be told here. The claims are read from the cluster, so one is found whatever mounts it
(a StatefulSet, a Deployment, a CronJob or nothing). .stores lists, for each store that is off, the label and pattern
its claims carry.
*/}}
{{- define "pipeshub-ai.external.claimCheck" -}}
{{- $root := .root -}}
{{- range (include "pipeshub-ai.live.claims" $root | fromJson).items -}}
  {{- $claim := . -}}
  {{- $annotations := .metadata.annotations | default dict -}}
  {{- if and (eq (index $annotations "meta.helm.sh/release-name" | default "") $root.Release.Name) (ne (index $annotations "helm.sh/resource-policy" | default "") "keep") -}}
    {{- range $.stores -}}
      {{- if regexMatch .pattern (index ($claim.metadata.labels | default dict) .label | default "") -}}
        {{- fail (printf "The bundled %s is off and its PVC %s is not annotated to stay, so an upgrade may delete it and its data. Keep it first: kubectl -n %s annotate pvc %s helm.sh/resource-policy=keep" .name $claim.metadata.name $root.Release.Namespace $claim.metadata.name) -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Refuses, on an upgrade, to move a store away from the one this release runs until <store>.external.dataMoved says the
data was copied: nothing here copies it. The cause is the live workload, not the values. .name is what to call the
store, .setting the values key, .components and .subchart say which of the release's workloads hold it (storeWorkloads).
*/}}
{{- define "pipeshub-ai.external.moveCheck" -}}
{{- $root := .root -}}
{{- $running := list -}}
{{- $claims := list -}}
{{- range (include "pipeshub-ai.external.storeWorkloads" . | fromJson).items -}}
    {{- $workload := .metadata.name -}}
    {{- $running = append $running (printf "%s %s" (.kind | default "workload") $workload) -}}
    {{- $replicas := max 1 (int (.spec.replicas | default 1)) -}}
    {{- range .spec.volumeClaimTemplates | default list -}}
      {{- $template := .metadata.name -}}
      {{- range $i := until (int $replicas) -}}
        {{- $claims = append $claims (printf "%s-%s-%d" $template $workload $i) -}}
      {{- end -}}
    {{- end -}}
    {{- range dig "template" "spec" "volumes" list .spec -}}
      {{- if .persistentVolumeClaim -}}{{- $claims = append $claims .persistentVolumeClaim.claimName -}}{{- end -}}
    {{- end -}}
{{- end -}}
{{- if $running -}}
{{- fail (printf "%s.external.enabled=true moves %s away from the one this release runs (%s). Its data is not copied: the app would start on whatever the external store holds. Copy the data first, then add --set %s.external.dataMoved=true. Volume claims that hold the old data and are not deleted: %s. To go back after switching, run helm rollback %s.%s Nothing was changed." .setting .name (join ", " $running) .setting (join ", " $claims | default "none, so that data is lost with the pods") $root.Release.Name (ternary " With Helm 3 that rollback fails for ArangoDB and a standalone subchart MongoDB: go back by changing the values instead (chart README)." "" (has .name (list "ArangoDB" "MongoDB")))) -}}
{{- end -}}
{{- end -}}

{{/*
Where the cluster can be read, refuses a Secret or key named for an external store that is not there: the pods could
not start, and the store they used is removed by the same upgrade. .keys lists the keys it needs.
*/}}
{{- define "pipeshub-ai.external.secretCheck" -}}
{{- $root := .root -}}
{{- $name := toString .name -}}
{{- /* Not echoed: a URI with its password is easily pasted into the wrong field. */ -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$" $name) -}}
  {{- fail (printf "The Secret name given for %s is not a Secret name: put the name of a Secret you created there, not its content." .setting) -}}
{{- end -}}
{{- range .keys -}}
  {{- if not (regexMatch "^[-._a-zA-Z0-9]+$" (toString .)) -}}
    {{- fail (printf "A key name given for %s is not a Secret key: put the name of the key there, not its value." $.setting) -}}
  {{- end -}}
{{- end -}}
{{- $createdByThisRelease := and $root.Values.secretManagement.externalSecrets.enabled (eq $name (include "pipeshub-ai.secretName" $root)) -}}
{{- if $createdByThisRelease -}}
  {{- /* Not there yet: it comes from this release's ExternalSecret, which must therefore name every key. */ -}}
  {{- $made := list -}}
  {{- range dig "spec" "data" list (include (print $root.Template.BasePath "/externalsecret.yaml") $root | fromYaml) -}}
    {{- $made = append $made (toString .secretKey) -}}
  {{- end -}}
  {{- range .keys -}}
    {{- if not (has (toString .) $made) -}}
      {{- fail (printf "Secret %s is created by this release's ExternalSecret, which has no key %s, named for %s: add its remote path to secretManagement.externalSecrets.extraRemoteRefs (or the matching remoteRefs setting)." $name . $.setting) -}}
    {{- end -}}
  {{- end -}}
  {{- /*
  The bundled store goes in this upgrade: its replacement's key must be in the Secret already, not only asked for.
  */ -}}
  {{- if and $root.Release.IsUpgrade (hasKey . "components") (include "pipeshub-ai.live.rootCA" $root | fromJson) -}}
    {{- if hasKey . "ownKeys" -}}
      {{- if (include "pipeshub-ai.external.storeWorkloads" (dict "root" $root "components" .ownComponents "subchart" .subchart) | fromJson).items -}}
        {{- range .keys -}}
          {{- if has (toString .) $.ownKeys -}}
            {{- fail (printf "%s is the key the bundled store reads, so Secret %s holding it does not show the external password arrived. Name another key for %s, add its remote path to secretManagement.externalSecrets.extraRemoteRefs, upgrade with only that path, then switch. Nothing was changed." (toString .) $name $.setting) -}}
          {{- end -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
    {{- if (include "pipeshub-ai.external.storeWorkloads" (dict "root" $root "components" .components "subchart" .subchart) | fromJson).items -}}
      {{- $data := (include "pipeshub-ai.live.secret" (dict "root" $root "name" $name) | fromJson).data | default dict -}}
      {{- range .keys -}}
        {{- if not (get $data (toString .)) -}}
          {{- fail (printf "Secret %s does not hold key %s yet, and this upgrade removes the bundled store it replaces. First upgrade with only the remote path for %s added, wait until External Secrets has written the key, then switch. Nothing was changed." $name (toString .) $.setting) -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- else if include "pipeshub-ai.live.rootCA" $root | fromJson -}}
  {{- $data := (include "pipeshub-ai.live.secret" (dict "root" $root "name" $name) | fromJson).data | default dict -}}
  {{- $missing := list -}}
  {{- range .keys -}}
    {{- if not (index $data .) -}}{{- $missing = append $missing . -}}{{- end -}}
  {{- end -}}
  {{- if $missing -}}
    {{- fail (printf "Secret %s with key(s) %s, named for %s, is not in namespace %s. Create it first; nothing was changed." $name (join ", " $missing) .setting $root.Release.Namespace) -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/* A host name alone: the chart adds the scheme and the port. Usage: (dict "name" "x.host" "value" $host) */}}
{{- define "pipeshub-ai.external.checkHost" -}}
{{- $host := toString .value -}}
{{- /* Not echoed: what precedes "@" may be a password. */ -}}
{{- if contains "@" $host -}}
{{- fail (printf "%s holds a user or password: give the host name alone and put the password in the store's existingSecret." .name) -}}
{{- end -}}
{{- $ipv6 := and .bareIPv6 (regexMatch "^[0-9a-fA-F.]*:[0-9a-fA-F.]*:[0-9a-fA-F:.]*$" $host) -}}
{{- if or (regexMatch "[/?#\\s]" $host) (and (contains ":" $host) (not $ipv6) (not (regexMatch "^\\[[0-9a-fA-F:.]+\\]$" $host))) -}}
{{- fail (printf "%s must be the host name alone, without a scheme, port, path or query." .name) -}}
{{- end -}}
{{- end -}}

{{/*
extraEnv as the app's container gets it, as {"entries": [...]}: deployment renders the list with tpl, names and values.
extraEnvFrom is not rendered that way, so it is read as written.
*/}}
{{- define "pipeshub-ai.external.renderedExtraEnv" -}}
{{- dict "entries" (fromYamlArray (tpl (toYaml (.Values.extraEnv | default list)) .)) | toJson -}}
{{- end -}}

{{/*
The extraEnv entries with a plain value, as a JSON map. Read with field access: a quoted variable name in a template
reads as the chart setting it (tests/test_compose_env_parity.py).
*/}}
{{- define "pipeshub-ai.external.extraEnvMap" -}}
{{- $map := dict -}}
{{- range (include "pipeshub-ai.external.renderedExtraEnv" . | fromJson).entries -}}
{{- if kindIs "map" . -}}{{- $_ := set $map (toString .name) (.value | default "" | toString) -}}{{- end -}}
{{- end -}}
{{- toJson $map -}}
{{- end -}}

{{/*
"true" where the app gets .name from somewhere the chart cannot read: an extraEnv entry by reference, or, with no entry
in extraEnv, an extraEnvFrom source that can carry the name.
*/}}
{{- define "pipeshub-ai.external.envUnknown" -}}
{{- $name := .name -}}
{{- $entry := dict -}}
{{- range (include "pipeshub-ai.external.renderedExtraEnv" .root | fromJson).entries -}}
  {{- if eq (toString .name) $name -}}{{- $entry = . -}}{{- end -}}
{{- end -}}
{{- if $entry -}}
  {{- if hasKey $entry "valueFrom" }}true{{ end -}}
{{- else if (include "pipeshub-ai.brokerRedisSources" (dict "root" .root "name" $name) | fromJson).sources -}}
true
{{- end -}}
{{- end -}}

{{- define "pipeshub-ai.external.validate" -}}
{{- $broker := include "pipeshub-ai.brokerType" . -}}
{{- include "pipeshub-ai.external.confirmationCheck" . -}}
{{- if include "pipeshub-ai.external.redisSecret" . -}}
  {{- if not .Values.redis.auth.enabled -}}
    {{- fail "redis.external.existingSecret needs redis.auth.enabled=true: with authentication off the password is not used." -}}
  {{- end -}}
  {{- if .Values.redis.auth.password -}}
    {{- fail "Set redis.external.existingSecret or redis.auth.password, not both." -}}
  {{- end -}}
{{- end -}}
{{- range $store := list "mongodb" "neo4j" "qdrant" "kafka" "redis" -}}
  {{- $external := (index $.Values $store).external | default dict -}}
  {{- if and $external.existingSecret (not $external.enabled) -}}
    {{- fail (printf "%s.external.existingSecret is set but %s.external.enabled is not: the chart would keep its own %s." $store $store $store) -}}
  {{- end -}}
{{- end -}}
{{- if ((.Values.redis).external).enabled -}}
  {{- with .Values.redis.external.host -}}
    {{- include "pipeshub-ai.external.checkHost" (dict "name" "redis.external.host" "value" . "bareIPv6" true) -}}
  {{- end -}}
  {{- if contains "@" (toString (.Values.redis.external.clusterEndpoints | default "")) -}}
    {{- fail "redis.external.clusterEndpoints holds a user or password: give host:port entries and put the password in redis.external.existingSecret." -}}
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
  {{- $unknown := include "pipeshub-ai.external.envUnknown" (dict "root" . "name" "VECTOR_REDIS_MODE") -}}
  {{- if and (not $unknown) (ne ($extra.VECTOR_REDIS_MODE | default $mode) "standalone") -}}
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
  {{- if contains "@" (toString .Values.neo4j.external.uri) -}}
    {{- fail "neo4j.external.uri holds a user or password, which would be stored in the Deployment: remove it, set neo4j.external.username and put the password in neo4j.external.existingSecret." -}}
  {{- end -}}
  {{- /* A query otherwise carries the routing context, which stays allowed. */ -}}
  {{- if regexMatch "(?i)[?&][^=&]*(password|passwd|pwd|secret|token|credential)[^=&]*=" (toString .Values.neo4j.external.uri) -}}
    {{- fail "neo4j.external.uri holds a credential in its query, which would be stored in the Deployment: remove it and put the password in neo4j.external.existingSecret." -}}
  {{- end -}}
  {{- if not (regexMatch "^(neo4j|bolt)(\\+s)?://" (toString .Values.neo4j.external.uri)) -}}
    {{- fail "neo4j.external.uri must start with neo4j://, neo4j+s://, bolt:// or bolt+s://." -}}
  {{- end -}}
  {{- $_ := required "neo4j.external.existingSecret is required: a Secret holding the password (key neo4j.external.passwordKey)" .Values.neo4j.external.existingSecret -}}
  {{- if include "pipeshub-ai.external.neo4jTls" . -}}
    {{- include "pipeshub-ai.external.needsImage" (dict "root" . "cap" "external-store-tls" "setting" "neo4j.external.tls (on by default)" "off" " Or use a neo4j+s:// URI (public CAs), or set neo4j.external.tls.enabled=false: the password then crosses the network unencrypted.") -}}
  {{- end -}}
{{- end -}}
{{- if include "pipeshub-ai.external.qdrant" . -}}
  {{- $_ := required "qdrant.external.host is required" .Values.qdrant.external.host -}}
  {{- include "pipeshub-ai.external.checkHost" (dict "name" "qdrant.external.host" "value" .Values.qdrant.external.host) -}}
  {{- if include "pipeshub-ai.external.qdrantTls" . -}}
    {{- include "pipeshub-ai.external.needsImage" (dict "root" . "cap" "external-store-tls" "setting" "qdrant.external.tls (on by default)" "off" " Or set qdrant.external.tls.enabled=false: the API key then crosses the network unencrypted.") -}}
  {{- end -}}
  {{- $_ := required "qdrant.external.existingSecret is required: a Secret holding the API key (key qdrant.external.apiKeyKey)" .Values.qdrant.external.existingSecret -}}
{{- end -}}
{{- if include "pipeshub-ai.external.kafka" . -}}
  {{- if ne $broker "kafka" -}}
    {{- fail "kafka.external.enabled=true requires messageBroker.type=kafka." -}}
  {{- end -}}
  {{- include "pipeshub-ai.external.needsImage" (dict "root" . "cap" "kafka-env-config" "setting" "kafka.external") -}}
  {{- /* These values are the only source of what the app connects with. */ -}}
  {{- $own := list "KAFKA_CONFIG_FROM_ENV" "KAFKA_BROKERS" "KAFKA_SSL" "KAFKA_SASL_MECHANISM" "KAFKA_USERNAME" "KAFKA_PASSWORD" -}}
  {{- range (include "pipeshub-ai.external.renderedExtraEnv" . | fromJson).entries -}}
    {{- if and (kindIs "map" .) (has (toString .name) $own) -}}
      {{- fail (printf "extraEnv sets %s with kafka.external.enabled: the chart sets it from kafka.external, the only source of the app's Kafka settings. Remove the entry and set kafka.external." .name) -}}
    {{- end -}}
  {{- end -}}
  {{- $_ := required "kafka.external.brokers is required: a comma-separated host:port list" .Values.kafka.external.brokers -}}
  {{- range splitList "," (toString .Values.kafka.external.brokers) -}}
    {{- if contains "[" . -}}
      {{- fail "kafka.external.brokers holds an IPv6 address, which the app's Node client cannot read: use a DNS name." -}}
    {{- end -}}
    {{- if not (regexMatch "^\\s*[A-Za-z0-9._-]+:[0-9]+\\s*$" .) -}}
      {{- fail "kafka.external.brokers must be a comma-separated host:port list, without a scheme, user or password." -}}
    {{- end -}}
  {{- end -}}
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
  {{- /* The chart's Kafka goes with this upgrade, and the events still queued in it. */ -}}
  {{- $bundled := false -}}
  {{- if .Release.IsUpgrade -}}
    {{- $bundled = include "pipeshub-ai.live.kafkaStatefulSet" . | fromJson -}}
    {{- range (include "pipeshub-ai.live.objects" (dict "root" . "kind" "StatefulSet") | fromJson).items -}}
      {{- $labels := .metadata.labels | default dict -}}
      {{- if and (eq (index $labels "app.kubernetes.io/instance" | default "") $.Release.Name) (eq (index $labels "app.kubernetes.io/component" | default "") "kafka") -}}
        {{- $bundled = . -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
  {{- if $bundled -}}
    {{- fail "kafka.external.enabled=true on a release that runs the chart's Kafka is not supported: queued events would be left behind. Keep the chart's Kafka, or install anew on empty stores." -}}
  {{- end -}}
  {{- /* The events still queued in Redis Streams are not moved. */ -}}
  {{- if .Release.IsUpgrade -}}
    {{- $env := include "pipeshub-ai.external.liveAppEnv" . | fromJson -}}
    {{- $broker := get $env "MESSAGE_BROKER" -}}
    {{- if and $broker (ne (toString (get $broker "value")) "kafka") -}}
      {{- $runs := ternary "a broker named by valueFrom, which cannot be read" (printf "%q" (toString (get $broker "value"))) (hasKey $broker "valueFrom") -}}
      {{- fail (printf "kafka.external.enabled=true on a release that runs on %s is not supported: queued events would be left behind. Keep the current broker, or install anew on empty stores (if this release never started, helm uninstall it first)." $runs) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- /*
Run whether the data was moved or not: what is left behind is the way back. A subchart turned off for the chart's own
store goes too; that store's workloads carry the same component label, so only the chart label names the subchart's.

These list the namespace. The rename check does so on every upgrade already, unless allowRename=true; then they run
only where a store is external, so an upgrade that moves nothing needs no list permission.
*/ -}}
{{- $listed := or (not .Values.allowRename) (include "pipeshub-ai.external.mongodb" .) (include "pipeshub-ai.external.neo4j" .) (include "pipeshub-ai.external.qdrant" .) ((.Values.redis).external).enabled -}}
{{- if and .Release.IsUpgrade $listed -}}
  {{- $off := list -}}
  {{- if not .Values.mongodb.enabled -}}
    {{- $off = append $off (dict "name" "MongoDB" "label" "helm.sh/chart" "pattern" "^mongodb-[0-9]") -}}
    {{- $components := ternary (list "mongodb" "arbiter") list (not (not (include "pipeshub-ai.external.mongodb" .))) -}}
    {{- include "pipeshub-ai.external.retentionCheck" (dict "root" . "name" "MongoDB" "components" $components "subchart" "mongodb") -}}
  {{- end -}}
  {{- if not .Values.redis.enabled -}}
    {{- $off = append $off (dict "name" "Redis" "label" "helm.sh/chart" "pattern" "^redis-[0-9]") -}}
    {{- $components := ternary (list "redis") list (not (not ((.Values.redis).external).enabled)) -}}
    {{- include "pipeshub-ai.external.retentionCheck" (dict "root" . "name" "Redis" "components" $components "subchart" "redis") -}}
  {{- end -}}
  {{- range $store := list (dict "name" "Neo4j" "component" "neo4j" "off" (not .Values.neo4j.enabled)) (dict "name" "ArangoDB" "component" "arango" "off" (not .Values.arango.enabled)) (dict "name" "Qdrant" "component" "qdrant" "off" (not (not (include "pipeshub-ai.external.qdrant" .)))) -}}
    {{- if $store.off -}}
      {{- $off = append $off (dict "name" $store.name "label" "app.kubernetes.io/component" "pattern" (printf "^%s$" $store.component)) -}}
      {{- include "pipeshub-ai.external.retentionCheck" (dict "root" $ "name" $store.name "components" (list $store.component) "subchart" "") -}}
    {{- end -}}
  {{- end -}}
  {{- if $off -}}
    {{- include "pipeshub-ai.external.claimCheck" (dict "root" . "stores" $off) -}}
  {{- end -}}
{{- end -}}
{{- if and .Release.IsUpgrade (include "pipeshub-ai.external.mongodb" .) (not ((.Values.mongodb).external).dataMoved) -}}
  {{- include "pipeshub-ai.external.moveCheck" (dict "root" . "name" "MongoDB" "setting" "mongodb" "components" (list "mongodb" "arbiter") "subchart" "mongodb") -}}
{{- end -}}
{{- if and .Release.IsUpgrade ((.Values.redis).external).enabled (not .Values.redis.external.dataMoved) -}}
  {{- include "pipeshub-ai.external.moveCheck" (dict "root" . "name" "Redis" "setting" "redis" "components" (list "redis") "subchart" "redis") -}}
{{- end -}}
{{- if and .Release.IsUpgrade (include "pipeshub-ai.external.neo4j" .) (not ((.Values.neo4j).external).dataMoved) -}}
  {{- include "pipeshub-ai.external.moveCheck" (dict "root" . "name" "Neo4j" "setting" "neo4j" "components" (list "neo4j") "subchart" "") -}}
  {{- include "pipeshub-ai.external.moveCheck" (dict "root" . "name" "ArangoDB" "setting" "neo4j" "components" (list "arango") "subchart" "") -}}
{{- end -}}
{{- if and .Release.IsUpgrade (include "pipeshub-ai.external.qdrant" .) (not ((.Values.qdrant).external).dataMoved) -}}
  {{- include "pipeshub-ai.external.moveCheck" (dict "root" . "name" "Qdrant" "setting" "qdrant" "components" (list "qdrant") "subchart" "") -}}
{{- end -}}
{{- if include "pipeshub-ai.external.mongodb" . -}}
  {{- $m := .Values.mongodb.external -}}
  {{- include "pipeshub-ai.external.secretCheck" (dict "root" . "setting" "mongodb.external" "components" (list "mongodb") "subchart" "mongodb" "name" $m.existingSecret "keys" (list ($m.uriKey | default "mongodb-uri"))) -}}
{{- end -}}
{{- with include "pipeshub-ai.external.redisSecret" . -}}
  {{- include "pipeshub-ai.external.secretCheck" (dict "root" $ "setting" "redis.external" "components" (list "redis") "subchart" "redis" "ownComponents" (list "redis") "ownKeys" (list "redis-password" (dig "auth" "existingSecretPasswordKey" "" $.Values.redis)) "name" . "keys" (list ($.Values.redis.external.passwordKey | default "redis-password"))) -}}
{{- end -}}
{{- if include "pipeshub-ai.external.neo4j" . -}}
  {{- $n := .Values.neo4j.external -}}
  {{- include "pipeshub-ai.external.secretCheck" (dict "root" . "setting" "neo4j.external" "components" (list "neo4j" "arango") "subchart" "" "ownComponents" (list "neo4j") "ownKeys" (list "neo4j-password") "name" $n.existingSecret "keys" (list ($n.passwordKey | default "neo4j-password"))) -}}
{{- end -}}
{{- if include "pipeshub-ai.external.qdrant" . -}}
  {{- $q := .Values.qdrant.external -}}
  {{- include "pipeshub-ai.external.secretCheck" (dict "root" . "setting" "qdrant.external" "components" (list "qdrant") "subchart" "" "ownComponents" (list "qdrant") "ownKeys" (list "qdrant-api-key") "name" $q.existingSecret "keys" (list ($q.apiKeyKey | default "qdrant-api-key"))) -}}
{{- end -}}
{{- if include "pipeshub-ai.external.kafka" . -}}
  {{- $k := .Values.kafka.external -}}
  {{- if ne ($k.saslMechanism | default "scram-sha-512" | toString) "none" -}}
    {{- include "pipeshub-ai.external.secretCheck" (dict "root" . "setting" "kafka.external" "name" $k.existingSecret "keys" (list ($k.usernameKey | default "username") ($k.passwordKey | default "password"))) -}}
  {{- end -}}
{{- end -}}
{{- /* The stores moving out, each with the bundled workloads its move removes. */ -}}
{{- $replaced := list -}}
{{- if include "pipeshub-ai.external.mongodb" . -}}{{- $replaced = append $replaced (dict "components" (list "mongodb") "subchart" "mongodb") -}}{{- end -}}
{{- if ((.Values.redis).external).enabled -}}{{- $replaced = append $replaced (dict "components" (list "redis") "subchart" "redis") -}}{{- end -}}
{{- if include "pipeshub-ai.external.neo4j" . -}}{{- $replaced = append $replaced (dict "components" (list "neo4j" "arango") "subchart" "") -}}{{- end -}}
{{- if include "pipeshub-ai.external.qdrant" . -}}{{- $replaced = append $replaced (dict "components" (list "qdrant") "subchart" "") -}}{{- end -}}
{{- $ca := (.Values.storeTls | default dict).ca | default dict -}}
{{- $caKey := $ca.key | default "ca.crt" -}}
{{- if and $replaced $ca.secretName -}}
  {{- range $replaced -}}
    {{- include "pipeshub-ai.external.secretCheck" (dict "root" $ "setting" "storeTls.ca" "name" $ca.secretName "keys" (list $caKey) "components" .components "subchart" .subchart) -}}
  {{- end -}}
{{- else if and $replaced $ca.configMapName (include "pipeshub-ai.live.rootCA" . | fromJson) -}}
  {{- $held := include "pipeshub-ai.live.configMap" (dict "root" . "name" $ca.configMapName) | fromJson -}}
  {{- if not (or (get ($held.data | default dict) $caKey) (get ($held.binaryData | default dict) $caKey)) -}}
    {{- fail (printf "ConfigMap %s with key %s, named for storeTls.ca, is not in namespace %s. Create it first; nothing was changed." $ca.configMapName $caKey .Release.Namespace) -}}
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
{{- if include "pipeshub-ai.external.neo4jTls" . }}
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
{{- if include "pipeshub-ai.external.qdrantTls" . }}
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
{{- $brokers := list }}
{{- range splitList "," (toString $k.brokers) }}{{- $brokers = append $brokers (trim .) }}{{- end }}
- name: KAFKA_CONFIG_FROM_ENV
  value: "true"
- name: KAFKA_BROKERS
  value: {{ join "," $brokers | quote }}
- name: KAFKA_SSL
  value: {{ ternary "false" "true" (eq (toString $k.ssl) "false") | quote }}
{{- $sasl := $k.saslMechanism | default "scram-sha-512" }}
{{- if ne $sasl "none" }}
- name: KAFKA_SASL_MECHANISM
  value: {{ $sasl | quote }}
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "KAFKA_USERNAME" "secret" $k.existingSecret "key" ($k.usernameKey | default "username")) }}
{{ include "pipeshub-ai.external.secretEnv" (dict "name" "KAFKA_PASSWORD" "secret" $k.existingSecret "key" ($k.passwordKey | default "password")) }}
{{- else }}
# Empty, so that no extraEnvFrom source can give the app a login these values do not name.
- name: KAFKA_USERNAME
  value: ""
{{- end }}
{{- end -}}
