# shellcheck shell=bash
# For the installer's suites, after TMP_ROOT is set: source it.
#
# The installer stops on a machine with less than 4 CPU cores, and GitHub's macOS runners have 3. What the suites say must
# not depend on the machine they run on, so on macOS the installer reads 8 cores and 32 GB from this sysctl.
if [[ "$(uname)" == Darwin ]]; then
  mkdir -p "$TMP_ROOT/roomy-mac"
  cat >"$TMP_ROOT/roomy-mac/sysctl" <<'EOF'
#!/bin/sh
case "$*" in
  "-n hw.logicalcpu") echo 8 ;;
  "-n hw.memsize") echo 34359738368 ;;
  *) exec /usr/sbin/sysctl "$@" ;;
esac
EOF
  chmod +x "$TMP_ROOT/roomy-mac/sysctl"
  export PATH="$TMP_ROOT/roomy-mac:$PATH"
fi
