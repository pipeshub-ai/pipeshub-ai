#!/bin/bash
# usage: up.sh <stack> <image> <sub> <api-port> [two]   e.g. up.sh a pipeshub-ai:local 61 48601
# Writes throw-away secrets to secrets-<stack>.env (mode 600; delete it with the stack). The Python query service is
# published on API port + 5 and Mailpit on API port + 7 (127.0.0.1 only).
set -e
cd "$(dirname "$0")"
S=$1; IMAGE=$2; SUB=$3; AP=$4
umask 077
[ -f secrets-$S.env ] || { M=$(openssl rand -hex 12); N=$(openssl rand -hex 12); Q=$(openssl rand -hex 12); K=$(openssl rand -hex 24)
  URI="mongodb://admin:$M@mongodb:27017/?authSource=admin"; [ "$MONGO_RS" = 1 ] && URI="mongodb://mongodb:27017/?replicaSet=rs0"
  printf 'SECRET_KEY=%s\nMONGO_URI=%s\nNEO4J_PASSWORD=%s\nQDRANT_API_KEY=%s\nMONGO_PASSWORD=%s\n' "$K" "$URI" "$N" "$Q" "$M" > secrets-$S.env; }
[ -n "$EXTRA_ENV" ] && printf '%s\n' $EXTRA_ENV > extra-$S.env
# The token the first account needs; the harness reads it from this file, after its own environment: an exported one
# replaces the saved one, so both send the app's.
if [ -n "$PIPESHUB_SETUP_TOKEN" ]; then
  # The file is sourced below and read by Compose and the harness: only characters all three take as written.
  case "$PIPESHUB_SETUP_TOKEN" in
    *[!][A-Za-z0-9._:/?=%+,@-]*) echo "PIPESHUB_SETUP_TOKEN: use letters, digits and . _ : / ? = % + , @ [ ] - only" >&2; exit 1 ;;
  esac
  grep -v '^PIPESHUB_SETUP_TOKEN=' secrets-$S.env > secrets-$S.env.new || true
  printf 'PIPESHUB_SETUP_TOKEN=%s\n' "$PIPESHUB_SETUP_TOKEN" >> secrets-$S.env.new
  mv secrets-$S.env.new secrets-$S.env
fi
grep -q '^PIPESHUB_SETUP_TOKEN=' secrets-$S.env || printf 'PIPESHUB_SETUP_TOKEN=%s\n' "$(openssl rand -hex 16)" >> secrets-$S.env
set -a; . ./secrets-$S.env; set +a
export STACK=$S IMAGE SUB APORT=$AP A2PORT=$((AP+1)) PYPORT=$((AP+5)) MPPORT=$((AP+7))
F="-f compose.yml"; [ "$MONGO_RS" = 1 ] && F="-f compose.yml -f rs.override.yml"
if [ "$MONGO_RS" = 1 ]; then
  # the replica set is initiated before the API starts, which would otherwise find no primary
  docker compose $F up -d mongodb
  for _ in $(seq 1 30); do docker compose $F exec -T mongodb mongosh --quiet --eval 'db.runCommand({ping:1}).ok' >/dev/null 2>&1 && break; sleep 2; done
  docker compose $F exec -T mongodb mongosh --quiet --eval 'rs.initiate({_id:"rs0",members:[{_id:0,host:"mongodb:27017"}]})' >/dev/null
  for _ in $(seq 1 30); do [ "$(docker compose $F exec -T mongodb mongosh --quiet --eval 'db.hello().isWritablePrimary' 2>/dev/null | tr -d '\r')" = true ] && break; sleep 2; done
fi
if [ "$5" = two ]; then docker compose $F --profile two up -d; else docker compose $F up -d; fi
