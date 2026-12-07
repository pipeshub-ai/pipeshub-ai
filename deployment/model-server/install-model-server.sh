#!/usr/bin/env bash
# Set up and start the PipesHub model server on this machine (README.md).
#
#   ./install-model-server.sh --mode cpu|gpu_small|gpu_large [--bind ADDRESS] [--port N] [--models-dir DIR]
#                             [--print-env-only]
#
#   --mode            the Private AI mode PipesHub runs in; it sets the model, slots, context and threads
#   --bind            the private address PipesHub reaches this machine on (default: this machine's first private
#                     IPv4 address). A public, wildcard or loopback address is refused
#   --port            the port on that address (default 8080)
#   --models-dir      where the model file is kept (default ./models)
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

mode="" bind="" port="8080" models_dir="" print_only=false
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

# 0-255, as a number.
octet() { [[ "$1" =~ ^[0-9]{1,3}$ ]] && (( 10#$1 <= 255 )); }

# Whether an address PipesHub may call on another host: RFC 1918, carrier-grade NAT (100.64/10) or IPv6 unique-local.
# Loopback, link-local, wildcard and public addresses are not: another machine cannot reach the first three, and the
# last would put the model on the internet.
is_private_address() {
  local ip="$1" a b c d
  if [[ "$ip" == *:* ]]; then
    case "$(printf '%s' "$ip" | tr 'A-F' 'a-f')" in fc*:*|fd*:*) return 0 ;; *) return 1 ;; esac
  fi
  IFS=. read -r a b c d <<<"$ip"
  octet "${a:-x}" && octet "${b:-x}" && octet "${c:-x}" && octet "${d:-x}" || return 1
  [[ "$ip" == "$a.$b.$c.$d" ]] || return 1
  a=$((10#$a)) b=$((10#$b))
  (( a == 10 )) && return 0
  (( a == 172 && b >= 16 && b <= 31 )) && return 0
  (( a == 192 && b == 168 )) && return 0
  (( a == 100 && b >= 64 && b <= 127 )) && return 0
  return 1
}

first_private_ipv4() {
  local ip
  for ip in $(hostname -I 2>/dev/null || true); do
    if is_private_address "$ip"; then printf '%s' "$ip"; return 0; fi
  done
  return 1
}

case "$mode" in
  cpu)       model="gemma-4-E4B_q4_0-it.gguf"; slots=2; ctx=16384;  reasoning=off;  profile=cpu ;;
  gpu_small) model="gemma-4-26B_q4_0-it.gguf"; slots=4; ctx=65536;  reasoning=auto; profile=gpu ;;
  gpu_large) model="gemma-4-26B_q4_0-it.gguf"; slots=8; ctx=262144; reasoning=auto; profile=gpu ;;
  "") die "--mode is required: cpu, gpu_small or gpu_large" ;;
  *) die "--mode must be cpu, gpu_small or gpu_large, not '${mode}'" ;;
esac

if [[ -z "$bind" ]]; then
  bind="$(first_private_ipv4)" || die "no private address found on this machine; pass --bind with the address PipesHub reaches it on"
fi
is_private_address "$bind" \
  || die "refusing to bind to ${bind}: the model server listens only on a private-network address (10/8, 172.16/12, 192.168/16, 100.64/10 or fc00::/7)"
[[ "$port" =~ ^[0-9]+$ ]] && (( port >= 1 && port <= 65535 )) || die "--port must be a number from 1 to 65535"

threads="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 16)"
models_dir="${models_dir:-./models}"

umask 077
mkdir -p "${here}/secrets"
if [[ ! -s "$KEY_FILE" ]]; then
  key="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  printf '%s\n' "$key" > "$KEY_FILE"
  unset key
fi
# The server runs as its own user (10001), never a login user, whose shell could signal it. As root the key file
# goes to that user, 0600; otherwise it stays the installer's, 0640, and the server runs with the installer's group.
if [[ "$(id -u)" == 0 ]]; then
  server_gid=10001
  chown "10001:${server_gid}" "$KEY_FILE"
  chmod 600 "$KEY_FILE"
else
  server_gid="$(id -g)"
  chmod 640 "$KEY_FILE"
fi

cat > "$ENV_FILE" <<EOF
# Written by install-model-server.sh --mode ${mode}. Edit and run docker compose up -d to change a value.
COMPOSE_PROFILES=${profile}
AI_MODE=${mode}
MODEL_FILE=${model}
MODELS_DIR=${models_dir}
SLOTS=${slots}
CTX=${ctx}
THREADS=${threads}
REASONING=${reasoning}
BIND_ADDRESS=${bind}
PORT=${port}
MODEL_SERVER_GID=${server_gid}
EOF
chmod 600 "$ENV_FILE"

host="$bind"
[[ "$bind" == *:* ]] && host="[${bind}]"
url="http://${host}:${port}/v1"

if ! $print_only; then
  case "$models_dir" in /*) abs_models="$models_dir" ;; *) abs_models="${here}/${models_dir#./}" ;; esac
  "$DOWNLOAD" "$abs_models" "$model" || die "the model could not be downloaded or checked; see above"
  (cd "$here" && docker compose up -d) || die "docker compose up failed"
  echo "model-server: waiting for the server to load the model"
  for _ in $(seq 1 120); do
    if curl -fsS --max-time 5 "http://${host}:${port}/health" >/dev/null 2>&1; then ok=1; break; fi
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
