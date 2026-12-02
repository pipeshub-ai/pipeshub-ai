#!/bin/sh
# Builds the Claude Code engine image from the admin's own copy of the binary.
#
#   deployment/sandbox-images/claude-code/build.sh --binary PATH [--version VERSION] [--tag TAG]
#   deployment/sandbox-images/claude-code/build.sh --binary PATH --candidate VERSION --digest sha256:HEX
#
# PATH is the `claude` executable the admin installed from Anthropic (for example
# ~/.local/share/claude/versions/<version>). The allowlist lists every tested version it accepts (CC-VERSIONS);
# --version picks one (default: the first listed), and PATH must hash to the binaryDigest it pins, or the build stops
# before docker runs. ./install.sh --add-claude-code finds the binary, picks the version by its digest and runs this. Nothing is downloaded and the image is not pushed
# anywhere by this script: it stays where the admin builds it (D29). The steps are engine-build.sh's.
# With --candidate and --digest (CC1, PipesHub's admission of a new version), the binary is verified against that
# digest instead and the image is tagged VERSION-candidate, which no deployment runs.
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec sh "$HERE/../engine-build.sh" claude_code "$@"
