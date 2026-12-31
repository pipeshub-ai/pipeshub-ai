#!/usr/bin/env bash
# ==============================================================================
# SEC-D-04: install.sh checks a release image's signature on the digest it
# pulled and pins that digest in .env. Pure bash with stub docker and cosign;
# no network. IMAGE_SIG_LIVE=1 with COSIGN_BIN and CRANE_BIN adds a real round
# trip: a throwaway key (generated here, deleted on exit), a local in-memory
# registry, a signed image that is accepted and a re-tagged unsigned one that is
# refused.
#
# Run: bash deployment/docker-compose/tests/image_signature_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALLER="$SCRIPT_DIR/../install.sh"
TMP_ROOT="$(mktemp -d)"
REGISTRY_PID=""
cleanup() { [[ -n "$REGISTRY_PID" ]] && kill "$REGISTRY_PID" 2>/dev/null; rm -rf "$TMP_ROOT"; }
trap cleanup EXIT

PASS=0; FAIL=0
pass() { printf "  ok   - %s\n" "$1"; PASS=$((PASS + 1)); }
fail() { printf "  FAIL - %s\n" "$1"; FAIL=$((FAIL + 1)); }
check() { if [[ "$2" == *"$3"* ]]; then pass "$1"; else fail "$1"; printf "         expected: %s\n         got: %s\n" "$3" "$2"; fi; }
lacks() { if [[ "$2" != *"$3"* ]]; then pass "$1"; else fail "$1"; printf "         unexpected: %s\n" "$3"; fi; }

extract_fn() { awk -v fn="$1" '$0 ~ "^"fn"\\(\\) \\{"{g=1} g{print} g&&/^\}/{exit}' "$2"; }
# The constants and helpers the functions read.
eval "$(grep -E '^(DEFAULT_MIGRATE_IMAGE_REPO|PIPESHUB_COSIGN_IMAGE|PIPESHUB_SIGNER_IDENTITY|PIPESHUB_SIGNER_ISSUER|IMAGE_VERIFY_DEFAULT|FIRST_SIGNED_RELEASE)=' "$INSTALLER")"
for fn in semver_gte image_verify_mode image_ref_verify_mode image_pinned_ref cosign_run signer_identity verify_image_signature refuse_image pin_release_image check_pg_images image_was_refused note_refused_image forget_refused_image pg_image_was_refused drop_refused_image check_kept_image env_assignments env_copy_left env_line_value write_env_file persist_env_var pin_release_images persist_requested_image_source; do
  eval "$(extract_fn "$fn" "$INSTALLER")"
done
eval "$(grep -E '^(migrate_image|runs_migration_job|pg_docstore_override|pg_only_override)\(\) \{.*\}$' "$INSTALLER")"
REFUSED_IMAGES_FILE="$TMP_ROOT/refused-images"
info() { printf '  > %s\n' "$*"; }; success() { printf '  + %s\n' "$*"; }
warn() { printf '  ! %s\n' "$*"; }; error() { printf '  x %s\n' "$*" >&2; }; die() { error "$*"; exit 1; }

echo "== The mode fails closed =="
check "default mode" "$(image_verify_mode '')" "$IMAGE_VERIFY_DEFAULT"
for m in require warn off; do check "mode $m" "$(image_verify_mode "$m")" "$m"; done
for m in REQUIRE Off 'off ' 'warn;off' '$(id)' no; do check "unknown mode '$m' is require" "$(image_verify_mode "$m")" "require"; done

echo "== The signer identity is the release workflow at a version tag =="
id_ok() { [[ "$1" =~ $PIPESHUB_SIGNER_IDENTITY ]] && echo yes || echo no; }
check "release workflow at v1.2.3" "$(id_ok 'https://github.com/pipeshub-ai/pipeshub-ai/.github/workflows/release-publish.yml@refs/tags/v1.2.3')" yes
check "a branch is not a release" "$(id_ok 'https://github.com/pipeshub-ai/pipeshub-ai/.github/workflows/release-publish.yml@refs/heads/main')" no
check "another workflow is not the release" "$(id_ok 'https://github.com/pipeshub-ai/pipeshub-ai/.github/workflows/e2e.yml@refs/tags/v1.2.3')" no
check "a fork is not the release" "$(id_ok 'https://github.com/evil/pipeshub-ai/.github/workflows/release-publish.yml@refs/tags/v1.2.3')" no
check "a look-alike owner is not the release" "$(id_ok 'https://github.com/pipeshub-ai-x/pipeshub-ai/.github/workflows/release-publish.yml@refs/tags/v1')" no
check "a prefix host is not github.com" "$(id_ok 'https://github.com.evil.example/pipeshub-ai/pipeshub-ai/.github/workflows/release-publish.yml@refs/tags/v1')" no
check "the dots are literal" "$(id_ok 'https://githubXcom/pipeshub-ai/pipeshub-ai/.github/workflows/release-publish.yml@refs/tags/v1')" no
check "the issuer is GitHub Actions OIDC" "$PIPESHUB_SIGNER_ISSUER" "https://token.actions.githubusercontent.com"
check "cosign runs from a digest-pinned image" "$PIPESHUB_COSIGN_IMAGE" "@sha256:"

# Stub docker: RepoDigests per image from $STUB_DIGESTS ("ref digestline" pairs).
STUB="$TMP_ROOT/bin"; mkdir -p "$STUB"
cat >"$STUB/docker" <<'STUBEOF'
#!/usr/bin/env bash
if [[ "$1 $2" == "image inspect" ]]; then
  ref="${@: -1}"
  while read -r r d; do [[ "$r" == "$ref" ]] && printf '%s\n' "$d"; done <"$STUB_DIGESTS"
  exit 0
fi
echo "docker $*" >>"$STUB_LOG"
exit 0
STUBEOF
# Stub cosign: verifies a ref only if it is listed in $STUB_SIGNED; logs its arguments.
cat >"$STUB/cosign" <<'STUBEOF'
#!/usr/bin/env bash
echo "cosign $*" >>"$STUB_LOG"
ref="${@: -1}"
grep -qxF "$ref" "$STUB_SIGNED" && exit 0
echo "Error: no matching signatures" >&2
exit 1
STUBEOF
chmod +x "$STUB/docker" "$STUB/cosign"
export STUB_DIGESTS="$TMP_ROOT/digests" STUB_SIGNED="$TMP_ROOT/signed" STUB_LOG="$TMP_ROOT/log"
D1="sha256:$(printf 'a%.0s' {1..64})"; D2="sha256:$(printf 'b%.0s' {1..64})"
cat >"$STUB_DIGESTS" <<DIG
pipeshubai/pipeshub-ai:1.2.3 pipeshubai/pipeshub-ai@$D1
pipeshubai/pipeshub-ai:1.2.3 other/mirror@$D2
pipeshubai/pipeshub-sandbox:1.2.3 pipeshubai/pipeshub-sandbox@$D2
DIG
printf 'pipeshubai/pipeshub-ai:1.2.3@%s\n' "$D1" >"$STUB_SIGNED"
: >"$STUB_LOG"
PATH="$STUB:$PATH"

echo "== The digest pinned is the pulled image's own =="
check "tag resolves to its repository's digest" "$(image_pinned_ref pipeshubai/pipeshub-ai:1.2.3)" "pipeshubai/pipeshub-ai:1.2.3@$D1"
lacks "another repository's digest is ignored" "$(image_pinned_ref pipeshubai/pipeshub-ai:1.2.3)" "$D2"
check "a digest reference is kept" "$(image_pinned_ref "x/y@$D2")" "x/y@$D2"
check "a locally built image has no pin" "[$(image_pinned_ref pipeshubai/pipeshub-ai:local)]" "[]"

_COSIGN_ERR="$TMP_ROOT/cosign.err"
echo "== require: a signed digest runs, anything else is refused =="
out="$(pin_release_image app pipeshubai/pipeshub-ai:1.2.3 require true 2>&1)"; rc=$?
check "signed image is pinned" "$out" "pipeshubai/pipeshub-ai:1.2.3@$D1"
check "signed image passes" "$rc" "0"
check "keyless check names the release identity" "$(cat "$STUB_LOG")" "--certificate-identity-regexp $PIPESHUB_SIGNER_IDENTITY --certificate-oidc-issuer $PIPESHUB_SIGNER_ISSUER pipeshubai/pipeshub-ai:1.2.3@$D1"
lacks "keyless check never skips the transparency log" "$(cat "$STUB_LOG")" "insecure-ignore-tlog"
out="$(pin_release_image sandbox pipeshubai/pipeshub-sandbox:1.2.3 require true 2>&1)"; rc=$?
check "an unsigned (re-pushed) image is refused" "$rc" "1"
check "the refusal says what happened" "$out" "Refusing to start PipesHub: the sandbox image pipeshubai/pipeshub-sandbox:1.2.3@$D2 has no valid PipesHub release signature"
check "the refusal says nothing started" "$out" "This run started nothing"
check "the refusal says what to do" "$out" "What to do: re-run install.sh"
check "the refusal shows cosign's reason" "$out" "no matching signatures"
lacks "a refused image is not pinned" "$out" $'\n'"pipeshubai/pipeshub-sandbox:1.2.3@$D2"$'\n'
out="$(pin_release_image app pipeshubai/pipeshub-ai:local require true 2>&1)"; rc=$?
check "require refuses an image with no registry digest" "$rc" "1"
check "and says why" "$out" "has no registry digest"

echo "== warn and off pin the digest but do not stop =="
out="$(pin_release_image sandbox pipeshubai/pipeshub-sandbox:1.2.3 warn true 2>&1)"; rc=$?
check "warn runs an unsigned image" "$rc" "0"
check "warn says so plainly" "$out" "has no valid PipesHub release signature; running it because PIPESHUB_IMAGE_VERIFY=warn"
check "warn still pins the digest" "$out" "pipeshubai/pipeshub-sandbox:1.2.3@$D2"
: >"$STUB_LOG"
out="$(pin_release_image sandbox pipeshubai/pipeshub-sandbox:1.2.3 off true 2>&1)"
check "off pins the digest" "$out" "pipeshubai/pipeshub-sandbox:1.2.3@$D2"
check "off runs no cosign" "[$(cat "$STUB_LOG")]" "[]"
: >"$REFUSED_IMAGES_FILE"
out="$(pin_release_image sandbox pipeshubai/pipeshub-sandbox:1.2.3 require false 2>&1)"; rc=$?
check "a run that did not pull pins what is cached" "$out" "@$D2"
check "and is not refused for a check it could not make" "$rc" "0"

echo "== a host cosign 3 finds the signatures releases carry =="
# cosign 3 reads only its own bundle format unless told otherwise; cosign 2.4 does not know that flag.
COSIGN2="$(cat "$STUB/cosign")"
cat >"$STUB/cosign" <<'STUBEOF'
#!/usr/bin/env bash
echo "cosign $*" >>"$STUB_LOG"
[[ " $* " == *" --new-bundle-format=false "* ]] || { echo "Error: no matching signatures exist" >&2; exit 1; }
grep -qxF "${@: -1}" "$STUB_SIGNED" && exit 0
echo "Error: legacy lookup failed" >&2
exit 1
STUBEOF
: >"$STUB_LOG"
out="$(pin_release_image app pipeshubai/pipeshub-ai:1.2.3 require true 2>&1)"; rc=$?
check "the signed image passes" "$rc" "0"
check "and is reported as verified" "$out" "Signature verified: app image $D1"
check "the second look keeps the release identity and the digest" "$(tail -n 1 "$STUB_LOG")" \
  "verify --certificate-identity-regexp $PIPESHUB_SIGNER_IDENTITY --certificate-oidc-issuer $PIPESHUB_SIGNER_ISSUER --new-bundle-format=false pipeshubai/pipeshub-ai:1.2.3@$D1"
lacks "and never skips the transparency log" "$(cat "$STUB_LOG")" "insecure-ignore-tlog"
out="$(pin_release_image sandbox pipeshubai/pipeshub-sandbox:1.2.3 require true 2>&1)"; rc=$?
check "an unsigned image is still refused" "$rc" "1"
check "with the first look's reason" "$out" "no matching signatures exist"
check "and the second's, which names another signer" "$out" "legacy lookup failed"
printf '#!/bin/sh\ncase "$*" in *--new-bundle-format*) echo "Error: unknown flag: --new-bundle-format" ;; *) echo "Error: no matching signatures" ;; esac >&2\nexit 1\n' >"$STUB/cosign"
out="$(pin_release_image app pipeshubai/pipeshub-ai:1.2.3 require true 2>&1)"
lacks "a cosign without the flag does not report it" "$out" "unknown flag"
check "but its own reason" "$out" "no matching signatures"
printf '%s\n' "$COSIGN2" >"$STUB/cosign"
: >"$STUB_LOG"
verify_image_signature "pipeshubai/pipeshub-ai:1.2.3@$D1"
check "a cosign that verifies at once is asked once" "[$(grep -c '^cosign' "$STUB_LOG")]" "[1]"

echo "== no host cosign: the pinned cosign image =="
# On macOS /bin/bash is 3.2, where an empty array under set -u ends the run: run it with that bash where there is one.
# Only the tools it needs are on PATH: a cosign package puts its own in /usr/bin.
NOCOSIGN="$TMP_ROOT/nocosign"; mkdir -p "$NOCOSIGN"; cp "$STUB/docker" "$NOCOSIGN/docker"
for tool in bash awk grep sed cat; do ln -s "$(command -v "$tool")" "$NOCOSIGN/$tool"; done
: >"$STUB_LOG"
{ echo 'set -euo pipefail'
  declare -p PIPESHUB_COSIGN_IMAGE PIPESHUB_SIGNER_IDENTITY PIPESHUB_SIGNER_ISSUER
  for fn in cosign_run signer_identity verify_image_signature; do extract_fn "$fn" "$INSTALLER"; done
  printf 'verify_image_signature "pipeshubai/pipeshub-ai:1.2.3@%s"\necho finished\n' "$D1"
} >"$TMP_ROOT/nocosign.sh"
out="$(PATH="$NOCOSIGN" /bin/bash "$TMP_ROOT/nocosign.sh" 2>&1)"
check "the check runs to the end" "$out" "finished"
check "in the pinned image" "$(cat "$STUB_LOG")" "docker run --rm $PIPESHUB_COSIGN_IMAGE verify --certificate-identity-regexp"

echo "== a key-signed mirror =="
: >"$STUB_LOG"
PIPESHUB_IMAGE_PUBKEY="$TMP_ROOT/k.pub" PIPESHUB_IMAGE_VERIFY_NO_TLOG=1 verify_image_signature "pipeshubai/pipeshub-ai:1.2.3@$D1"
check "a key replaces the keyless identity" "$(cat "$STUB_LOG")" "verify --key $TMP_ROOT/k.pub --insecure-ignore-tlog=true pipeshubai/pipeshub-ai:1.2.3@$D1"
lacks "and the identity flags are gone" "$(cat "$STUB_LOG")" "certificate-identity"

echo "== .env gets the pins, mode 600, nothing else changed =="
ENV_FILE="$TMP_ROOT/.env"; printf 'IMAGE_TAG=1.2.3\nPIPESHUB_APP_PINNED=old\nSECRET_KEY=keep\n' >"$ENV_FILE"; chmod 644 "$ENV_FILE"
_APP_IMAGE=pipeshubai/pipeshub-ai:1.2.3 _SANDBOX_IMAGE=pipeshubai/pipeshub-sandbox:1.2.3
_REQUESTED_SOURCE_VARS=()
cp "$ENV_FILE" "$TMP_ROOT/env.before"
PIPESHUB_IMAGE_VERIFY=warn pin_release_images true true >/dev/null 2>&1
check "Compose gets the pin at once" "$(bash -c 'printf %s "$PIPESHUB_APP_PINNED"')" "pipeshubai/pipeshub-ai:1.2.3@$D1"
check "and .env is not written before the tag is" "$(cmp -s "$ENV_FILE" "$TMP_ROOT/env.before" && echo same)" same
persist_requested_image_source
envtext="$(cat "$ENV_FILE")"
check "the app pin is written" "$envtext" "PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai:1.2.3@$D1"
check "the sandbox pin is written" "$envtext" "PIPESHUB_SANDBOX_PINNED=pipeshubai/pipeshub-sandbox:1.2.3@$D2"
lacks "the old pin is replaced" "$envtext" "PIPESHUB_APP_PINNED=old"
check "other keys are kept" "$envtext" "SECRET_KEY=keep"
check "the file stays private" "$(stat -c %a "$ENV_FILE" 2>/dev/null || stat -f %Lp "$ENV_FILE")" "600"
status=0; (PIPESHUB_IMAGE_VERIFY=require pin_release_images true true >/dev/null 2>&1) || status=$?
check "require stops the install on the unsigned sandbox" "$status" "1"

echo "== The PostgreSQL images are checked with the app's =="
P1="sha256:$(printf 'c%.0s' {1..64})"; P2="sha256:$(printf 'd%.0s' {1..64})"
printf '%s\n' "pipeshubai/pipeshub-migrate:1.2.3 pipeshubai/pipeshub-migrate@$P1" "pipeshubai/postgres:18-9 pipeshubai/postgres@$P2" >>"$STUB_DIGESTS"
app_service_config() { [[ "$*" == "image postgres" ]] && echo pipeshubai/postgres:18-9; }
IMAGE_TAG=1.2.3 PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml
: >"$STUB_LOG"; _REQUESTED_SOURCE_VARS=()
PIPESHUB_IMAGE_VERIFY=warn pin_release_images true true >/dev/null 2>&1
check "the migration image is verified by digest" "$(cat "$STUB_LOG")" "pipeshubai/pipeshub-migrate:1.2.3@$P1"
check "and so is PostgreSQL's" "$(cat "$STUB_LOG")" "pipeshubai/postgres:18-9@$P2"
persist_requested_image_source
check "the migration pin is written with the app's" "$(cat "$ENV_FILE")" "PIPESHUB_MIGRATE_PINNED=pipeshubai/pipeshub-migrate:1.2.3@$P1"
printf '%s\n' "pipeshubai/pipeshub-sandbox:1.2.3@$D2" "pipeshubai/pipeshub-migrate:1.2.3@$P1" >>"$STUB_SIGNED"
status=0; out="$(PIPESHUB_IMAGE_VERIFY=require pin_release_images true true 2>&1)" || status=$?
check "require stops the install on an unsigned PostgreSQL image" "$status $out" "1 "
check "and names it" "$out" "the PostgreSQL image pipeshubai/postgres:18-9@$P2 has no valid PipesHub release signature"
printf '%s\n' "pipeshubai/postgres:18-9@$P2" >>"$STUB_SIGNED"
status=0; (PIPESHUB_IMAGE_VERIFY=require pin_release_images true true >/dev/null 2>&1) || status=$?
check "with all four signed it goes on" "$status" "0"
# A migration image that an override names is what Compose starts, so it is the one checked; .env keeps no digest of it.
app_service_config() { case "$*" in "image postgres") echo pipeshubai/postgres:18-9 ;; "image pipeshub-migrate") echo mirror.example/migrate:7 ;; esac; }
P3="sha256:$(printf 'e%.0s' {1..64})"; printf '%s\n' "mirror.example/migrate:7 mirror.example/migrate@$P3" >>"$STUB_DIGESTS"
status=0; out="$(PIPESHUB_IMAGE_VERIFY=require pin_release_images true true 2>&1)" || status=$?
check "require stops on an override's own unsigned migration image" "$status $out" "1 "
check "naming the image that would run" "$out" "the migration image mirror.example/migrate:7@$P3 has no valid PipesHub release signature"
_REQUESTED_SOURCE_VARS=(); PIPESHUB_IMAGE_VERIFY=warn pin_release_images true true >/dev/null 2>&1
check "and no digest is saved for it" "${_REQUESTED_SOURCE_VARS[*]} " "PIPESHUB_MIGRATE_PINNED= "
app_service_config() { [[ "$*" == "image postgres" ]] && echo pipeshubai/postgres:18-9; }
: >"$STUB_LOG"; PIPESHUB_IMAGE_VERIFY=warn pin_release_images false true >/dev/null 2>&1
check "a run that pulls nothing checks nothing" "[$(cat "$STUB_LOG")]" "[]"
_PG_PULLED=true PIPESHUB_IMAGE_VERIFY=warn pin_release_images false true >/dev/null 2>&1
check "one that had to fetch a PostgreSQL image checks them" "$(cat "$STUB_LOG")" "pipeshubai/pipeshub-migrate:1.2.3@$P1"
lacks "and only them" "$(cat "$STUB_LOG")" "pipeshub-ai:1.2.3"
PIPESHUB_COMPOSE_OVERRIDES="" COMPOSE_PROFILES=graph-neo4j; : >"$STUB_LOG"; _REQUESTED_SOURCE_VARS=()
PIPESHUB_IMAGE_VERIFY=warn pin_release_images true true >/dev/null 2>&1
lacks "an install on MongoDB checks neither" "$(cat "$STUB_LOG")" "postgres"
persist_requested_image_source
check "and keeps no migration pin" "$(cat "$ENV_FILE")"$'\n' $'PIPESHUB_MIGRATE_PINNED=\n'

echo "== No mode set: a release published signed must verify =="
rel=registry.example/release hub=registry.example/release/pipeshub-ai mirror=registry.example:5000/mirror/pipeshub-ai
cat >>"$STUB_DIGESTS" <<DIG
$rel/pipeshub-ai:2.0.0 $rel/pipeshub-ai@$D1
$rel/pipeshub-sandbox:2.0.0 $rel/pipeshub-sandbox@$D2
$rel/pipeshub-ai:2.10.0-slim $rel/pipeshub-ai@$D2
$rel/pipeshub-ai:1.3.0 $rel/pipeshub-ai@$D2
$rel/pipeshub-ai:2.0.0-rc.1 $rel/pipeshub-ai@$D2
$rel/pipeshub-ai:latest $rel/pipeshub-ai@$D2
registry.example:5000/mirror/pipeshub-ai:2.0.0 registry.example:5000/mirror/pipeshub-ai@$D2
registry.example:5000/own/app:2.0.0 registry.example:5000/own/app@$D2
DIG
printf '%s\n' "$hub:2.0.0@$D1" >>"$STUB_SIGNED"
# args: app image, with_sandbox, PIPESHUB_IMAGE_VERIFY (none: unset) -> exit status, then the app pin of a run that goes on
# RETRY=true: with what the run before it refused.
unset_run() {
  ${RETRY:-false} || : >"$REFUSED_IMAGES_FILE"
  (
    unset PIPESHUB_IMAGE_VERIFY PIPESHUB_APP_PINNED
    [[ -z "${3:-}" ]] || PIPESHUB_IMAGE_VERIFY="$3"
    _APP_IMAGE="$1" _SANDBOX_IMAGE=$rel/pipeshub-sandbox:2.0.0 _REQUESTED_SOURCE_VARS=()
    pin_release_images "${PULLED:-true}" "$2" >"$TMP_ROOT/unset.out" 2>&1
    printf '0 %s' "$PIPESHUB_APP_PINNED"
  ) || printf 'refused'
}
is() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1"; printf "         expected: %s\n         got: %s\n" "$3" "$2"; fi; }
is "a signed release runs, pinned" "$(unset_run "$hub:2.0.0" false)" "0 $hub:2.0.0@$D1"
is "its unsigned sandbox stops the run" "$(unset_run "$hub:2.0.0" true)" "refused"
check "and the refusal names it" "$(cat "$TMP_ROOT/unset.out")" "Refusing to start PipesHub: the sandbox image $rel/pipeshub-sandbox:2.0.0@$D2"
is "a later slim release that does not verify is refused" "$(unset_run "$hub:2.10.0-slim" false)" "refused"
is "so is an unsigned mirror" "$(unset_run "$mirror:2.0.0" false)" "refused"
is "unless the operator sets warn" "$(unset_run "$mirror:2.0.0" false warn)" "0 $mirror:2.0.0@$D2"
is "a release from before signing runs with the warning" "$(unset_run "$hub:1.3.0" false)" "0 $hub:1.3.0@$D2"
check "which is said" "$(cat "$TMP_ROOT/unset.out")" "has no valid PipesHub release signature"
is "a pre-release may be unsigned" "$(unset_run "$hub:2.0.0-rc.1" false)" "0 $hub:2.0.0-rc.1@$D2"
is "a rolling tag has the default mode" "$(image_ref_verify_mode '' "$hub:latest")" "$IMAGE_VERIFY_DEFAULT"
is "an image of another name has its own versions" "$(unset_run registry.example:5000/own/app:2.0.0 false)" "0 registry.example:5000/own/app:2.0.0@$D2"
is "an image loaded here, with no registry digest, runs by tag" "$(unset_run "$hub:2.5.0" false)" "0 "
is "a mode that is set wins over the release" "$(image_ref_verify_mode off "$hub:2.0.0") $(image_ref_verify_mode require "$hub:1.3.0")" "off require"
is "a cached release runs unchecked with --no-pull" "$(PULLED=false unset_run "$hub:2.10.0-slim" false)" "0 $hub:2.10.0-slim@$D2"
: >"$STUB_LOG"
is "one that --no-pull had to fetch is checked" "$(PULLED=false _APP_PULLED=true unset_run "$hub:2.10.0-slim" false)" "refused"
check "and removed, so the next run does not find it cached" "$(cat "$STUB_LOG")" "docker image rm $hub:2.10.0-slim"
is "and its cached sandbox is not" "$(PULLED=false _APP_PULLED=true unset_run "$hub:2.0.0" true)" "0 $hub:2.0.0@$D1"
: >"$STUB_LOG"
is "a sandbox --no-pull had to fetch is checked" "$(PULLED=false _SANDBOX_PULLED=true unset_run "$hub:2.0.0" true)" "refused"
check "and removed" "$(cat "$STUB_LOG")" "docker image rm $rel/pipeshub-sandbox:2.0.0"
echo "== A refused image that stays on this machine is not run unchecked =="
is "a pulled release is refused" "$(unset_run "$hub:2.10.0-slim" false)" "refused"
is "the next run, which finds it cached, refuses it too" "$(RETRY=true PULLED=false unset_run "$hub:2.10.0-slim" false)" "refused"
is "another cached release still runs unchecked" "$(RETRY=true PULLED=false unset_run "$hub:2.0.0" false)" "0 $hub:2.0.0@$D1"
is "off still skips the check" "$(RETRY=true PULLED=false unset_run "$hub:2.10.0-slim" false off)" "0 $hub:2.10.0-slim@$D2"
cp "$STUB_SIGNED" "$TMP_ROOT/signed.before"; printf '%s\n' "$hub:2.10.0-slim@$D2" >>"$STUB_SIGNED"
is "once its signature is published it runs" "$(RETRY=true PULLED=false unset_run "$hub:2.10.0-slim" false)" "0 $hub:2.10.0-slim@$D2"
is "and is no longer listed" "$(cat "$REFUSED_IMAGES_FILE")" ""
cp "$TMP_ROOT/signed.before" "$STUB_SIGNED"
is "a cached sandbox that was refused is refused again" \
  "$(unset_run "$hub:2.0.0" true) $(RETRY=true PULLED=false unset_run "$hub:2.0.0" true)" "refused refused"
# A plain restart keeps the saved pin. args: saved pin, PIPESHUB_IMAGE_VERIFY (none: unset) -> runs|refused
kept_run() {
  ${RETRY:-false} || : >"$REFUSED_IMAGES_FILE"
  : >"$STUB_LOG"
  (
    unset PIPESHUB_IMAGE_VERIFY
    [[ -z "${2:-}" ]] || PIPESHUB_IMAGE_VERIFY="$2"
    check_kept_image "${LABEL:-app}" "$1" "${FETCHED:-false}" >"$TMP_ROOT/kept.out" 2>&1
    printf 'runs'
  ) || printf 'refused'
}
is "a restart runs its cached pin" "$(kept_run "$hub:2.10.0-slim@$D2")" "runs"
is "without a check" "$(cat "$STUB_LOG")" ""
is "a kept release that had to be fetched must verify" "$(FETCHED=true kept_run "$hub:2.10.0-slim@$D2")" "refused"
check "the refusal names it" "$(cat "$TMP_ROOT/kept.out")" "Refusing to start PipesHub: the app image $hub:2.10.0-slim@$D2"
check "and it is removed by its digest" "$(cat "$STUB_LOG")" "docker image rm $hub@$D2"
is "a signed one runs" "$(FETCHED=true kept_run "$hub:2.0.0@$D1")" "runs"
check "once its signature is checked" "$(cat "$TMP_ROOT/kept.out")" "Signature verified: app image $D1"
is "a fetched release from before signing runs" "$(FETCHED=true kept_run "$hub:1.3.0@$D2")" "runs"
check "with the warning" "$(cat "$TMP_ROOT/kept.out")" "has no valid PipesHub release signature"
is "warn lets a fetched release run" "$(FETCHED=true kept_run "$hub:2.10.0-slim@$D2" warn)" "runs"
is "a kept sandbox that had to be fetched must verify" "$(LABEL=sandbox FETCHED=true kept_run "$rel/pipeshub-sandbox:2.0.0@$D2")" "refused"
check "it is removed by its digest" "$(cat "$STUB_LOG")" "docker image rm $rel/pipeshub-sandbox@$D2"
is "where it could not be removed, the next restart refuses it" "$(RETRY=true LABEL=sandbox kept_run "$rel/pipeshub-sandbox:2.0.0@$D2")" "refused"
is "a cached sandbox runs as it is" "$(LABEL=sandbox kept_run "$rel/pipeshub-sandbox:2.0.0@$D2")" "runs"
is "require checks a cached pin too" "$(kept_run "$hub:2.10.0-slim@$D2" require)" "refused"
lacks "and leaves that image here" "$(cat "$STUB_LOG")" "image rm"
# Its migration image is tagged with the release too, so it must verify. PostgreSQL's own tag names no release.
printf '%s\n' "$rel/pipeshub-migrate:2.0.0 $rel/pipeshub-migrate@$P1" >>"$STUB_DIGESTS"
pg_run() { (IMAGE_TAG=2.0.0 PIPESHUB_MIGRATE_IMAGE="$rel/pipeshub-migrate" PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml; app_service_config() { [[ "$*" == "image postgres" ]] && echo $rel/postgres:17-9; }; unset_run "$hub:2.0.0" "$1"); }
printf '%s\n' "$rel/postgres:17-9 $rel/postgres@$D2" >>"$STUB_DIGESTS"
is "its unsigned migration image stops the run" "$(pg_run false)" "refused"
check "and the refusal names the migration image" "$(cat "$TMP_ROOT/unset.out")" "Refusing to start PipesHub: the migration image $rel/pipeshub-migrate:2.0.0@$P1"
is "so does a retry that finds it cached" "$(RETRY=true PULLED=false pg_run false)" "refused"
is "a restart that keeps its images knows it was refused" "$(app_service_config() { [[ "$2" == pipeshub-migrate ]] && echo "$rel/pipeshub-migrate:2.0.0@$P1"; }; pg_image_was_refused && echo yes)" "yes"
is "and not one that never was" "$(app_service_config() { echo "$hub:2.0.0@$D1"; }; pg_image_was_refused || echo no)" "no"
: >"$STUB_LOG"
is "a migration image --no-pull had to fetch is refused" "$(PULLED=false _PG_PULLED=true _MIGRATE_PULLED=true pg_run false)" "refused"
check "and removed" "$(cat "$STUB_LOG")" "docker image rm $rel/pipeshub-migrate:2.0.0"
printf '%s\n' "$rel/pipeshub-migrate:2.0.0@$P1" "$rel/pipeshub-sandbox:2.0.0@$D2" >>"$STUB_SIGNED"
is "PostgreSQL keeps the default mode beside signed images" "$(pg_run true)" "0 $hub:2.0.0@$D1"
check "with the warning" "$(cat "$TMP_ROOT/unset.out")" "The PostgreSQL image $rel/postgres:17-9@$D2 has no valid PipesHub release signature"

echo "== Compose runs the pinned references =="
compose="$(cat "$SCRIPT_DIR/../docker-compose.yml")"
check "app image" "$compose" 'image: ${PIPESHUB_APP_PINNED:-${PIPESHUB_IMAGE:-pipeshubai/pipeshub-ai}:${IMAGE_TAG:-latest}}'
check "sandbox image" "$compose" 'image: ${PIPESHUB_SANDBOX_PINNED:-${SANDBOX_DOCKER_IMAGE:-pipeshubai/pipeshub-sandbox:${IMAGE_TAG:-latest}}}'
check "migration image" "$compose" 'image: ${PIPESHUB_MIGRATE_PINNED:-${PIPESHUB_MIGRATE_IMAGE:-pipeshubai/pipeshub-migrate}:${IMAGE_TAG:-latest}}'
check_all="$(grep -hc 'image:.*pipeshub-migrate' "$SCRIPT_DIR/../docker-compose.yml" "$SCRIPT_DIR/../docker-compose.postgres-only.yml" | tr '\n' ' ')"
pinned="$(grep -hc 'image: ${PIPESHUB_MIGRATE_PINNED:-' "$SCRIPT_DIR/../docker-compose.yml" "$SCRIPT_DIR/../docker-compose.postgres-only.yml" | tr '\n' ' ')"
check "every service on it runs the pinned one" "$pinned" "$check_all"
check "the broker runs sandboxes from the pinned sandbox" "$compose" 'SANDBOX_DOCKER_IMAGE: ${PIPESHUB_SANDBOX_PINNED:-'
# R44STOP-FU-3: the proxy's broker profile lets the egress firewall's root helper run from that image alone.
proxy_block="$(awk '/^  docker-socket-proxy:/{g=1;next} g&&/^  [a-z]/{exit} g{print}' "$SCRIPT_DIR/../docker-compose.yml")"
check "the proxy holds the firewall helper to the pinned sandbox" "$proxy_block" 'SANDBOX_DOCKER_IMAGE: ${PIPESHUB_SANDBOX_PINNED:-${SANDBOX_DOCKER_IMAGE:-pipeshubai/pipeshub-sandbox:${IMAGE_TAG:-latest}}}'
inner="$(cat "$INSTALLER")"
check "the installer pins after every prebuilt pull" "$inner" 'pin_release_images "$_DO_PULL"'
check "the pull fetches the tag, not an old pin" "$inner" $'# The pull must fetch the tag, not the digest an earlier run pinned.\n    export PIPESHUB_APP_PINNED="" PIPESHUB_SANDBOX_PINNED=""'

if [[ "${IMAGE_SIG_LIVE:-}" == 1 ]]; then
  echo "== Live: a throwaway key, a local registry, a signed and a re-tagged unsigned image =="
  : "${COSIGN_BIN:?COSIGN_BIN}" "${CRANE_BIN:?CRANE_BIN}"
  live="$TMP_ROOT/live"; mkdir -p "$live/bin"
  ln -s "$COSIGN_BIN" "$live/bin/cosign"
  port=$((20000 + RANDOM % 20000))
  PORT=$port "$CRANE_BIN" registry serve --address "127.0.0.1:$port" >"$live/registry.log" 2>&1 &
  REGISTRY_PID=$!
  for _ in $(seq 1 50); do curl -fsS "http://127.0.0.1:$port/v2/" >/dev/null 2>&1 && break; kill -0 "$REGISTRY_PID" || break; sleep 0.1; done
  reg="127.0.0.1:$port"
  printf 'signed\n' >"$live/a.txt"; tar -C "$live" -cf "$live/a.tar" a.txt
  printf 'attacker\n' >"$live/b.txt"; tar -C "$live" -cf "$live/b.tar" b.txt
  "$CRANE_BIN" append --insecure -f "$live/a.tar" -t "$reg/pipeshubai/pipeshub-ai:9.9.9" >/dev/null
  good="$reg/pipeshubai/pipeshub-ai@$("$CRANE_BIN" digest --insecure "$reg/pipeshubai/pipeshub-ai:9.9.9")"
  (cd "$live" && COSIGN_PASSWORD=throwaway "$COSIGN_BIN" generate-key-pair >/dev/null 2>&1)
  COSIGN_PASSWORD=throwaway "$COSIGN_BIN" sign --yes --key "$live/cosign.key" --tlog-upload=false \
    --allow-insecure-registry "$good" >/dev/null 2>&1 && pass "a throwaway key signed the image" || fail "a throwaway key signed the image"
  "$CRANE_BIN" append --insecure -f "$live/b.tar" -t "$reg/pipeshubai/pipeshub-ai:9.9.9" >/dev/null
  bad="$reg/pipeshubai/pipeshub-ai@$("$CRANE_BIN" digest --insecure "$reg/pipeshubai/pipeshub-ai:9.9.9")"
  export COSIGN_ALLOW_INSECURE_REGISTRY=true
  ok=0; PATH="$live/bin:$PATH" PIPESHUB_IMAGE_PUBKEY="$live/cosign.pub" PIPESHUB_IMAGE_VERIFY_NO_TLOG=1 \
    verify_image_signature "$good" || ok=$?
  check "the signed digest verifies" "$ok" "0"
  ok=0; PATH="$live/bin:$PATH" PIPESHUB_IMAGE_PUBKEY="$live/cosign.pub" PIPESHUB_IMAGE_VERIFY_NO_TLOG=1 \
    _COSIGN_ERR="$live/err" verify_image_signature "$bad" || ok=$?
  check "the re-tagged unsigned image is refused" "$ok" "1"
  (cd "$live" && COSIGN_PASSWORD=other "$COSIGN_BIN" generate-key-pair --output-key-prefix other >/dev/null 2>&1)
  ok=0; PATH="$live/bin:$PATH" PIPESHUB_IMAGE_PUBKEY="$live/other.pub" PIPESHUB_IMAGE_VERIFY_NO_TLOG=1 \
    verify_image_signature "$good" || ok=$?
  check "a signature by another key is refused" "$ok" "1"
  out="$(PATH="$live/bin:$PATH" PIPESHUB_IMAGE_PUBKEY="$live/cosign.pub" PIPESHUB_IMAGE_VERIFY_NO_TLOG=1 \
    _COSIGN_ERR="$live/err" pin_release_image app "$bad" require true 2>&1)"; rc=$?
  check "install refuses the re-tagged image" "$rc" "1"
  check "with the plain refusal" "$out" "has no valid PipesHub release signature"
  rm -f "$live/cosign.key" "$live/other.key"
fi

printf "Results: %s passed, %s failed\n" "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
