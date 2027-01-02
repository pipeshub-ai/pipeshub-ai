#!/usr/bin/env bash
# Pull images from a registry, retrying with backoff. Docker Hub's token service
# (auth.docker.io) answers 500 and 504 for minutes at a time; a single pull then
# fails the job before any test runs.
#
#   docker_pull_retry.sh IMAGE...                pull each image
#   docker_pull_retry.sh --compose FILE... [-- SERVICE...]
#                                                pull every image the files name, or those of the services
#                                                and of what they depend on
set -euo pipefail

attempts=5
delay=10

if [ "${1:-}" = "--compose" ]; then
  [ -n "${2:-}" ] || { echo "::error::--compose needs a file"; exit 2; }
  shift
  pull=(docker compose)
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    pull+=(-f "$1")
    shift
  done
  [ "${1:-}" != "--" ] || shift
  pull+=(pull --quiet --include-deps "$@")
else
  [ "$#" -gt 0 ] || { echo "::error::no image to pull"; exit 2; }
  pull=()
fi

run_pull() {
  if [ "${#pull[@]}" -gt 0 ]; then
    "${pull[@]}"
  else
    local image
    for image in "$@"; do
      docker pull --quiet "$image" || return 1
    done
  fi
}

for attempt in $(seq 1 "$attempts"); do
  if run_pull "$@"; then
    exit 0
  fi
  if [ "$attempt" -lt "$attempts" ]; then
    echo "::warning::image pull failed (attempt $attempt of $attempts); retrying in ${delay}s"
    sleep "$delay"
    delay=$((delay * 2))
  fi
done
echo "::error::image pull failed after $attempts attempts"
exit 1
