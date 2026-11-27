"""``RepoIndex.classify`` with the data source entities processor's real ``save_would_publish`` (TG-5, review R3-1).

The cases are the ones a status list gets wrong: indexing turned back on, a trashed record the source has again, a file whose
type changed, a record whose event was lost, and one whose indexing is pending.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.connectors.core.base.content_cache.publish_rule import would_publish_for
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.core.base.content_cache.types import Decision, KeptEntry, StoredRow
from app.models.entities import CodeFileRecord, RecordType

A, B = "a" * 40, "b" * 40
S = ProgressStatus


def incoming(kept: KeptEntry) -> CodeFileRecord:
    name = kept.path.decode().rsplit("/", 1)[-1]
    return CodeFileRecord(
        org_id="o", external_record_id=kept.path.decode(), external_revision_id=kept.sha, version=0, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GITHUB, connector_id="c", id="i-" + name, record_name=name, record_type=RecordType.CODE_FILE,
        mime_type="text/x-python", file_path=kept.path.decode(),
    )


def stored(path: bytes, sha: str, status: str, *, trashed: bool = False, source: str | None = None, mime: str = "text/x-python") -> StoredRow:
    return StoredRow(
        path.decode(), path, sha, status, False, trashed, source, "CONNECTOR", sha, mime, path.decode().rsplit("/", 1)[-1]
    )


@pytest.fixture
def index(tmp_path: Path):
    ix = RepoIndex(tmp_path / "scratch" / "index.run1.sqlite")
    yield ix
    ix.close()


def decisions(index: RepoIndex, kept: list[KeptEntry], rows: list[StoredRow]) -> dict[bytes, Decision]:
    index.add_kept(kept)
    index.add_stored(rows)
    index.mark_complete()
    return {e.path: d for d, e in index.classify(would_publish_for(incoming)) if d is not Decision.PRUNE}


def test_classification_follows_the_processor(index: RepoIndex) -> None:
    paths = {n: KeptEntry(n.encode(), A, 0o100644) for n in ("new", "done", "reenabled", "pending", "lost", "restored", "userdel", "retyped", "bumped")}
    paths["bumped"] = KeptEntry(b"bumped", B, 0o100644)
    got = decisions(index, list(paths.values()), [
        stored(b"done", A, S.COMPLETED.value),
        stored(b"reenabled", A, S.AUTO_INDEX_OFF.value),
        stored(b"pending", A, S.QUEUED.value),
        stored(b"lost", A, S.NOT_STARTED.value),
        stored(b"restored", A, S.COMPLETED.value, trashed=True, source="CONNECTOR"),
        stored(b"userdel", A, S.COMPLETED.value, trashed=True, source="USER"),
        stored(b"retyped", A, S.COMPLETED.value, mime="application/x-sh"),
        stored(b"bumped", A, S.COMPLETED.value),
        stored(b"gone", A, S.COMPLETED.value),
    ])
    assert got == {
        b"new": Decision.HOLD,
        b"done": Decision.SKIP_UNCHANGED,
        b"reenabled": Decision.HOLD,  # an unchanged file the owner now indexes
        b"pending": Decision.SKIP_UNCHANGED,  # its event exists
        b"lost": Decision.HOLD,  # NOT_STARTED: the event was not acknowledged
        b"restored": Decision.HOLD,  # the source has it again: its vectors went with the delete
        b"userdel": Decision.SKIP_UNCHANGED,  # a user's delete holds
        b"retyped": Decision.HOLD,  # same bytes under another type
        b"bumped": Decision.HOLD,
    }


def test_a_status_list_rule_would_have_missed_these(index: RepoIndex) -> None:
    kept = [KeptEntry(b"reenabled", A, 0o100644), KeptEntry(b"restored", A, 0o100644)]
    rows = [stored(b"reenabled", A, S.AUTO_INDEX_OFF.value), stored(b"restored", A, S.COMPLETED.value, trashed=True, source="CONNECTOR")]
    index.add_kept(kept)
    index.add_stored(rows)
    index.mark_complete()
    listed = {e.path: d for d, e in index.classify(lambda k, s: s is None or s.status in {"NOT_STARTED", "PAUSED"}) if d is not Decision.PRUNE}
    assert listed == {b"reenabled": Decision.SKIP_UNCHANGED, b"restored": Decision.SKIP_UNCHANGED}
