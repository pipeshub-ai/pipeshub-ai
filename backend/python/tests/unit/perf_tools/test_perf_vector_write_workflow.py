"""Self-tests of ``.github/workflows/perf-vector-write.yml`` and its gate manifest.

The workflow is the only place the vector write path's timing, memory and baseline gates are decided (a shared host's load moves
one arm 2.6x), so a gate that quietly stops running must fail a test: a renamed or deleted test file marked built, a flag that says
built for a file that is not there, or a workflow edit that unpins an action or leaves the 4-CPU runner.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.perf.indexing_throughput import gate_manifest

WORKFLOW = (
    Path(__file__).resolve().parents[5]
    / ".github"
    / "workflows"
    / "perf-vector-write.yml"
)
BACKEND = gate_manifest.ROOT
# Every job is skipped once it has passed on the pull request (rerun-gate.yml).
RERUN_GATE = "!contains(needs.rerun-gate.outputs.passed, '\"{}\"')"


def _workflow() -> dict:
    doc = yaml.safe_load(WORKFLOW.read_text())
    doc["on"] = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` as True
    return doc


def test_workflow_shape() -> None:
    wf = _workflow()
    assert wf["permissions"] == {"contents": "read"}
    # the gates run on the 4-CPU runner of speed.yml (indexing) and only by hand (a scheduled trigger comes with the first gate test)
    gates = wf["jobs"]["gates"]
    assert "runner=4cpu-linux-x64" in gates["runs-on"]
    assert gates["if"] == f"github.event_name == 'workflow_dispatch' && github.event.inputs.gate != 'w1-ab' && {RERUN_GATE.format('gates')}"
    assert "schedule" not in wf["on"]
    options = wf["on"]["workflow_dispatch"]["inputs"]["gate"]["options"]
    assert options == [*gate_manifest.gates(), "w1-ab"]
    # the A/B runs on a pull request from this repository (never a fork) and on dispatch, on the same runner, from the same rule module
    ab = wf["jobs"]["w1-store-ab"]
    assert "runner=4cpu-linux-x64" in ab["runs-on"]
    assert "head.repo.full_name == github.repository" in ab["if"] and "inputs.gate == 'w1-ab'" in ab["if"]
    assert "tests.perf.indexing_throughput.w1_store_ab" in "\n".join(st.get("run", "") for st in ab["steps"])
    assert "@sha256:" in ab["env"]["QDRANT_IMAGE"]
    for path in ("w1_ab.py", "w1_store_ab.py", "vector_write_harness.py"):
        assert f"backend/python/tests/perf/indexing_throughput/{path}" in wf["on"]["pull_request"]["paths"]
    # the self-test job is the only other one a pull request starts
    assert wf["jobs"]["harness-selftest"]["if"] == f"github.event_name == 'pull_request' && {RERUN_GATE.format('harness-selftest')}"
    # every action is pinned to a full commit SHA
    for job in wf["jobs"].values():
        for step in job.get("steps", []):
            if "uses" in step:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step[
                    "uses"
                ]
    # the dispatch input reaches the shell only through env
    text = WORKFLOW.read_text()
    assert "${{ github.event.inputs.gate }}" not in "\n".join(
        s.get("run", "") for j in wf["jobs"].values() for s in j.get("steps", [])
    )
    assert text.count("GATE_INPUT") >= 3


def test_manifest_flags_agree_with_the_files() -> None:
    """built=true needs the file; built=false needs its absence, so the PR that adds a gate test must flip the flag."""
    for gate in gate_manifest.gates():
        for e in gate_manifest.entries(gate):
            exists = (BACKEND / e["path"]).is_file()
            assert exists == e["built"], (
                f"{gate}: {e['path']} built={e['built']} but file exists={exists}"
            )


def test_gates_fail_on_a_missing_test_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A test marked built that is not on disk fails (exit 2); it is never silently dropped from the run."""
    manifest = tmp_path / "gates.json"
    manifest.write_text(
        '{"smoke": [{"path": "tests/perf/x_missing.py", "built": true}, {"path": "tests/perf/y_later.py", "built": false}]}'
    )
    monkeypatch.setattr(gate_manifest, "MANIFEST", manifest)
    monkeypatch.setattr(gate_manifest, "ROOT", tmp_path)
    assert gate_manifest.main(["smoke"]) == 2
    with pytest.raises(gate_manifest.GateTestMissing):
        gate_manifest.built_paths("smoke", tmp_path)
    # once the file exists the gate lists it, and the unbuilt one is only a notice
    (tmp_path / "tests/perf").mkdir(parents=True)
    (tmp_path / "tests/perf/x_missing.py").write_text("")
    capsys.readouterr()
    assert gate_manifest.main(["smoke"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "tests/perf/x_missing.py"
    assert "gate test not built yet: tests/perf/y_later.py" in out.err
    assert gate_manifest.main(["nope"]) == 3


def test_no_built_test_prints_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """With nothing built the selection is zero bytes: one empty line would be read as a path and select the working directory."""
    manifest = tmp_path / "gates.json"
    manifest.write_text('{"smoke": [{"path": "tests/perf/later.py", "built": false}]}')
    monkeypatch.setattr(gate_manifest, "MANIFEST", manifest)
    assert gate_manifest.main(["smoke"]) == 0
    assert capsys.readouterr().out == ""
