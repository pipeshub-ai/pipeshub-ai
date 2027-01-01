"""How many records went between two readings, and how many reports that takes, over a store with known deletions."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.scripts import deleted_records_report as script
from app.scripts.deleted_records_report import Held, compare, read, save, saved

ORG = "org-1"


class _Graph:
    """Only the one read there is: any other call fails."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = sorted(records, key=lambda r: r["_key"])

    async def disconnect(self) -> None:
        pass

    async def get_documents_paginated(
        self, collection: str, *, limit: int, filters: dict[str, Any], sort_field: str, after_key: str | None,
        return_fields: list[str], raise_on_error: bool,
    ) -> list[dict[str, Any]]:
        assert (collection, sort_field, raise_on_error) == ("records", "_key", True)
        rows = [r for r in self.records if r["_key"] > (after_key or "") and r["orgId"] == filters["orgId"]]
        return [{f: r.get(f) for f in return_fields} for r in rows[:limit]]


def _ticket(n: int, container: str, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"_key": f"{container}-{n:04}", "orgId": ORG, "origin": "CONNECTOR", "connectorName": "JIRA", "recordType": "TICKET",
            "recordGroupId": container, "recordName": "secret title", "isDeleted": None, **more}


async def test_it_counts_what_went_and_the_containers_it_went_from(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(script, "_PAGE", 7)
    records = [_ticket(n, f"c{c}") for c in range(10) for n in range(5)]
    other = [_ticket(0, "x", orgId="org-2"), _ticket(1, "x", origin="UPLOAD"), _ticket(2, "x", isDeleted=True)]
    then = await read(_Graph(records + other), ORG)
    assert len(then) == 50
    # One is gone, one of the same container is in the trash, one is new.
    after = [{**r, "isDeleted": r["_key"] == "c3-0001"} for r in records if r["_key"] != "c3-0000"] + [_ticket(9, "c1")]
    found = compare(then, await read(_Graph(after), ORG), days=30)
    assert (found["records"], found["deleted"], found["apps"]) == (50, 2, {"JIRA": {"records": 50, "deleted": 2}})
    assert found["reports"]["ofOneContainer"] == {"reports": 10, "lost": 1, "shareIn30Days": 0.1}
    assert found["reports"]["bySize"]["2000"] == {"reports": 0, "lost": 0, "shareIn30Days": None}


def test_a_shorter_time_is_scaled_and_never_past_all_of_them() -> None:
    then = {f"r{n}": Held("JIRA", "TICKET", f"c{n}") for n in range(10)}
    assert compare(then, {k: v for k, v in then.items() if k != "r0"}, days=15)["reports"]["ofOneContainer"]["shareIn30Days"] == 0.19
    assert compare(then, {}, days=1)["reports"]["ofOneContainer"]["shareIn30Days"] == 1
    assert compare(then, then, days=1)["reports"]["ofOneContainer"]["shareIn30Days"] == 0


def test_bigger_reports_are_lost_more_often() -> None:
    then = {f"r{n:04}": Held("JIRA", "TICKET", "") for n in range(4000)}
    now = {k: v for k, v in then.items() if int(k[1:]) % 400}
    by_size = compare(then, now, days=30)["reports"]["bySize"]
    shares = [by_size[size]["shareIn30Days"] for size in ("25", "200", "2000")]
    # Ten of 4,000 are gone: about 1 - (1 - n / 4000) ** 10.
    assert shares == pytest.approx([0.061, 0.401, 0.999], abs=0.05)


async def test_the_file_holds_no_text_and_is_for_one_organization(tmp_path: Path) -> None:
    path, held = tmp_path / "first.json", await read(_Graph([_ticket(1, "c1")]), ORG)
    save(path, ORG, 5, held)
    assert "secret title" not in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert saved(path, ORG) == (5, held)
    with pytest.raises(ValueError, match="another organization"):
        saved(path, "org-2")
    assert json.loads(path.read_text(encoding="utf-8"))["records"] == {"c1-0001": ["JIRA", "TICKET", "c1"]}


def test_a_reading_is_never_written_over_another(tmp_path: Path) -> None:
    """The file that is there can be open to others, and is a reading that can't be taken again."""
    path = tmp_path / "first.json"
    path.write_text("the first", encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(FileExistsError):
        save(path, ORG, 5, {})
    assert path.read_text(encoding="utf-8") == "the first"


# The command in a process of its own, over a store that holds one ticket and logs as it starts. Everything else is the command's.
COMMAND = """
import asyncio, sys
from app.config import configuration_service
from app.config.providers import encrypted_store
from app.scripts import deleted_records_report as script
from app.services.graph_db.graph_db_provider_factory import GraphDBProviderFactory
from tests.unit.scripts.test_deleted_records_report_cli import _Graph, _ticket

async def create(logger, _config):
    logger.warning("starting up")
    return _Graph([_ticket(1, "c1")])

GraphDBProviderFactory.create_provider = create
encrypted_store.EncryptedKeyValueStore = lambda _logger: None
configuration_service.ConfigurationService = lambda _logger, _store: None
script.load_dotenv = lambda: None
sys.exit(asyncio.run(script._main(sys.argv[1:])))
"""


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", COMMAND, "--org-id", ORG, *args], cwd=Path(script.__file__).parents[2], capture_output=True, text=True,
        timeout=120, check=False)


def test_stdout_is_the_result_alone_and_a_file_that_is_there_is_refused_first(tmp_path: Path) -> None:
    path = str(tmp_path / "first.json")
    first, second, third = _run("--save", path), _run("--compare", path), _run("--save", path)
    assert (first.returncode, json.loads(first.stdout)) == (0, {"saved": 1}), first.stderr
    assert (second.returncode, json.loads(second.stdout)["records"]) == (0, 1), second.stderr
    assert "starting up" in first.stderr and "starting up" in second.stderr
    assert (third.returncode, third.stdout) == (2, "")
    assert "there already" in third.stderr and "starting up" not in third.stderr
