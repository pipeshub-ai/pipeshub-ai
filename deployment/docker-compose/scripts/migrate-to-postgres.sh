#!/usr/bin/env bash
# Moves a Docker Compose install's document store from MongoDB to PostgreSQL with the migration tool.
#
#   scripts/migrate-to-postgres.sh --offline       open the import login, stop the application, preflight, copy and verify
#                                                  (migrate --offline), close the import login
#   scripts/migrate-to-postgres.sh --online        needs docker-compose.docstore-shadow.yml in PIPESHUB_COMPOSE_OVERRIDES
#                                                  (MongoDB is already the replica set rs0 that the change stream needs):
#                                                  restarts the application in shadow mode, then opens the import login,
#                                                  preflight, copies while the application runs (migrate --online) and
#                                                  follows MongoDB until Ctrl+C (or a signal to its process group). The
#                                                  login stays open: cutover, reverse and rollback --online write as it
#   scripts/migrate-to-postgres.sh --close-login   close the import login (after an online move, or when `status` warns)
#   scripts/migrate-to-postgres.sh --reset         empty the copied tables after a failed copy, so it can run again
#
# Before it: the `postgres` and `postgres-migrate` profiles in COMPOSE_PROFILES, the PG_*_PASSWORD values in the env file, and
# `docker compose up -d postgres pgbouncer pipeshub-migrate` done (the schema job exited 0). It exits like the tool: 0 done,
# 1 refused or found problems, 2 error. Re-running after a failed or interrupted run is safe. scripts/docstore-migrate.sh says how
# the install is found; no password is printed.
set -euo pipefail
# stdout carries only the tool's reports: Compose's own output (container states, BuildKit progress) goes to stderr

usage() { sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; }
MODE=""
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --offline|--online|--close-login|--reset)
      [ -z "$MODE" ] || { echo "choose one of --offline, --online, --close-login, --reset" >&2; exit 2; }
      MODE="$arg" ;;
    *) echo "unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done
[ -n "$MODE" ] || { usage >&2; exit 2; }

# shellcheck source-path=SCRIPTDIR source=docstore-migrate.sh
. "$(dirname "${BASH_SOURCE[0]}")/docstore-migrate.sh"

if [ "$MODE" = --close-login ]; then import_login_close; exit; fi

if [ "$MODE" = --online ]; then
  if ! has_override docker-compose.docstore-shadow.yml; then
    {
      echo "The online move needs the application in shadow mode with the write fence: docker-compose.docstore-shadow.yml"
      echo "(DOC_STORE=shadow and DOC_STORE_FENCE=on) is missing from PIPESHUB_COMPOSE_OVERRIDES."
      echo "Set it in $ENV_FILE, then run $0 --online again (it restarts the application):"
      echo "  PIPESHUB_COMPOSE_OVERRIDES=${_ov:+$_ov:}docker-compose.docstore-shadow.yml"
    } >&2
    exit 1
  fi
  "${DC[@]}" up -d pipeshub-ai >&2
fi

KEEP_LOGIN=0
# any exit closes the login, unless an online move is running that still writes as it. The exit status stays the run's: a failed
# close prints its own warning and must not turn a finished copy (0) or an error (2) into a refusal (1).
trap 'rc=$?; [ "$KEEP_LOGIN" = 1 ] || import_login_close || true; exit "$rc"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
import_login_open

case "$MODE" in
  --reset)
    docstore reset --yes ;;
  --offline)
    "${DC[@]}" stop pipeshub-ai >&2
    docstore preflight
    docstore migrate --offline
    echo "Copied and verified. Start the application on PostgreSQL:" >&2
    echo "  ${DC[*]} -f docker-compose.postgres-docstore.yml up -d pipeshub-ai" >&2
    echo "and add docker-compose.postgres-docstore.yml to PIPESHUB_COMPOSE_OVERRIDES in the env file to keep it." >&2
    echo "If that start refuses the change of store and prints a PIPESHUB_STORES_CHANGE code, set it in the env file and start again; do not run the move again." >&2 ;;
  --online)
    docstore preflight --allow-clients
    docstore migrate --online
    KEEP_LOGIN=1
    echo "Following MongoDB; stop with Ctrl+C. Run cutover and reverse with scripts/docstore-migrate.sh while the import login is open." >&2
    # A handler, not '' (an ignored signal stays ignored in docker, which then never stops the follower): docker gets Ctrl+C and
    # passes it on, the tool stops and exits, and this shell goes on to the message.
    trap 'true' INT TERM
    rc=0
    docstore follow run || rc=$?
    echo "The follower stopped. The import login stays open while the move runs; close it when the move is over: $0 --close-login" >&2
    exit "$rc" ;;
esac
