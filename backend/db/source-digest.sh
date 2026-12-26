#!/bin/sh
# The SHA-256 of the migration image's source: each file under DIR, named by its path from DIR and hashed, in byte
# order of the names; times and owners do not count. The image runs it on its /app at build time (source-sha256);
# install.sh runs it on the same files exported from the build context, to tell an image of this checkout from one
# built from another. usage: source-digest.sh DIR
set -eu
cd "$1"
if command -v sha256sum >/dev/null 2>&1; then sum() { sha256sum "$@"; }; else sum() { shasum -a 256 "$@"; }; fi
find . -type f ! -path ./source-sha256 | LC_ALL=C sort | while IFS= read -r f; do sum "$f"; done | sum | cut -d' ' -f1
