#!/usr/bin/env bash
# Every file outside the tests that runs the schema upgrade (db.migrate) or waits for it (db.wait_schema), or that a deployment
# names the migration image in, is listed below with why it is safe. Each path listed stops the application before the upgrade
# and starts it after, or runs on a database nothing serves from. The upgrade's locks are measured for a stopped application
# only, so a new caller fails here until it is reviewed. A file that drops off the list fails too, so the list stays exact.
# Needs git (it reads the tracked and untracked, not ignored, files). Run: bash deployment/docker-compose/tests/migrate_callers_test.sh
set -euo pipefail
cd "$(dirname "$0")/../../.."

# Each line: a file, then why it is safe.
# read, not $(cat <<END): bash 3.2 cannot parse a here-document with an apostrophe inside $( ).
IFS= read -r -d '' LIST <<'END' || true
.github/workflows/db-migrations.yml CI: upgrades a throwaway database
backend/db/Dockerfile the migration image; Compose runs it as pipeshub-migrate, which the app waits for and is stopped for
backend/db/doctor.py names the command in its advice and reads the runner's report; upgrades nothing
backend/db/env.py the runner's Alembic environment, loaded by db.migrate as it upgrades; imports a constant from it
backend/db/maintain.py the maintenance workers import the runner's lock, address and exit codes; they never run its upgrade
backend/nodejs/apps/src/scripts/docstore-migrate/config.ts the document-store move's schema step; on Compose it is off (MIGRATE_SCHEMA_COMMAND=none in scripts/docstore-migrate.sh) and pipeshub-migrate runs it
backend/nodejs/apps/src/scripts/docstore-migrate/preflight.ts names the command in an error message; runs nothing
deployment/docker-compose/docker-compose.yml the pipeshub-migrate job; every service that talks to PostgreSQL waits for it and is stopped while it runs (tests/compose_migrate_deps_test.sh)
deployment/docker-compose/docker-compose.postgres-only.yml the migration image for the maintenance workers, which wait for pipeshub-migrate and are stopped while it runs
deployment/e2e/pg_migrate.sh the end-to-end lane's one-shot job, before the app starts, on a fresh database
deployment/native/launcher/src/launcher.ts the native launcher migrates on start, before it starts any service
scripts/prepare_pg_test_db.sh prepares a test database
END
reason() { printf '%s\n' "$LIST" | awk -v f="$1" '$1 == f {sub(/^[^ ]+ +/, ""); print; found = 1} END {exit !found}'; }

# `-m db.migrate` on a command line, "db.migrate" as a module name in a list or call, an import of db.migrate or db.wait_schema
# (or of names from them), or a reference to their main.
call='-m[[:space:]]+db\.(migrate|wait_schema)([^a-z_]|$)|["'"'"']db\.(migrate|wait_schema)["'"'"']|from[[:space:]]+db[[:space:]]+import[^#]*[^a-z_](migrate|wait_schema)([^a-z_]|$)|(import|from)[[:space:]]+db\.(migrate|wait_schema)([^a-z_]|$)|db\.(migrate|wait_schema)\.main([^a-z_]|$)'
fail=0
# The pattern itself: each line before the blank one must match, each after it must not.
while IFS= read -r line; do
  if [ -z "$line" ]; then want=no; continue; fi
  if printf '%s\n' "$line" | grep -qE -e "$call"; then got=yes; else got=no; fi
  [ "$got" = "${want:-yes}" ] || { echo "FAIL the caller pattern says '$got' to: $line"; fail=1; }
done <<'END'
python -m db.migrate
cmd = ["python", "-m", "db.migrate", "--check"]
importlib.import_module("db.migrate").main()
runpy.run_module('db.migrate', run_name="__main__")
from db.migrate import main
from db.migrate import (
import db.migrate
import db.migrate as runner
from db import migrate
from db import boot_assert, migrate
db.migrate.main(["--check"])
python -m db.wait_schema
from db.wait_schema import main
from db import wait_schema

python -m db.maintain fold --watch
from db.migrate_helpers import plan
import db.migrated
from db import migrate_plan
from db import boot_assert
the db.migrate runner's docs
END
# The migration image named in a deployment (a chart or Compose job that runs its default command).
image='pipeshubai/pipeshub-migrate|PIPESHUB_MIGRATE_IMAGE'
test_dir='(^|/)(tests?|__tests__)/'
test_file='^(test_.*|.*_test\.[a-z]+|conftest\.py|.*\.(i?test|spec)\.[cm]?[jt]sx?)$'

# The runner's own modules and its revisions are excluded: they are what runs, and their text names the command. git grep
# exits 1 when nothing matches, and more on an error.
found="$({
  git grep --untracked -lIE -e "$call" -- . ':!*.md' ':!backend/db/versions' ':!backend/db/migrate.py' ':!backend/db/wait_schema.py' || [ $? -eq 1 ]
  git grep --untracked -lIE -e "$image" -- deployment ':!*.md' || [ $? -eq 1 ]
} | sort -u | while IFS= read -r f; do
  [[ "$f" =~ $test_dir || "$(basename "$f")" =~ $test_file ]] || echo "$f"
done)"

for f in $found; do
  if why="$(reason "$f")"; then echo "ok   $f: $why"
  else
    echo "FAIL $f runs the schema upgrade (db.migrate or db.wait_schema) or the migration image, and is not on this test's list."
    echo "     Every path on it stops the application before the upgrade. One that upgrades while the application serves (a"
    echo "     Kubernetes job, a rolling deploy) first needs the upgrade lock gate (backend/db/tests/upgrade_locks.py) to pass with"
    echo "     its rules blocking under load; then add the file here with its reason."
    fail=1
  fi
done
for f in $(printf '%s\n' "$LIST" | cut -d' ' -f1); do
  case $'\n'"$found"$'\n' in *$'\n'"$f"$'\n'*) ;; *) echo "FAIL $f is on the list but no longer runs the upgrade: remove it"; fail=1 ;; esac
done
exit "$fail"
