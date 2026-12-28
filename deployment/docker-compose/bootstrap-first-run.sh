#!/usr/bin/env bash
# ==============================================================================
# PipesHub — first-run from a terminal
# ==============================================================================
# For an *empty* instance only. Creates the first org, logs in, configures
# an LLM, mints a PAT, and writes that PAT to --token-file. Never prints
# the secret. Run this script instead of curling the same APIs from an
# agent transcript (PAT create returns the token in JSON).
#
# Does:
#   1. POST /api/v1/org                         (first org; needs the setup token)
#   2. POST /api/v1/userAccount/initAuth        (x-session-token response header)
#   3. POST /api/v1/userAccount/authenticate    (password; session JWT)
#      then, if that token is scoped to email:verified only:
#      POST /api/v1/auth/token/switch           (the organization's token)
#   4. POST /api/v1/configurationManager/ai-models/providers   (LLM)
#   5. POST /api/v1/personal-access-tokens      (secret → --token-file only)
#   6. PUT  /api/v1/org/onboarding-status       { status: configured }
#      then adds the built-in embedding model, which uploads and connectors need
#   7. PIPESHUB_DEMO_DATA=1 only: create the bundled "Demo" connector (the
#      Acme Corp sample company) and start its sync, so the instance has
#      something to search before any real source is connected. With
#      PIPESHUB_DEMO_PERSONAS=1 as well, first create the sample employees
#      who can sign in (DEMO_SIGN_IN below) with PIPESHUB_DEMO_PASSWORD.
#
# Does not:
#   - Connect Slack / Drive / Jira (browser OAuth)
#   - Print, log, or echo the PAT, password, or LLM key
#   - Pass those secrets on process argv (use env or a 0600 curl --config file)
#   - Accept a token as a CLI argument
#
# Requires: bash, curl, python3, an empty instance (GET /api/v1/org/exists
# is {exists:false}). Origin must be loopback / private unless you set
# PIPESHUB_ALLOW_NONLOCAL=1.
#
# Usage:
#   ./bootstrap-first-run.sh --env-file ./bootstrap-first-run.env \
#       --token-file "$HOME/.config/pipeshub/token"
# ==============================================================================
set -euo pipefail
# Never dump secrets if someone runs `bash -x`.
set +x
unset HISTFILE || true

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ENV_FILE=""
TOKEN_FILE=""
ORIGIN=""

usage() {
  cat <<'EOF'
Usage: bootstrap-first-run.sh --env-file PATH --token-file PATH

  --env-file PATH     gitignored env file (see bootstrap-first-run.env.example)
  --token-file PATH   write the PAT here (mode 0600). The file is created
                      and must not already exist. Do not cat this file.
  --origin URL        override PIPESHUB_ORIGIN from the env file
  --help              this message

Environment (also accepted in --env-file):
  PIPESHUB_ORIGIN              default http://localhost:3000
  PIPESHUB_SETUP_TOKEN         required: the instance's one-time setup token (the
                               installer prints it and saves it in .env)
  PIPESHUB_ACCOUNT_EMAIL
  PIPESHUB_ACCOUNT_PASSWORD    complexity: 8+ with upper, lower, digit, special
  PIPESHUB_ACCOUNT_FULL_NAME
  PIPESHUB_ACCOUNT_TYPE        individual | business  (default individual)
  PIPESHUB_REGISTERED_NAME     required when account type is business
  PIPESHUB_LLM_PROVIDER        e.g. ollama, openAI, anthropic, gemini
  PIPESHUB_LLM_MODEL
  PIPESHUB_LLM_API_KEY         required except ollama / openAICompatible-with-endpoint
  PIPESHUB_LLM_ENDPOINT        ollama default http://host.docker.internal:11434
  PIPESHUB_LLM_DEPLOYMENT      azureOpenAI only: the deployment name
  PIPESHUB_DEMO_DATA           1 to load the Acme Corp demo data (Demo connector)
  PIPESHUB_DEMO_PERSONAS       1 to also create the demo's sign-in users
                               (needs DEMO_DATA=1, a business account, and
                               PIPESHUB_DEMO_PASSWORD; same complexity rule)
  PIPESHUB_DEMO_PASSWORD       starting password for the demo personas
  PIPESHUB_ALLOW_NONLOCAL      1 to skip the loopback/private-host check
  PIPESHUB_BOOTSTRAP_CURL      curl binary (tests inject a fake)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    --token-file) TOKEN_FILE="${2:-}"; shift 2 ;;
    --origin) ORIGIN="${2:-}"; shift 2 ;;
    --help|-h) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

die() { echo "bootstrap-first-run: $*" >&2; exit 1; }

need_bin() {
  command -v "$1" >/dev/null 2>&1 || die "missing required binary: $1"
}
need_bin python3
CURL_BIN="${PIPESHUB_BOOTSTRAP_CURL:-curl}"
need_bin "$CURL_BIN"

[[ -n "$ENV_FILE" ]] || die "--env-file is required"
[[ -f "$ENV_FILE" ]] || die "env file not found: $ENV_FILE"
[[ -n "$TOKEN_FILE" ]] || die "--token-file is required"
[[ "$TOKEN_FILE" != "-" && "$TOKEN_FILE" != "/dev/stdout" && "$TOKEN_FILE" != "/dev/stderr" ]] \
  || die "--token-file must be a real file path, not stdout"
[[ ! -e "$TOKEN_FILE" ]] || die "--token-file already exists: $TOKEN_FILE (refusing to overwrite)"

# Load KEY=VALUE lines for known keys only. No `source`, no `eval`.
load_env_file() {
  python3 - "$1" <<'PY'
import os, sys
allowed = {
    "PIPESHUB_ORIGIN",
    "PIPESHUB_SETUP_TOKEN",
    "PIPESHUB_ACCOUNT_EMAIL",
    "PIPESHUB_ACCOUNT_PASSWORD",
    "PIPESHUB_ACCOUNT_FULL_NAME",
    "PIPESHUB_ACCOUNT_TYPE",
    "PIPESHUB_REGISTERED_NAME",
    "PIPESHUB_LLM_PROVIDER",
    "PIPESHUB_LLM_MODEL",
    "PIPESHUB_LLM_API_KEY",
    "PIPESHUB_LLM_ENDPOINT",
    "PIPESHUB_LLM_DEPLOYMENT",
    "PIPESHUB_DEMO_DATA",
    "PIPESHUB_DEMO_PERSONAS",
    "PIPESHUB_DEMO_PASSWORD",
    "PIPESHUB_ALLOW_NONLOCAL",
}
path = sys.argv[1]
# ASCII blanks only: a Unicode space is part of a value, for the checks to refuse.
blank = " \t\n\v\f\r"
out = {}
with open(path, encoding="utf-8") as f:
    for raw in f:
        line = raw.strip(blank)
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip(blank)
        if "=" not in line:
            raise SystemExit(f"invalid env line (expected KEY=VALUE): {line!r}")
        key, _, val = line.partition("=")
        key = key.strip()
        if key not in allowed:
            raise SystemExit(f"unknown env key {key!r} — will not load it")
        val = val.strip(blank)
        if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
            val = val[1:-1]
        out[key] = val
for k, v in out.items():
    print(f"{k}={v}")
PY
}

# Apply file values only when the process env does not already have the key.
while IFS= read -r kv; do
  key="${kv%%=*}"
  val="${kv#*=}"
  if [[ -z "${!key:-}" ]]; then
    printf -v "$key" '%s' "$val"
  fi
done < <(load_env_file "$ENV_FILE")

ORIGIN="${ORIGIN:-${PIPESHUB_ORIGIN:-http://localhost:3000}}"
ORIGIN="${ORIGIN%/}"
SETUP_TOKEN="${PIPESHUB_SETUP_TOKEN:-}"
ACCOUNT_EMAIL="${PIPESHUB_ACCOUNT_EMAIL:-}"
ACCOUNT_PASSWORD="${PIPESHUB_ACCOUNT_PASSWORD:-}"
ACCOUNT_NAME="${PIPESHUB_ACCOUNT_FULL_NAME:-}"
ACCOUNT_TYPE="${PIPESHUB_ACCOUNT_TYPE:-individual}"
REGISTERED_NAME="${PIPESHUB_REGISTERED_NAME:-}"
LLM_PROVIDER="${PIPESHUB_LLM_PROVIDER:-}"
LLM_MODEL="${PIPESHUB_LLM_MODEL:-}"
LLM_API_KEY="${PIPESHUB_LLM_API_KEY:-}"
LLM_ENDPOINT="${PIPESHUB_LLM_ENDPOINT:-}"
LLM_DEPLOYMENT="${PIPESHUB_LLM_DEPLOYMENT:-}"
DEMO_DATA="${PIPESHUB_DEMO_DATA:-0}"
DEMO_PERSONAS="${PIPESHUB_DEMO_PERSONAS:-0}"
DEMO_PASSWORD="${PIPESHUB_DEMO_PASSWORD:-}"
ALLOW_NONLOCAL="${PIPESHUB_ALLOW_NONLOCAL:-0}"

# The app's rules for a token, checked before any request (the installer and the chart apply the same).
if [[ -n "$SETUP_TOKEN" ]]; then
  token_fault="$(SETUP_TOKEN="$SETUP_TOKEN" python3 -I - <<'PY'
import os
# Bytes: 0x09 to 0x0D and 0x20 come off both ends, and the rest must be printable ASCII.
token = os.environb[b"SETUP_TOKEN"].strip(b" \t\n\v\f\r")
other = next((byte for byte in token if not 0x20 <= byte <= 0x7E), None)
if other is not None and (other < 0x20 or other == 0x7F):
    print("holds a control character (a tab or line break, for example), which a setup token may not")
elif other is not None:
    print("holds a character outside ASCII (an accented letter, a non-breaking space or a byte order mark, for example), which a setup token may not")
elif token and len(token) < 16:
    print("is shorter than 16 characters")
elif len(token) > 256:
    print("is longer than 256 characters")
PY
)"
  [[ -z "$token_fault" ]] || die "PIPESHUB_SETUP_TOKEN ${token_fault}. Give the token the instance was set up with."
fi

[[ -n "$ACCOUNT_EMAIL" ]] || die "PIPESHUB_ACCOUNT_EMAIL is required"
[[ -n "$ACCOUNT_PASSWORD" ]] || die "PIPESHUB_ACCOUNT_PASSWORD is required"
[[ -n "$ACCOUNT_NAME" ]] || die "PIPESHUB_ACCOUNT_FULL_NAME is required"
[[ "$ACCOUNT_TYPE" == "individual" || "$ACCOUNT_TYPE" == "business" ]] \
  || die "PIPESHUB_ACCOUNT_TYPE must be individual or business"
if [[ "$ACCOUNT_TYPE" == "business" && -z "$REGISTERED_NAME" ]]; then
  die "PIPESHUB_REGISTERED_NAME is required for business accounts"
fi
if [[ "$DEMO_PERSONAS" == "1" ]]; then
  [[ "$DEMO_DATA" == "1" ]] || die "PIPESHUB_DEMO_PERSONAS=1 needs PIPESHUB_DEMO_DATA=1"
  [[ "$ACCOUNT_TYPE" == "business" ]] \
    || die "PIPESHUB_DEMO_PERSONAS=1 needs PIPESHUB_ACCOUNT_TYPE=business (individual accounts are single-user)"
  [[ -n "$DEMO_PASSWORD" ]] || die "PIPESHUB_DEMO_PASSWORD is required with PIPESHUB_DEMO_PERSONAS=1"
  # The server's own rule (passwordValidator), checked before any request. The
  # personas are created last, after the org, the model and the token, so a
  # password refused there would leave a half-set-up instance that this script
  # refuses to run against again.
  DEMO_PASSWORD="$DEMO_PASSWORD" python3 - <<'PY' \
    || die "PIPESHUB_DEMO_PASSWORD needs 8+ characters with an uppercase letter, a lowercase letter, a number and one of #?!@\$%^&*-, and at most 72 bytes"
import os, re, sys
p = os.environ["DEMO_PASSWORD"]
# JavaScript's "." (the server's regex) stops at line and paragraph separators.
c = r"[^\n\r\u2028\u2029]"
rule = rf"(?={c}*?[A-Z])(?={c}*?[a-z])(?={c}*?[0-9])(?={c}*?[#?!@$%^&*-]){c}{{8,}}"
sys.exit(0 if len(p.encode("utf-8")) <= 72 and re.fullmatch(rule, p) else 1)
PY
fi
[[ -n "$LLM_PROVIDER" ]] || die "PIPESHUB_LLM_PROVIDER is required"
[[ -n "$LLM_MODEL" ]] || die "PIPESHUB_LLM_MODEL is required"
if [[ "$LLM_PROVIDER" == "ollama" && -z "$LLM_ENDPOINT" ]]; then
  LLM_ENDPOINT="http://host.docker.internal:11434"
fi
if [[ "$LLM_PROVIDER" != "ollama" && -z "$LLM_API_KEY" ]]; then
  die "PIPESHUB_LLM_API_KEY is required for provider $LLM_PROVIDER"
fi

origin_rc=0
python3 - "$ORIGIN" "$ALLOW_NONLOCAL" <<'PY' || origin_rc=$?
import ipaddress, sys, urllib.parse
origin, allow = sys.argv[1], sys.argv[2]
u = urllib.parse.urlparse(origin)
if u.scheme not in ("http", "https") or not u.netloc:
    sys.exit(1)
host = (u.hostname or "").lower()
local = False
if host in ("localhost", "host.docker.internal"):
    local = True
elif host.endswith((".local", ".internal", ".svc")) or "." not in host:
    local = True
else:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_loopback or ip.is_private or ip.is_link_local):
        local = True
if local:
    sys.exit(0)
if allow != "1":
    sys.exit(1)
if u.scheme != "https":
    sys.exit(2)
sys.exit(0)
PY
if [[ "$origin_rc" -eq 2 ]]; then
  die "non-local origin must use https"
elif [[ "$origin_rc" -ne 0 ]]; then
  die "origin is not loopback/private; set PIPESHUB_ALLOW_NONLOCAL=1 if you intend a remote empty instance"
fi

WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/pipeshub-bootstrap.XXXXXX")"
chmod 700 "$WORKDIR"
cleanup() {
  if [[ -d "$WORKDIR" ]]; then
    find "$WORKDIR" -type f -exec rm -f {} + 2>/dev/null || true
    rm -rf "$WORKDIR"
  fi
  unset SETUP_TOKEN PIPESHUB_SETUP_TOKEN ACCOUNT_PASSWORD LLM_API_KEY SESSION_TOKEN ACCESS_TOKEN || true
}
trap cleanup EXIT

# The agent preset (AgentMcpScopes, all in the stock MCP_SCOPES). Do not omit
# `scopes` on create — the API then grants the full mcpScopes set.
AGENT_SCOPES='["conversation:chat","semantic:write","kb:read","kb:write","kb:upload","user:read","connector:read","connector:write","connector:sync","code:read"]'

json_escape() {
  # Value through the environment, not argv — /proc/<pid>/cmdline is world-readable.
  PIPESHUB_JSON_VALUE="$1" python3 -c 'import json,os; print(json.dumps(os.environ["PIPESHUB_JSON_VALUE"]))'
}

header_value() {
  # $1 headers file, $2 header name
  python3 - "$1" "$2" <<'PY'
import sys
path, name = sys.argv[1], sys.argv[2].lower()
with open(path, encoding="utf-8", errors="replace") as f:
    for line in f:
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        if k.strip().lower() == name:
            print(v.strip())
            break
PY
}

json_str() {
  # $1 body file, $2 dotted path of a string field → stdout (caller must redirect to a 0600 file)
  python3 - "$1" "$2" <<'PY'
import json, sys
obj = json.load(open(sys.argv[1], encoding="utf-8"))
for part in sys.argv[2].split("."):
    if not isinstance(obj, dict) or part not in obj:
        raise SystemExit(f"missing JSON field {sys.argv[2]}")
    obj = obj[part]
if not isinstance(obj, str) or not obj:
    raise SystemExit(f"JSON field {sys.argv[2]} is not a non-empty string")
sys.stdout.write(obj)
PY
}

json_bool() {
  python3 - "$1" "$2" <<'PY'
import json, sys
obj = json.load(open(sys.argv[1], encoding="utf-8"))
for part in sys.argv[2].split("."):
    obj = obj[part]
print("true" if obj is True else "false" if obj is False else str(obj))
PY
}

write_curl_config() {
  # curl --config lives in the 0700 WORKDIR; the secret must not appear on argv.
  local header_name="$1" header_value="$2"
  PIPESHUB_HDR_NAME="$header_name" PIPESHUB_HDR_VALUE="$header_value" python3 - "$WORKDIR/curl.cfg" <<'PY'
import os, sys
path = sys.argv[1]
name = os.environ["PIPESHUB_HDR_NAME"]
value = os.environ["PIPESHUB_HDR_VALUE"]
escaped = value.replace("\\", "\\\\").replace('"', '\\"')
with open(path, "w", encoding="utf-8") as f:
    f.write(f'header = "{name}: {escaped}"\n')
PY
  chmod 600 "$WORKDIR/curl.cfg"
}

ph_request() {
  local method="$1" path="$2" body_file="${3:-}" auth="${4:-}"
  local url="${ORIGIN}${path}"
  local hdr="$WORKDIR/last.hdr" body="$WORKDIR/last.body" code_file="$WORKDIR/last.code"
  : >"$hdr"; : >"$body"
  local args=(-sS -D "$hdr" -o "$body" -w "%{http_code}" -X "$method" "$url")
  args+=(-H "Accept: application/json")
  if [[ -n "$body_file" ]]; then
    args+=(-H "Content-Type: application/json" --data-binary @"$body_file")
  fi
  if [[ "$auth" == "session" ]]; then
    write_curl_config "x-session-token" "$SESSION_TOKEN"
    args+=(--config "$WORKDIR/curl.cfg")
  elif [[ "$auth" == "bearer" ]]; then
    write_curl_config "Authorization" "Bearer ${ACCESS_TOKEN}"
    args+=(--config "$WORKDIR/curl.cfg")
  fi
  local code
  code="$("$CURL_BIN" "${args[@]}")"
  printf '%s' "$code" >"$code_file"
  if [[ "$code" != "200" && "$code" != "201" ]]; then
    # Do not print response bodies — they can contain secrets or stack traces.
    die "HTTP $code on $method $path"
  fi
}

# --- 0. instance must be empty ---
ph_request GET "/api/v1/org/exists"
exists="$(json_bool "$WORKDIR/last.body" "exists")"
[[ "$exists" == "false" ]] || die "instance already has an org (GET /api/v1/org/exists is true). This script is first-run only. Use a fresh empty instance, not one that already has data."
[[ -n "$SETUP_TOKEN" ]] \
  || die "PIPESHUB_SETUP_TOKEN is required. The installer prints it and saves it in .env; otherwise the app logged it (docker compose logs pipeshub-ai | grep 'Setup token')."

# --- 1. create org ---
{
  printf '{"setupToken":%s,"accountType":%s,"contactEmail":%s,"adminFullName":%s,"password":%s' \
    "$(json_escape "$SETUP_TOKEN")" \
    "$(json_escape "$ACCOUNT_TYPE")" \
    "$(json_escape "$ACCOUNT_EMAIL")" \
    "$(json_escape "$ACCOUNT_NAME")" \
    "$(json_escape "$ACCOUNT_PASSWORD")"
  if [[ "$ACCOUNT_TYPE" == "business" ]]; then
    printf ',"registeredName":%s' "$(json_escape "$REGISTERED_NAME")"
  fi
  printf '}'
} >"$WORKDIR/org.json"
chmod 600 "$WORKDIR/org.json"
ph_request POST "/api/v1/org" "$WORKDIR/org.json"

# --- 2–3. login (session machine, not two independent posts) ---
printf '{"email":%s}' "$(json_escape "$ACCOUNT_EMAIL")" >"$WORKDIR/init.json"
chmod 600 "$WORKDIR/init.json"
ph_request POST "/api/v1/userAccount/initAuth" "$WORKDIR/init.json"
SESSION_TOKEN="$(header_value "$WORKDIR/last.hdr" "x-session-token")"
[[ -n "$SESSION_TOKEN" ]] || die "initAuth did not return x-session-token (CAPTCHA/Turnstile on this instance?)"

ACCOUNT_EMAIL="$ACCOUNT_EMAIL" ACCOUNT_PASSWORD="$ACCOUNT_PASSWORD" python3 - "$WORKDIR/auth.json" <<'PY'
import json, os, sys
path = sys.argv[1]
with open(path, "w", encoding="utf-8") as f:
    json.dump(
        {
            "method": "password",
            "email": os.environ["ACCOUNT_EMAIL"],
            "credentials": {"password": os.environ["ACCOUNT_PASSWORD"]},
        },
        f,
        separators=(",", ":"),
    )
PY
chmod 600 "$WORKDIR/auth.json"
ph_request POST "/api/v1/userAccount/authenticate" "$WORKDIR/auth.json" session
json_str "$WORKDIR/last.body" "accessToken" >"$WORKDIR/access.jwt"
chmod 600 "$WORKDIR/access.jwt"
ACCESS_TOKEN="$(cat "$WORKDIR/access.jwt")"
[[ -n "$ACCESS_TOKEN" ]] || die "authenticate did not return accessToken"
rm -f "$WORKDIR/access.jwt"

# --- 3b. organization token, when sign-in proves only the email ---
# Some servers answer sign-in with a token scoped to `email:verified` alone, which
# the organization's APIs refuse (401). It is exchanged for the organization's
# token at /api/v1/auth/token/switch, as the web sign-in does. Read from the
# token's own scopes (its payload, not verified here); any other token is used
# as it is.
email_verified_only() {
  # Token through the environment, not argv.
  PIPESHUB_JWT="$ACCESS_TOKEN" python3 - <<'PY'
import base64, json, os, sys
parts = os.environ["PIPESHUB_JWT"].split(".")
try:
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload))
    scopes = claims.get("scopes") if isinstance(claims, dict) else None
except Exception:
    scopes = None
sys.exit(0 if scopes == ["email:verified"] else 1)
PY
}
if email_verified_only; then
  # The organization sign-in resolved to; else the one organization this account belongs to.
  ORG_ID="$(python3 - "$WORKDIR/last.body" <<'PY'
import json, re, sys
org = json.load(open(sys.argv[1], encoding="utf-8")).get("orgId")
if isinstance(org, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", org):
    sys.stdout.write(org)
PY
)"
  if [[ -z "$ORG_ID" ]]; then
    ph_request GET "/api/v1/workspaces" "" bearer
    ORG_ID="$(python3 - "$WORKDIR/last.body" <<'PY'
import json, re, sys
try:
    spaces = json.load(open(sys.argv[1], encoding="utf-8")).get("workspaces")
except (ValueError, AttributeError):
    spaces = None  # not a workspace list: no organization, and the script says so below
spaces = spaces if isinstance(spaces, list) else []
ids = [w.get("id") for w in spaces if isinstance(w, dict) and w.get("isMember") is True]
ids = [i for i in ids if isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", i)]
if len(ids) == 1:
    sys.stdout.write(ids[0])
PY
)"
  fi
  [[ -n "$ORG_ID" ]] || die "sign-in returned an email-verified token but no single organization to switch into"
  printf '{"orgId":%s}' "$(json_escape "$ORG_ID")" >"$WORKDIR/switch.json"
  ph_request POST "/api/v1/auth/token/switch" "$WORKDIR/switch.json" bearer
  json_str "$WORKDIR/last.body" "accessToken" >"$WORKDIR/access.jwt" 2>/dev/null \
    || die "token switch did not return accessToken"
  chmod 600 "$WORKDIR/access.jwt"
  ACCESS_TOKEN="$(cat "$WORKDIR/access.jwt")"
  rm -f "$WORKDIR/access.jwt"
  [[ "$ACCESS_TOKEN" =~ [^[:space:]] ]] || die "token switch returned an empty accessToken"
  if email_verified_only; then
    die "token switch returned another email-verified token"
  fi
fi

# --- 4. LLM ---
LLM_PROVIDER="$LLM_PROVIDER" LLM_MODEL="$LLM_MODEL" LLM_API_KEY="$LLM_API_KEY" LLM_ENDPOINT="$LLM_ENDPOINT" LLM_DEPLOYMENT="$LLM_DEPLOYMENT" python3 - "$WORKDIR/llm.json" <<'PY'
import json, os, sys
path = sys.argv[1]
provider = os.environ["LLM_PROVIDER"]
model = os.environ["LLM_MODEL"]
api_key = os.environ.get("LLM_API_KEY", "")
endpoint = os.environ.get("LLM_ENDPOINT", "")
deployment = os.environ.get("LLM_DEPLOYMENT", "")
configuration = {"model": model}
if api_key:
    configuration["apiKey"] = api_key
if endpoint:
    configuration["endpoint"] = endpoint
if deployment:
    configuration["deploymentName"] = deployment
body = {
    "modelType": "llm",
    "provider": provider,
    "configuration": configuration,
    "isMultimodal": False,
    "isReasoning": False,
    "isDefault": True,
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(body, f, separators=(",", ":"))
PY
chmod 600 "$WORKDIR/llm.json"
ph_request POST "/api/v1/configurationManager/ai-models/providers" "$WORKDIR/llm.json" bearer

# --- 5. PAT → file, never stdout ---
python3 - "$WORKDIR/pat.json" "$AGENT_SCOPES" <<'PY'
import json, sys
path, scopes_raw = sys.argv[1], sys.argv[2]
with open(path, "w", encoding="utf-8") as f:
    json.dump({"name": "agent-bootstrap", "scopes": json.loads(scopes_raw), "expiryDays": 30}, f, separators=(",", ":"))
PY
chmod 600 "$WORKDIR/pat.json"
ph_request POST "/api/v1/personal-access-tokens" "$WORKDIR/pat.json" bearer

token_dir="$(dirname "$TOKEN_FILE")"
mkdir -p "$token_dir"
umask 077
json_str "$WORKDIR/last.body" "token.accessToken" >"$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"
# Confirm we wrote something without reading it back into the transcript later.
python3 - "$TOKEN_FILE" <<'PY'
import os, sys
path = sys.argv[1]
size = os.path.getsize(path)
if size < 20:
    raise SystemExit("token file is too small — PAT create response was not token.accessToken")
PY

# --- 6. flip onboarding so the dashboard is not the wizard ---
printf '{"status":"configured"}' >"$WORKDIR/onboard.json"
ph_request PUT "/api/v1/org/onboarding-status" "$WORKDIR/onboard.json" bearer

# Uploads and connectors are refused until an embedding model is saved, and there is no one here to pick one:
# save the built-in model. A failure leaves the rest of the run usable.
add_builtin_embedding() {
  ph_request GET "/api/v1/configurationManager/ai-models/registry?capability=embedding" "" bearer
  python3 - "$WORKDIR/last.body" "$WORKDIR/embedding.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    providers = json.load(f).get("providers", [])
model = next((p.get("modelName") for p in providers if p.get("providerId") == "default"), None)
if not model:
    raise SystemExit("the registry names no built-in embedding model")
body = {"modelType": "embedding", "provider": "default", "configuration": {"model": model}, "isDefault": True}
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(body, f, separators=(",", ":"))
PY
  ph_request POST "/api/v1/configurationManager/ai-models/providers" "$WORKDIR/embedding.json" bearer
}
( add_builtin_embedding ) || echo "bootstrap-first-run: could not add the built-in embedding model; add one in Settings > AI Models before uploading." >&2

# --- 7. optional demo data: the bundled Demo connector, synced once ---
# The people of the demo's default company who sign in (`login: true` in the
# fixture); test_demo_fixture.py keeps this list and the closing hint's
# restricted question in step with the fixture.
DEMO_SIGN_IN=(
  "Alice Chen|alice@acme-demo.example"
  "Bob Okafor|bob@acme-demo.example"
  "Chioma Eze|chioma@acme-demo.example"
  "Raj Mehta|raj@acme-demo.example"
  "Tobias Weber|tobias@acme-demo.example"
)
if [[ "$DEMO_PERSONAS" == "1" ]]; then
  # The sample employees, created before the sync so the connector's group
  # memberships attach to real accounts.
  for persona in "${DEMO_SIGN_IN[@]}"; do
    PERSONA_NAME="${persona%%|*}" PERSONA_EMAIL="${persona#*|}" DEMO_PASSWORD="$DEMO_PASSWORD" \
      python3 - "$WORKDIR/persona.json" <<'PY'
import json, os, sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(
        {
            "fullName": os.environ["PERSONA_NAME"],
            "email": os.environ["PERSONA_EMAIL"],
            "role": "member",
            "password": os.environ["DEMO_PASSWORD"],
        },
        f,
        separators=(",", ":"),
    )
PY
    chmod 600 "$WORKDIR/persona.json"
    ph_request POST "/api/v1/users/" "$WORKDIR/persona.json" bearer
    rm -f "$WORKDIR/persona.json"
  done
fi
if [[ "$DEMO_DATA" == "1" ]]; then
  # The agent picks which sources to search by their names, so the name says
  # what the sample company's records imitate: every system of the fixture's
  # containers (test_demo_fixture.py keeps the two in step).
  printf '{"connectorType":"Demo","instanceName":"Acme Corp demo data: GitHub, Jira, Slack, Google Drive, ServiceNow, Zendesk, Confluence, Gmail, Salesforce and Linear","scope":"team","authType":"NONE"}' >"$WORKDIR/demo-create.json"
  ph_request POST "/api/v1/connectors/" "$WORKDIR/demo-create.json" bearer
  DEMO_CONNECTOR_ID="$(json_str "$WORKDIR/last.body" "connector.connectorId")"
  # Saving any config marks the instance configured, which enabling requires.
  printf '{"auth":{},"sync":{"strategy":"MANUAL"}}' >"$WORKDIR/demo-config.json"
  ph_request PUT "/api/v1/connectors/${DEMO_CONNECTOR_ID}/config" "$WORKDIR/demo-config.json" bearer
  printf '{"type":"sync","fullSync":true}' >"$WORKDIR/demo-toggle.json"
  ph_request POST "/api/v1/connectors/${DEMO_CONNECTOR_ID}/toggle" "$WORKDIR/demo-toggle.json" bearer
fi

echo "bootstrap-first-run: first-run complete."
echo "PAT written to ${TOKEN_FILE} (mode 600). Do not cat, log, or paste that file into chat."
echo "MCP origin: ${ORIGIN}/mcp"
echo "Slack / Drive / Jira still need a browser. This script does not connect them."
if [[ "$DEMO_DATA" == "1" ]]; then
  echo "Demo data: the Acme Corp connector is syncing; records index over the next minute or two."
  echo "Try: \"Why was the payment service architecture changed, and how was the decision made?\""
  if [[ "$DEMO_PERSONAS" == "1" ]]; then
    sign_in=""
    for persona in "${DEMO_SIGN_IN[@]}"; do sign_in="${sign_in:+$sign_in, }${persona#*|}"; done
    echo "Personas: ${sign_in} can sign in with PIPESHUB_DEMO_PASSWORD."
    echo "Ask Alice and Bob \"What is the enterprise pricing strategy for 2026?\" — only Bob is on the pricing committee."
  fi
else
  echo "Next: Knowledge Base upload or Local FS, then pipeshub_search with backoff."
fi
