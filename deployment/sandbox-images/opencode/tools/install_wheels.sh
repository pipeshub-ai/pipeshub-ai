#!/bin/sh
# Installs requirements.lock into a folder, in the builder stage of an Alpine tools image: install_wheels.sh TARGET
#
# Wheels only, each hash-pinned, no resolver. On arm64 matplotlib publishes no musllinux wheel, so that one package is
# compiled from its hash-pinned source release with hash-pinned build tools (musl-arm64/).
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
TARGET=$1
LOCK=$HERE/requirements.lock
pip_install() {
    python3 -m pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
        --require-hashes --no-deps --no-compile "$@"
}

if [ "$(uname -m)" != aarch64 ]; then
    pip_install --only-binary=:all: --target "$TARGET" -r "$LOCK"
    exit 0
fi
# The lock without matplotlib's entry: its line and the hash lines under it.
awk '/^[^ #]/ { skip = /^matplotlib==/ } !skip' "$LOCK" > /tmp/wheels.lock
pip_install --only-binary=:all: --target "$TARGET" -r /tmp/wheels.lock
apk add --no-cache g++ patch
pip_install --only-binary=:all: -r "$HERE/musl-arm64/build.lock"
pip_install --no-binary=matplotlib --no-build-isolation --target "$TARGET" -r "$HERE/musl-arm64/matplotlib.lock"
