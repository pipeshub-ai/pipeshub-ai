#!/usr/bin/env bash
# shellcheck shell=bash
# Sourced by docling_offline_first_parse.sh. A detached container is removed by the script's cleanup, not by --rm, so
# its exit code and OOM flag can still be read after it dies.
# container_failure NAME: prints "exited with code N, OOM killed" and returns 0 when NAME is not running with a
# clean state; returns 1 when it is running or exited 0 without an OOM kill.
container_failure() {
  local state running code oom
  state="$(docker inspect -f '{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$1" 2>/dev/null)" || { echo "container $1 is gone"; return 0; }
  read -r running code oom <<<"$state"
  [[ "$running" = true ]] && return 1
  if [[ "$oom" = true ]]; then echo "container $1 was OOM killed (exit code $code)"; return 0; fi
  [[ "$code" = 0 ]] && return 1
  echo "container $1 exited with code $code"
}
