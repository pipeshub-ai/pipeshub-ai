#!/usr/bin/env bash
# ==============================================================================
# The Docling PDF models in an app image: the first parse needs no Hugging Face request.
# ==============================================================================
#   bash deployment/docker-compose/tests/docling_offline_first_parse.sh IMAGE [CASE...]
#
# Cases (all by default):
#   image_files               the baked directory is complete and read-only for uid 1000; an empty tmpfs over it fails
#   offline                   no network at all: a one-page PDF parses (both table modes), models read from the image
#   no_hub_requests           the Docling service on an internal network with a stub Hub: 200, zero Hub requests
#   fallback_and_operator     PIPESHUB_DOCLING_MODELS_DIR=off asks the Hub (the stub sees it); DOCLING_ARTIFACTS_PATH wins
#   same_job_differential     the image's models and a Hub-filled cache give the same document, byte for byte
#
# Needs Docker and python3. Every container is named ${DOFP_PREFIX:-dofp}-*, has a memory cap, and foreground ones --rm (detached ones are
# removed by the cleanup trap so a crash can be read), runs one
# at a time (the helpers of a case run while only its stub, redis and service are up) and is removed with its volumes. The checks run as uid 1000 with the image's own entrypoint overridden.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
FIX="$REPO/backend/python/tests/fixtures/docling_baked"
IMAGE="${1:?usage: $0 IMAGE [CASE...]}"; shift
CASES=("$@"); [[ ${#CASES[@]} -gt 0 ]] || CASES=(image_files offline no_hub_requests fallback_and_operator same_job_differential)
P="${DOFP_PREFIX:-dofp}-$$"
MEM="${DOFP_MEMORY:-2g}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/dofp.XXXXXX")"
PARSE_LIMIT_S="${DOFP_PARSE_LIMIT_S:-30}"
FAILED=0
# shellcheck source=docling_container_state.sh
. "$HERE/docling_container_state.sh"
declare -F container_failure >/dev/null || { echo "docling_container_state.sh did not load" >&2; exit 2; }

log() { printf '[docling-offline] %s\n' "$*"; }
fail() { printf '[docling-offline] FAIL %s\n' "$*" >&2; FAILED=1; }
cleanup() {
  docker rm -f -v "$P-stub" "$P-redis" "$P-svc" "$P-run" "$P-check" "$P-control" "$P-health" "$P-client" "$P-pin" "$P-fill" >/dev/null 2>&1 || true
  docker network rm "$P-net" >/dev/null 2>&1 || true
  docker volume rm "$P-hf" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

# one container, as the service user, no entrypoint: run_py NETWORK [docker args] -- cmd...
run_py() {
  local net="$1"; shift
  docker run --rm --name "$P-run" --network "$net" --user 1000:1000 --memory "$MEM" --entrypoint python \
    -v "$HERE/docling_parse_probe.py:/probe.py:ro" -v "$FIX:/fixtures:ro" -v "$HERE/docling_stub_hub.py:/stub.py:ro" "$@"
}
parse_json() { python3 -c 'import json,sys
for l in sys.stdin:
    l=l.strip()
    if l.startswith("{"): print(l)'; }

case_image_files() {
  docker run --rm --name "$P-check" --memory "$MEM" --user 1000:1000 --entrypoint python3 -v "$REPO/scripts/check_image_docling_models.py:/check.py:ro" "$IMAGE" /check.py \
    >"$WORK/files.out" 2>&1 || { fail "image_files: $(head -3 "$WORK/files.out" | tr '\n' ' ')"; return; }
  if docker run --rm --name "$P-control" --memory "$MEM" --user 1000:1000 --entrypoint python3 --tmpfs /opt/pipeshub/docling-models \
      -v "$REPO/scripts/check_image_docling_models.py:/check.py:ro" "$IMAGE" /check.py >/dev/null 2>&1; then
    fail "image_files: the check passed over an empty directory (the check proves nothing)"
  fi
}

case_offline() {
  local mode out
  for mode in accurate fast; do
    out="$WORK/offline-$mode"
    run_py none -e PDF_DOCLING_TABLE_MODE="$mode" "$IMAGE" /probe.py /fixtures/one_page_table.pdf >"$out.out" 2>"$out.err"
    local rc=$?
    [[ $rc -eq 0 ]] || { fail "offline($mode): exit $rc: $(tail -3 "$out.err" | tr '\n' ' ')"; continue; }
    grep -q 'docling.models.source source=image' "$out.err" || fail "offline($mode): no 'source=image' line"
    parse_json <"$out.out" | python3 -c '
import json, sys
limit = float(sys.argv[1])
row = json.loads(sys.stdin.readline())
assert row["texts"] > 0 and row["tables"] >= 1, row
seconds = row["seconds"]
assert seconds <= limit, "parse took %s s, limit %s" % (seconds, limit)
print("offline %s: parse %s s, %s table(s)" % (row["mode"], seconds, row["tables"]))' "$PARSE_LIMIT_S" || fail "offline($mode): $(cat "$out.out")"
  done
}

start_stub() { # internal network with a stub Hub; log in $WORK/hub.log
  docker network create --internal "$P-net" >/dev/null || return 1
  : >"$WORK/hub.log"; chmod 666 "$WORK/hub.log"
  docker run -d --name "$P-stub" --memory 256m --network "$P-net" --network-alias hub --user 1000:1000 --entrypoint python \
    -v "$HERE/docling_stub_hub.py:/stub.py:ro" -v "$WORK/hub.log:/hub.log" "$IMAGE" /stub.py 8080 /hub.log >/dev/null || return 1
  docker run -d --name "$P-redis" --network "$P-net" --memory 64m --cpus 0.25 redis:7.4-bookworm redis-server --save '' --appendonly no >/dev/null || return 1
  local n=0 why
  until docker exec "$P-redis" redis-cli ping 2>/dev/null | grep PONG >/dev/null; do
    if why="$(container_failure "$P-redis")"; then echo "redis did not become ready: $why" >&2; return 1; fi
    n=$((n+1)); [[ $n -gt 100 ]] && { echo "redis did not become ready within 30 s" >&2; return 1; }; sleep 0.3
  done
}
stop_stub() { docker rm -f -v "$P-svc" "$P-stub" "$P-redis" >/dev/null 2>&1; docker network rm "$P-net" >/dev/null 2>&1; }

# the Docling service in the redis container's network namespace, as the cold-start rig runs it; POST a PDF; $1 = extra -e args
service_parse() {
  local sk; sk="$(python3 -c 'import secrets;print(secrets.token_hex(32))')"
  docker run -d --name "$P-svc" --network "container:$P-redis" --memory "$MEM" --cpus 2 -e PIPESHUB_ROLE=parsing \
    -e SECRET_KEY="$sk" -e KV_STORE_TYPE=redis -e REDIS_HOST=localhost \
    -e HF_ENDPOINT=http://hub:8080 "$@" "$IMAGE" >/dev/null || return 1
  local n=0
  until docker run --rm --name "$P-health" --memory 256m --network "container:$P-redis" --entrypoint python "$IMAGE" -c \
      'import urllib.request;urllib.request.urlopen("http://127.0.0.1:8081/health",timeout=2)' >/dev/null 2>&1; do
    if why="$(container_failure "$P-svc")"; then echo "service did not become healthy: $why"; return 1; fi
    n=$((n+1)); [[ $n -gt 240 ]] && { echo "service did not become healthy"; return 1; }; sleep 1
  done
  # /parse-pdf takes the parsing service token. With no Node here to write the JWT secrets, the client seeds them in
  # the same store, under the same SECRET_KEY, and mints the token the indexing and parsing services send.
  docker run --rm --name "$P-client" --memory 256m --network "container:$P-redis" --entrypoint python -w /app/python \
    -e SECRET_KEY="$sk" -e KV_STORE_TYPE=redis -e REDIS_HOST=localhost -v "$FIX:/fixtures:ro" "$IMAGE" -c '
import asyncio, logging, secrets, requests
from app.config.configuration_service import ConfigurationService
from app.config.constants.service import TokenScopes, config_node_constants
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.utils.jwt import generate_jwt

async def parse_token():
    log = logging.getLogger("probe")
    config = ConfigurationService(logger=log, key_value_store=EncryptedKeyValueStore(logger=log))
    keys = await config.get_config(config_node_constants.SECRET_KEYS.value, use_cache=False) or {}
    if not keys.get("scopedJwtSecret"):
        keys = {**keys, "jwtSecret": secrets.token_hex(32), "scopedJwtSecret": secrets.token_hex(32)}
        await config.set_config(config_node_constants.SECRET_KEYS.value, keys, raise_on_error=True)
    return await generate_jwt(config, {"scopes": [TokenScopes.DOCUMENT_PARSE.value]})

token = asyncio.run(parse_token())
r = requests.post("http://127.0.0.1:8081/parse-pdf", files={"file": ("one_page_table.pdf", open("/fixtures/one_page_table.pdf","rb"), "application/pdf")},
                  data={"record_name": "one_page_table.pdf"}, headers={"Authorization": f"Bearer {token}"}, timeout=170)
print(r.status_code)'
}

case_no_hub_requests() {
  start_stub || { fail "no_hub_requests: could not start the stub"; stop_stub; return; }
  local code; code="$(service_parse | tail -1)"
  docker logs "$P-svc" >"$WORK/svc.log" 2>&1
  if why="$(container_failure "$P-svc")"; then fail "no_hub_requests: $why"; fi
  [[ "$code" = 200 ]] || fail "no_hub_requests: /parse-pdf answered '$code'"
  [[ ! -s "$WORK/hub.log" ]] || fail "no_hub_requests: the stub saw requests: $(head -3 "$WORK/hub.log" | tr '\n' ' ')"
  grep -q 'docling.models.source source=image' "$WORK/svc.log" || fail "no_hub_requests: no 'source=image' line"
  grep -qE 'exit(ed)? .*139|Segmentation' "$WORK/svc.log" && fail "no_hub_requests: the service crashed (139)"
  stop_stub
}

case_fallback_and_operator() {
  start_stub || { fail "fallback: could not start the stub"; stop_stub; return; }
  local code; code="$(service_parse -e PIPESHUB_DOCLING_MODELS_DIR=off | tail -1)"
  docker logs "$P-svc" >"$WORK/svc-off.log" 2>&1
  grep -q 'docling-project/docling-layout-heron' "$WORK/hub.log" || fail "fallback: the stub saw no heron request (it records nothing, or the Hub was not asked)"
  # An error answer, from a service that is still up: an empty code (the service died before it replied) is not a pass.
  [[ "$code" =~ ^[45][0-9][0-9]$ ]] || fail "fallback: /parse-pdf answered '$code', expected an HTTP error from a stub that has no models"
  if why="$(container_failure "$P-svc")"; then fail "fallback: $why"; fi
  grep -q 'docling.models.source source=hub reason=off' "$WORK/svc-off.log" || fail "fallback: no 'source=hub reason=off' line"
  stop_stub
  start_stub || { fail "operator: could not start the stub"; stop_stub; return; }
  code="$(service_parse -e DOCLING_ARTIFACTS_PATH=/opt/pipeshub/docling-models | tail -1)"
  docker logs "$P-svc" >"$WORK/svc-op.log" 2>&1
  [[ "$code" = 200 ]] || fail "operator: /parse-pdf answered '$code'"
  [[ ! -s "$WORK/hub.log" ]] || fail "operator: the stub saw requests"
  grep -q 'docling.models.source source=operator' "$WORK/svc-op.log" || fail "operator: no 'source=operator' line"
  stop_stub
}

case_same_job_differential() {
  local pdfs=(one_page_table two_tables text_only rotated thirty_page) mode f
  # the Hub's main must still be the pin, or the two legs would hold different weights
  local main pin
  main="$(python3 - <<'PY' 2>/dev/null
import json, urllib.request
print(json.load(urllib.request.urlopen("https://huggingface.co/api/models/docling-project/docling-layout-heron/revision/main", timeout=20))["sha"])
PY
)"
  pin="$(docker run --rm --name "$P-pin" --memory 256m --entrypoint python "$IMAGE" -c 'import sys;sys.path.insert(0,"/app/python");from app.modules.parsers.pdf import docling_models as d;print(d.DOCLING_PDF_MODELS[0].revision)')"
  local sha='^[0-9a-f]{40}$'
  [[ "$pin" =~ $sha ]] || { fail "differential: could not read the image's pin ('$pin')"; return; }
  [[ "$main" =~ $sha ]] || { fail "differential: could not read the Hub's heron main ('$main')"; return; }
  if [[ "$main" != "$pin" ]]; then
    log "SKIP same_job_differential: heron main ($main) moved from the pin ($pin); re-pin"; echo "::warning::heron main moved, re-pin" ; return
  fi
  docker volume create "$P-hf" >/dev/null
  docker run --rm --name "$P-fill" --memory "$MEM" --user 0:0 -e PIPESHUB_DOCLING_MODELS_DIR=off -v "$P-hf:/root/.cache/huggingface" -w /app/python "$IMAGE" \
    python -m app.modules.parsers.pdf.docling_models >"$WORK/fill.out" 2>"$WORK/fill.err" || { fail "differential: the online fill failed: $(tail -3 "$WORK/fill.err" | tr '\n' ' ')"; return; }
  local cached
  cached="$(docker run --rm --name "$P-pin" --memory 256m --user 0:0 --entrypoint python -v "$P-hf:/root/.cache/huggingface" "$IMAGE" -c \
    'print(open("/root/.cache/huggingface/hub/models--docling-project--docling-layout-heron/refs/main").read().strip())' 2>/dev/null)"
  [[ "$cached" = "$pin" ]] || { fail "differential: the fill cached heron revision '$cached', not the image's pin '$pin'"; return; }
  for mode in accurate fast; do
    files=(); for f in "${pdfs[@]}"; do files+=("/fixtures/$f.pdf"); done
    [[ $mode = fast ]] && files=(/fixtures/one_page_table.pdf /fixtures/two_tables.pdf)
    run_py none -e PDF_DOCLING_TABLE_MODE="$mode" "$IMAGE" /probe.py "${files[@]}" >"$WORK/a-$mode.out" 2>"$WORK/a-$mode.err" || { fail "differential(a,$mode): $(tail -3 "$WORK/a-$mode.err" | tr '\n' ' ')"; continue; }
    run_py none -e PDF_DOCLING_TABLE_MODE="$mode" -e PIPESHUB_DOCLING_MODELS_DIR=off -e HF_HUB_OFFLINE=1 -v "$P-hf:/root/.cache/huggingface" \
      "$IMAGE" /probe.py "${files[@]}" >"$WORK/b-$mode.out" 2>"$WORK/b-$mode.err" || { fail "differential(b,$mode): $(tail -3 "$WORK/b-$mode.err" | tr '\n' ' ')"; continue; }
    grep -q 'docling.models.source source=image' "$WORK/a-$mode.err" || fail "differential(a,$mode): not the image's models"
    grep -q 'docling.models.source source=hub reason=off' "$WORK/b-$mode.err" || fail "differential(b,$mode): leg b did not read the Hub cache, so the comparison proves nothing"
    python3 - "$WORK/a-$mode.out" "$WORK/b-$mode.out" "$mode" <<'PY' || fail "differential($mode): outputs differ"
import json, sys
a, b = ([json.loads(l) for l in open(p) if l.startswith("{")] for p in sys.argv[1:3])
assert len(a) == len(b) > 0, (len(a), len(b))
bad = [x["file"] for x, y in zip(a, b) if x["sha256"] != y["sha256"]]
print(f"{sys.argv[3]}: {len(a) - len(bad)}/{len(a)} identical")
sys.exit(1 if bad else 0)
PY
  done
  docker volume rm "$P-hf" >/dev/null 2>&1
}

for c in "${CASES[@]}"; do
  declare -F "case_$c" >/dev/null || { echo "unknown case: $c" >&2; exit 2; }
  log "case $c"
  "case_$c"
done
if [[ $FAILED -eq 0 ]]; then log "all cases passed"; else log "FAILED"; exit 1; fi
