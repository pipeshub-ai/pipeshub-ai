"""An issue and a merge request can have the same id: GitLab numbers them apart, each over the whole instance.

They are two records. Merge requests used to be stored under their id, so the two took turns in one record. A test that
syncs with ``former_keys`` goes on from what that version left.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any

import pytest
from gitlab_world import ALICE, API, BOB, WEB, build_acme

from app.connectors.sources.gitlab.deletion_index import book_of
from app.connectors.sources.gitlab.item_keys import merge_request_key
from app.models.permission import EntityType, Permission, PermissionType
from app.utils import time_conversion
from app.utils.time_conversion import parse_timestamp
from tests.support.gitlab_former_keys import former_keys

if TYPE_CHECKING:
    from gitlab_store_fakes import FakeRecordsDb

ALICE_MAIL, BOB_MAIL, CAROL_MAIL = "alice@example.com", "bob@example.com", "carol@example.com"
T0, T1, T2, T3, T4 = (f"2026-09-0{day}T10:00:00Z" for day in (1, 2, 3, 4, 5))
SPEC, DRAFT = "/uploads/" + "a" * 32 + "/spec.pdf", "/uploads/" + "b" * 32 + "/draft.pdf"
SAME = 77
ISSUE, REQUEST = str(SAME), merge_request_key(SAME)


def file_key(project_id: int, upload: str) -> str:
    return f"https://gitlab.example.com/api/v4/projects/{project_id}{upload}"


def same_id(gitlab, *, issue_in: int = WEB, request_in: int = WEB, **issue: Any) -> None:  # noqa: ANN401
    """Issue 1 and merge request 1 with one id, each with a file; issue 2 and merge request 2 with ids of their own."""
    build_acme(gitlab)
    gitlab.add_issue(issue_in, 1, "Plan", T1, description=f"PLAN [spec]({SPEC})", **issue)["id"] = SAME
    gitlab.add_merge_request(request_in, 1, "Change", T2, description=f"CHANGE [draft]({DRAFT})")["id"] = SAME
    gitlab.add_issue(issue_in, 2, "Other plan", T0)["id"] = 502
    gitlab.add_merge_request(request_in, 2, "Other change", T0, description=f"[spec]({SPEC}2)")["id"] = 602


def files_of(db: FakeRecordsDb, key: str) -> set[str]:
    return {r.external_record_id for r in db.records.values() if r.parent_external_record_id == key}


def assert_two_items(db: FakeRecordsDb, *, issue_in: int = WEB, request_in: int = WEB, later: tuple[int, ...] = ()) -> None:
    issue, request = db.records[ISSUE], db.records[REQUEST]
    assert (issue.record_type, issue.record_name) == ("TICKET", "Plan")
    assert (request.record_type, request.record_name) == ("PULL_REQUEST", "Change")
    assert issue.id != request.id
    assert files_of(db, ISSUE) == {file_key(issue_in, SPEC)}
    assert files_of(db, REQUEST) == {file_key(request_in, DRAFT)}
    assert db.details[issue.id] == {"tickets"} and db.details[request.id] == {"prs"}
    assert db.by_type("PULL_REQUEST").keys() == {REQUEST, *(merge_request_key(i) for i in (602, *later))}


async def test_they_are_two_records(harness, gitlab, db) -> None:
    same_id(gitlab, confidential=True, author=BOB)
    await harness.sync()

    assert_two_items(db)
    assert BOB_MAIL in db.access(ISSUE) and BOB_MAIL not in db.access(REQUEST)

    ids = db.records[ISSUE].id, db.records[REQUEST].id
    gitlab.projects[WEB].issues[0].update(title="Plan", updated_at=T3)
    await harness.sync()
    gitlab.projects[WEB].merge_requests[0].update(title="Change", updated_at=T3)
    await harness.sync()

    assert_two_items(db)
    assert (db.records[ISSUE].id, db.records[REQUEST].id) == ids


@pytest.mark.parametrize(("issue_in", "request_in"), [(WEB, WEB), (WEB, API), (API, WEB)])
async def test_a_record_that_was_both_becomes_two(harness, gitlab, db, monkeypatch, issue_in, request_in) -> None:
    same_id(gitlab, issue_in=issue_in, request_in=request_in, confidential=True, author=BOB)
    with former_keys(monkeypatch):
        await harness.sync()
        await harness.sync()
    [shared] = [r for r in db.records.values() if len(db.details[r.id]) == 2]
    assert shared.external_record_id == ISSUE and REQUEST not in db.records

    await harness.sync()

    assert_two_items(db, issue_in=issue_in, request_in=request_in)
    assert db.record_by_id(shared.id) is None, "neither item goes on with the record that was both"
    assert (BOB_MAIL in db.access(ISSUE)) == (issue_in == WEB)      # its author, a Guest of that project
    assert not db.record_permissions[REQUEST]


@pytest.mark.parametrize("details", [True, False], ids=["", "the details of the issue are gone"])
async def test_the_author_of_a_confidential_issue_does_not_keep_a_merge_request(harness, gitlab, db, monkeypatch, details) -> None:
    same_id(gitlab, request_in=API, confidential=True, author=BOB)
    with former_keys(monkeypatch):
        await harness.sync()
    # The processor only adds the permissions of a merge request, so the author's stayed.
    db.record_permissions[ISSUE] = [Permission(email=BOB_MAIL, type=PermissionType.OWNER, entity_type=EntityType.USER)]
    if not details:
        db.details[db.records[ISSUE].id].discard("tickets")

    await harness.sync()

    assert BOB_MAIL not in db.access(REQUEST) and CAROL_MAIL in db.access(REQUEST)
    assert BOB_MAIL in db.access(ISSUE) and db.records[ISSUE].record_type == "TICKET"


async def test_what_was_never_shared_keeps_its_record(harness, gitlab, db, monkeypatch) -> None:
    same_id(gitlab)
    with former_keys(monkeypatch):
        await harness.sync()
    before_ids = {name: db.records[name].id for name in ("502", "602", file_key(WEB, SPEC + "2"))}
    writes, reads = len(db.record_writes), len(gitlab.requests)

    await harness.sync()

    assert db.records["502"].id == before_ids["502"]
    assert db.records[merge_request_key(602)].id == before_ids["602"] and "602" not in db.records
    assert files_of(db, merge_request_key(602)) == {file_key(WEB, SPEC + "2")}
    assert db.records[file_key(WEB, SPEC + "2")].id == before_ids[file_key(WEB, SPEC + "2")]
    assert not {merge_request_key(602), "502"} & {key for batch in db.record_writes[writes:] for key in batch}, "neither is read again"
    assert not [r for r in gitlab.requests[reads:] if r.path.endswith("/merge_requests/2/notes")]


async def test_a_merge_request_that_only_moved_goes_with_its_files_when_gitlab_deletes_it(harness, gitlab, db, monkeypatch) -> None:
    same_id(gitlab)
    with former_keys(monkeypatch):
        await harness.sync()
    connector = await harness.sync()

    await connector.deleted_merge_requests._remove(
        {"id": db.records[merge_request_key(602)].id, "externalRecordId": merge_request_key(602)})

    assert merge_request_key(602) not in db.records and file_key(WEB, SPEC + "2") not in db.records


async def test_it_is_done_before_gitlab_is_asked(harness, gitlab, db, monkeypatch) -> None:
    """A connector that cannot sign in keeps what it stored open: the shared record is gone all the same."""
    same_id(gitlab, request_in=API, confidential=True, author=BOB)
    with former_keys(monkeypatch):
        await harness.sync()
    connector = await harness.connector()
    monkeypatch.setattr(connector.runtime, "refresh_token_if_needed", _refused)

    with pytest.raises(RuntimeError, match="sign in again"):
        await connector.run_sync()

    assert ISSUE not in db.records and REQUEST not in db.records
    assert merge_request_key(602) in db.records


async def _refused() -> None:
    raise RuntimeError("sign in again")


async def test_nothing_is_written_while_the_store_does_not_answer(harness, gitlab, db, monkeypatch) -> None:
    same_id(gitlab)
    with former_keys(monkeypatch):
        await harness.sync()
    connector = await harness.connector()
    writes = len(db.record_writes)
    connector.data_store_provider.fail_reads = True

    with pytest.raises(ConnectionError):
        await connector.run_sync()

    assert len(db.record_writes) == writes


async def test_a_reindex_before_the_first_sync_finds_the_same_record(harness, gitlab, db, monkeypatch) -> None:
    """The service has the new version, the connector has not synced yet, and somebody indexes merge request 2 again."""
    same_id(gitlab)
    with former_keys(monkeypatch):
        await harness.sync()
    stored = db.records["602"]
    gitlab.projects[WEB].merge_requests[1].update(title="Changed", updated_at=T3)

    await (await harness.connector()).reindex_records([stored])

    assert db.records[merge_request_key(602)].id == stored.id and db.records[merge_request_key(602)].record_name == "Changed"
    assert "602" not in db.records


@pytest.mark.parametrize("last", ["merge request", "issue"])
async def test_the_next_sync_repairs_what_an_older_version_wrote_in_between(harness, gitlab, db, monkeypatch, last) -> None:
    """``last``: what the one record for both was when the older version ended."""
    clock = itertools.count(parse_timestamp(T2))      # as GitLab's
    monkeypatch.setattr(time_conversion, "get_epoch_timestamp_in_ms", lambda: next(clock))
    same_id(gitlab, confidential=True, author=BOB)
    await harness.sync()
    gitlab.projects[WEB].merge_requests[0].update(description=f"CHANGE, edited [draft]({DRAFT})", updated_at=T3)
    gitlab.projects[WEB].merge_requests[1].update(title="Other change, edited", updated_at=T3)
    gitlab.add_merge_request(WEB, 3, "Later", T4)["id"] = 603       # what the older version read last
    with former_keys(monkeypatch):
        await harness.sync()
        if last == "issue":
            gitlab.projects[WEB].issues[0].update(updated_at=T4)
            await harness.sync()
    assert db.details[db.records[ISSUE].id] == {"tickets", "prs"}
    assert db.records["602"].record_type == "PULL_REQUEST", "merge request 2 is stored twice"
    own = db.records[merge_request_key(602)].id

    await harness.sync()

    assert_two_items(db, later=(603,))
    assert "602" not in db.records
    assert (db.records[merge_request_key(602)].id, db.records[merge_request_key(602)].record_name) == (own, "Other change, edited")
    assert files_of(db, merge_request_key(602)) == {file_key(WEB, SPEC + "2")}
    assert db.records[REQUEST].source_updated_at == parse_timestamp(T3), "the change the older version read has arrived"
    assert BOB_MAIL in db.access(ISSUE) and BOB_MAIL not in db.access(REQUEST)


async def test_a_connector_that_goes_on_running_sees_that_both_items_are_missing(harness, gitlab, db, monkeypatch) -> None:
    """The deletion check remembers what is stored. An older version ran in between, in another process."""
    same_id(gitlab)
    connector = await harness.sync()
    remembered = book_of(connector).items
    assert remembered, "in a large project it lasts for more than one sync"
    gitlab.projects[WEB].merge_requests[0].update(updated_at=T3)
    with former_keys(monkeypatch):
        await harness.sync()

    await connector.bring_item_keys_in_line()
    assert not remembered
    await harness.sync(connector)

    assert_two_items(db)


async def test_an_issue_never_takes_over_a_merge_request(harness, gitlab, db, monkeypatch) -> None:
    """The keys are in line, then an older version still running stores merge request 1 under its id."""
    same_id(gitlab, issue_in=API, confidential=True, author=ALICE)
    gitlab.projects[API].issues, late = [i for i in gitlab.projects[API].issues if i["iid"] != 1], gitlab.projects[API].issues[0]
    await harness.sync()
    gitlab.projects[WEB].merge_requests[0].update(updated_at=T3)
    with former_keys(monkeypatch):
        await harness.sync()
    assert db.records[ISSUE].record_type == "PULL_REQUEST"

    gitlab.projects[API].issues.append(late)
    await harness.sync()

    assert db.records[ISSUE].record_type == "TICKET" and db.details[db.records[ISSUE].id] == {"tickets"}
    assert db.records[REQUEST].record_type == "PULL_REQUEST" and ALICE_MAIL not in {p.email for p in db.record_permissions[REQUEST]}
