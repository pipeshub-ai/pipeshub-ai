#!/usr/bin/env bash
# Run a command inside a real memory limit: a systemd scope with MemoryMax=<MB> and no swap, as the calling user.
# Fails loudly unless the limit is in force. From inside the scope it prints memory.max, memory.swap.max and the uid,
# then proves the kernel kills an allocation past the limit (a negative control), then runs the command.
# Usage: scripts/run_in_memory_limit.sh <MB> <command...>   (needs passwordless sudo and systemd, as CI runners have)
set -euo pipefail

limit_mb=$1
shift
if ! command -v systemd-run >/dev/null || ! command -v setpriv >/dev/null; then
  echo "run_in_memory_limit: systemd-run and setpriv are required; refusing to run without the limit" >&2
  exit 2
fi

inside=$(cat <<'INNER'
set -euo pipefail
limit_mb=$1
shift
cgroup=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)
max=$(cat "$cgroup/memory.max")
swap=$(cat "$cgroup/memory.swap.max" 2>/dev/null || echo "absent")
swap_total=$(awk '/^SwapTotal:/ {print $2}' /proc/meminfo)
echo "memory limit: cgroup=$cgroup memory.max=$max memory.swap.max=$swap SwapTotal_kB=$swap_total uid=$(id -u)"
if [ "$max" = max ] || [ "$max" -gt $((limit_mb * 1024 * 1024)) ]; then
  echo "memory limit not in force (memory.max=$max)" >&2; exit 3
fi
if [ "$swap" != 0 ] && { [ "$swap" != absent ] || [ "$swap_total" != 0 ]; }; then
  echo "swap not capped (memory.swap.max=$swap, SwapTotal=${swap_total} kB): a test could pass by swapping" >&2; exit 3
fi
if [ "$(id -u)" = 0 ]; then
  echo "running as root inside the limit: expected the calling user" >&2; exit 3
fi
# Negative control: touching more than the limit must be killed by the kernel.
set +e
python3 -c "import sys; b = b'\x01' * ((int(sys.argv[1]) + 256) << 20); print('allocated', len(b))" "$limit_mb"
code=$?
set -e
if [ "$code" -ne 137 ] && [ "$code" -ne -9 ]; then
  echo "negative control: an allocation past the limit was not OOM-killed (exit $code)" >&2; exit 3
fi
echo "negative control: OOM-killed as expected"
exec "$@"
INNER
)

# OOMPolicy=continue: an OOM kill inside the scope (the negative control below, the pdfium process the OCR route lets
# the kernel take first) ends that process only. systemd's default, stop, ends the whole scope with SIGTERM (exit 143).
exec sudo --preserve-env systemd-run --scope --quiet -p "MemoryMax=${limit_mb}M" -p MemorySwapMax=0 -p OOMPolicy=continue -- \
  setpriv --reuid "$(id -u)" --regid "$(id -g)" --init-groups \
  env "PATH=$PATH" "HOME=$HOME" bash -c "$inside" run_in_memory_limit "$limit_mb" "$@"
