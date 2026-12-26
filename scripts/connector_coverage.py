#!/usr/bin/env python3
"""Report which shipped connectors have integration coverage, and gate on it.

    scripts/connector_coverage.py             # human-readable report
    scripts/connector_coverage.py --json      # machine-readable
    scripts/connector_coverage.py --check     # non-zero if a NEW gap appeared

Connectors break for reasons no unit test can catch: a provider changes a scope,
deprecates an endpoint, or alters a token-refresh response. The code did not
change, the world did. Only a test that talks to the real service notices, which
is what integration-tests/connectors/ is for — and today most connectors have
none.

The number matters less than the direction. `--check` compares against the
recorded baseline and fails when a connector is registered without a test, so
the gap can shrink over time but cannot silently widen. Update the baseline
deliberately, in a commit, when you add or remove a connector.

What this counts is whether a connector HAS tests, not whether they ran. A
suite whose credentials are missing skips itself, and a skipped suite still
counts as covered here. On the nightly a missing credential fails instead of
skipping (PIPESHUB_REQUIRE_CONNECTOR_SECRETS, see
integration-tests/helper/source_credentials.py), and the run summary names any
suite that covered nothing. A suite no CI job runs (shard_balance.py's
HELD_OUT_CONNECTORS) is not counted: it is there to run by hand. A connector whose live
suite is held out still counts when its simulator suite runs.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Loaded by path too (deployment/docker-compose/tests/release_tooling_test.sh), so scripts/ may not be on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shard_balance import HELD_OUT_CONNECTORS, connector_markers, declared_markers  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
FACTORY = REPO / "backend/python/app/connectors/core/factory/connector_factory.py"
INTEGRATION = REPO / "integration-tests/connectors"
PYTEST_INI = REPO / "integration-tests/pytest.ini"
BASELINE = REPO / "scripts/connector_coverage_baseline.json"

# A registry key and its test directory rarely match character for character.
# Only genuinely different spellings belong here; anything else should be named
# consistently rather than aliased.
ALIASES = {
    "drive": {"google_drive_individual"},
    "driveworkspace": {"google_drive_workspace"},
    "postgresql": {"postgres"},
    "azureblob": {"azure_blob"},
    "azurefiles": {"azure_files"},
    "localfs": {"local_fs"},
    "sharepointonline": {"sharepoint"},
    "confluencedatacenter": {"confluence"},
    "confluencedatacenterpersonal": {"confluence"},
    "jiracloudpersonal": {"jira"},
    "jiradatacenter": {"jira"},
    "jiradatacenterpersonal": {"jira"},
    "gmail": {"gmail_individual"},
    "gmailworkspace": {"gmail", "gmail_workspace"},
    "notionpersonal": {"notion"},
    "dropboxpersonal": {"dropbox"},
    "boxpersonal": {"box"},
    "gitlabpersonal": {"gitlab"},
    # Not "github": a test directory by that name would shadow the PyGithub package. Its simulator tests are
    # github_teams/github_sim_personal_test.py.
    "github": {"github_personal", "github_teams"},
    "githubteams": {"github", "github_teams"},
    "slackworkspace": {"slack"},
    "outlookpersonal": {"outlook"},
}

# Not customer-facing connectors; excluded so the percentage means something.
NOT_A_CONNECTOR = {"kb"}


def _imported_from(factory_src: str) -> dict[str, Path]:
    """Class name -> source file, from the factory's `from app... import` lines."""
    found: dict[str, Path] = {}
    imports = re.findall(r"^from (app\.[\w.]+) import \(([^)]*)\)", factory_src, re.M)
    imports += re.findall(r"^from (app\.[\w.]+) import ([\w, ]+)$", factory_src, re.M)
    for module, names in imports:
        path = REPO / "backend/python" / (module.replace(".", "/") + ".py")
        for name in re.findall(r"\w+", names):
            found[name] = path
    return found


def _sync_disabled(cls: str, path: Path | None) -> bool:
    """Whether `cls` is declared with `with_sync_support(False)`: a placeholder with nothing to sync."""
    if path is None or not path.is_file():
        return False
    src = path.read_text(encoding="utf-8")
    m = re.search(rf"@ConnectorBuilder\((.*?)\n(?:@[^\n]*\n)*class {cls}\b", src, re.S)
    if not m:
        return False
    # The decorator body can span other classes' decorators; keep only the last one.
    decorator = m.group(1).rsplit("@ConnectorBuilder(", 1)[-1]
    return re.search(r"with_sync_support\(\s*False\s*\)", decorator) is not None


def registered_connectors() -> dict[str, str]:
    """Registry key -> class name, for the main and beta registries.

    Connectors declared without sync support are left out: they are placeholders
    with nothing an integration test could check.
    """
    src = FACTORY.read_text(encoding="utf-8")
    sources = _imported_from(src)
    found: dict[str, str] = {}
    for block in ("_connector_registry", "_beta_connector_definitions"):
        m = re.search(rf"{block}[^=]*=\s*\{{(.*?)\n    \}}", src, re.S)
        if not m:
            continue
        for key, cls in re.findall(r"""['"]([a-z0-9_]+)['"]\s*:\s*(\w+)""", m.group(1)):
            found[key] = cls
    return {
        k: v for k, v in found.items()
        if k not in NOT_A_CONNECTOR and not _sync_disabled(v, sources.get(v))
    }


def _runs_in_ci(test_file: Path, suites: set[str]) -> bool:
    """Whether a CI job runs `test_file`: one of its connector markers is not held out.

    A file that names no connector marker goes by its directory's name."""
    marked = set(re.findall(r"\bmark\.(\w+)", test_file.read_text(encoding="utf-8"))) & suites
    return bool((marked or {test_file.parent.name}) - HELD_OUT_CONNECTORS)


def tested_connectors() -> set[str]:
    """Directories under integration-tests/connectors that hold a test a CI job runs."""
    if not INTEGRATION.is_dir():
        return set()
    suites = connector_markers(declared_markers(PYTEST_INI.read_text(encoding="utf-8")))
    return {
        d.name
        for d in INTEGRATION.iterdir()
        if d.is_dir() and any(_runs_in_ci(f, suites) for f in (*d.glob("*_test.py"), *d.glob("test_*.py")))
    }


def covered(key: str, tests: set[str]) -> str | None:
    """The test directory covering this registry key, if any."""
    for candidate in {key, *ALIASES.get(key, set())}:
        if candidate in tests:
            return candidate
    return None


def build_report() -> dict:
    registry = registered_connectors()
    tests = tested_connectors()
    rows = []
    for key in sorted(registry):
        by = covered(key, tests)
        rows.append({"connector": key, "class": registry[key], "tested_by": by})
    have = [r for r in rows if r["tested_by"]]
    orphan = sorted(tests - {r["tested_by"] for r in have if r["tested_by"]})
    return {
        "total": len(rows),
        "covered": len(have),
        "uncovered": len(rows) - len(have),
        "percent": round(100 * len(have) / len(rows), 1) if rows else 0.0,
        "connectors": rows,
        "test_dirs_without_a_registered_connector": orphan,
    }


def print_report(rep: dict) -> None:
    print(f"Connector integration coverage: {rep['covered']}/{rep['total']} ({rep['percent']}%)")
    print()
    have = [r for r in rep["connectors"] if r["tested_by"]]
    miss = [r for r in rep["connectors"] if not r["tested_by"]]
    if have:
        print(f"  Covered ({len(have)}):")
        for r in have:
            suffix = "" if r["tested_by"] == r["connector"] else f"  -> {r['tested_by']}"
            print(f"    {r['connector']}{suffix}")
        print()
    if miss:
        print(f"  No integration test that CI runs ({len(miss)}):")
        for r in miss:
            print(f"    {r['connector']}")
        print()
    if rep["test_dirs_without_a_registered_connector"]:
        print("  Test directories with no registered connector:")
        for d in rep["test_dirs_without_a_registered_connector"]:
            print(f"    {d}")
        print()


def check(rep: dict) -> int:
    """Fail when a connector is registered without a test that was not there before."""
    if not BASELINE.exists():
        print(f"No baseline at {BASELINE.relative_to(REPO)}. Create it with:")
        print("  scripts/connector_coverage.py --write-baseline")
        return 1

    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    known = set(baseline.get("uncovered_connectors", []))
    now = {r["connector"] for r in rep["connectors"] if not r["tested_by"]}

    new_gaps = sorted(now - known)
    closed = sorted(known - now)

    if closed:
        print("Coverage improved — these connectors now have integration tests:")
        for c in closed:
            print(f"  + {c}")
        print()
        print("Record it:  scripts/connector_coverage.py --write-baseline")
        print()

    if new_gaps:
        print("FAIL: these connectors are registered but have no integration test:")
        for c in new_gaps:
            print(f"  - {c}")
        print()
        print("A connector without one breaks when the provider changes, and nothing")
        print("notices until a user reports it. Add a test under")
        print("integration-tests/connectors/, or record the gap deliberately with")
        print("  scripts/connector_coverage.py --write-baseline")
        return 1

    print(f"OK: no new uncovered connectors ({rep['covered']}/{rep['total']} covered).")
    print("Covered means the connector has tests. Whether they ran depends on")
    print("credentials being present; the run summary names suites that skipped.")
    return 0


def write_baseline(rep: dict) -> int:
    payload = {
        "_comment": (
            "Connectors knowingly shipping without integration coverage. "
            "--check fails when a connector appears that is not listed here, so "
            "this list may shrink freely but should only grow deliberately."
        ),
        "covered": rep["covered"],
        "total": rep["total"],
        "uncovered_connectors": sorted(
            r["connector"] for r in rep["connectors"] if not r["tested_by"]
        ),
    }
    BASELINE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {BASELINE.relative_to(REPO)} ({rep['covered']}/{rep['total']} covered)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--check", action="store_true", help="fail if a new gap appeared")
    ap.add_argument("--write-baseline", action="store_true", help="record the current gaps")
    args = ap.parse_args()

    if not FACTORY.exists():
        print(f"cannot find {FACTORY}", file=sys.stderr)
        return 2

    rep = build_report()
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0
    if args.write_baseline:
        return write_baseline(rep)
    if args.check:
        return check(rep)
    print_report(rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
