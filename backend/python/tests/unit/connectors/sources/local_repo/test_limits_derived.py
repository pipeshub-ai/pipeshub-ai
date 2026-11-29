"""Page size, file size and transport limits derived from the transport, the reader and the measured cost, not chosen."""

# ruff: noqa: ANN201, ANN202, ANN001
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import store

KEY = "repo-key-0001"
BACKEND = Path(__file__).resolve().parents[6]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.delenv("PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES", raising=False)
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def test_the_body_limit_is_one_number_for_node_and_this_service():
    app_ts = (BACKEND / "nodejs/apps/src/app.ts").read_text("utf-8")
    assert re.search(r"express\.json\(\{ limit: '10mb' \}\)", app_ts)
    assert store.MAX_BODY_BYTES == 10 * 1024 * 1024


def test_a_full_page_of_the_longest_paths_fits_the_body_even_with_escaped_characters(repo):
    limits = repo.transport_limits(60)
    page = limits["manifestPageSize"]
    path = "dir/" + "文" * 330  # 1,000 bytes of UTF-8; json.dumps with its default ensure_ascii writes 6 bytes a character
    entry = {"path": path, "sha256": "0" * 64, "size": 123456789}
    body = json.dumps({"files": [entry] * page, "complete": False})
    assert len(body.encode()) <= limits["maxBodyBytes"]


def test_the_page_shrinks_to_what_the_measured_cost_allows_in_half_the_call_budget(repo):
    assert repo.transport_limits(60)["manifestPageSource"] == "body"  # nothing measured yet
    db = repo._db(create=True)
    with db.tx() as conn:  # this repository's diff cost 20 ms an entry (a slow host)
        store.ManifestDB.set_meta(conn, "diff_seconds", 20.0)
        store.ManifestDB.set_meta(conn, "diff_entries", 1000)
    limits = repo.transport_limits(60)
    assert limits["manifestPageSize"] == 1500 and limits["manifestPageSource"] == "time"  # 30 s / 0.02 s


def test_a_diff_records_its_own_cost(repo):
    repo.diff([{"path": f"f{i}.py", "sha256": sha(str(i)), "size": 1} for i in range(50)], False, [])
    with repo._db().read() as conn:
        assert int(store.ManifestDB.get_meta(conn, "diff_entries")) == 50 and float(store.ManifestDB.get_meta(conn, "diff_seconds")) > 0


def test_the_file_limit_follows_the_reader_of_each_file(repo):
    from app.modules.parsers.code_parser import engine

    assert repo.file_limit("src/a.py") == min(store.MAX_BODY_BYTES - store.ENVELOPE_BYTES, engine.MAX_FILE_SIZE_BYTES)
    for name in ("data/a.csv", "x.TSV", "conf.json", "k.yaml", "k.yml"):
        assert repo.file_limit(name) == store.MAX_BODY_BYTES - store.ENVELOPE_BYTES  # no parser limit: the transport's bound


def test_an_operator_limit_applies_to_every_file(repo, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES", "10")
    repo = store.Repo("org1", "user1", KEY, base=repo.dir.parents[2])
    assert repo.file_limit("a.py") == repo.file_limit("a.csv") == 10


def test_a_data_file_over_the_parser_limit_is_taken_and_a_source_file_of_that_size_is_not(repo, monkeypatch):
    from app.modules.parsers.code_parser import engine

    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 100)
    big = "x" * 500
    stored, rejected = repo.store([{"path": "data.csv", "sha256": sha(big), "content": big}, {"path": "big.py", "sha256": sha(big), "content": big}])
    assert stored == ["data.csv"] and rejected == [{"path": "big.py", "reason": "too_large"}]
    assert repo.diff([{"path": "big.py", "sha256": sha(big), "size": 500}], False, []).rejected == [{"path": "big.py", "reason": "too_large"}]


def test_generation_folders_are_counted_in_the_largest_step(repo, monkeypatch):
    from app.connectors.sources.local_repo import budget

    monkeypatch.setattr(budget, "statvfs", lambda path: (50 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([{"path": f"d{i}/f.py", "sha256": sha(str(i)), "content": str(i)} for i in range(30)])
    before = repo.budget().terms["largestStep"]
    status = repo.request_commit()
    repo.wait_commit(status["epoch"], 60)
    after = repo.budget().terms["largestStep"]
    assert after - before >= 30 * budget.BLOCK  # the folders of the generation just built


def test_the_janitor_of_the_store_stops_when_its_time_is_up(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    for key in ("repo-key-0001", "repo-key-0002"):
        store.Repo("org1", "user1", key, base=tmp_path).save_meta(name=key)
    assert store.janitor_all(tmp_path, 0)["stopped"] == 1
    done = store.janitor_all(tmp_path, 60)
    assert done["stopped"] == 0 and done["repositories"] == 2
