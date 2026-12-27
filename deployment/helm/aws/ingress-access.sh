# shellcheck shell=bash disable=SC2034 # the variables that resolve_inbound_cidrs sets are read by the scripts that source this file
# Who may reach the load balancer. Sourced by deploy.sh and install.sh. Requires die(), RELEASE and NAMESPACE, and helm.
#
# Until the first administrator exists, anyone who reaches a new install can create it. So a new internet-facing load
# balancer needs the address ranges that may connect:
#   PIPESHUB_INBOUND_CIDRS=203.0.113.0/24,...   becomes the annotation alb.ingress.kubernetes.io/inbound-cidrs
#   PIPESHUB_ALLOW_PUBLIC_ACCESS=true           accepts the whole internet instead
# A PIPESHUB_EXTRA_VALUES file may set the inbound-cidrs, security-groups or scheme annotation instead.
# A release that already has an Ingress keeps the access it has, also when the values file that set it is not given again.
# The load balancer controller ignores inbound-cidrs while security-groups is set, so the two are refused together.

public_access_allowed() {
  case "$(printf '%s' "${PIPESHUB_ALLOW_PUBLIC_ACCESS:-}" | tr '[:upper:]' '[:lower:]')" in
    true|1|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

# Points PIPESHUB_EXTRA_VALUES at private copies of its files, so that the access that was checked, and shown in the plan,
# is the access that is installed, whatever happens to the files meanwhile.
VALUES_COPY_DIR=""
copy_extra_values() {
  local file copies="" n=0
  local -a files=()
  IFS=':' read -r -a files <<<"${PIPESHUB_EXTRA_VALUES:-}"
  for file in ${files[@]+"${files[@]}"}; do
    [[ -n "$file" ]] || continue
    [[ -f "$file" ]] || die "PIPESHUB_EXTRA_VALUES file not found: ${file}"
    [[ -n "$VALUES_COPY_DIR" ]] || VALUES_COPY_DIR="$(mktemp -d)"
    n=$((n + 1))
    mkdir "${VALUES_COPY_DIR}/${n}"
    cp "$file" "${VALUES_COPY_DIR}/${n}/" # keeps the name, for Helm's messages
    copies+="${copies:+:}${VALUES_COPY_DIR}/${n}/${file##*/}"
  done
  [[ -z "$copies" ]] || export PIPESHUB_EXTRA_VALUES="$copies"
}
drop_values_copies() {
  [[ -z "$VALUES_COPY_DIR" ]] || rm -rf "$VALUES_COPY_DIR"
}

# Sets FILE_SCHEME, FILE_CIDRS and FILE_GROUPS, the annotations in the PIPESHUB_EXTRA_VALUES files, and FILE_INGRESS (false:
# they turn the Ingress off). Helm reads and merges the files, as it will for the install, so any YAML it accepts is
# understood. This renders locally and asks no cluster.
FILE_SCHEME="" FILE_CIDRS="" FILE_GROUPS="" FILE_INGRESS=""
read_file_access() {
  local file dir rendered
  local -a files=() args=()
  FILE_SCHEME="" FILE_CIDRS="" FILE_GROUPS="" FILE_INGRESS=""
  IFS=':' read -r -a files <<<"${PIPESHUB_EXTRA_VALUES:-}"
  for file in ${files[@]+"${files[@]}"}; do
    [[ -z "$file" ]] || args+=(-f "$file")
  done
  [[ "${#args[@]}" -gt 0 ]] || return 0
  dir="$(mktemp -d)"
  mkdir "${dir}/templates"
  printf 'apiVersion: v2\nname: ingress-access\nversion: 0.0.0\n' >"${dir}/Chart.yaml"
  cat >"${dir}/templates/access.yaml" <<'EOF'
{{- $ingress := .Values.ingress | default dict }}
{{- $annotations := $ingress.annotations | default dict }}
apiVersion: v1
kind: ConfigMap
metadata:
  name: ingress-access
data:
  enabled: {{ $ingress.enabled | toString | quote }}
{{- range list "scheme" "inbound-cidrs" "security-groups" }}
  {{ . }}: {{ get $annotations (printf "alb.ingress.kubernetes.io/%s" .) | default "" | toString | regexReplaceAll "\\s+" " " | trim | quote }}
{{- end }}
EOF
  if ! rendered="$(trap - ERR; helm template ingress-access "$dir" "${args[@]}")"; then
    rm -rf "$dir"
    die "Helm cannot read the load balancer annotations in PIPESHUB_EXTRA_VALUES (${PIPESHUB_EXTRA_VALUES})"
  fi
  rm -rf "$dir"
  FILE_INGRESS="$(sed -n 's/^  enabled: "\(.*\)"$/\1/p' <<<"$rendered")"
  FILE_SCHEME="$(sed -n 's/^  scheme: "\(.*\)"$/\1/p' <<<"$rendered")"
  FILE_CIDRS="$(sed -n 's/^  inbound-cidrs: "\(.*\)"$/\1/p' <<<"$rendered" | tr -d '[:space:]')"
  FILE_GROUPS="$(sed -n 's/^  security-groups: "\(.*\)"$/\1/p' <<<"$rendered")"
}

# The Ingress of the running release as name|scheme|inbound-cidrs|security-groups, or nothing. One read, so that the
# parts belong together. Only "not found" means there is no release: a failed read must not pass for a new install.
read_live_access() {
  local err
  if ! err="$(helm status "$RELEASE" --namespace "$NAMESPACE" 2>&1 >/dev/null)"; then
    [[ "$err" != *"release: not found"* ]] || return 0
    printf '%s\n' "$err" >&2
    return 1
  fi
  kubectl get ingress -n "$NAMESPACE" -l "app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/managed-by=Helm" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.metadata.annotations.alb\.ingress\.kubernetes\.io/scheme}{"|"}{.metadata.annotations.alb\.ingress\.kubernetes\.io/inbound-cidrs}{"|"}{.metadata.annotations.alb\.ingress\.kubernetes\.io/security-groups}{"\n"}{end}'
}

CIDR_OCTET='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
CIDR4_RE="^(${CIDR_OCTET}[.]){3}${CIDR_OCTET}/(3[0-2]|[12]?[0-9])\$"
CIDR6_RE='^[0-9a-fA-F:]*:[0-9a-fA-F:]*/(12[0-8]|1[01][0-9]|[1-9]?[0-9])$'

is_cidr6() { # one range: eight groups of up to four digits, or fewer around a single ::
  [[ "$1" =~ $CIDR6_RE ]] || return 1
  local address="${1%/*}" group
  local -a groups=()
  [[ "$address" != *:::* && "$address" != *::*::* ]] || return 1
  [[ "$address" != :* || "$address" == ::* ]] || return 1
  [[ "$address" != *: || "$address" == *:: ]] || return 1
  IFS=' ' read -r -a groups <<<"${address//:/ }"
  for group in ${groups[@]+"${groups[@]}"}; do
    [[ "${#group}" -le 4 ]] || return 1
  done
  if [[ "$address" == *::* ]]; then [[ "${#groups[@]}" -le 7 ]]; else [[ "${#groups[@]}" -eq 8 ]]; fi
}

# 0.0.0.0/0 and ::/0, and the few very large ranges that together make them (0.0.0.0/1 with 128.0.0.0/1).
inbound_cidrs_open() { # comma-separated ranges
  local one
  local -a ranges=()
  IFS=',' read -r -a ranges <<<"$1"
  for one in ${ranges[@]+"${ranges[@]}"}; do
    if [[ "$one" == *:* ]]; then
      [[ "${one##*/}" -ge 16 ]] || return 0
    else
      [[ "${one##*/}" -ge 8 ]] || return 0
    fi
  done
  return 1
}

check_inbound_cidrs() { # comma-separated ranges, load balancer scheme
  local one
  local -a ranges=()
  [[ "$1" != ,* && "$1" != *, && "$1" != *,,* ]] || die "the allowed address ranges '$1' have an empty entry"
  IFS=',' read -r -a ranges <<<"$1"
  for one in ${ranges[@]+"${ranges[@]}"}; do
    [[ "$one" =~ $CIDR4_RE ]] || is_cidr6 "$one" \
      || die "'${one}' is not an address range such as 203.0.113.0/24 (a single address is 203.0.113.7/32)"
  done
  [[ "$2" != internal ]] || return 0
  if inbound_cidrs_open "$1" && ! public_access_allowed; then
    die "the ranges $1 open the load balancer to the internet, where anyone can create the first administrator. List only the addresses that need access, or accept this with deploy.sh --allow-public-access (install.sh: PIPESHUB_ALLOW_PUBLIC_ACCESS=true)"
  fi
}

# Sets what to pass to Helm (empty: pass nothing): INBOUND_CIDRS, and INGRESS_SCHEME and SECURITY_GROUPS when the running
# release has them and no values file does, because the upgrade would drop them. INGRESS_ACCESS is one line that says who
# can connect, LIVE_ACCESS what the running release had. Stops when a load balancer would become open to the internet and
# nobody accepted that.
INBOUND_CIDRS="" INGRESS_SCHEME="" SECURITY_GROUPS="" INGRESS_ACCESS="" LIVE_ACCESS=""
resolve_inbound_cidrs() { # topology (dedicated or single-az), cluster state (live, or new when there is no cluster yet)
  local given preset scheme ranges groups name live_scheme live_cidrs live_groups public_before=false
  INBOUND_CIDRS="" INGRESS_SCHEME="" SECURITY_GROUPS="" INGRESS_ACCESS="" LIVE_ACCESS=""
  given="$(printf '%s' "${PIPESHUB_INBOUND_CIDRS:-}" | tr -d '[:space:]')"
  read_file_access
  if [[ "$FILE_INGRESS" == false ]]; then
    INGRESS_ACCESS="no load balancer (PIPESHUB_EXTRA_VALUES sets ingress.enabled to false)"
    return 0
  fi
  if [[ "$2" == live ]]; then
    LIVE_ACCESS="$(trap - ERR; read_live_access)" \
      || die "cannot read the Ingress of release ${RELEASE}, so who may reach its load balancer is unknown"
  fi
  IFS='|' read -r name live_scheme live_cidrs live_groups <<<"${LIVE_ACCESS%%$'\n'*}"
  live_cidrs="$(printf '%s' "$live_cidrs" | tr -d '[:space:]')"
  [[ "$live_scheme" != internet-facing ]] || public_before=true

  # values-eks-single-az.yaml makes the load balancer internal; values-eks.yaml alone, internet-facing.
  if [[ "$1" == single-az ]]; then preset=internal; else preset=internet-facing; fi
  scheme="$FILE_SCHEME"
  if [[ -z "$scheme" && -n "$name" ]]; then
    scheme="${live_scheme:-internal}" # the controller's default
    [[ "$scheme" == "$preset" ]] || INGRESS_SCHEME="$scheme"
  fi
  scheme="${scheme:-$preset}"

  ranges="${given:-$FILE_CIDRS}"
  groups="${FILE_GROUPS:-$live_groups}"
  if [[ -n "$ranges" && -n "$groups" ]]; then
    if [[ -z "$given" && "$ranges" == "$live_cidrs" && "$groups" == "$live_groups" ]]; then
      echo "WARNING: the ranges ${ranges} have no effect: the load balancer uses the security groups ${groups}, and those decide who can connect" >&2
      ranges=""
    elif [[ -n "$FILE_GROUPS" ]]; then
      die "the ranges ${ranges} would have no effect: PIPESHUB_EXTRA_VALUES sets alb.ingress.kubernetes.io/security-groups (${groups}), and the load balancer controller then ignores ranges. Limit access in those security groups and pass no ranges, or remove that annotation"
    else
      die "the ranges ${ranges} would have no effect: the load balancer of release ${RELEASE} uses the security groups ${groups}, and the controller then ignores ranges. Limit access in those security groups and pass no ranges, or replace them with the ranges in one step and run this again: kubectl annotate ingress -n ${NAMESPACE} ${name} --overwrite alb.ingress.kubernetes.io/security-groups- alb.ingress.kubernetes.io/inbound-cidrs=${ranges}"
    fi
  fi

  if [[ -n "$ranges" ]]; then
    # Ranges in a file that are already in use are kept as they are. Any other ones are a change, and are checked.
    if [[ -n "$given" || "$ranges" != "$live_cidrs" ]] || [[ "$scheme" != internal && "$public_before" == false ]]; then
      check_inbound_cidrs "$ranges" "$scheme"
    fi
    INBOUND_CIDRS="$given"
    INGRESS_ACCESS="${scheme} load balancer, open to ${ranges}"
    [[ -n "$given" ]] || INGRESS_ACCESS+=" (PIPESHUB_EXTRA_VALUES)"
  elif [[ -n "$FILE_GROUPS" ]]; then
    [[ -n "$FILE_CIDRS" ]] || INBOUND_CIDRS="$live_cidrs" # no effect beside the groups, but not lost
    INGRESS_ACCESS="${scheme} load balancer, behind your own security groups (PIPESHUB_EXTRA_VALUES)"
  elif [[ -n "$live_groups" ]]; then
    SECURITY_GROUPS="$live_groups"
    [[ -n "$FILE_CIDRS" ]] || INBOUND_CIDRS="$live_cidrs"
    INGRESS_ACCESS="${scheme} load balancer, behind the security groups ${live_groups} (kept from the running release)"
  elif [[ -n "$live_cidrs" ]]; then
    [[ "$scheme" == internal || "$public_before" == true ]] || check_inbound_cidrs "$live_cidrs" "$scheme"
    INBOUND_CIDRS="$live_cidrs"
    INGRESS_ACCESS="${scheme} load balancer, open to ${live_cidrs} (kept from the running release)"
  elif [[ "$scheme" == internal ]]; then
    INGRESS_ACCESS="internal load balancer, not reachable from the internet"
  elif [[ "$public_before" == true ]]; then
    INGRESS_ACCESS="${scheme} load balancer, open to the internet (unchanged)"
    echo "WARNING: the load balancer of release ${RELEASE} accepts connections from the whole internet. Its access is not changed. To limit it, re-run with deploy.sh --inbound-cidrs <ranges> (install.sh: PIPESHUB_INBOUND_CIDRS=<ranges>)" >&2
  elif public_access_allowed; then
    INBOUND_CIDRS="0.0.0.0/0"
    INGRESS_ACCESS="${scheme} load balancer, open to the internet (public access was accepted)"
    echo "WARNING: until the first administrator exists, anyone on the internet can create it. Do that as soon as the install finishes" >&2
  else
    die "a new internet-facing load balancer needs the address ranges that may connect: until the first administrator exists, anyone who reaches it can create it. Pass deploy.sh --inbound-cidrs 203.0.113.0/24,... (install.sh: PIPESHUB_INBOUND_CIDRS). To open it to the internet, pass --allow-public-access (PIPESHUB_ALLOW_PUBLIC_ACCESS=true). If you publish the service yourself, run install.sh with PIPESHUB_INGRESS=false"
  fi
}
