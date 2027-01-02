#!/usr/bin/env bash
# Release helpers for a small service.
set -euo pipefail
source ./lib/common.sh

readonly OUT_DIR="out"

# Prints a message to stderr.
log() {
  echo "[deploy] $*" >&2
}

die() {
  log "$@"
  exit 1
}

function build {
  log "building"
  mkdir -p "$OUT_DIR"
  compile() { cc -o "$OUT_DIR/app" main.c; }
  compile
}

function test_all() {
  build
  ./run_tests.sh || die "tests failed"
}

package() {
  tar -czf "$OUT_DIR/app.tgz" -C "$OUT_DIR" app
}

upload() {
  local target="${1:?target}"
  scp "$OUT_DIR/app.tgz" "$target:/srv/"
}

function rollback {
  log "rolling back"
}

case "${1:-}" in
  build) build ;;
  release) test_all && package && upload "$2" ;;
  *) die "usage: $0 build|release HOST" ;;
esac
