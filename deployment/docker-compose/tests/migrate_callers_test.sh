#!/usr/bin/env bash
# Every file outside the tests that runs the schema upgrade (db.migrate) or waits for it (db.wait_schema), or that names the
# migration image, is listed below with why it is safe. Each path listed stops the application before the upgrade
# and starts it after, or runs on a database nothing serves from. The upgrade's locks are measured for a stopped application
# only, so a new caller fails here until it is reviewed. A file that drops off the list fails too, so the list stays exact.
# Needs git (it reads the tracked and untracked, not ignored, files) and python3 (it parses the Python files for imports in any
# form; outside CI it skips that part without python3). Run: bash deployment/docker-compose/tests/migrate_callers_test.sh
set -euo pipefail
cd "$(dirname "$0")/../../.."

# Each line: a file, then why it is safe.
# read, not $(cat <<END): bash 3.2 cannot parse a here-document with an apostrophe inside $( ).
IFS= read -r -d '' LIST <<'END' || true
.github/workflows/db-migrations.yml CI: upgrades a throwaway database
.github/workflows/release-publish.yml publishes only: builds and pushes the image, never runs it against a database
backend/db/Dockerfile the migration image; Compose runs it as pipeshub-migrate, which the app waits for and is stopped for
backend/db/doctor.py names the command in its advice and reads the runner's report; upgrades nothing
backend/db/env.py the runner's Alembic environment, loaded by db.migrate as it upgrades; imports a constant from it
backend/db/maintain.py the maintenance workers import the runner's lock, address and exit codes; they never run its upgrade
backend/nodejs/apps/src/scripts/docstore-migrate/config.ts the document-store move's schema step; on Compose it is off (MIGRATE_SCHEMA_COMMAND=none in scripts/docstore-migrate.sh) and pipeshub-migrate runs it
backend/nodejs/apps/src/scripts/docstore-migrate/preflight.ts names the command in an error message; runs nothing
contracts/supply-chain/image-pins.json publishes only: the digest pin of the released image, never run against a database
deployment/docker-compose/docker-compose.yml the pipeshub-migrate job; every service that talks to PostgreSQL waits for it and is stopped while it runs (tests/compose_migrate_deps_test.sh)
deployment/docker-compose/docker-compose.postgres-only.yml the migration image for the maintenance workers, which wait for pipeshub-migrate and are stopped while it runs
deployment/docker-compose/install.sh pulls the image and checks its signature; the job runs only in Compose's own start, which stops the application first (tests/compose_migrate_order_test.sh)
deployment/docker-compose/scripts/move-arangodb-to-postgres.sh runs the job only while the application has nothing in PostgreSQL yet, so on a database nothing serves from; skipped when its documents are there (tests/move_arangodb_test.sh)
deployment/e2e/pg_migrate.sh the end-to-end lane's one-shot job, before the app starts, on a fresh database
deployment/native/launcher/src/launcher.ts the native launcher migrates on start, before it starts any service
scripts/pg_graph_it_local.sh runs scripts/prepare_pg_test_db.sh in the migration image, on a throwaway PostgreSQL container of its own
scripts/prepare_pg_test_db.sh prepares a test database
scripts/release_artifacts.py publishes only: lists the image among the released ones, never runs it against a database
END
reason() { printf '%s\n' "$LIST" | awk -v f="$1" '$1 == f {sub(/^[^ ]+ +/, ""); print; found = 1} END {exit !found}'; }

# `-m db.migrate` on a command line, "db.migrate" as a module name in a list or call, an import of db.migrate or db.wait_schema
# (or of names from them), or a reference to their main.
call='-m[[:space:]]+db\.(migrate|wait_schema)([^a-z_]|$)|["'"'"']db\.(migrate|wait_schema)["'"'"']|from[[:space:]]+db[[:space:]]+import[^#]*[^a-z_](migrate|wait_schema)([^a-z_]|$)|(import|from)[[:space:]]+db\.(migrate|wait_schema)([^a-z_]|$)|db\.(migrate|wait_schema)\.main([^a-z_]|$)'
fail=0
# The pattern itself: each line before the blank one must match, each after it must not.
while IFS= read -r line; do
  if [ -z "$line" ]; then want=no; continue; fi
  if grep -qE -e "$call" <<< "$line"; then got=yes; else got=no; fi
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
# The migration image, anywhere: a chart, Compose job or script that runs its default command upgrades the database.
image='pipeshubai/pipeshub-migrate|PIPESHUB_MIGRATE_IMAGE'

# An import of db.migrate or db.wait_schema in any form a line grep misses: `from db import (` with the names on later lines,
# a relative import inside the db package, `import db` then db.migrate, or the module name as a string. Prints each Python file
# (tracked or untracked, not ignored) that has one; with --self-check, judges inline sources instead.
IFS= read -r -d '' AST <<'END' || true
import ast, subprocess, sys
T = ("db.migrate", "db.wait_schema")
def hit(name):
    return any(name == t or name.startswith(t + ".") or name.endswith("." + t) or f".{t}." in name for t in T)
def imports(src, path):
    pkg = path.rsplit("/", 1)[0].split("/") if "/" in path else []
    for n in ast.walk(ast.parse(src, path)):
        if isinstance(n, ast.Import) and any(hit(a.name) for a in n.names):
            return True
        if isinstance(n, ast.ImportFrom):
            base = n.module or ""
            if n.level:         # relative: from the file's own package, up level - 1
                base = ".".join(pkg[:len(pkg) - n.level + 1] + ([n.module] if n.module else []))
            if hit(base) or any(hit(f"{base}.{a.name}") for a in n.names):
                return True
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and hit(f"{n.value.id}.{n.attr}"):
            return True
        if isinstance(n, ast.Constant) and n.value in T:
            return True
    return False

if sys.argv[1:] == ["--self-check"]:
    yes = ["from db import (\n    boot_assert,\n    migrate,\n)", "from db import (migrate as m)", "from db import wait_schema",
           "import db.migrate", "import db.migrate as runner", "import os, db.wait_schema", "from db.migrate import (\n    main,\n)",
           "from db.wait_schema import main", "from backend.db.migrate import main", "import db\ndb.migrate.main([])",
           "import importlib\nimportlib.import_module(\n    'db.migrate'\n)", "__import__('db.' 'wait_schema')",
           "runpy.run_module('db.migrate', run_name='__main__')"]
    rel = ["from . import migrate", "from .migrate import main", "from . import (\n    wait_schema,\n)"]
    no = ["from db import maintain", "from db import (\n    boot_assert,\n)", "import db.migrated", "from db.migrate_helpers import x",
          "from db import migrate_plan", "x = 'the db.migrate runner'", "import db\ndb.maintain.main()", "from .maintain import x",
          "import migrate"]
    bad = ([c for c in yes if not imports(c, "app/x.py")] + [c for c in rel if not imports(c, "backend/db/x.py")]
           + [c for c in no if imports(c, "app/x.py") or imports(c, "backend/db/x.py")])
    for c in bad:
        print(f"FAIL the import scan is wrong about: {c!r}")
    print("FAIL the import scan self-check" if bad else "ok   the import scan self-check")
    sys.exit(1 if bad else 0)

files = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard", "--", "*.py", ":!backend/db/versions",
                        ":!backend/db/migrate.py", ":!backend/db/wait_schema.py"], check=True, capture_output=True).stdout
for f in filter(None, files.decode().split("\0")):
    try:
        src = open(f, encoding="utf-8").read()
    except (OSError, UnicodeDecodeError):
        continue        # deleted in the worktree, or not text: the grep sees what it can
    if ("migrate" in src or "wait_schema" in src) and imports(src, f):
        print(f)
END
test_dir='(^|/)(tests?|__tests__)/'
test_file='^(test_.*|.*_test\.[a-z]+|conftest\.py|.*\.(i?test|spec)\.[cm]?[jt]sx?)$'

if command -v python3 >/dev/null 2>&1; then
  python3 -I -c "$AST" --self-check || fail=1
  scan=yes
elif [ "${CI:-}" = true ]; then
  echo "FAIL migrate_callers_test.sh needs python3 to parse the Python imports, and CI has none"; exit 1
else
  echo "skip: the Python import scan needs python3; only the line grep runs"; scan=no
fi

# The runner's own modules and its revisions are excluded: they are what runs, and their text names the command. git grep
# exits 1 when nothing matches, and more on an error.
found="$({
  git grep --untracked -lIE -e "$call" -- . ':!*.md' ':!backend/db/versions' ':!backend/db/migrate.py' ':!backend/db/wait_schema.py' || [ $? -eq 1 ]
  [ "$scan" = no ] || python3 -I -c "$AST"
  git grep --untracked -lIE -e "$image" -- . ':!*.md' || [ $? -eq 1 ]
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
