"""The end date of the Modified filter: what is changed in GitLab after it has left the filter.

A search for changes that stops at the end date never shows such a change, so whoever lost an issue by it (made
confidential, an assignee taken off, moved) would keep it, with every text written later. The next sync takes the item
out for everybody, as a full sync leaves it out.
"""

from __future__ import annotations

import pytest
from gitlab_server_fake import parse_time
from gitlab_store_fakes import FakeDataStore
from gitlab_world import ALICE, API, WEB, build_acme, web_issue_ids, web_mr_ids

BOB, ALICE_MAIL = "bob@example.com", "alice@example.com"
IN, END, AFTER = "2026-09-01T10:00:00Z", "2026-10-01T00:00:00Z", "2026-10-05T10:00:00Z"
SPEC = "/uploads/" + "a" * 32 + "/spec.pdf"
SPEC_ID = f"https://gitlab.example.com/api/v4/projects/{WEB}{SPEC}"
ISSUES = rf"^/api/v4/projects/{WEB}/issues$"


def ms(ts: str) -> int:
    return int(parse_time(ts).timestamp() * 1000)


def modified_before(harness, end: str = END, start: str | None = None) -> None:
    harness.set_sync_filter(
        "modified", "is_between" if start else "is_before", {"start": ms(start) if start else None, "end": ms(end)}, "datetime")


def tickets(db) -> set[str]:
    return set(db.by_type("TICKET"))


def listed_since(gitlab, path: str = ISSUES) -> list[str]:
    """The start of each search for changes the connector made (the deletion check's own reads name iids or a count)."""
    return [r.params.get("updated_after", "") for r in gitlab.calls("GET", path)
            if r.params.get("order_by") == "updated_at"]


@pytest.mark.parametrize("start", [None, "2026-08-01T00:00:00Z"])
async def test_an_issue_made_confidential_after_the_end_date_leaves_its_readers(harness, gitlab, db, start) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Plan", IN, description=f"See [spec]({SPEC})")
    gitlab.add_issue(WEB, 2, "Other", IN)
    modified_before(harness, start=start)
    await harness.sync()
    assert BOB in db.access("11001") and BOB in db.access(SPEC_ID)

    gitlab.add_issue(WEB, 1, "Plan", AFTER, confidential=True, author=ALICE, description=f"SECRET [spec]({SPEC})")
    await harness.sync()

    assert not {"11001", SPEC_ID} & set(db.records)
    assert tickets(db) == web_issue_ids(2) and BOB in db.access("11002")


async def test_a_merge_request_changed_after_the_end_date_goes_with_its_files(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Change", IN, description=f"See [spec]({SPEC})")
    gitlab.add_merge_request(WEB, 2, "Other", IN)
    modified_before(harness)
    await harness.sync()
    assert web_mr_ids(1, 2) <= set(db.records) and SPEC_ID in db.records

    gitlab.add_merge_request(WEB, 1, "Change", AFTER, description=f"New text [spec]({SPEC})")
    await harness.sync()

    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(2) and SPEC_ID not in db.records


async def test_an_issue_changed_at_the_end_date_itself_is_inside(harness, gitlab, db) -> None:
    """GitLab's ``updated_before`` includes the bound, to the millisecond."""
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "At the end", IN)
    gitlab.add_issue(WEB, 2, "Just after it", IN)
    modified_before(harness, end="2026-10-01T00:00:00.500Z")
    await harness.sync()
    gitlab.add_issue(WEB, 1, "At the end", "2026-10-01T00:00:00.500Z")
    gitlab.add_issue(WEB, 2, "Just after it", "2026-10-01T00:00:00.501Z")

    await harness.sync()

    assert tickets(db) == web_issue_ids(1)


async def test_what_was_never_inside_is_neither_stored_nor_read(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Inside", IN)
    gitlab.add_issue(WEB, 2, "Too new", AFTER)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 3, "Newer still", "2026-10-06T10:00:00Z")

    await harness.sync()

    assert tickets(db) == web_issue_ids(1)
    assert not gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/issues/[23](/notes)?$")


async def test_newer_items_are_listed_once_and_not_by_every_sync(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Inside", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 2, "Too new", AFTER)
    await harness.sync()
    assert checkpoints.issues_checkpoint(WEB) == ms(AFTER)

    await harness.sync()

    assert parse_time(listed_since(gitlab)[-1]) == parse_time(AFTER)


async def test_more_than_one_page_of_them(harness, gitlab, db, monkeypatch) -> None:
    build_acme(gitlab)
    for iid in range(1, 131):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", IN)
    modified_before(harness)
    await harness.sync()
    assert len(tickets(db)) == 130
    for iid in range(1, 130):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", AFTER, confidential=True, author=ALICE)

    await harness.sync()

    assert tickets(db) == web_issue_ids(130)


async def test_an_issue_that_could_not_be_removed_goes_with_the_next_sync(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    """One that fails holds up neither the others nor what is still inside the filter."""
    build_acme(gitlab)
    for iid in (1, 2, 3):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 1, "Issue 1", AFTER, confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 2, "Issue 2", "2026-10-06T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 3, "Issue 3, edited inside", "2026-09-20T10:00:00Z")
    doomed, delete = db.records["11001"].id, db.on_record_deleted

    async def failing(record_id: str, **kwargs: object) -> None:
        if record_id == doomed:
            raise ConnectionError("graph unavailable")
        await delete(record_id, **kwargs)

    monkeypatch.setattr(db, "on_record_deleted", failing)
    connector = await harness.sync_incomplete()
    assert tickets(db) == web_issue_ids(1, 3) and db.records["11003"].record_name == "Issue 3, edited inside"
    assert any(f"1 issue(s) of project {WEB} could not be synced" in p for p in connector.sync_problems)
    assert checkpoints.issues_checkpoint(WEB) < ms(AFTER)

    monkeypatch.setattr(db, "on_record_deleted", delete)
    await harness.sync()

    assert tickets(db) == web_issue_ids(3) and checkpoints.issues_checkpoint(WEB) == ms("2026-10-06T10:00:00Z")


async def test_a_lookup_that_fails_holds_up_nothing_else_and_is_made_again(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Leaves", IN)
    gitlab.add_issue(WEB, 2, "Stays", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 1, "Leaves", AFTER, confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 2, "Stays, edited", "2026-09-20T10:00:00Z")
    with monkeypatch.context() as patched:
        async def failing(*_: object, **__: object) -> dict:
            raise ConnectionError("graph unavailable")

        patched.setattr(FakeDataStore, "get_records_by_external_ids", failing)
        await harness.sync_incomplete()
    assert db.records["11002"].record_name == "Stays, edited"
    assert "11001" in db.records and checkpoints.issues_checkpoint(WEB) < ms(AFTER)

    await harness.sync()

    assert tickets(db) == web_issue_ids(2)


async def test_a_failed_write_of_the_rest_does_not_keep_them(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Leaves", IN)
    gitlab.add_issue(WEB, 2, "Stays", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 1, "Leaves", AFTER, confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 2, "Stays, edited", "2026-09-20T10:00:00Z")
    db.fail_writes_for = {"11002"}

    await harness.sync_incomplete()

    assert tickets(db) == web_issue_ids(2)


async def test_it_goes_after_a_full_sync_that_could_not_read_everything(harness, gitlab, db, checkpoints) -> None:
    """Such a full sync unlinks nothing, and it left no saved time when nothing of the project was inside the filter any
    more: a search that ends at the end date would show the issue to no later sync either."""
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "The only one", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 1, "The only one", AFTER, confidential=True, author=ALICE)
    gitlab.fail("GET", rf"^/api/v4/projects/{API}/issues$", 500)
    checkpoints.points.clear()

    await harness.sync_incomplete()
    await harness.sync_incomplete()

    assert "11001" not in db.records


async def test_the_deletion_check_does_not_bring_it_back(harness, gitlab, db) -> None:
    """The check stores what GitLab shows and PipesHub lacks, within the same dates."""
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Left", IN)
    gitlab.add_issue(WEB, 2, "Inside", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 1, "Left", AFTER, confidential=True, author=ALICE)

    for _ in range(4):
        await harness.sync()

    assert tickets(db) == web_issue_ids(2)


async def test_it_comes_back_when_the_filter_is_taken_away(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Plan", IN)
    modified_before(harness)
    await harness.sync()
    gitlab.add_issue(WEB, 1, "Plan", AFTER, confidential=True, author=ALICE)
    await harness.sync()
    assert "11001" not in db.records

    harness.stored["filters"]["sync"]["values"].pop("modified")
    checkpoints.points.clear()          # a changed filter runs a full sync
    await harness.sync()

    assert ALICE_MAIL in db.access("11001") and BOB not in db.access("11001")


async def test_a_merge_request_with_the_number_of_an_issue_that_left_stays(harness, gitlab, db) -> None:
    """GitLab numbers issues and merge requests apart, so an id can be both."""
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Plan", AFTER)
    gitlab.add_merge_request(WEB, 1, "Change", IN)
    gitlab.projects[WEB].issues[0]["id"] = gitlab.projects[WEB].merge_requests[0]["id"]
    modified_before(harness)

    await harness.sync()
    await harness.sync()

    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1) and not tickets(db)
    assert db.deleted == [], "not even for a moment"
