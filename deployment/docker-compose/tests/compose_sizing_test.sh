#!/usr/bin/env bash
# Datastore sizing and search diversity tuning (needs `docker compose config` only; starts nothing).
#  1. With an empty environment Neo4j pins no size (the wrapper derives them from its limit) and the sizing values of the
#     other stores equal the literals they replaced; Neo4j starts through the memory wrapper, which is mounted.
#  2. The new variables take effect.
#  3. An empty value falls back to the default.
#  4. An override file that sets the existing neo4j key names still wins.
# Set DOCKER="sudo -n docker" if the daemon socket needs it.
set -euo pipefail

COMPOSE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOCKER="${DOCKER:-docker}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# render <compose-file> <out.json> [VAR=value...]: renders with an empty environment plus the given variables.
render() {
  local file="$1" out="$2"; shift 2
  local envf="$TMP/render.env"
  # SEC-D-05, ADR-KEY-02 D6: the build files refuse to render without a SECRET_KEY and the legacy proxy's token;
  # any random ones do here.
  printf 'SECRET_KEY=%s\nDOCKER_PROXY_TOKEN=%s\n' "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
    "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" > "$envf"
  # SEC-D-06: every store's credential is required to render.
  printf 'REDIS_PASSWORD=ci\nQDRANT_API_KEY=ci\nMONGO_PASSWORD=ci\nKAFKA_PASSWORD=ci\nNEO4J_PASSWORD=ci-password\n' >> "$envf"
  (( $# )) && printf '%s\n' "$@" >> "$envf"
  env -i PATH="$PATH" HOME="$HOME" $DOCKER compose -f "$COMPOSE_DIR/$file" ${EXTRA_FILE:+-f "$EXTRA_FILE"} \
    --env-file "$envf" --profile graph-neo4j config --format json > "$out"
}

# summarize <json> -> one line per sizing fact
summarize() {
  python3 - "$1" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))["services"]
def mem(s, kind):
    r = c[s].get("deploy", {}).get("resources", {}).get(kind, {})
    return r.get("memory", "-")
neo = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in
       (c["neo4j"]["environment"] if isinstance(c["neo4j"]["environment"], list)
        else [f"{k}={v}" for k, v in c["neo4j"]["environment"].items()])} \
      if isinstance(c["neo4j"]["environment"], list) else c["neo4j"]["environment"]
for k in ("NEO4J_server_memory_heap_initial__size", "NEO4J_server_memory_heap_max__size",
          "NEO4J_server_memory_pagecache_size", "NEO4J_db_tx__log_rotation_retention__policy"):
    print(k, neo.get(k) or "-")
n = c["neo4j"]
print("neo4j entrypoint", " ".join(n.get("entrypoint", [])), "|", " ".join(n.get("command", [])))
print("neo4j wrapper mounted", any(v.get("target") == "/pipeshub/memory-entrypoint.sh" and v.get("read_only")
                                  and v.get("source", "").endswith("/deployment/docker-compose/neo4j/memory-entrypoint.sh")
                                  for v in n.get("volumes", [])))
for s in ("neo4j", "mongodb", "qdrant"):
    if s in c:
        print(s, "limit", mem(s, "limits"), "reservation", mem(s, "reservations"))
PY
}

fail=0
check() { # check <name> <expected> <actual>
  if [[ "$2" == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1"; diff <(echo "$2") <(echo "$3") || true; fail=1; fi
}

GiB=1073741824; MiB=1048576
for f in docker-compose.yml docker-compose.build.neo4j.yml; do
  render "$f" "$TMP/default.json"
  got="$(summarize "$TMP/default.json" | grep -E '^(NEO4J_|neo4j|qdrant)')"
  want="NEO4J_server_memory_heap_initial__size -
NEO4J_server_memory_heap_max__size -
NEO4J_server_memory_pagecache_size -
NEO4J_db_tx__log_rotation_retention__policy 2 files
neo4j entrypoint tini -g -- /pipeshub/memory-entrypoint.sh | neo4j
neo4j wrapper mounted True
neo4j limit $((4*GiB)) reservation $((2*GiB))
qdrant limit $(( $( [[ $f == docker-compose.yml ]] && echo 6 || echo 4 ) *GiB)) reservation $((2*GiB))"
  check "$f defaults" "$want" "$got"
  if [[ $f == docker-compose.yml ]]; then
    check "$f mongo defaults" "mongodb limit $((2*GiB)) reservation $((512*MiB))" \
      "$(summarize "$TMP/default.json" | grep '^mongodb')"
  fi

  render "$f" "$TMP/set.json" \
    NEO4J_HEAP_INITIAL=256M NEO4J_HEAP_MAX=1536M NEO4J_PAGECACHE=128M \
    NEO4J_MEMORY_LIMIT=2304M NEO4J_MEMORY_RESERVATION=1G QDRANT_MEMORY_RESERVATION=512M \
    MONGO_MEMORY_RESERVATION=256M
  got="$(summarize "$TMP/set.json" | grep -E '^(NEO4J_|neo4j|qdrant)')"
  want="NEO4J_server_memory_heap_initial__size 256M
NEO4J_server_memory_heap_max__size 1536M
NEO4J_server_memory_pagecache_size 128M
NEO4J_db_tx__log_rotation_retention__policy 2 files
neo4j entrypoint tini -g -- /pipeshub/memory-entrypoint.sh | neo4j
neo4j wrapper mounted True
neo4j limit $((2304*MiB)) reservation $GiB
qdrant limit $(( $( [[ $f == docker-compose.yml ]] && echo 6 || echo 4 ) *GiB)) reservation $((512*MiB))"
  check "$f variables take effect" "$want" "$got"
  # The values the case renders must also START: the wrapper, given them at that limit, derives sizes (a warning, not a refusal, below
  # the smallest limit it derives a heap for, because the heap and page cache are pinned).
  cg="$(mktemp -d)"; echo $((2304 * MiB)) > "$cg/memory.max"
  if out="$(env -i PATH="$PATH" NEO4J_server_memory_heap_initial__size=256M NEO4J_server_memory_heap_max__size=1536M NEO4J_server_memory_pagecache_size=128M \
      PIPESHUB_NEO4J_MEMORY_DRY_RUN=1 PIPESHUB_CGROUP_ROOT="$cg" PIPESHUB_PROC_CGROUP="$cg/none" PIPESHUB_NPROC=8 sh "$COMPOSE_DIR/neo4j/memory-entrypoint.sh" 2>/dev/null)"; then
    check "$f the pinned variables start the wrapper at their limit" "1536 128" "$(sed -n -e 's/^heap_max=//p' -e 's/^page_cache=//p' <<<"$out" | paste -sd' ')"
  else
    check "$f the pinned variables start the wrapper at their limit" "starts" "refused"
  fi
  rm -rf "$cg"
  if [[ $f == docker-compose.yml ]]; then
    check "$f mongo reservation takes effect" "mongodb limit $((2*GiB)) reservation $((256*MiB))" \
      "$(summarize "$TMP/set.json" | grep '^mongodb')"
  fi

  # An empty value means unset: it falls back to the default instead of rendering an invalid size.
  render "$f" "$TMP/empty.json" NEO4J_MEMORY_LIMIT= NEO4J_HEAP_MAX=
  check "$f empty value uses the default" "NEO4J_server_memory_heap_max__size -
neo4j limit $((4*GiB)) reservation $((2*GiB))" \
    "$(summarize "$TMP/empty.json" | grep -E '^(NEO4J_server_memory_heap_max|neo4j limit)')"

  # An override file using the key names still wins over the base file.
  cat > "$TMP/override.yml" <<'YML'
services:
  neo4j:
    environment:
      - NEO4J_server_memory_heap_max__size=3G
YML
  EXTRA_FILE="$TMP/override.yml" render "$f" "$TMP/ovr.json"
  check "$f override file wins" "NEO4J_server_memory_heap_max__size 3G" \
    "$(summarize "$TMP/ovr.json" | grep heap_max)"
done

# A source build on its own file takes the same tuning from .env as docker-compose.yml, with the same defaults. The four that
# differ on purpose: it requires the passwords and gives Qdrant less memory.
render docker-compose.build.neo4j.yml "$TMP/build.json" APP_MEMORY_LIMIT=18G APP_MEMSWAP_LIMIT=20G PIPESHUB_EMBED_TOKEN_LIMIT=240
check "docker-compose.build.neo4j.yml passes the tuning on" "$((18*GiB)) $((20*GiB)) 240 missing: different: NEO4J_PASSWORD NEO4J_USERNAME QDRANT_API_KEY QDRANT_MEMORY_LIMIT" \
  "$(python3 - "$TMP/build.json" "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.build.neo4j.yml" <<'PY'
import json, re, sys

app = json.load(open(sys.argv[1]))["services"]["pipeshub-ai"]
main, build = (dict(re.findall(r"(?m)^      - ([A-Z][A-Z0-9_]*)=(.*)$", open(f).read().split("\n  pipeshub-ai:\n")[1].split("\n    volumes:\n")[0]))
               for f in sys.argv[2:])
tuning = re.compile(
    r"EMBED|PIPESHUB_EMBED|INDEXING_|MAX_CONCURRENT_|GOVERNOR_|PARSE_|PDF_|RECORD_PROCESSING|EXTRACTION_|VECTOR_|QDRANT_|SEARCH_"
    r"|PRIORITY_LANE|RERANKER_|KH_READ|CODE_|PIPESHUB_(CPU|MEMORY|CAPACITY)_|CONNECTOR_UVICORN|NEO4J_|DB_SLOW")
assert len(main) > 300, "the settings of docker-compose.yml were not found"
print(app["deploy"]["resources"]["limits"]["memory"], app["memswap_limit"], app["environment"]["PIPESHUB_EMBED_TOKEN_LIMIT"],
      "missing:", *sorted(n for n in main if tuning.match(n) and n not in build),
      "different:", *sorted(n for n in main if tuning.match(n) and n in build and build[n] != main[n]))
PY
)"

render docker-compose.yml "$TMP/search-diversity.json" \
  SEARCH_SOURCE_DIVERSITY=true SEARCH_DIVERSITY_WINDOW=20 SEARCH_DIVERSITY_PER_SOURCE=2 SEARCH_DIVERSITY_POOL=100
check "docker-compose.yml forwards search diversity tuning" "true 20 2 100" \
  "$(python3 - "$TMP/search-diversity.json" <<'PY'
import json, sys

environment = json.load(open(sys.argv[1]))["services"]["pipeshub-ai"]["environment"]
print(*(environment.get(name) for name in (
    "SEARCH_SOURCE_DIVERSITY", "SEARCH_DIVERSITY_WINDOW",
    "SEARCH_DIVERSITY_PER_SOURCE", "SEARCH_DIVERSITY_POOL",
)))
PY
)"

(( fail == 0 )) && echo "compose_sizing_test: PASS" || { echo "compose_sizing_test: FAIL"; exit 1; }
