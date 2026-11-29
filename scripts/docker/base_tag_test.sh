#!/usr/bin/env bash
# base_tag.sh is deterministic, follows the Python locks, and ignores application code.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/backend/python/requirements" "$tmp/backend/python/app"
cp "$ROOT/Dockerfile.base" "$tmp/Dockerfile.base"
cp "$ROOT/backend/python/pyproject.toml" "$tmp/backend/python/pyproject.toml"
for f in install.sh build.lock runtime.lock vcs.lock; do
  cp "$ROOT/backend/python/requirements/$f" "$tmp/backend/python/requirements/$f"
done
printf 'x = 1\n' > "$tmp/backend/python/app/code.py"

hash1="$(BASE_TAG_ROOT="$tmp" bash "$ROOT/scripts/docker/base_tag.sh" --hash)"
hash2="$(BASE_TAG_ROOT="$tmp" bash "$ROOT/scripts/docker/base_tag.sh" --hash)"
[ "$hash1" = "$hash2" ] || { echo "hash is not stable: $hash1 vs $hash2"; exit 1; }

printf '\n# changed\n' >> "$tmp/backend/python/requirements/runtime.lock"
hash3="$(BASE_TAG_ROOT="$tmp" bash "$ROOT/scripts/docker/base_tag.sh" --hash)"
[ "$hash1" != "$hash3" ] || { echo "hash did not change when runtime.lock changed"; exit 1; }

printf '\n# app\n' >> "$tmp/backend/python/app/code.py"
hash4="$(BASE_TAG_ROOT="$tmp" bash "$ROOT/scripts/docker/base_tag.sh" --hash)"
[ "$hash3" = "$hash4" ] || { echo "hash changed when only application code changed"; exit 1; }

tags="$(BASE_TAG_ROOT="$tmp" bash "$ROOT/scripts/docker/base_tag.sh")"
printf '%s\n' "$tags" | grep -q "^python-deps-${hash4}$"
printf '%s\n' "$tags" | grep -q "^runtime-${hash4}$"
printf '%s\n' "$tags" | grep -q "^models-bge-${hash4}$"
echo "base_tag_test: ok"
