#!/usr/bin/env bash
# The oldest Docker Compose that install.sh accepts (MIN_COMPOSE) can read every shipped compose file: docker-compose.yml with
# every profile, each overlay layered on it, and the standalone files. `config` only; nothing is started and no daemon is needed.
#
# It needs that release's docker-compose-linux-x86_64, cached under $COMPOSE_FLOOR_CACHE. With COMPOSE_FLOOR_DOWNLOAD=1 (CI) a
# missing binary is downloaded and checked against the sha256 below; without it the test skips.
#   compose_floor_test.sh --available   exit 0 if the test can run here, else say why and exit 1 (scripts/verify.sh)
set -euo pipefail

COMPOSE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Change both with MIN_COMPOSE in install.sh. The sha256 is docker-compose-linux-x86_64.sha256 on the release page.
PINNED_VERSION="2.29.1"
PINNED_SHA256="5ea89dd65d33912a83737d8a4bf070d5de534a32b8493a21fbefc924484786a9"
# Not layered on docker-compose.yml: the two build files stand alone, and mongo-app-user.yml is retired (it refuses to render).
STANDALONE="docker-compose.build.neo4j.yml docker-compose.prod-legacy.yml"
RETIRED="docker-compose.mongo-app-user.yml"

MIN="$(sed -n 's/^MIN_COMPOSE="\(.*\)"$/\1/p' "$COMPOSE_DIR/install.sh")"
PROFILES="$(sed -n 's/^ALL_COMPOSE_PROFILES="\(.*\)"$/\1/p' "$COMPOSE_DIR/install.sh")"
CACHE="${COMPOSE_FLOOR_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/pipeshub/compose-floor}"
BIN="$CACHE/v$MIN/docker-compose"

available() {
  [[ -n "$MIN" && "$MIN" == "$PINNED_VERSION" ]] && [[ "$(uname -sm)" != "Linux x86_64" ]] \
    && { echo "needs Linux x86_64 (the pinned binary is docker-compose-linux-x86_64)"; return 1; }
  [[ -n "$MIN" && "$MIN" == "$PINNED_VERSION" && ! -x "$BIN" && "${COMPOSE_FLOOR_DOWNLOAD:-}" != 1 ]] \
    && { echo "Docker Compose $MIN not cached at $BIN (COMPOSE_FLOOR_DOWNLOAD=1 downloads it)"; return 1; }
  return 0
}
if [[ "${1:-}" == --available ]]; then available; exit; fi

[[ -n "$MIN" ]] || { echo "FAIL MIN_COMPOSE not found in install.sh"; exit 1; }
[[ -n "$PROFILES" ]] || { echo "FAIL ALL_COMPOSE_PROFILES not found in install.sh"; exit 1; }
if [[ "$MIN" != "$PINNED_VERSION" ]]; then
  echo "FAIL install.sh says MIN_COMPOSE=$MIN but this test pins $PINNED_VERSION: set PINNED_VERSION and PINNED_SHA256"
  echo "     (docker-compose-linux-x86_64.sha256 from https://github.com/docker/compose/releases/tag/v$MIN)"
  exit 1
fi
if ! reason="$(available)"; then echo "SKIP $reason"; exit 0; fi

if [[ ! -x "$BIN" ]]; then
  mkdir -p "$CACHE/v$MIN"
  # A name of this run's own, beside $BIN so the mv is a rename: a run sharing the cache never publishes a file it did not check.
  part="$(mktemp "$BIN.part.XXXXXX")"
  trap 'rm -f "$part"' EXIT
  curl -fsSL --retry 3 -o "$part" "https://github.com/docker/compose/releases/download/v$MIN/docker-compose-linux-x86_64"
  echo "$PINNED_SHA256  $part" | sha256sum -c --quiet
  chmod 755 "$part"
  mv -f "$part" "$BIN"
  trap - EXIT
fi
# A cached file is checked as well: the cache is not trusted more than the download.
echo "$PINNED_SHA256  $BIN" | sha256sum -c --quiet
[[ "$("$BIN" version --short)" == "$MIN" ]] || { echo "FAIL $BIN is not Docker Compose $MIN"; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
# A value for every setting a file refuses to render without (`${VAR:?...}`: passwords the installer generates, addresses an
# overlay needs); the retired file's variable stays unset so that file is still refused.
grep -ohE '\$\{[A-Z_][A-Z0-9_]*:\?' "$COMPOSE_DIR"/docker-compose*.yml | sed -E 's/^\$\{//; s/:\?$//' | sort -u \
  | grep -vx PIPESHUB_RETIRED_MONGO_APP_USER_FILE | sed 's/.*/&=floor-test-&/' >"$TMP/env"
: >"$TMP/pgbackrest.env"
echo "PGBACKREST_ENV_FILE=$TMP/pgbackrest.env" >>"$TMP/env"

fail=0
render() { # render <label> <profiles> <file...>
  local label="$1" profiles="$2" args=() f out; shift 2
  for f in "$@"; do args+=(-f "$COMPOSE_DIR/$f"); done
  if out="$(env -i PATH="$PATH" HOME="$TMP" COMPOSE_PROFILES="$profiles" \
      "$BIN" "${args[@]}" --project-directory "$COMPOSE_DIR" --env-file "$TMP/env" -p compose-floor config -q 2>&1)"; then
    echo "ok   $label"
  else
    echo "FAIL $label"; printf '%s\n' "$out" | head -5 | sed 's/^/     /'; fail=1
  fi
}

echo "Docker Compose $MIN (install.sh MIN_COMPOSE)"
render "docker-compose.yml, no profile" "" docker-compose.yml
render "docker-compose.yml, every profile" "$PROFILES" docker-compose.yml
for path in "$COMPOSE_DIR"/docker-compose.*.yml; do
  f="${path##*/}"
  case " $STANDALONE $RETIRED " in
    *" $f "*) ;;
    *)
      # docker-compose.<x>.<y>.yml layers on docker-compose.<y>.yml when that file exists.
      stem="${f#docker-compose.}"; stem="${stem%.yml}"; parent="docker-compose.${stem##*.}.yml"
      if [[ "$stem" == *.* && -f "$COMPOSE_DIR/$parent" ]]; then
        render "docker-compose.yml + $parent + $f, every profile" "$PROFILES" docker-compose.yml "$parent" "$f"
      else
        render "docker-compose.yml + $f, every profile" "$PROFILES" docker-compose.yml "$f"
      fi ;;
  esac
done
for f in $STANDALONE; do render "$f" "" "$f"; done
exit "$fail"
