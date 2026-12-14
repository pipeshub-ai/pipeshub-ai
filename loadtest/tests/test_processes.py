"""The one process classifier: exact label maps for the stack's process trees."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lt import agent, processes  # noqa: E402

TREES = json.loads((Path(__file__).parent / "fixtures" / "process_trees.json").read_text(encoding="utf-8"))
TREES.pop("_note")


@pytest.mark.parametrize("name", sorted(TREES))
def test_exact_mapping(name: str) -> None:
    tree = TREES[name]
    procs = {pid: (ppid, args) for pid, ppid, args in tree["procs"]}
    got = {str(pid): lab.label for pid, lab in processes.label_tree(procs).items()}
    assert got == tree["expected"]


def test_a_main_is_marked_and_its_children_are_not() -> None:
    tree = TREES["app"]
    labels = processes.label_tree({pid: (ppid, args) for pid, ppid, args in tree["procs"]})
    assert labels[40].main and not labels[41].main and not labels[42].main
    assert labels[21].main is False  # an MCP child of the API inherits; it is not a second API


def test_classify_keeps_the_single_argument_contract() -> None:
    assert processes.classify("python -m app.connectors_main") == "connector"
    assert agent.classify("python -m app.indexing_main") == "indexing"
    assert agent.classify("watchmedo auto-restart -- python -m app.connectors_main") is None
    assert agent.classify("/bin/sh -c sleep 1") is None
    assert agent.classify("") is None


def test_classify_with_a_chain_inherits_from_the_topmost_match() -> None:
    chain = ["bash /app/process_monitor.sh", "python -m app.indexing_main"]
    assert processes.classify("python -c spawn_main()", chain) == "indexing"
    # the supervisor's own children are not the supervisor
    assert processes.classify("sleep 5", ["bash /app/process_monitor.sh"]) is None


def test_argv_not_substring() -> None:
    """A command that merely mentions a module is not that service."""
    assert processes.classify("tail -f /var/log/app.query_main.log") is None
    assert processes.classify("grep app.indexing_main /tmp/x") is None
    assert processes.classify("node /app/node_modules/x/dist/index.js") == "node"  # argv[1] rule, no chain


def test_every_service_the_supervisor_starts_has_a_rule() -> None:
    """`deployment/process_monitor.sh` is the source of the mains; a service added there must be labelled here."""
    script = Path(__file__).resolve().parents[2] / "deployment" / "process_monitor.sh"
    if not script.exists():
        pytest.fail(f"{script} is missing: the loadtest job checks out the whole repository")
    started = set(re.findall(r"python -m (app\.\w+_main)", script.read_text(encoding="utf-8")))
    assert started, "no spawn lines found: the pattern no longer matches the script"
    assert started <= set(processes.MODULE_LABELS), sorted(started - set(processes.MODULE_LABELS))


def test_t0_does_not_import_boto3() -> None:
    """The test job installs the tools lock, which has no boto3: nothing the T0 tests import may need it."""
    code = (
        "import sys, importlib;"
        "[importlib.import_module(m) for m in ('lt.agent','lt.processes','lt.logscan','lt.series','lt.soak',"
        "'lt.soak_report',"
        "'lt.segments','lt.target','lt.cli','lt.metrics')];"
        "sys.exit(1 if 'boto3' in sys.modules or 'botocore' in sys.modules else 0)"
    )
    import subprocess

    out = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr
