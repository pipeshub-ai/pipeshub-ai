#!/usr/bin/env bash
# ==============================================================================
# Tests for bootstrap-first-run.sh — no Docker, no live instance.
# Run: bash deployment/docker-compose/tests/bootstrap_first_run_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BOOTSTRAP="$COMPOSE_DIR/bootstrap-first-run.sh"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

PASS_FILE="$TMP_ROOT/.pass"; FAIL_FILE="$TMP_ROOT/.fail"
: >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf "  ok   - %s\n" "$1"; echo x >>"$PASS_FILE"; }
fail() { printf "  FAIL - %s\n" "$1"; echo "$1" >>"$FAIL_FILE"; }

# Fixture PAT — must never appear on the script's stdout/stderr.
FIXTURE_PAT='phpat_eyJtestfixtureTokenNotForHumans'
export FIXTURE_PAT

# Sign-in tokens shaped like the server's JWTs (header.payload.signature); only the payload's scopes matter here.
fixture_jwt() {
  python3 -I -c 'import base64,json,sys
enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
print(enc({"alg": "HS256", "typ": "JWT"}) + "." + enc(json.loads(sys.argv[1])) + ".fixturesig")' "$1"
}
FIXTURE_EMAIL_JWT="$(fixture_jwt '{"email":"demo@example.com","scopes":["email:verified"]}')"
FIXTURE_MIXED_JWT="$(fixture_jwt '{"email":"demo@example.com","scopes":["email:verified","user:read"]}')"
FIXTURE_ORG_JWT="$(fixture_jwt '{"userId":"u1","orgId":"org1","email":"demo@example.com"}')"
export FIXTURE_EMAIL_JWT FIXTURE_MIXED_JWT FIXTURE_ORG_JWT

make_env() {
  local path="$1"
  cat >"$path" <<EOF
PIPESHUB_ORIGIN=http://localhost:3000
PIPESHUB_SETUP_TOKEN=fixture-setup-token-0123456789
PIPESHUB_ACCOUNT_EMAIL=demo@example.com
PIPESHUB_ACCOUNT_PASSWORD='ChangeMe1!'
PIPESHUB_ACCOUNT_FULL_NAME='Demo User'
PIPESHUB_ACCOUNT_TYPE=individual
  PIPESHUB_LLM_PROVIDER=ollama
PIPESHUB_LLM_MODEL=qwen3.5:2b
PIPESHUB_LLM_API_KEY='sk_test_llm_not_for_argv'
PIPESHUB_LLM_ENDPOINT=http://host.docker.internal:11434
EOF
}

make_fake_curl() {
  local bindir="$1"
  mkdir -p "$bindir"
  cat >"$bindir/curl" <<'EOF'
#!/usr/bin/env bash
method="GET"
url=""
hdr_out=""
body_out=""
data_file=""
config_file=""
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  case "${args[$i]}" in
    --config) config_file="${args[$((i+1))]}"; i=$((i+1)) ;;
    -X) method="${args[$((i+1))]}"; i=$((i+1)) ;;
    -D) hdr_out="${args[$((i+1))]}"; i=$((i+1)) ;;
    -o) body_out="${args[$((i+1))]}"; i=$((i+1)) ;;
    --data-binary)
      raw="${args[$((i+1))]}"; i=$((i+1))
      data_file="${raw#@}"
      ;;
    http://*|https://*) url="${args[$i]}" ;;
  esac
done
path="${url#*://}"
path="/${path#*/}"
path="${path#/}"
# url is origin + path; strip scheme+host
if [[ "$url" == *://* ]]; then
  path="${url#*://*/}"
  path="/${path}"
fi
# More reliable: everything after the origin port
if [[ "$url" =~ ^https?://[^/]+(/.*)$ ]]; then
  path="${BASH_REMATCH[1]}"
fi

mkdir -p "$(dirname "$CURL_LOG")"
{
  echo "METHOD=$method PATH=$path"
  echo "ARGS=${args[*]}"
  if [[ -n "$data_file" && -f "$data_file" ]]; then
    echo "BODY=$(tr -d '\n' <"$data_file")"
  fi
  # The header the script hands curl in its 0600 --config file (which token each call carries).
  if [[ -n "$config_file" && -f "$config_file" ]]; then
    echo "AUTH=$(tr -d '\n' <"$config_file")"
  fi
} >>"$CURL_LOG"

write_hdr() {
  printf 'HTTP/1.1 %s\n' "$1" >"$hdr_out"
  shift
  printf '%s\n' "$@" >>"$hdr_out"
  printf '\n' >>"$hdr_out"
}

case "$method $path" in
  "GET /api/v1/org/exists")
    write_hdr 200
    if [[ "${FAKE_ORG_EXISTS:-false}" == "true" ]]; then
      printf '{"exists":true}' >"$body_out"
    else
      printf '{"exists":false}' >"$body_out"
    fi
    printf '200'
    ;;
  "POST /api/v1/org")
    write_hdr 200
    printf '{"_id":"org1","accountType":"individual"}' >"$body_out"
    printf '200'
    ;;
  "POST /api/v1/userAccount/initAuth")
    write_hdr 200 "x-session-token: sess_test_token"
    printf '{"message":"Authentication initialized"}' >"$body_out"
    printf '200'
    ;;
  "POST /api/v1/userAccount/authenticate")
    write_hdr 200
    case "${FAKE_SIGN_IN:-session}" in
      # A server whose sign-in proves only the email, naming the organization to switch into (or not).
      email-verified) printf '{"accessToken":"%s","orgId":"org1"}' "$FIXTURE_EMAIL_JWT" >"$body_out" ;;
      email-verified-no-org) printf '{"accessToken":"%s"}' "$FIXTURE_EMAIL_JWT" >"$body_out" ;;
      mixed-scopes) printf '{"accessToken":"%s","orgId":"org1"}' "$FIXTURE_MIXED_JWT" >"$body_out" ;;
      *) printf '{"message":"Fully authenticated","accessToken":"jwt_test_access"}' >"$body_out" ;;
    esac
    printf '200'
    ;;
  "GET /api/v1/workspaces")
    write_hdr 200
    case "${FAKE_WORKSPACES:-one}" in
      none) printf '{"workspaces":[{"id":"other-org","isMember":false}]}' >"$body_out" ;;
      two) printf '{"workspaces":[{"id":"org1","isMember":true},{"id":"org2","isMember":true}]}' >"$body_out" ;;
      not-json) printf '<html>gateway</html>' >"$body_out" ;;
      array) printf '[]' >"$body_out" ;;
      *) printf '{"isPersonalEmail":false,"domainExists":true,"workspaces":[{"id":"other-org","isMember":false},{"id":"org1","isMember":true}]}' >"$body_out" ;;
    esac
    printf '200'
    ;;
  "POST /api/v1/auth/token/switch")
    if [[ "${FAKE_SWITCH:-ok}" == "refused" ]]; then
      write_hdr 403
      printf '{"message":"You are not a member of this organization"}' >"$body_out"
      printf '403'
      exit 0
    fi
    write_hdr 200
    case "${FAKE_SWITCH:-ok}" in
      email-verified) printf '{"accessToken":"%s"}' "$FIXTURE_EMAIL_JWT" >"$body_out" ;;
      not-json) printf '<html>gateway</html>' >"$body_out" ;;
      no-token) printf '{"refreshToken":"refresh_fixture"}' >"$body_out" ;;
      blank-token) printf '{"accessToken":" \\n\\t "}' >"$body_out" ;;
      *) printf '{"accessToken":"%s","refreshToken":"refresh_fixture"}' "$FIXTURE_ORG_JWT" >"$body_out" ;;
    esac
    printf '200'
    ;;
  "POST /api/v1/configurationManager/ai-models/providers")
    write_hdr 200
    printf '{"ok":true}' >"$body_out"
    printf '200'
    ;;
  "POST /api/v1/personal-access-tokens")
    write_hdr 201
    printf '{"message":"ok","token":{"id":"t1","name":"agent-bootstrap","accessToken":"%s"}}' "${FIXTURE_PAT}" >"$body_out"
    printf '201'
    ;;
  "GET /api/v1/configurationManager/ai-models/registry?capability=embedding")
    write_hdr 200
    printf '{"success":true,"providers":[{"providerId":"default","modelName":"BAAI/bge-large-en-v1.5"}]}' >"$body_out"
    printf '200'
    ;;
  "PUT /api/v1/org/onboarding-status")
    write_hdr 200
    printf '{"status":"configured"}' >"$body_out"
    printf '200'
    ;;
  "POST /api/v1/connectors/")
    write_hdr 200
    printf '{"success":true,"connector":{"connectorId":"demo-conn-1","connectorType":"Demo"}}' >"$body_out"
    printf '200'
    ;;
  "PUT /api/v1/connectors/demo-conn-1/config")
    write_hdr 200
    printf '{"success":true}' >"$body_out"
    printf '200'
    ;;
  "POST /api/v1/connectors/demo-conn-1/toggle")
    write_hdr 200
    printf '{"success":true}' >"$body_out"
    printf '200'
    ;;
  "POST /api/v1/users/")
    write_hdr 201
    printf '{"_id":"u1","email":"persona@example.com"}' >"$body_out"
    printf '201'
    ;;
  *)
    write_hdr 500
    printf '{"error":"unexpected %s %s"}' "$method" "$path" >"$body_out"
    printf '500'
    ;;
esac
EOF
  chmod +x "$bindir/curl"
}

echo "== syntax =="
if bash -n "$BOOTSTRAP"; then
  pass "bash -n bootstrap-first-run.sh"
else
  fail "bash -n bootstrap-first-run.sh"
fi

echo "== refuses public origin =="
envf="$TMP_ROOT/public.env"
make_env "$envf"
# override origin
printf '\nPIPESHUB_ORIGIN=https://example.com\n' >>"$envf"
out="$TMP_ROOT/public.out"
if "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/should-not-exist" >"$out" 2>&1; then
  fail "public origin should fail"
else
  if grep -q "not loopback/private" "$out"; then
    pass "public origin refused"
  else
    fail "public origin error message"
    cat "$out"
  fi
fi
if [[ -e "$TMP_ROOT/should-not-exist" ]]; then
  fail "token file must not be created on origin reject"
else
  pass "no token file on origin reject"
fi
if grep -F "$FIXTURE_PAT" "$out" >/dev/null; then
  fail "fixture PAT leaked on origin reject"
else
  pass "no PAT on origin-reject stderr/stdout"
fi

echo "== refuses non-local HTTP even with ALLOW_NONLOCAL =="
envf="$TMP_ROOT/nonlocal-http.env"
make_env "$envf"
printf '\nPIPESHUB_ORIGIN=http://example.com\nPIPESHUB_ALLOW_NONLOCAL=1\n' >>"$envf"
out="$TMP_ROOT/nonlocal-http.out"
if "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/should-not-exist-http" >"$out" 2>&1; then
  fail "non-local HTTP should fail"
else
  if grep -q "must use https" "$out"; then
    pass "non-local HTTP refused"
  else
    fail "non-local HTTP error message"
    cat "$out"
  fi
fi
if [[ -e "$TMP_ROOT/should-not-exist-http" ]]; then
  fail "token file must not be created on non-local HTTP reject"
else
  pass "no token file on non-local HTTP reject"
fi

echo "== refuses existing org =="
bindir="$TMP_ROOT/bin-exists"
CURL_LOG="$TMP_ROOT/exists.log"; export CURL_LOG
make_fake_curl "$bindir"
envf="$TMP_ROOT/exists.env"; make_env "$envf"
out="$TMP_ROOT/exists.out"
if FAKE_ORG_EXISTS=true PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/nope-exists" >"$out" 2>&1; then
  fail "existing org should fail"
else
  if grep -q "already has an org" "$out"; then
    pass "existing org refused"
  else
    fail "existing org error message"
    cat "$out"
  fi
fi

echo "== needs the setup token =="
bindir="$TMP_ROOT/bin-no-token"
CURL_LOG="$TMP_ROOT/no-token.log"; export CURL_LOG
: >"$CURL_LOG"
make_fake_curl "$bindir"
envf="$TMP_ROOT/no-token.env"; make_env "$envf"
grep -v '^PIPESHUB_SETUP_TOKEN=' "$envf" >"$envf.tmp" && mv "$envf.tmp" "$envf"
out="$TMP_ROOT/no-token.out"
if env -u PIPESHUB_SETUP_TOKEN PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/nope-token" >"$out" 2>&1; then
  fail "missing setup token should fail"
elif grep -q "PIPESHUB_SETUP_TOKEN is required" "$out" && ! grep -q "METHOD=POST" "$CURL_LOG"; then
  pass "missing setup token refused before anything is posted"
else
  fail "missing setup token error"
  cat "$out"
fi

echo "== a setup token the app would refuse is refused before any request =="
bindir="$TMP_ROOT/bin-token-cases"
CURL_LOG="$TMP_ROOT/token-cases.log"; export CURL_LOG
make_fake_curl "$bindir"
envf="$TMP_ROOT/token-cases.env"; make_env "$envf"
out="$TMP_ROOT/token-cases.out"
while IFS= read -r -d '' name && IFS= read -r -d '' value && IFS= read -r -d '' fault; do
  : >"$CURL_LOG"
  # The instance says it has an organisation, so a token that passes stops the script right after.
  if FAKE_ORG_EXISTS=true PIPESHUB_SETUP_TOKEN="$value" PATH="$bindir:$PATH" \
    "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/nope-case" >"$out" 2>&1; then
    fail "bootstrap: $name"
  elif [[ -n "$fault" ]] && grep -q "$fault" "$out" && [[ ! -s "$CURL_LOG" ]]; then
    pass "bootstrap: $name"
  elif [[ -z "$fault" ]] && grep -q "already has an org" "$out"; then
    pass "bootstrap: $name"
  else
    fail "bootstrap: $name"
    cat "$out"
  fi
done < <(python3 -I -c 'import json,sys
for c in json.load(open(sys.argv[1], encoding="utf-8")):
    sys.stdout.buffer.write("".join(c[k] + "\0" for k in ("name", "value", "fault")).encode())' "$(dirname "$BOOTSTRAP")/../tests/setup-token-cases.json")

# The same cases from --env-file: what the file's loader strips is what the app strips.
while IFS= read -r -d '' name && IFS= read -r -d '' value && IFS= read -r -d '' fault; do
  [[ -n "$fault" && "$value" != *$'\n'* && "$value" != *$'\r'* ]] || continue
  : >"$CURL_LOG"
  grep -v '^PIPESHUB_SETUP_TOKEN=' "$envf" >"$envf.case"
  printf 'PIPESHUB_SETUP_TOKEN=%s\n' "$value" >>"$envf.case"
  if env -u PIPESHUB_SETUP_TOKEN FAKE_ORG_EXISTS=true PATH="$bindir:$PATH" \
    "$BOOTSTRAP" --env-file "$envf.case" --token-file "$TMP_ROOT/nope-case" >"$out" 2>&1; then
    fail "bootstrap, env file: $name"
  elif grep -q "$fault" "$out" && [[ ! -s "$CURL_LOG" ]]; then
    pass "bootstrap, env file: $name"
  else
    fail "bootstrap, env file: $name"
    cat "$out"
  fi
done < <(python3 -I -c 'import json,sys
for c in json.load(open(sys.argv[1], encoding="utf-8")):
    sys.stdout.buffer.write("".join(c[k] + "\0" for k in ("name", "value", "fault")).encode())' "$(dirname "$BOOTSTRAP")/../tests/setup-token-cases.json")

echo "== happy path writes PAT to a file =="
bindir="$TMP_ROOT/bin-ok"
CURL_LOG="$TMP_ROOT/ok.log"; export CURL_LOG
: >"$CURL_LOG"
make_fake_curl "$bindir"
envf="$TMP_ROOT/ok.env"; make_env "$envf"
token="$TMP_ROOT/token"
out="$TMP_ROOT/ok.out"
if PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$token" >"$out" 2>&1; then
  pass "happy path exit 0"
else
  fail "happy path exit 0"
  cat "$out"
fi

if grep -F "$FIXTURE_PAT" "$out" >/dev/null; then
  fail "PAT must not appear on stdout/stderr"
  cat "$out"
else
  pass "PAT absent from stdout/stderr"
fi

if [[ -f "$token" ]]; then
  mode="$(stat -c '%a' "$token" 2>/dev/null || stat -f '%OLp' "$token")"
  if [[ "$mode" == "600" ]]; then
    pass "token file mode 600"
  else
    fail "token file mode (got $mode)"
  fi
  if [[ "$(cat "$token")" == "$FIXTURE_PAT" ]]; then
    pass "token file contains PAT only"
  else
    fail "token file contents"
  fi
else
  fail "token file created"
fi

if grep -q 'Do not cat' "$out"; then
  pass "success copy tells the operator not to cat the file"
else
  fail "success copy missing cat warning"
fi

log="$(cat "$CURL_LOG")"
for needle in \
  "METHOD=GET PATH=/api/v1/org/exists" \
  "METHOD=POST PATH=/api/v1/org" \
  "METHOD=POST PATH=/api/v1/userAccount/initAuth" \
  "METHOD=POST PATH=/api/v1/userAccount/authenticate" \
  "METHOD=POST PATH=/api/v1/configurationManager/ai-models/providers" \
  "METHOD=POST PATH=/api/v1/personal-access-tokens" \
  "METHOD=PUT PATH=/api/v1/org/onboarding-status" \
  "METHOD=GET PATH=/api/v1/configurationManager/ai-models/registry"
 do
  if grep -q "$needle" "$CURL_LOG"; then
    pass "called $needle"
  else
    fail "called $needle"
  fi
done

if grep -q 'BODY={"setupToken":"fixture-setup-token-0123456789"' "$CURL_LOG"; then
  pass "org body carries the setup token"
else
  fail "org body carries the setup token"
fi
if grep '^ARGS=' "$CURL_LOG" | grep 'fixture-setup-token' >/dev/null || grep -q 'fixture-setup-token' "$out"; then
  fail "setup token must not reach argv or the output"
else
  pass "setup token absent from argv and output"
fi
if grep -q '"accountType":"individual"' "$CURL_LOG"; then
  pass "org body includes accountType"
else
  fail "org body includes accountType"
fi
if grep -q '"modelType":"embedding","provider":"default","configuration":{"model":"BAAI/bge-large-en-v1.5"}' "$CURL_LOG"; then
  pass "built-in embedding model saved"
else
  fail "built-in embedding model saved"
fi
if grep -q '"status":"configured"' "$CURL_LOG"; then
  pass "onboarding status configured"
else
  fail "onboarding status configured"
fi
if grep -q '"semantic:write"' "$CURL_LOG"; then
  pass "PAT create sends agent scopes"
else
  fail "PAT create sends agent scopes"
fi
if grep -q '"provider":"ollama"' "$CURL_LOG"; then
  pass "LLM provider ollama"
else
  fail "LLM provider ollama"
fi

if grep -q "PATH=/api/v1/auth/token/switch" "$CURL_LOG" || grep -q "PATH=/api/v1/workspaces" "$CURL_LOG"; then
  fail "a session token from sign-in is used as it is (no token switch)"
else
  pass "a session token from sign-in is used as it is (no token switch)"
fi
if grep -A3 'METHOD=POST PATH=/api/v1/configurationManager/ai-models/providers' "$CURL_LOG" | grep '^AUTH=header = "Authorization: Bearer jwt_test_access"' >/dev/null; then
  pass "LLM added with the sign-in token"
else
  fail "LLM added with the sign-in token"
fi

echo "== an email-verified sign-in token is switched for the organization's token =="
for mode in email-verified email-verified-no-org; do
  bindir="$TMP_ROOT/bin-$mode"
  CURL_LOG="$TMP_ROOT/$mode.log"; export CURL_LOG
  : >"$CURL_LOG"
  make_fake_curl "$bindir"
  envf="$TMP_ROOT/$mode.env"; make_env "$envf"
  out="$TMP_ROOT/$mode.out"
  if FAKE_SIGN_IN="$mode" PATH="$bindir:$PATH" \
    "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-$mode" >"$out" 2>&1; then
    pass "$mode: exit 0"
  else
    fail "$mode: exit 0"
    cat "$out"
  fi
  if grep -A3 'METHOD=POST PATH=/api/v1/auth/token/switch' "$CURL_LOG" | grep '^BODY={"orgId":"org1"}' >/dev/null \
     && grep -A3 'METHOD=POST PATH=/api/v1/auth/token/switch' "$CURL_LOG" | grep -F "AUTH=header = \"Authorization: Bearer $FIXTURE_EMAIL_JWT\"" >/dev/null; then
    pass "$mode: switched into org1 with the email-verified token"
  else
    fail "$mode: switched into org1 with the email-verified token"
  fi
  if [[ "$mode" == "email-verified-no-org" ]]; then
    if grep -q 'METHOD=GET PATH=/api/v1/workspaces' "$CURL_LOG"; then
      pass "$mode: the organization is found in the account's workspaces"
    else
      fail "$mode: the organization is found in the account's workspaces"
    fi
  elif grep -q 'METHOD=GET PATH=/api/v1/workspaces' "$CURL_LOG"; then
    fail "$mode: the orgId sign-in named is used without listing workspaces"
  else
    pass "$mode: the orgId sign-in named is used without listing workspaces"
  fi
  # Every call after the switch carries the organization's token, never the email-verified one.
  after_switch="$(awk '/^METHOD=/ && seen { on = 1 } /^METHOD=POST PATH=\/api\/v1\/auth\/token\/switch/ { seen = 1 } on' "$CURL_LOG")"
  calls="$(printf '%s\n' "$after_switch" | grep -c '^METHOD=' || true)"
  with_org_token="$(printf '%s\n' "$after_switch" | grep -cxF "AUTH=header = \"Authorization: Bearer $FIXTURE_ORG_JWT\"" || true)"
  if [[ "$calls" -gt 0 && "$with_org_token" == "$calls" ]] \
     && printf '%s\n' "$after_switch" | grep '^METHOD=POST PATH=/api/v1/configurationManager/ai-models/providers' >/dev/null \
     && printf '%s\n' "$after_switch" | grep '^METHOD=POST PATH=/api/v1/personal-access-tokens' >/dev/null; then
    pass "$mode: LLM, PAT and the rest use the organization's token"
  else
    fail "$mode: LLM, PAT and the rest use the organization's token"
  fi
  if [[ "$(cat "$TMP_ROOT/token-$mode" 2>/dev/null)" == "$FIXTURE_PAT" ]]; then
    pass "$mode: PAT written"
  else
    fail "$mode: PAT written"
  fi
  if grep -qF -e "$FIXTURE_EMAIL_JWT" -e "$FIXTURE_ORG_JWT" "$out" || grep '^ARGS=' "$CURL_LOG" | grep -F -e "$FIXTURE_EMAIL_JWT" -e "$FIXTURE_ORG_JWT" >/dev/null; then
    fail "$mode: sign-in tokens stay off the output and curl argv"
  else
    pass "$mode: sign-in tokens stay off the output and curl argv"
  fi
done

echo "== a token with more scopes than email:verified is used as it is =="
bindir="$TMP_ROOT/bin-mixed"
mixed_log="$TMP_ROOT/mixed.log"; : >"$mixed_log"
make_fake_curl "$bindir"
envf="$TMP_ROOT/mixed.env"; make_env "$envf"
if CURL_LOG="$mixed_log" FAKE_SIGN_IN=mixed-scopes PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-mixed" >"$TMP_ROOT/mixed.out" 2>&1 \
  && ! grep -q -e "PATH=/api/v1/auth/token/switch" -e "PATH=/api/v1/workspaces" "$mixed_log"; then
  pass "a token with more scopes is not switched"
else
  fail "a token with more scopes is not switched"
  cat "$TMP_ROOT/mixed.out"
fi
for call in configurationManager/ai-models/providers personal-access-tokens; do
  if grep -A3 "^METHOD=POST PATH=/api/v1/$call\$" "$mixed_log" | grep -xF "AUTH=header = \"Authorization: Bearer $FIXTURE_MIXED_JWT\"" >/dev/null; then
    pass "a token with more scopes: POST /api/v1/$call carries the sign-in token"
  else
    fail "a token with more scopes: POST /api/v1/$call carries the sign-in token"
  fi
done

echo "== a token switch that cannot finish stops the script =="
# case name | sign-in | workspaces | switch | message
while IFS='|' read -r name sign_in spaces switch message; do
  bindir="$TMP_ROOT/bin-$name"
  log="$TMP_ROOT/$name.log"; : >"$log"
  make_fake_curl "$bindir"
  envf="$TMP_ROOT/$name.env"; make_env "$envf"
  out="$TMP_ROOT/$name.out"
  if CURL_LOG="$log" FAKE_SIGN_IN="$sign_in" FAKE_WORKSPACES="$spaces" FAKE_SWITCH="$switch" PATH="$bindir:$PATH" \
    "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-$name" >"$out" 2>&1 </dev/null; then
    fail "$name: refused"
  elif grep -qF "$message" "$out" && ! grep -q "Traceback" "$out"; then
    pass "$name: refused with a clear message"
  else
    fail "$name: refused with a clear message"
    cat "$out"
  fi
  if [[ -e "$TMP_ROOT/token-$name" ]] || grep -q "PATH=/api/v1/configurationManager/ai-models/providers" "$log"; then
    fail "$name: no organization call and no token file"
  else
    pass "$name: no organization call and no token file"
  fi
  # A switch that fails stops the script at once: the switch is the last call made.
  if [[ "$switch" != "ok" ]]; then
    if [[ "$(grep '^METHOD=' "$log" | tail -n 1)" == "METHOD=POST PATH=/api/v1/auth/token/switch" ]]; then
      pass "$name: no call after the switch"
    else
      fail "$name: no call after the switch"
    fi
  fi
done <<'CASES'
no-member-workspace|email-verified-no-org|none|ok|no single organization to switch into
two-member-workspaces|email-verified-no-org|two|ok|no single organization to switch into
workspaces-not-json|email-verified-no-org|not-json|ok|no single organization to switch into
workspaces-array|email-verified-no-org|array|ok|no single organization to switch into
switch-refused|email-verified|one|refused|HTTP 403 on POST /api/v1/auth/token/switch
switch-email-token|email-verified|one|email-verified|token switch returned another email-verified token
switch-not-json|email-verified|one|not-json|token switch did not return accessToken
switch-no-token|email-verified|one|no-token|token switch did not return accessToken
switch-blank-token|email-verified|one|blank-token|token switch returned an empty accessToken
CASES

echo "== demo data is opt-in =="
if grep -q "PATH=/api/v1/connectors" "$CURL_LOG"; then
  fail "no connector calls without PIPESHUB_DEMO_DATA"
else
  pass "no connector calls without PIPESHUB_DEMO_DATA"
fi

echo "== PIPESHUB_DEMO_DATA=1 creates and syncs the Demo connector =="
bindir="$TMP_ROOT/bin-demo"
CURL_LOG="$TMP_ROOT/demo.log"; export CURL_LOG
: >"$CURL_LOG"
make_fake_curl "$bindir"
envf="$TMP_ROOT/demo.env"; make_env "$envf"
printf '\nPIPESHUB_DEMO_DATA=1\n' >>"$envf"
out="$TMP_ROOT/demo.out"
if PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-demo" >"$out" 2>&1; then
  pass "demo path exit 0"
else
  fail "demo path exit 0"
  cat "$out"
fi
for needle in \
  "METHOD=POST PATH=/api/v1/connectors/" \
  "METHOD=PUT PATH=/api/v1/connectors/demo-conn-1/config" \
  "METHOD=POST PATH=/api/v1/connectors/demo-conn-1/toggle"
 do
  if grep -q "$needle" "$CURL_LOG"; then
    pass "called $needle"
  else
    fail "called $needle"
  fi
done
if grep -q '"connectorType":"Demo"' "$CURL_LOG" && grep -q '"scope":"team"' "$CURL_LOG"; then
  pass "Demo connector created as a team connector"
else
  fail "Demo connector created as a team connector"
fi
for system in GitHub Jira Slack "Google Drive" ServiceNow Zendesk Confluence Gmail Salesforce Linear; do
  if grep -q "\"instanceName\":\"Acme Corp demo data:.*${system}" "$CURL_LOG"; then
    pass "Demo connector name lists $system"
  else
    fail "Demo connector name lists $system"
  fi
done
if grep -q '"type":"sync"' "$CURL_LOG"; then
  pass "sync toggled on"
else
  fail "sync toggled on"
fi
if grep -q 'Demo data' "$out"; then
  pass "success copy mentions the demo data"
else
  fail "success copy mentions the demo data"
fi

echo "== personas need a business account =="
bindir="$TMP_ROOT/bin-persona-indiv"
CURL_LOG="$TMP_ROOT/persona-indiv.log"; export CURL_LOG
make_fake_curl "$bindir"
envf="$TMP_ROOT/persona-indiv.env"; make_env "$envf"
printf '\nPIPESHUB_DEMO_DATA=1\nPIPESHUB_DEMO_PERSONAS=1\nPIPESHUB_DEMO_PASSWORD=Persona1!\n' >>"$envf"
out="$TMP_ROOT/persona-indiv.out"
if PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-persona-indiv" >"$out" 2>&1; then
  fail "personas on an individual account should be refused"
else
  if grep -q "needs PIPESHUB_ACCOUNT_TYPE=business" "$out" && ! grep -q "METHOD=" "$CURL_LOG" 2>/dev/null; then
    pass "personas refused on individual account before any request"
  else
    fail "personas refused on individual account before any request"
    cat "$out"
  fi
fi

echo "== a persona password the server would refuse is refused before any request =="
long_pw="Aa1!$(printf 'x%.0s' $(seq 1 70))"   # meets every rule except the 72-byte cap
# Strong-looking, but the server's JavaScript "." stops at a line separator (U+2028).
sep_pw="Persona1!$(printf '\342\200\250')tail"
for case in "weak:weakpass" "long:$long_pw" "separator:$sep_pw"; do
  label="${case%%:*}"; pw="${case#*:}"
  bindir="$TMP_ROOT/bin-persona-pw-$label"
  CURL_LOG="$TMP_ROOT/persona-pw-$label.log"; export CURL_LOG
  : >"$CURL_LOG"
  make_fake_curl "$bindir"
  envf="$TMP_ROOT/persona-pw-$label.env"; make_env "$envf"
  printf '\nPIPESHUB_ACCOUNT_TYPE=business\nPIPESHUB_REGISTERED_NAME=Acme\nPIPESHUB_DEMO_DATA=1\nPIPESHUB_DEMO_PERSONAS=1\nPIPESHUB_DEMO_PASSWORD=%s\n' "$pw" >>"$envf"
  out="$TMP_ROOT/persona-pw-$label.out"
  if PATH="$bindir:$PATH" \
    "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-persona-pw-$label" >"$out" 2>&1; then
    fail "$label persona password should be refused"
  elif grep -q "PIPESHUB_DEMO_PASSWORD needs" "$out" && ! grep -q "METHOD=" "$CURL_LOG" 2>/dev/null \
       && ! grep -qF -- "$pw" "$out"; then
    pass "$label persona password refused before any request, without echoing it"
  else
    fail "$label persona password refused before any request, without echoing it"
    cat "$out"
  fi
done

echo "== PIPESHUB_DEMO_PERSONAS=1 creates the sign-in personas before the connector =="
bindir="$TMP_ROOT/bin-persona"
CURL_LOG="$TMP_ROOT/persona.log"; export CURL_LOG
: >"$CURL_LOG"
make_fake_curl "$bindir"
envf="$TMP_ROOT/persona.env"; make_env "$envf"
printf '\nPIPESHUB_ACCOUNT_TYPE=business\nPIPESHUB_REGISTERED_NAME=Acme\nPIPESHUB_DEMO_DATA=1\nPIPESHUB_DEMO_PERSONAS=1\nPIPESHUB_DEMO_PASSWORD=Persona1!\n' >>"$envf"
out="$TMP_ROOT/persona.out"
if PATH="$bindir:$PATH" \
  "$BOOTSTRAP" --env-file "$envf" --token-file "$TMP_ROOT/token-persona" >"$out" 2>&1; then
  pass "persona path exit 0"
else
  fail "persona path exit 0"
  cat "$out"
fi
if [[ "$(grep -c 'METHOD=POST PATH=/api/v1/users/' "$CURL_LOG")" == "5" ]]; then
  pass "five persona users created"
else
  fail "five persona users created"
fi
if grep -q 'Personas: alice@acme-demo.example, bob@acme-demo.example, chioma@acme-demo.example, raj@acme-demo.example, tobias@acme-demo.example can sign in' "$out" \
   && grep -q 'pricing strategy for 2026?" — only Bob' "$out"; then
  pass "closing hint names every persona and the restricted question"
else
  fail "closing hint names every persona and the restricted question"
fi
if grep -q '"email":"alice@acme-demo.example"' "$CURL_LOG" && grep -q '"email":"bob@acme-demo.example"' "$CURL_LOG" \
   && grep -q '"fullName":"Alice Chen"' "$CURL_LOG" && grep -q '"password":"Persona1!"' "$CURL_LOG"; then
  pass "personas carry fixture emails, full names and the starting password"
else
  fail "personas carry fixture emails, full names and the starting password"
fi
users_line="$(grep -n 'METHOD=POST PATH=/api/v1/users/' "$CURL_LOG" | sed -n 1p | cut -d: -f1)"
conn_line="$(grep -n 'METHOD=POST PATH=/api/v1/connectors/' "$CURL_LOG" | sed -n 1p | cut -d: -f1)"
if [[ -n "$users_line" && -n "$conn_line" && "$users_line" -lt "$conn_line" ]]; then
  pass "personas created before the connector sync"
else
  fail "personas created before the connector sync"
fi
if grep -q 'Persona1!' "$out"; then
  fail "persona password must not appear on stdout/stderr"
else
  pass "persona password absent from stdout/stderr"
fi
if grep -q 'ARGS=.*Persona1!' "$CURL_LOG"; then
  fail "persona password must stay off curl argv"
else
  pass "persona password off curl argv"
fi

echo "== secrets stay off curl argv =="
args_only="$(grep '^ARGS=' "$CURL_LOG" || true)"
for secret in 'ChangeMe1!' 'jwt_test_access' 'sess_test_token' 'sk_test_llm_not_for_argv'; do
  if printf '%s\n' "$args_only" | grep -F -- "$secret" >/dev/null; then
    fail "secret on curl argv ($secret)"
  else
    pass "secret off curl argv ($secret)"
  fi
done

echo
pass_n=$(wc -c <"$PASS_FILE" | tr -d ' ')
fail_n=$(wc -l <"$FAIL_FILE" | tr -d ' ')
echo "passed=$pass_n failed=$fail_n"
if [[ "$fail_n" != "0" ]]; then
  echo "failures:"
  cat "$FAIL_FILE"
  exit 1
fi
exit 0
