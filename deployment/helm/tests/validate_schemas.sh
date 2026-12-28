# shellcheck shell=bash
# Sourced by check_chart.sh: kubeconform over one rendered file.
#
# kubeconform fetches each API schema while it runs. They are kept in one folder for the whole check, so each is fetched
# once, and a run whose only failures are downloads is tried again. What it says about a manifest is never retried, and
# a schema that never arrives fails the check.

SCHEMA_ATTEMPTS=4
# Seconds before the second attempt; each later one waits that much longer.
SCHEMA_RETRY_DELAY="${SCHEMA_RETRY_DELAY:-10}"
# Set once a file has used up its attempts, so that a host that is down is not waited for again on every other file.
SCHEMAS_UNREACHABLE=false

# Whether every failure in kubeconform's output is a download that failed; "failed parsing schema from" is its wording
# for one that broke off. args: output
only_downloads_failed() {
  local other
  [[ "$1" == *"Summary: "*"Invalid: 0,"* ]] || return 1
  other="$(grep -v -e '^Summary: ' -e ' failed validation: failed downloading schema at ' \
    -e ' failed validation: error while downloading schema at ' \
    -e ' failed validation: failed parsing schema from ' <<<"$1" || true)"
  [[ -z "$other" ]]
}

validate_schemas() { # args: cache-dir kubernetes-version file
  local attempt=1 output status
  mkdir -p "$1"
  while :; do
    status=0
    output="$(kubeconform -strict -summary -cache "$1" \
      -schema-location default \
      -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
      -kubernetes-version "$2" "$3" 2>&1)" || status=$?
    printf '%s\n' "$output"
    (( status != 0 )) || return 0
    only_downloads_failed "$output" || return 1
    if $SCHEMAS_UNREACHABLE || (( attempt >= SCHEMA_ATTEMPTS )); then break; fi
    echo "Some schemas could not be downloaded; trying again (attempt $(( attempt + 1 )) of ${SCHEMA_ATTEMPTS})."
    sleep "$(( SCHEMA_RETRY_DELAY * attempt ))"
    attempt=$(( attempt + 1 ))
  done
  SCHEMAS_UNREACHABLE=true
  echo "!! $3 (Kubernetes $2): schemas could not be downloaded, so those resources were not validated."
  return 1
}
