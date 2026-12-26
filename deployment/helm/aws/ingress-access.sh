# shellcheck shell=bash disable=SC2034 # INBOUND_CIDRS and INGRESS_ACCESS are read by the scripts that source this file
# Who may reach the load balancer. Sourced by deploy.sh and install.sh. Requires die(), RELEASE and NAMESPACE.
#
# Until the first administrator exists, anyone who reaches a new install can create it. So a new internet-facing load
# balancer needs the address ranges that may connect:
#   PIPESHUB_INBOUND_CIDRS=203.0.113.0/24,...   becomes the annotation alb.ingress.kubernetes.io/inbound-cidrs
#   PIPESHUB_ALLOW_PUBLIC_ACCESS=true           accepts the whole internet instead
# A PIPESHUB_EXTRA_VALUES file may set the inbound-cidrs, security-groups or scheme annotation instead, one per line.
# A release that already has an Ingress keeps the access it has.

public_access_allowed() {
  case "$(printf '%s' "${PIPESHUB_ALLOW_PUBLIC_ACCESS:-}" | tr '[:upper:]' '[:lower:]')" in
    true|1|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

# The value of one load balancer annotation in PIPESHUB_EXTRA_VALUES; the last file that sets it wins, as in Helm.
extra_ingress_annotation() { # name without the alb.ingress.kubernetes.io/ prefix
  local file line value=""
  local -a files=()
  IFS=':' read -r -a files <<<"${PIPESHUB_EXTRA_VALUES:-}"
  for file in ${files[@]+"${files[@]}"}; do
    [[ -f "$file" ]] || continue
    line="$(sed -n "s|^[[:space:]]*[\"']\{0,1\}alb\.ingress\.kubernetes\.io/$1[\"']\{0,1\}[[:space:]]*:[[:space:]]*|=|p" "$file" | tail -n 1)"
    [[ -n "$line" ]] || continue
    value="$(printf '%s\n' "${line#=}" | sed -e 's/^#.*$//' -e 's/^"\([^"]*\)".*$/\1/' -e "s/^'\([^']*\)'.*\$/\1/" \
      -e 's/[[:space:]]#.*$//' -e 's/[[:space:]]*$//')"
    case "$value" in null|"~") value="" ;; esac
  done
  printf '%s' "$value"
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

# Sets INBOUND_CIDRS, the ranges to pass to Helm (empty: pass none), and INGRESS_ACCESS, one line that says who can
# connect. Stops when a new internet-facing load balancer would be open and nobody accepted that.
INBOUND_CIDRS="" INGRESS_ACCESS=""
resolve_inbound_cidrs() { # topology (dedicated or single-az), cluster state (live, or new when there is no cluster yet)
  local given from_file scheme names="" live=""
  INBOUND_CIDRS="" INGRESS_ACCESS=""
  given="$(printf '%s' "${PIPESHUB_INBOUND_CIDRS:-}" | tr -d '[:space:]')"
  from_file="$(extra_ingress_annotation inbound-cidrs | tr -d '[:space:]')"
  scheme="$(extra_ingress_annotation scheme)"
  if [[ -z "$scheme" ]]; then
    # values-eks-single-az.yaml makes the load balancer internal; values-eks.yaml alone, internet-facing.
    if [[ "$1" == single-az ]]; then scheme=internal; else scheme=internet-facing; fi
  fi

  if [[ -n "$given" ]]; then
    check_inbound_cidrs "$given" "$scheme"
    INBOUND_CIDRS="$given"
    INGRESS_ACCESS="${scheme} load balancer, open to ${given}"
    return 0
  fi

  if [[ "$2" == live ]] && helm status "$RELEASE" --namespace "$NAMESPACE" >/dev/null 2>&1; then
    names="$(trap - ERR; kubectl get ingress -n "$NAMESPACE" -l "app.kubernetes.io/instance=${RELEASE}" -o name)" \
      || die "cannot read the Ingress of release ${RELEASE}, so its allowed address ranges are unknown"
    live="$(trap - ERR; kubectl get ingress -n "$NAMESPACE" -l "app.kubernetes.io/instance=${RELEASE}" \
      -o jsonpath='{range .items[*]}{.metadata.annotations.alb\.ingress\.kubernetes\.io/inbound-cidrs}{"\n"}{end}' \
      | awk 'NF && !found {print; found = 1}' | tr -d '[:space:]')" \
      || die "cannot read the allowed address ranges of release ${RELEASE}"
  fi

  if [[ -n "$from_file" ]]; then
    [[ -n "$names" ]] || check_inbound_cidrs "$from_file" "$scheme"
    INGRESS_ACCESS="${scheme} load balancer, open to ${from_file} (PIPESHUB_EXTRA_VALUES)"
  elif [[ -n "$(extra_ingress_annotation security-groups)" ]]; then
    INGRESS_ACCESS="${scheme} load balancer, behind your own security groups (PIPESHUB_EXTRA_VALUES)"
  elif [[ -n "$live" ]]; then
    # The values files do not hold the ranges of an earlier run: without this the upgrade would drop them.
    INBOUND_CIDRS="$live"
    INGRESS_ACCESS="${scheme} load balancer, open to ${live} (kept from the running release)"
  elif [[ "$scheme" == internal ]]; then
    INGRESS_ACCESS="internal load balancer, not reachable from the internet"
  elif [[ -n "$names" ]]; then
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
