#!/usr/bin/env bash
# Wait for the workloads of a Helm release, using what is actually deployed
# instead of a list of names that goes stale when the chart renames a workload
# or changes its kind (Deployment <-> StatefulSet).
#
# Sourced by local-setup-kind-cluster.sh; tests source it with a stub kubectl.
#
#   release_workloads <release> <namespace> <infra|all>
#       prints one "kind/name" per line: every StatefulSet and Deployment of
#       the release. "infra" leaves out the application tier (the Deployment
#       named after the release, and any workload carrying the
#       pipeshub.ai/workload label, such as the parsing pool).
#   wait_for_release_infra <release> <namespace> [timeout]
#       `kubectl rollout status` on each infra workload.
#   wait_for_release_ready <release> <namespace> [timeout]
#       the same on every workload, once everything is deployed. Rollout status
#       judges the current ReplicaSet or StatefulSet revision, so a pod of an
#       older revision that is still Terminating after an upgrade can neither
#       hold the wait up nor fail it (a `kubectl wait` over all pods does).

release_workloads() {
  local release="$1" namespace="$2" scope="$3" listing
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
    if [[ "${scope}" == "infra" ]]; then
      [[ "${target}" == "Deployment/${release}" ]] && continue
      [[ -n "${workload}" ]] && continue
    fi
    printf '%s\n' "${target}" | tr '[:upper:]' '[:lower:]'
  done <<<"${listing}"
}

release_infra_workloads() { release_workloads "$1" "$2" infra; }

_wait_for_workloads() {
  local release="$1" namespace="$2" timeout="$3" scope="$4" targets target
  targets="$(release_workloads "${release}" "${namespace}" "${scope}")" || {
    echo "Error: could not list the workloads of release ${release} in ${namespace}." >&2
    return 1
  }
  if [[ -z "${targets}" ]]; then
    echo "No ${scope} workloads found for release ${release}; nothing to wait for."
    return 0
  fi
  while IFS= read -r target; do
    kubectl rollout status "${target}" -n "${namespace}" --timeout="${timeout}" || return 1
  done <<<"${targets}"
}

wait_for_release_infra() { _wait_for_workloads "$1" "$2" "${3:-15m}" infra; }
wait_for_release_ready() { _wait_for_workloads "$1" "$2" "${3:-20m}" all; }
