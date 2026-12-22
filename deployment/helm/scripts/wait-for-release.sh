#!/usr/bin/env bash
# Wait for the in-cluster stores of a Helm release, using what is actually
# deployed instead of a list of names that goes stale when the chart renames a
# store or changes its kind (Deployment <-> StatefulSet).
#
# Sourced by local-setup-kind-cluster.sh; tests source it with a stub kubectl.
#
#   release_infra_workloads <release> <namespace>
#       prints one "kind/name" per line: every StatefulSet and Deployment of
#       the release except the application tier (the Deployment named after the
#       release, and any workload carrying the pipeshub.ai/workload label, such
#       as the parsing pool), which is deployed in a later step.
#   wait_for_release_infra <release> <namespace> [timeout]
#       runs `kubectl rollout status` on each, with the same timeout.

release_infra_workloads() {
  local release="$1" namespace="$2" listing
  # A kubectl failure must stop the install, not read as "nothing to wait for".
  listing="$(kubectl get statefulsets,deployments -n "${namespace}" \
    -l "app.kubernetes.io/instance=${release}" \
    -o jsonpath='{range .items[*]}{.kind}{"/"}{.metadata.name}{" "}{.metadata.labels.pipeshub\.ai/workload}{"\n"}{end}')" || return 1
  local line target workload
  while IFS= read -r line; do
    [[ -n "${line}" ]] || continue
    target="${line%% *}"
    workload=""
    [[ "${line}" == *" "* ]] && workload="${line#* }"
    [[ "${target}" == "Deployment/${release}" ]] && continue
    [[ -n "${workload}" ]] && continue
    printf '%s\n' "${target}" | tr '[:upper:]' '[:lower:]'
  done <<<"${listing}"
}

wait_for_release_infra() {
  local release="$1" namespace="$2" timeout="${3:-15m}" targets target
  targets="$(release_infra_workloads "${release}" "${namespace}")" || {
    echo "Error: could not list the workloads of release ${release} in ${namespace}." >&2
    return 1
  }
  if [[ -z "${targets}" ]]; then
    echo "No in-cluster stores found for release ${release}; nothing to wait for."
    return 0
  fi
  while IFS= read -r target; do
    kubectl rollout status "${target}" -n "${namespace}" --timeout="${timeout}" || return 1
  done <<<"${targets}"
}
