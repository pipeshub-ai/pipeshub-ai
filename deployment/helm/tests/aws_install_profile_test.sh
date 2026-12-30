#!/usr/bin/env bash
# ADR-OPS-07 in deployment/helm/aws/install.sh: a new release gets hardened=true, an existing release keeps the value
# it was given (none: the compatibility profile it has run since before the switch), and PIPESHUB_HARDENED decides
# instead. The load balancer's TLS policy: values-eks.yaml sets the TLS 1.3-first one, and install.sh accepts an
# ALB_SSL_POLICY only when it allows TLS 1.2 or newer. helm is a stub; no cluster and no network.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
INSTALL="$ROOT/deployment/helm/aws/install.sh"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
passed=0
failed=0
check() { # name expected got
  if [[ "$2" == "$3" ]]; then printf '  ok   - %s\n' "$1"; passed=$((passed + 1))
  else printf '  FAIL - %s (expected %s, got %s)\n' "$1" "$2" "$3"; failed=$((failed + 1)); fi
}

awk '$0 ~ /^release_hardened\(\) \{/{g=1} g{print} g && $0 == "}"{exit}' "$INSTALL" >"$TMP/fn.sh"
grep -q '^release_hardened()' "$TMP/fn.sh" || { echo "FAIL - extract release_hardened"; exit 1; }
# shellcheck disable=SC1091
source "$TMP/fn.sh"
die() { echo "DIE $*"; exit 1; }
# shellcheck disable=SC2034 # read by the sourced release_hardened
RELEASE=pipeshub-ai
# shellcheck disable=SC2034
NAMESPACE=pipeshub

# The stub answers `helm status` from RELEASE_EXISTS and `helm get values` with VALUES.
helm() {
  case "$1" in
    status) [[ "${RELEASE_EXISTS:-false}" == true ]] ;;
    get) printf '%s\n' "${VALUES:-}" ;;
    *) return 2 ;;
  esac
}

run() { # RELEASE_EXISTS VALUES PIPESHUB_HARDENED
  RELEASE_EXISTS="$1" VALUES="$2" PIPESHUB_HARDENED="$3" release_hardened
}

check "a new release is hardened" true "$(run false "" "")"
check "an existing release without the value keeps compatibility" false \
  "$(run true $'image:\n  tag: 1.0.0\nsecretManagement:\n  existingSecrets:\n    enabled: true' "")"
check "an existing hardened release stays hardened" true "$(run true $'hardened: true\nimage:\n  tag: 1.0.0' "")"
check "a quoted value reads the same" true "$(run true 'hardened: "true"' "")"
check "an existing release given false keeps false" false "$(run true 'hardened: false' "")"
check "a nested key named hardened is not the switch" false "$(run true $'foo:\n  hardened: true' "")"
check "PIPESHUB_HARDENED=true adopts it on an existing release" true "$(run true "" true)"
check "PIPESHUB_HARDENED=off keeps a new release on compatibility" false "$(run false "" off)"
# pipefail-ok: only the first three characters are compared, and the status of an argument's substitution is unused.
check "a value that is not a boolean is refused" "DIE" "$(run false "" maybe | head -c3)"

# The TLS policy rule, read from install.sh itself (its regex line and its function).
{ grep -E "^SSL_POLICY_TLS12_RE=" "$INSTALL"
  awk '$0 ~ /^ssl_policy_is_tls12_plus\(\) \{/{g=1} g{print} g && $0 == "}"{exit}' "$INSTALL"; } >"$TMP/tls.sh"
grep -q '^ssl_policy_is_tls12_plus()' "$TMP/tls.sh" || { echo "FAIL - extract ssl_policy_is_tls12_plus"; exit 1; }
# shellcheck disable=SC1091
source "$TMP/tls.sh"
tls_ok() { if ssl_policy_is_tls12_plus "$1"; then echo yes; else echo no; fi; }
check "the default policy (TLS 1.3, TLS 1.2 restricted) is accepted" yes "$(tls_ok ELBSecurityPolicy-TLS13-1-2-Res-2021-06)"
check "the TLS 1.3-only policy is accepted" yes "$(tls_ok ELBSecurityPolicy-TLS13-1-3-2021-06)"
check "a TLS 1.2 forward-secrecy policy is accepted" yes "$(tls_ok ELBSecurityPolicy-FS-1-2-Res-2020-10)"
check "AWS's 2016-08 default (TLS 1.0) is refused" no "$(tls_ok ELBSecurityPolicy-2016-08)"
check "a TLS 1.1 policy is refused" no "$(tls_ok ELBSecurityPolicy-TLS-1-1-2017-01)"
check "a TLS13 policy that allows TLS 1.0 is refused" no "$(tls_ok ELBSecurityPolicy-TLS13-1-0-2021-06)"
check "an unknown name is refused" no "$(tls_ok my-policy)"
# Every TLS 1.2+ policy AWS lists (describe-ssl-policies.html, 2026-12) is accepted; the TLS 1.0 / 1.1 ones are refused.
for p in TLS13-1-2-2021-06 TLS13-1-2-Res-2021-06 TLS13-1-2-Res-PQ-2025-09 TLS13-1-2-Ext1-2021-06 TLS13-1-2-Ext2-PQ-2025-09 \
  TLS13-1-2-Ext0-FIPS-2023-04 TLS13-1-2-RFC9151-INTEROP4-FIPS-2023-07 TLS13-1-2-CNSA2-INTEROP3-FIPS-PQ-2026-07 \
  TLS13-1-3-2021-06 TLS13-1-3-PQ-2025-09 TLS13-1-3-FIPS-PQ-2025-09 TLS-1-2-2017-01 TLS-1-2-Ext-2018-06 \
  FS-1-2-2019-08 FS-1-2-Res-2019-08 FS-1-2-Res-2020-10; do
  check "AWS policy ELBSecurityPolicy-$p is accepted" yes "$(tls_ok "ELBSecurityPolicy-$p")"
done
for p in TLS13-1-0-2021-06 TLS13-1-0-FIPS-PQ-2025-09 TLS13-1-1-2021-06 TLS13-1-1-FIPS-2023-04 TLS-1-1-2017-01 \
  FS-1-1-2019-08 FS-2018-06; do
  check "AWS policy ELBSecurityPolicy-$p is refused" no "$(tls_ok "ELBSecurityPolicy-$p")"
done
check "a malformed date is refused" no "$(tls_ok ELBSecurityPolicy-TLS13-1-2-Res-2021-6)"
check "a name cut after the version is refused" no "$(tls_ok ELBSecurityPolicy-TLS13-1-2-)"
check "trailing text is refused" no "$(tls_ok 'ELBSecurityPolicy-TLS13-1-2-2021-06 x')"
# shellcheck disable=SC2016 # the literal text of install.sh
check "install.sh refuses a weak ALB_SSL_POLICY before installing" 1 \
  "$(grep -c 'ssl_policy_is_tls12_plus "${ALB_SSL_POLICY}"; then' "$INSTALL")"
# shellcheck disable=SC2016 # the literal text of install.sh
check "install.sh passes ALB_SSL_POLICY to the ingress annotation" 1 \
  "$(grep -c 'ssl-policy=${ALB_SSL_POLICY}' "$INSTALL")"
check "values-eks.yaml sets the TLS 1.3-first policy" 1 \
  "$(grep -cE '^    alb\.ingress\.kubernetes\.io/ssl-policy: ELBSecurityPolicy-TLS13-1-2-Res-2021-06$' "$ROOT/deployment/helm/pipeshub-ai/values-eks.yaml")"

# The setup token in the app Secret: added when missing, never replaced, and never on a command line.
awk '$0 ~ /^ensure_setup_token\(\) \{/{g=1} g{print} g && $0 == "}"{exit}' "$INSTALL" >"$TMP/token.sh"
# shellcheck disable=SC1091
source "$TMP/token.sh"
# shellcheck disable=SC2034
SECRET_NAME=pipeshub-ai-secrets
kubectl() {
  printf '%s\n' "$*" >>"$TMP/kubectl.args"
  case "$1" in
    get) printf '%s' "${HELD:-}" ;;
    patch) cat >"$TMP/kubectl.patch" ;;
  esac
}
: >"$TMP/kubectl.patch"
HELD="" ensure_setup_token 2>/dev/null
check "a Secret without a setup token gets a 128-bit one" 1 \
  "$(grep -cE '^\{"stringData":\{"setup-token":"[0-9a-f]{32}"\}\}$' "$TMP/kubectl.patch")"
check "the token is not on a command line" 0 "$(grep -cE '[0-9a-f]{32}' "$TMP/kubectl.args")"
: >"$TMP/kubectl.patch"
HELD=aGVsZA== ensure_setup_token 2>/dev/null
check "a saved setup token is kept" "" "$(cat "$TMP/kubectl.patch")"
openssl() { return 1; }
: >"$TMP/kubectl.patch"
check "a failed generation stops the script" failed "$( (HELD="" ensure_setup_token >/dev/null 2>&1) && echo passed || echo failed)"
check "and patches nothing" "" "$(cat "$TMP/kubectl.patch")"
unset -f openssl
check "deploy.sh reads the Secret that was installed" 1 \
  "$(grep -c 'get secret ${SECRET_NAME} -n ${NAMESPACE} -o jsonpath=.{.data.setup-token}' "$ROOT/deployment/helm/aws/deploy.sh")"
check "install.sh adds the token after the Secret step" 1 "$(grep -cx 'ensure_setup_token' "$INSTALL")"
for script in install.sh deploy.sh; do
  check "$script says how to read the token" 1 \
    "$(grep -c "jsonpath='{.data.setup-token}'" "$ROOT/deployment/helm/aws/$script" | awk '{print ($1>0)}')"
done

echo "aws_install_profile_test: ${passed} passed, ${failed} failed"
[[ "$failed" -eq 0 ]]
