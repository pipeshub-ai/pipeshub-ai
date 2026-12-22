"""The command line's resume and capacity paths, and verify's handling of the store's answers, without a database."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.interface.graph_db_provider import (
    PermissionVerificationUnavailableError,
)
from tests.worldgen import Manifest, Stores, World, WorldSpec, build, passed, verify
from tests.worldgen.__main__ import main, read_progress
from tests.worldgen.load import write_chunk

if TYPE_CHECKING:
    from pathlib import Path

SPEC = WorldSpec(records=800, seed=5, vectors=False)


def progress(path: Path, spec: WorldSpec) -> list[str]:
    """The progress file of a build of ``spec`` that wrote everything: the spec, the structure, then every chunk."""
    w = World(spec)
    lines = [json.dumps({"spec": {k: v for k, v in vars(spec).items() if k != "shape"}}), json.dumps({"chunk": None, "t": 0.1})]
    lines += [json.dumps({"chunk": c.name, "t": 0.1, "facts": asyncio.run(write_chunk(w, c, Stores(None)))}) for c in w.chunks]
    path.write_text("".join(f"{x}\n" for x in lines))
    return lines


def test_a_partial_last_line_is_cut_off_and_the_complete_entries_kept(tmp_path: Path) -> None:
    prog = tmp_path / "progress.jsonl"
    lines = progress(prog, SPEC)
    prog.write_text("".join(f"{x}\n" for x in lines[:-1]) + lines[-1][:40])        # killed in the middle of the last append
    assert [json.dumps(x) for x in read_progress(prog)] == lines[:-1]
    assert prog.read_text() == "".join(f"{x}\n" for x in lines[:-1])                 # the next append starts on a line of its own


def test_a_complete_last_entry_without_its_newline_is_kept_and_the_next_append_starts_a_line(tmp_path: Path) -> None:
    prog = tmp_path / "progress.jsonl"
    lines = progress(prog, SPEC)
    prog.write_text("".join(f"{x}\n" for x in lines[:-1]) + lines[-1])              # killed after the brace, before the newline
    assert [json.dumps(x) for x in read_progress(prog)] == lines
    with prog.open("a") as f:                                                         # what the build's next append does
        f.write(json.dumps({"chunk": "next", "t": 0.1, "facts": {}}) + "\n")
    assert [x.get("chunk") for x in read_progress(prog)][-2:] == [json.loads(lines[-1])["chunk"], "next"]


def test_a_failed_cut_off_repair_leaves_the_checkpoint_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prog = tmp_path / "progress.jsonl"
    lines = progress(prog, SPEC)
    prog.write_text("".join(f"{x}\n" for x in lines[:-1]) + lines[-1][:40])
    before = prog.read_text()

    def disk_full(fd: int) -> None:
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("tests.worldgen.__main__.os.fsync", disk_full)
    with pytest.raises(OSError, match="No space left"):
        read_progress(prog)
    assert prog.read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == ["progress.jsonl"]                # no temporary file left behind


@pytest.mark.parametrize("bad", ["middle", "last-complete"])
def test_a_bad_line_that_is_not_a_cut_off_append_is_refused(tmp_path: Path, bad: str) -> None:
    prog = tmp_path / "progress.jsonl"
    lines = progress(prog, SPEC)
    if bad == "middle":
        lines[3] = lines[3][:30]
    else:
        lines[-1] = lines[-1][:30]
    prog.write_text("".join(f"{x}\n" for x in lines))                               # a newline after it: the append finished
    before = prog.read_text()
    with pytest.raises(ValueError, match="is not a progress entry"):
        read_progress(prog)
    assert prog.read_text() == before


@pytest.mark.timeout(60)
def test_a_resume_with_nothing_left_finishes_while_the_host_is_busy(tmp_path: Path) -> None:
    progress(tmp_path / "progress.jsonl", SPEC)
    assert main(["build", "--out", str(tmp_path), "--resume", "--capacity-cmd", "false", "--workers", "1",
                 "--sample-records", "100", "--sample-chunks", "4"]) == 0
    planned = asyncio.run(build(SPEC, Stores(None), sample_records=100, sample_chunks=4))
    assert Manifest.read(tmp_path / "manifest.json").sha256 == planned.sha256


class FakeGraph:
    """Answers check_access as the oracle's facts say for the world's org, and with nothing for any other org."""

    def __init__(self, m: Manifest, foreign: Exception | None = None) -> None:
        self.m, self.foreign = m, foreign

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str) -> dict:
        return {}

    async def check_access(self, user_key: str, org_id: str, *, node_ids, access=None) -> SimpleNamespace:
        if org_id != self.m.org_id:
            if self.foreign:
                raise self.foreign
            return SimpleNamespace(node_ids=frozenset(), placeholder_ids=frozenset())
        return SimpleNamespace(node_ids=frozenset(set(node_ids) & set(self.m.access["admitted"][user_key])), placeholder_ids=frozenset())


@pytest.fixture(scope="module")
def manifest() -> Manifest:
    return asyncio.run(build(SPEC, Stores(None), sample_records=100, sample_chunks=4))


def test_a_store_that_agrees_and_refuses_the_foreign_org_passes(manifest: Manifest) -> None:
    report = asyncio.run(verify(manifest, FakeGraph(manifest)))
    assert passed(report) and report["isolation"] == {"admitted": 0, "pairs": 6 * len(manifest.access["records"])}


def test_an_unavailable_check_on_the_foreign_org_fails_verify_instead_of_counting_as_a_refusal(manifest: Manifest) -> None:
    with pytest.raises(PermissionVerificationUnavailableError):
        asyncio.run(verify(manifest, FakeGraph(manifest, foreign=PermissionVerificationUnavailableError())))


def test_a_report_without_isolation_pairs_does_not_pass(manifest: Manifest) -> None:
    report = asyncio.run(verify(manifest, FakeGraph(manifest)))
    assert not passed({**report, "isolation": {"admitted": 0}})
