#!/usr/bin/env bash
# Set up and start the PipesHub model server on this machine (README.md).
#
#   ./install-model-server.sh --mode cpu|gpu_small|gpu_large [--bind ADDRESS] [--port N] [--models-dir DIR]
#                             [--print-env-only]
#
#   --mode            the Private AI mode PipesHub runs in; it sets the model, slots, context and threads
#   --bind            the private address PipesHub reaches this machine on (default: this machine's first private
#                     IPv4 address, or the saved one). A public, wildcard or loopback address is refused
#   --port            the port on that address (default: the saved one, else 8080)
#   --models-dir      where the model file is kept (default: the saved one, else ./models)
#   --print-env-only  write .env and the key, download nothing, start nothing
#
# It writes .env and secrets/api-key (0600, generated once and kept), downloads the model and checks its pinned
# checksum, starts the server and waits for its health check. It prints the URL and where the key is, never the key.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${here}/.env"
KEY_FILE="${here}/secrets/api-key"
DOWNLOAD="${here}/../docker-compose/scripts/local-ai-model.sh"

die() { echo "model-server: $*" >&2; exit 1; }

mode="" bind="" port="" models_dir="" print_only=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) [[ $# -ge 2 ]] || die "--mode needs a value"; mode="$2"; shift ;;
    --bind) [[ $# -ge 2 ]] || die "--bind needs a value"; bind="$2"; shift ;;
    --port) [[ $# -ge 2 ]] || die "--port needs a value"; port="$2"; shift ;;
    --models-dir) [[ $# -ge 2 ]] || die "--models-dir needs a value"; models_dir="$2"; shift ;;
    --print-env-only) print_only=true ;;
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
  shift
done

# Whether an address may serve a Private AI mode's model to another machine: RFC 1918, carrier-grade NAT (100.64/10)
# or IPv6 unique-local (fc00::/7), written plainly (IPv4 as four decimal numbers without leading zeros, no IPv6 zone).
# Loopback and link-local cannot be reached from another machine, a cloud metadata address never serves a model, and
# anything public would leave the network. install.sh and model-server/install-model-server.sh hold the same copy.
private_model_address() {
  python3 -I -c '
import ipaddress, re, sys
text = sys.argv[1]
try:
    ip = ipaddress.ip_address(text)
except ValueError:
    sys.exit(1)
if ip.version == 4 and not re.fullmatch(r"(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}", text):
    sys.exit(1)
if ip.version == 6:
    if getattr(ip, "scope_id", None):
        sys.exit(1)
    ip = ip.ipv4_mapped or ip
private = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
metadata = {ipaddress.ip_address(a) for a in ("100.100.100.200", "fd00:ec2::254")}
sys.exit(0 if ip not in metadata and any(ip.version == n.version and ip in n for n in private) else 1)
' "$1" 2>/dev/null
}

# Whether group $1 may read the model server's key: this user is in it, no other account is (as a member or by its
# primary group), and it is no common group. A group that cannot be looked up counts as shared.
# shortcut: accounts a directory service does not list (getent passwd) are not seen; ask for sudo if that matters.
group_is_only_mine() {
  local gid="$1" me line m accounts
  me="$(id -un)" || return 1
  [[ " $(id -G) " == *" ${gid} "* ]] || return 1
  line="$(getent group "$gid" 2>/dev/null)" || return 1
  case "${line%%:*}" in ""|users|staff|wheel|admin|adm|sudo|docker|everyone) return 1 ;; esac
  for m in $(printf '%s' "${line##*:}" | tr ',' ' '); do [[ "$m" == "$me" ]] || return 1; done
  accounts="$(getent passwd 2>/dev/null)" || return 1
  printf '%s\n' "$accounts" | awk -F: -v g="$gid" -v me="$me" '$4 == g && $1 != me { o = 1 } END { exit !o }' && return 1
  return 0
}

# Whether a value can be saved in .env as written. Compose reads .env as an env file, where these characters read
# literally unquoted; it interpolates $ and treats quotes, # and blanks specially. install.sh holds the same rule.
ENV_STORABLE_HINT="it holds a character that cannot be saved in .env as written (only letters, digits and . _ : / ? = % + , @ [ ] - are read the same by this installer and by Compose)"
env_value_storable() { local re='^[][A-Za-z0-9._:/?=%+,@-]*$'; [[ "$1" =~ $re ]]; }

first_private_ipv4() {
  local ip
  for ip in $(hostname -I 2>/dev/null || true); do
    if private_model_address "$ip"; then printf '%s' "$ip"; return 0; fi
  done
  return 1
}

# A re-run (a key rotation passes only --mode) keeps the saved address, port, models directory and every setting this
# script does not write (MEMORY_LIMIT, ...); --mode writes its own settings again. Read as data, never sourced.
saved_bind="" saved_port="" saved_models="" kept=()
if [[ -f "$ENV_FILE" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in
      BIND_ADDRESS=*) saved_bind="${line#*=}" ;;
      PORT=*) saved_port="${line#*=}" ;;
      MODELS_DIR=*) saved_models="${line#*=}" ;;
      COMPOSE_PROFILES=*|AI_MODE=*|MODEL_FILE=*|SLOTS=*|CTX=*|THREADS=*|REASONING=*|MODEL_SERVER_GID=*) ;;
      [A-Za-z_]*=*) kept+=("$line") ;;
    esac
  done <"$ENV_FILE"
fi
bind="${bind:-$saved_bind}" port="${port:-${saved_port:-8080}}" models_dir="${models_dir:-$saved_models}"

case "$mode" in
  cpu)       model="gemma-4-E4B_q4_0-it.gguf"; slots=2; ctx=16384;  reasoning=off;  profile=cpu ;;
  gpu_small) model="gemma-4-26B_q4_0-it.gguf"; slots=4; ctx=65536;  reasoning=auto; profile=gpu ;;
  gpu_large) model="gemma-4-26B_q4_0-it.gguf"; slots=8; ctx=262144; reasoning=auto; profile=gpu ;;
  "") die "--mode is required: cpu, gpu_small or gpu_large" ;;
  *) die "--mode must be cpu, gpu_small or gpu_large, not '${mode}'" ;;
esac

command -v python3 >/dev/null 2>&1 || die "python3 is needed to check the bind address; install it and run this again"
# The download script sits beside this package in a checkout; a copy of model-server/ alone lacks it. Said before
# anything is written, not after the key and .env.
$print_only || [[ -x "$DOWNLOAD" ]] || die "the model download script ${DOWNLOAD} is missing: run this from a checkout \
of the repository (or a release archive), which has deployment/docker-compose/scripts/local-ai-model.sh beside it"
if [[ -z "$bind" ]]; then
  bind="$(first_private_ipv4)" || die "no private address found on this machine; pass --bind with the address PipesHub reaches it on"
fi
private_model_address "$bind" \
  || die "refusing to bind to ${bind}: the model server listens only on a private-network address (10/8, 172.16/12, 192.168/16, 100.64/10 or fc00::/7)"
[[ "$port" =~ ^[0-9]+$ ]] && (( port >= 1 && port <= 65535 )) || die "--port must be a number from 1 to 65535"

threads="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 16)"
models_dir="${models_dir:-./models}"
# Compose reads a volume source that does not start with / or . as a named volume, not this directory.
case "$models_dir" in /*|.*) ;; *) models_dir="./${models_dir}" ;; esac
env_value_storable "$models_dir" || die "refusing --models-dir ${models_dir}: ${ENV_STORABLE_HINT}"

# The server runs as its own user (10001), never a login user, whose shell could signal it. As root the key file
# goes to that user, 0600. Otherwise it stays the installer's, 0640, and the server runs with a group that may read it:
# MODEL_SERVER_GID, else the installer's own, and only if no one else is in that group.
if [[ "$(id -u)" == 0 ]]; then
  server_gid=10001
else
  server_gid="${MODEL_SERVER_GID:-$(id -g)}"
  group_is_only_mine "$server_gid" || die "the key would be readable by group ${server_gid}, which other accounts share, \
which you are not in, or which cannot be checked. Re-run with sudo (the key then belongs to the server's own user, \
0600), or set MODEL_SERVER_GID to a group only you are in."
fi

# Only the key and .env are kept from other accounts: the model is downloaded readable by the server's user (10001).
(umask 077 && mkdir -p "${here}/secrets")
# Kept until a server has started with the new key, so a run that fails or is stopped first still recreates it.
PENDING="${here}/secrets/.key-not-applied"
if [[ ! -s "$KEY_FILE" ]]; then
  (umask 077 && : >"$PENDING")
  key="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  (umask 077 && printf '%s\n' "$key" > "$KEY_FILE")
  unset key
fi
if [[ "$(id -u)" == 0 ]]; then
  chown "10001:${server_gid}" "$KEY_FILE"
  chmod 600 "$KEY_FILE"
else
  chgrp "$server_gid" "$KEY_FILE" || die "cannot give the key file to group ${server_gid}"
  chmod 640 "$KEY_FILE"
fi

# Also passed to every Compose call: Compose takes a variable from the shell before .env, so an exported BIND_ADDRESS
# would otherwise publish the port on an address that was never checked.
settings=(COMPOSE_PROFILES="$profile" AI_MODE="$mode" MODEL_FILE="$model" MODELS_DIR="$models_dir" SLOTS="$slots"
  CTX="$ctx" THREADS="$threads" REASONING="$reasoning" BIND_ADDRESS="$bind" PORT="$port" MODEL_SERVER_GID="$server_gid")
(umask 077 && { echo "# Written by install-model-server.sh --mode ${mode}. Edit and run docker compose up -d to change a value."
  printf '%s\n' "${settings[@]}" ${kept[@]+"${kept[@]}"}; } >"$ENV_FILE")
chmod 600 "$ENV_FILE"

host="$bind"
[[ "$bind" == *:* ]] && host="[${bind}]"
url="http://${host}:${port}/v1"

if ! $print_only; then
  case "$models_dir" in /*) abs_models="$models_dir" ;; *) abs_models="${here}/${models_dir#./}" ;; esac
  (umask 022 && "$DOWNLOAD" "$abs_models" "$model") || die "the model could not be downloaded or checked; see above"
  # Both profiles' servers publish the same address and port, and Compose leaves a service of a profile that is not
  # selected running: the other mode's server is removed (stopped alone, restart: always brings it back with Docker).
  other=gpu; [[ "$profile" == gpu ]] && other=cpu
  (cd "$here" && env "${settings[@]}" docker compose --profile "$other" rm -f -s "llama-${other}") || die "could not remove the ${other} server"
  # Compose recreates a container when its configuration changes, not its secret file's contents, and llama.cpp reads
  # the key once at start: a new key needs a new container.
  recreate=()
  [[ -e "$PENDING" ]] && recreate=(--force-recreate)
  (cd "$here" && env "${settings[@]}" docker compose up -d ${recreate[@]+"${recreate[@]}"} "llama-${profile}") || die "docker compose up failed"
  rm -f "$PENDING"
  # Probed where the server was published, which is 127.0.0.1 behind a TLS proxy (README, "TLS"), not the URL above.
  published="$(cd "$here" && env "${settings[@]}" docker compose port "llama-${profile}" 8080 2>/dev/null | head -n 1)" \
    || published=""
  published="${published:-${bind}:${port}}"
  probe_host="${published%:*}"; probe_host="${probe_host#[}"; probe_host="${probe_host%]}"
  [[ "$probe_host" == *:* ]] && probe_host="[${probe_host}]"
  echo "model-server: waiting for the server to load the model"
  for _ in $(seq 1 120); do
    if curl -fsS --max-time 5 "http://${probe_host}:${published##*:}/health" >/dev/null 2>&1; then ok=1; break; fi
    sleep 5
  done
  [[ "${ok:-}" == 1 ]] || die "the server did not answer its health check within 10 minutes (docker compose logs)"
fi

cat <<EOF
model-server: ready for PipesHub (mode ${mode})
  URL:       ${url}
  Key file:  ${KEY_FILE} (0600; copy it to the PipesHub host over a private channel)
  On the PipesHub host:
    ./install.sh --ai-mode ${mode} --model-url ${url} --model-key-file <path of the copied key file>
  Let only the PipesHub host reach port ${port} (README.md, "Firewall").
EOF
