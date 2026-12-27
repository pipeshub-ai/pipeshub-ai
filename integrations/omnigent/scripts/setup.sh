#!/usr/bin/env bash
# Configure the local Omnigent agent to talk to a PipesHub MCP endpoint.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

usage() {
  cat <<'EOF'
Usage: ./scripts/setup.sh [options]

Configure integrations/omnigent for a running PipesHub instance.

Options:
  --url URL                 PipesHub origin (e.g. http://localhost:3000)
  --auth token|password|oauth
                            Authentication method (default: prompt)
  --email EMAIL             Email for password sign-in (creates a personal
                            access token for this agent; see README)
  --non-interactive         Fail instead of prompting
  --skip-mcp-check          Write config without calling /mcp
  -h, --help                Show this help

Secrets (token, password, client secret) are never accepted as flags.
Provide them via hidden prompts or environment variables:
  PIPESHUB_MCP_TOKEN
  PIPESHUB_PASSWORD
  PIPESHUB_CLIENT_ID / PIPESHUB_CLIENT_SECRET
EOF
}

AUTH_METHOD=""
PIPESHUB_URL_ARG=""
EMAIL_ARG=""
NON_INTERACTIVE=0
SKIP_MCP_CHECK=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)
      PIPESHUB_URL_ARG="${2:-}"
      shift 2
      ;;
    --auth)
      AUTH_METHOD="${2:-}"
      shift 2
      ;;
    --email)
      EMAIL_ARG="${2:-}"
      shift 2
      ;;
    --non-interactive)
      NON_INTERACTIVE=1
      shift
      ;;
    --skip-mcp-check)
      SKIP_MCP_CHECK=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1"
      ;;
  esac
done

require_cmd curl "install curl"
require_cmd python3 "install python3"

prompt() {
  local label="$1"
  local default="${2:-}"
  local value=""
  if [[ -n "$default" ]]; then
    read -r -p "${label} [${default}]: " value || true
    printf '%s\n' "${value:-$default}"
  else
    read -r -p "${label}: " value || true
    printf '%s\n' "$value"
  fi
}

prompt_secret() {
  local label="$1"
  local value=""
  read -r -s -p "${label}: " value || true
  echo >&2
  printf '%s\n' "$value"
}

if [[ -z "$PIPESHUB_URL_ARG" ]]; then
  if [[ "$NON_INTERACTIVE" -eq 1 ]]; then
    die "--url is required in non-interactive mode"
  fi
  PIPESHUB_URL_ARG="$(prompt "PipesHub URL" "http://localhost:3000")"
fi
ORIGIN="$(normalize_pipeshub_url "$PIPESHUB_URL_ARG")"
MCP_URL="$(mcp_url_from_origin "$ORIGIN")"

if [[ -z "$AUTH_METHOD" ]]; then
  if [[ -n "${PIPESHUB_MCP_TOKEN:-}" ]]; then
    AUTH_METHOD="token"
  elif [[ -n "${PIPESHUB_CLIENT_ID:-}" && -n "${PIPESHUB_CLIENT_SECRET:-}" ]]; then
    AUTH_METHOD="oauth"
  elif [[ "$NON_INTERACTIVE" -eq 1 ]]; then
    die "--auth is required in non-interactive mode (or set PIPESHUB_MCP_TOKEN / OAuth env vars)"
  else
    cat <<'EOF'
How should Omnigent connect to PipesHub?
  1) Paste an existing access token
  2) Sign in with email and password (creates a personal access token)
  3) Use OAuth app client credentials (CI/service)
EOF
    local_choice="$(prompt "Choice" "1")"
    case "$local_choice" in
      1) AUTH_METHOD="token" ;;
      2) AUTH_METHOD="password" ;;
      3) AUTH_METHOD="oauth" ;;
      *) die "invalid choice: ${local_choice}" ;;
    esac
  fi
fi

ACCESS_TOKEN=""

# The files below hold a password, client secret, sign-in session or new token:
# remove them however setup ends, including Ctrl-C.
INIT_HEADERS=""
INIT_BODY=""
PREAUTH_HEADER=""
AUTH_REQUEST=""
AUTH_BODY=""
TOKEN_REQUEST=""
SESSION_HEADER=""
PAT_BODY=""
trap 'rm -f -- "$INIT_HEADERS" "$INIT_BODY" "$PREAUTH_HEADER" "$AUTH_REQUEST" "$AUTH_BODY" "$TOKEN_REQUEST" "$SESSION_HEADER" "$PAT_BODY"' EXIT
trap 'exit 130' INT TERM

case "$AUTH_METHOD" in
  token)
    if [[ -n "${PIPESHUB_MCP_TOKEN:-}" ]]; then
      ACCESS_TOKEN="${PIPESHUB_MCP_TOKEN}"
    elif [[ "$NON_INTERACTIVE" -eq 1 ]]; then
      die "PIPESHUB_MCP_TOKEN must be set in non-interactive token mode"
    else
      ACCESS_TOKEN="$(prompt_secret "Access token")"
    fi
    [[ -n "$ACCESS_TOKEN" ]] || die "access token is required"
    ;;
  password)
    EMAIL="${EMAIL_ARG:-${PIPESHUB_EMAIL:-}}"
    if [[ -z "$EMAIL" ]]; then
      [[ "$NON_INTERACTIVE" -eq 0 ]] || die "--email or PIPESHUB_EMAIL required for password auth"
      EMAIL="$(prompt "Email")"
    fi
    if [[ -n "${PIPESHUB_PASSWORD:-}" ]]; then
      PASSWORD="${PIPESHUB_PASSWORD}"
    elif [[ "$NON_INTERACTIVE" -eq 1 ]]; then
      die "PIPESHUB_PASSWORD must be set in non-interactive password mode"
    else
      PASSWORD="$(prompt_secret "Password")"
    fi
    [[ -n "$EMAIL" && -n "$PASSWORD" ]] || die "email and password are required"

    info "Logging in to ${ORIGIN} ..."
    INIT_HEADERS="$(mktemp)"
    INIT_BODY="$(mktemp)"
    HTTP_CODE="$(curl -sS -D "$INIT_HEADERS" -o "$INIT_BODY" -w '%{http_code}' \
      -X POST "${ORIGIN}/api/v1/userAccount/initAuth" \
      -H 'Content-Type: application/json' \
      -d "$(python3 -c 'import json,sys; print(json.dumps({"email": sys.argv[1]}))' "$EMAIL")" || true)"
    if [[ "$HTTP_CODE" != "200" ]]; then
      die "initAuth failed with HTTP ${HTTP_CODE}"
    fi
    # The pre-auth session goes straight from the response into a private header
    # file: on a multi-step policy it has passed the password step once used.
    PREAUTH_HEADER="$(awk -F': ' 'tolower($1)=="x-session-token"{gsub(/\r/,"",$2); print "x-session-token: " $2}' "$INIT_HEADERS" | private_tmp)"
    ALLOWED="$(python3 - "$INIT_BODY" <<'PY'
import json,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  raise SystemExit("initAuth response was not valid JSON")
if not isinstance(data, dict):
  raise SystemExit("initAuth response was not a JSON object")
methods=data.get("allowedMethods") or []
if methods and (not isinstance(methods, list) or any(not isinstance(m, str) for m in methods)):
  raise SystemExit("initAuth allowedMethods must be a list of strings")
print(",".join(methods) if isinstance(methods, list) else "")
PY
)" || die "initAuth response was malformed"
    rm -f "$INIT_HEADERS" "$INIT_BODY"
    [[ -s "$PREAUTH_HEADER" ]] || die "initAuth did not return x-session-token"
    if [[ -n "$ALLOWED" && ",${ALLOWED}," != *",password,"* ]]; then
      die "this PipesHub org does not allow password login (allowed: ${ALLOWED}). Use --auth token or --auth oauth."
    fi

    AUTH_BODY="$(mktemp)"
    AUTH_REQUEST="$(LOGIN_EMAIL="$EMAIL" LOGIN_PASSWORD="$PASSWORD" python3 -c 'import json,os; print(json.dumps({"email":os.environ["LOGIN_EMAIL"],"method":"password","credentials":{"password":os.environ["LOGIN_PASSWORD"]}}))' | private_tmp)"
    HTTP_CODE="$(curl -sS -o "$AUTH_BODY" -w '%{http_code}' \
      -X POST "${ORIGIN}/api/v1/userAccount/authenticate" \
      -H "Content-Type: application/json" \
      -H @"$PREAUTH_HEADER" \
      --data-binary @"$AUTH_REQUEST" || true)"
    rm -f "$AUTH_REQUEST" "$PREAUTH_HEADER"
    PASSWORD=""
    if [[ "$HTTP_CODE" != "200" ]]; then
      msg="$(python3 - "$AUTH_BODY" <<'PY'
import json,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  print("authentication failed")
  raise SystemExit
if not isinstance(data, dict):
  print("authentication failed")
  raise SystemExit
err=data.get("error")
print((err.get("message") if isinstance(err, dict) else err) or data.get("message") or "authentication failed")
PY
)"
      rm -f "$AUTH_BODY"
      die "authenticate failed with HTTP ${HTTP_CODE}: ${msg}"
    fi
    # The session goes straight into a private header file, never a variable
    # or argv. /mcp refuses sign-in sessions, so it is used once, to create a
    # personal access token for this agent, and only that token is stored.
    SESSION_HEADER="$(python3 - "$AUTH_BODY" <<'PY' | private_tmp
import json,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  raise SystemExit("authenticate response was not valid JSON")
if not isinstance(data, dict):
  raise SystemExit("authenticate response was not a JSON object")
if data.get("nextStep") and not data.get("accessToken"):
  raise SystemExit("org requires multi-step or SSO authentication; use --auth token")
token=data.get("accessToken")
if not isinstance(token, str) or not token:
  raise SystemExit("authenticate response did not include accessToken")
print(f"Authorization: Bearer {token}")
PY
)" || die "sign-in failed; use --auth token with a personal access token instead"
    rm -f "$AUTH_BODY"

    SCOPES_BODY="$(mktemp)"
    HTTP_CODE="$(curl -sS -o "$SCOPES_BODY" -w '%{http_code}' \
      -H @"$SESSION_HEADER" \
      "${ORIGIN}/api/v1/personal-access-tokens/scopes" || true)"
    if [[ "$HTTP_CODE" != "200" ]]; then
      rm -f "$SCOPES_BODY"
      die "could not list personal access token scopes (HTTP ${HTTP_CODE}); create a token in Personal settings and use --auth token"
    fi
    # Ask for the kit's scopes that this account may give a token, never "all":
    # a create request without scopes gets every scope the instance allows.
    PAT_REQUEST="$(WANTED_SCOPES="$PAT_SCOPES" TOKEN_NAME="Omnigent kit on $(hostname 2>/dev/null || echo this computer) $(date +%Y-%m-%d)" \
      python3 - "$SCOPES_BODY" <<'PY' | private_tmp
import json,os,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  raise SystemExit("token scopes response was not valid JSON")
offered=data.get("scopes") if isinstance(data, dict) else None
if not isinstance(offered, list):
  raise SystemExit("token scopes response had no scopes list")
offered={s.get("name") if isinstance(s, dict) else s for s in offered}
wanted=os.environ["WANTED_SCOPES"].split()
chosen=[s for s in wanted if s in offered]
skipped=[s for s in wanted if s not in offered]
if skipped:
  print("Note: this account can't give a token " + ", ".join(skipped) + "; leaving it out.", file=sys.stderr)
if not chosen:
  raise SystemExit("this account can't give a token any of: " + " ".join(wanted))
print(json.dumps({"name": os.environ["TOKEN_NAME"][:100], "scopes": chosen, "expiryDays": 30}))
PY
)" || { rm -f "$SCOPES_BODY"; die "could not build the personal access token request"; }
    rm -f "$SCOPES_BODY"

    info "Creating a personal access token for this agent ..."
    PAT_BODY="$(mktemp)"
    HTTP_CODE="$(curl -sS -o "$PAT_BODY" -w '%{http_code}' \
      -X POST "${ORIGIN}/api/v1/personal-access-tokens" \
      -H @"$SESSION_HEADER" \
      -H 'Content-Type: application/json' \
      --data-binary @"$PAT_REQUEST" || true)"
    rm -f "$SESSION_HEADER" "$PAT_REQUEST"
    if [[ "$HTTP_CODE" != "201" && "$HTTP_CODE" != "200" ]]; then
      msg="$(python3 - "$PAT_BODY" <<'PY'
import json,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  data={}
err=data.get("error") if isinstance(data, dict) else None
print((err.get("message") if isinstance(err, dict) else None) or (data.get("message") if isinstance(data, dict) else None) or "token creation failed")
PY
)"
      die "creating a personal access token failed with HTTP ${HTTP_CODE}: ${msg}"
    fi
    eval "$(python3 - "$PAT_BODY" <<'PY'
import json,sys,shlex
try:
  token=json.load(open(sys.argv[1])).get("token") or {}
except Exception:
  token={}
secret=token.get("accessToken") if isinstance(token, dict) else None
if not isinstance(secret, str) or not secret:
  print('die "token creation response did not include the token"')
  raise SystemExit
print(f"ACCESS_TOKEN={shlex.quote(secret)}")
print(f"PAT_NAME={shlex.quote(str(token.get('name') or ''))}")
print(f"PAT_SCOPES={shlex.quote(' '.join(token.get('scopes') or []))}")
print(f"PAT_EXPIRES={shlex.quote(str(token.get('expiresAt') or '')[:10])}")
PY
)"
    rm -f "$PAT_BODY"
    info "Created personal access token \"${PAT_NAME}\" (expires ${PAT_EXPIRES:-in 30 days})."
    info "  Scopes: ${PAT_SCOPES}"
    info "  Revoke it any time in PipesHub: Personal settings > Developer settings > Personal access tokens."
    ;;
  oauth)
    CLIENT_ID="${PIPESHUB_CLIENT_ID:-}"
    CLIENT_SECRET="${PIPESHUB_CLIENT_SECRET:-}"
    if [[ -z "$CLIENT_ID" || -z "$CLIENT_SECRET" ]]; then
      [[ "$NON_INTERACTIVE" -eq 0 ]] || die "PIPESHUB_CLIENT_ID and PIPESHUB_CLIENT_SECRET are required"
      CLIENT_ID="$(prompt "OAuth client ID")"
      CLIENT_SECRET="$(prompt_secret "OAuth client secret")"
    fi
    [[ -n "$CLIENT_ID" && -n "$CLIENT_SECRET" ]] || die "client id and secret are required"
    info "Requesting client_credentials token from ${ORIGIN} ..."
    TOKEN_BODY="$(mktemp)"
    TOKEN_REQUEST="$(OAUTH_CLIENT_ID="$CLIENT_ID" OAUTH_CLIENT_SECRET="$CLIENT_SECRET" OAUTH_SCOPE="$OAUTH_SCOPES" python3 -c 'import json,os; print(json.dumps({"grant_type":"client_credentials","client_id":os.environ["OAUTH_CLIENT_ID"],"client_secret":os.environ["OAUTH_CLIENT_SECRET"],"scope":os.environ["OAUTH_SCOPE"]}))' | private_tmp)"
    HTTP_CODE="$(curl -sS -o "$TOKEN_BODY" -w '%{http_code}' \
      -X POST "${ORIGIN}/api/v1/oauth2/token" \
      -H 'Content-Type: application/json' \
      --data-binary @"$TOKEN_REQUEST" || true)"
    rm -f "$TOKEN_REQUEST"
    CLIENT_SECRET=""
    if [[ "$HTTP_CODE" != "200" ]]; then
      msg="$(python3 - "$TOKEN_BODY" <<'PY'
import json,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  data={}
if not isinstance(data, dict):
  data={}
print(data.get("error_description") or data.get("error") or "no details")
PY
)"
      rm -f "$TOKEN_BODY"
      die "oauth token request failed with HTTP ${HTTP_CODE}: ${msg}. The OAuth app must hold every scope in: ${OAUTH_SCOPES}"
    fi
    ACCESS_TOKEN="$(python3 - "$TOKEN_BODY" <<'PY'
import json,sys
try:
  data=json.load(open(sys.argv[1]))
except Exception:
  raise SystemExit("oauth response was not valid JSON")
if not isinstance(data, dict):
  raise SystemExit("oauth response was not a JSON object")
token=data.get("access_token") or ""
if not isinstance(token, str) or not token:
  raise SystemExit("oauth response did not include access_token")
print(token)
PY
)" || die "oauth response was malformed"
    rm -f "$TOKEN_BODY"
    [[ -n "$ACCESS_TOKEN" ]] || die "oauth response did not include access_token"
    info "Note: client_credentials results use the OAuth app owner's permissions, not each end user's."
    ;;
  *)
    die "unsupported --auth value: ${AUTH_METHOD} (use token|password|oauth)"
    ;;
esac

write_credentials "$ORIGIN" "$ACCESS_TOKEN" "$AUTH_METHOD"
write_agent_config "$MCP_URL"

if [[ "$SKIP_MCP_CHECK" -eq 0 ]]; then
  info "Checking MCP endpoint ${MCP_URL} ..."
  # shellcheck disable=SC2086
  PIPESHUB_MCP_TOKEN="$ACCESS_TOKEN" python3 "${SCRIPT_DIR}/mcp-check.py" --url "$MCP_URL" --require-tool ${REQUIRED_TOOLS}
else
  info "Skipped MCP check (--skip-mcp-check)."
fi

cat <<EOF

Setup complete.
  config:      ${CONFIG_FILE}
  credentials: ${CREDENTIALS_FILE} (mode 600)

Run the knowledge agent:
  ./scripts/run.sh -p "What is our refund policy?"

OAuth apps need scopes:
  ${OAUTH_SCOPES}
EOF
