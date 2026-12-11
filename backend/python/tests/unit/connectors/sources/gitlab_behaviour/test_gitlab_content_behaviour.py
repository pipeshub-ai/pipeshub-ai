"""What indexing reads back: issue and merge request content, attachments, reindex and pickers."""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING

import pytest
from gitlab_server_fake import REPORTER
from gitlab_world import ALICE, WEB, blob, build_acme, web_mr_ids

if TYPE_CHECKING:
    from fastapi.responses import StreamingResponse

SHOT = "/uploads/" + "c" * 32 + "/shot.png"
SPEC = "/uploads/" + "d" * 32 + "/spec.pdf"
NOTE_IMG = "/uploads/" + "e" * 32 + "/note.png"
PNG = b"\x89PNG\r\n\x1a\nfake-image"
WHEN = {"created_at": "2026-09-01T11:00:00Z", "updated_at": "2026-09-01T11:00:00Z"}


async def body_of(response: StreamingResponse) -> bytes:
    return b"".join([chunk if isinstance(chunk, bytes) else chunk.encode() async for chunk in response.body_iterator])


async def test_an_issue_streams_with_its_description_images_comments_and_attachments(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.uploads[SHOT] = PNG
    gitlab.uploads[NOTE_IMG] = PNG + b"2"
    gitlab.add_issue(WEB, 1, "Login broken", "2026-09-01T10:00:00Z", author=ALICE,
                     description=f"Steps below\n\n![shot]({SHOT})\n\n[spec]({SPEC})",
                     notes=[{"id": 1, "body": f"Seen it ![n]({NOTE_IMG})", "author": {"username": "alice"}}])
    connector = await harness.sync()

    blocks = json.loads(await body_of(await connector.stream_record(db.records["11001"])))

    description, comment = blocks["block_groups"][0], blocks["block_groups"][1]
    assert description["data"].startswith("# Login broken")
    assert base64.b64encode(PNG).decode() in description["data"]
    spec_record = db.records[f"https://gitlab.example.com/api/v4/projects/11{SPEC}"]
    assert [c["child_id"] for c in description["children_records"]] == [spec_record.id]
    assert comment["name"] == "Comment by alice on issue 1"
    assert base64.b64encode(PNG + b"2").decode() in comment["data"]


async def test_an_issue_and_a_merge_request_with_a_dash_or_cjk_title_still_stream(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Login — 登录 fails", "2026-09-01T10:00:00Z", author=ALICE, description="Steps")
    gitlab.add_merge_request(WEB, 1, "Fix login — 修复", "2026-09-01T11:00:00Z", description="Fixes it")
    connector = await harness.sync()

    issue = await connector.stream_record(db.records["11001"])
    merge_request = await connector.stream_record(db.records[next(iter(web_mr_ids(1)))])

    assert issue.headers["content-disposition"] == 'attachment; filename="Login   fails"'
    assert json.loads(await body_of(issue))["block_groups"][0]["data"].startswith("# Login — 登录 fails")
    assert merge_request.headers["content-disposition"].startswith('attachment; filename="Fix login')
    mr_groups = json.loads(await body_of(merge_request))["block_groups"]
    assert "Fix login — 修复" in mr_groups[0]["data"], mr_groups[0]["data"][:80]


async def test_a_title_with_a_quote_or_a_backslash_is_escaped_in_the_download_name(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, 'Fix "login" on C:\\app', "2026-09-01T10:00:00Z", author=ALICE, description="Steps")
    connector = await harness.sync()

    response = await connector.stream_record(db.records["11001"])

    assert response.headers["content-disposition"] == 'attachment; filename="Fix \\"login\\" on C:\\\\app"'


async def test_an_attachment_streams_its_bytes(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.uploads[SPEC] = b"%PDF-1.7 spec"
    gitlab.add_issue(WEB, 1, "Spec", "2026-09-01T10:00:00Z", description=f"[spec]({SPEC})")
    connector = await harness.sync()

    record = db.records[f"https://gitlab.example.com/api/v4/projects/11{SPEC}"]
    assert await body_of(await connector.stream_record(record)) == b"%PDF-1.7 spec"


async def test_a_merge_request_streams_comments_file_changes_and_commits(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(
        WEB, 1, "Fix login", "2026-09-01T11:00:00Z", description="Fixes the login",
        notes=[
            {"id": 1, "body": "Please look", "author": {"username": "bob"}, "system": False, **WHEN},
            {"id": 2, "body": "assigned to @alice", "author": {"username": "alice"}, "system": True, **WHEN},
            {"id": 3, "body": "Rename this", "author": {"username": "alice"}, "system": False,
             "position": {"new_path": "src/app.py"}, **WHEN},
        ],
        changes=[{"new_path": "src/app.py", "old_path": "src/app.py", "diff": "@@ -1 +1 @@",
                  "new_file": False, "deleted_file": False}],
        commits=[{"id": "abc123", "title": "Fix", "message": "Fix login bug",
                  "web_url": "https://gitlab.example.com/acme/web/-/commit/abc123",
                  "committed_date": "2026-09-01T10:30:00Z"}],
    )
    connector = await harness.sync()

    mr = db.records[next(iter(web_mr_ids(1)))]
    blocks = json.loads(await body_of(await connector.stream_record(mr)))

    groups = blocks["block_groups"]
    names = [g["name"] for g in groups]
    assert "Comment by bob on merge request 1" in names
    assert not any("System" in n for n in names), "a system note is not a comment"
    change = next(g for g in groups if g["name"] == "block for file src/app.py")
    # The diff describes the change; the file itself is not indexed again.
    assert change["data"] == "Existing file\n\nDiff content\n\n```diff\n@@ -1 +1 @@\n```"
    assert change["comments"][0][0]["text"] == "Rename this"
    assert [b["data"] for b in blocks["blocks"]] == ["Fix login bug"]


async def test_a_merge_request_fetches_no_file_contents_even_without_a_diff(harness, gitlab, db) -> None:
    build_acme(gitlab)
    diffed = [{"new_path": path, "old_path": path, "diff": "@@ -1 +1 @@\n-old\n+new", "new_file": False,
               "deleted_file": False, "too_large": False} for path in ("README.md", "src/app.py", "src/util/helpers.py")]
    too_large = {"new_path": ".gitignore", "old_path": ".gitignore", "diff": "", "new_file": False,
                 "deleted_file": False, "too_large": True}
    gitlab.add_merge_request(WEB, 1, "Touch four files", "2026-09-01T11:00:00Z", changes=[*diffed, too_large])
    connector = await harness.sync()
    seen_before = len(gitlab.requests)

    blocks = json.loads(await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))])))

    streamed = gitlab.requests[seen_before:]
    file_fetches = [r.path for r in streamed if "/repository/files/" in r.path]
    mr_fetches = [r for r in streamed if r.method == "GET" and r.path == f"/api/v4/projects/{WEB}/merge_requests/1"]
    assert file_fetches == []
    # Without raw diffs GitLab empties every patch over 10% of its hard limit
    # on a multi-file merge request, which would leave those files diff-less.
    changes_calls = [r for r in streamed if r.path.endswith("/merge_requests/1/changes")]
    assert [r.params.get("access_raw_diffs") for r in changes_calls] == ["true"]
    assert len(mr_fetches) == 1
    groups = {g["name"]: g["data"] for g in blocks["block_groups"]}
    assert "print('app')" not in groups["block for file src/app.py"]
    assert "*.pyc" not in groups["block for file .gitignore"]
    assert groups["block for file .gitignore"].endswith("Diff content\n\n(no textual diff available)\n\n[TRUNCATED] Diff")


async def test_reindex_refreshes_changed_issues_and_requeues_everything_else(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Old title", "2026-09-01T10:00:00Z")
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z")
    connector = await harness.sync()
    gitlab.add_issue(WEB, 1, "New title", "2026-09-06T10:00:00Z")
    gitlab.add_merge_request(WEB, 1, "MR, reworded", "2026-09-07T11:00:00Z")
    mr_id = next(iter(web_mr_ids(1)))

    await connector.reindex_records([db.records["11001"], db.records[mr_id], db.records[blob("README.md")]])

    assert db.records["11001"].record_name == "New title"
    assert db.records[mr_id].record_name == "MR, reworded"
    assert [r.external_record_id for r in db.reindexed] == [blob("README.md")]


async def test_the_group_and_project_pickers_list_what_the_token_can_see(harness, gitlab) -> None:
    build_acme(gitlab)
    connector = await harness.connector()

    groups = await connector.get_filter_options("group_ids")
    projects = await connector.get_filter_options("project_ids", search="web")
    too_short = await connector.get_filter_options("project_ids", search="we")

    assert [o.id for o in groups.options] == ["acme", "acme/platform"]
    assert [o.id for o in projects.options] == ["acme/web"]
    assert too_short.options == [] and "at least 3" in (too_short.message or "")
    with pytest.raises(ValueError):
        await connector.get_filter_options("labels")


async def test_a_failure_that_only_mentions_401_does_not_trigger_a_token_refresh(harness, gitlab, db, token_refresher) -> None:
    build_acme(gitlab)
    gitlab.add_project(1401, "acme/legacy", members={ALICE: REPORTER}, files={"a.py": "a\n"})
    gitlab.add_issue(1401, 1, "Broken image", "2026-09-01T10:00:00Z", description=f"![gone]({SHOT})")
    connector = await harness.sync()

    blocks = json.loads(await body_of(await connector.stream_record(db.records["1401001"])))

    assert blocks["block_groups"][0]["data"].startswith("# Broken image")
    assert token_refresher.calls == []



ISSUE = "11001"
SYSTEM_NOTES = [
    {"id": 10, "body": "mentioned in issue secret-group/vault-project#3", "system": True,
     "author": {"username": "alice"}, **WHEN},
    {"id": 11, "body": "created branch [`7-rotate-leaked-prod-key`](/acme/web/-/compare/main...7)",
     "system": True, "author": {"username": "alice"}, **WHEN},
    {"id": 12, "body": f"changed the description ![x]({SHOT})", "system": True,
     "author": {"username": "alice"}, **WHEN},
]


async def test_an_issue_ticket_carries_no_system_note_and_a_guest_can_read_it(harness, gitlab, db) -> None:
    """GitLab hides cross-references from readers who cannot see their target; the token's account
    sees them all, so none may reach a ticket every Guest reads. The fake answers system notes
    whatever filter is sent, as a GitLab that ignores it would."""
    build_acme(gitlab)
    gitlab.uploads[SHOT] = PNG
    gitlab.add_issue(WEB, 1, "Login broken", "2026-09-01T10:00:00Z", author=ALICE, description="Steps",
                     notes=[*SYSTEM_NOTES, {"id": 13, "body": "a real comment", "author": {"username": "alice"}, **WHEN}])
    connector = await harness.sync()

    text = (await body_of(await connector.stream_record(db.records[ISSUE]))).decode()

    assert "bob@example.com" in db.access(ISSUE), "precondition: the Guest reads the ticket"
    assert "a real comment" in text
    for leaked in ("secret-group/vault-project#3", "7-rotate-leaked-prod-key", "changed the description"):
        assert leaked not in text


async def test_an_issue_with_only_system_notes_streams_its_description_alone(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Quiet", "2026-09-01T10:00:00Z", author=ALICE, description="Only text",
                     notes=SYSTEM_NOTES[:2])
    connector = await harness.sync()

    blocks = json.loads(await body_of(await connector.stream_record(db.records[ISSUE])))

    assert len(blocks["block_groups"]) == 1
    assert "Only text" in blocks["block_groups"][0]["data"]


async def test_a_merge_request_keeps_comments_and_drops_system_notes(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(
        WEB, 1, "Fix login", "2026-09-01T11:00:00Z", description="Fixes it",
        notes=[*SYSTEM_NOTES[:2], {"id": 13, "body": "Please look", "author": {"username": "bob"}, **WHEN}],
        changes=[], commits=[],
    )
    connector = await harness.sync()

    mr = db.records[next(iter(web_mr_ids(1)))]
    blocks = json.loads(await body_of(await connector.stream_record(mr)))

    comments = [g for g in blocks["block_groups"] if g["name"].startswith(("Comment", "System"))]
    assert [g["name"] for g in comments] == ["Comment by bob on merge request 1"]
    assert "secret-group" not in json.dumps(blocks)


async def test_the_notes_listings_ask_gitlab_for_comments_only(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Login broken", "2026-09-01T10:00:00Z", author=ALICE, description="Steps")
    gitlab.add_merge_request(WEB, 1, "Fix", "2026-09-01T11:00:00Z", description="x", notes=[], changes=[], commits=[])
    connector = await harness.sync()
    await connector.stream_record(db.records[ISSUE])
    await connector.stream_record(db.records[next(iter(web_mr_ids(1)))])

    for pattern in (r"/issues/1/notes$", r"/merge_requests/1/notes$"):
        listed = gitlab.calls("GET", pattern)
        assert listed, pattern
        assert all(r.params.get("activity_filter") == "only_comments" for r in listed), pattern


def _file_id(href: str) -> str:
    return f"https://gitlab.example.com/api/v4/projects/{WEB}{href}"


# A .pdf: images are inlined and never become FILE records, so only a document can show the scan's guard.
@pytest.mark.parametrize("kind", ["issue", "merge_request"])
async def test_an_upload_linked_only_from_a_system_note_makes_no_file_record(harness, gitlab, db, kind) -> None:
    build_acme(gitlab)
    gitlab.uploads[SPEC] = b"%PDF-1.4 plan"
    note = {"id": 20, "body": f"changed the description [plan]({SPEC})", "system": True,
            "author": {"username": "alice"}, **WHEN}
    if kind == "issue":
        gitlab.add_issue(WEB, 1, "Quiet", "2026-09-01T10:00:00Z", author=ALICE, description="Only text", notes=[note])
    else:
        gitlab.add_merge_request(WEB, 1, "Fix", "2026-09-01T11:00:00Z", description="x", changes=[], commits=[],
                                 notes=[note])
    await harness.sync()
    assert _file_id(SPEC) not in db.records


@pytest.mark.parametrize("kind", ["issue", "merge_request"])
async def test_an_upload_linked_from_a_comment_makes_a_file_record(harness, gitlab, db, kind) -> None:
    """Control for the test above: the same upload in an ordinary comment is filed."""
    build_acme(gitlab)
    gitlab.uploads[SPEC] = b"%PDF-1.4 plan"
    note = {"id": 20, "body": f"see [plan]({SPEC})", "author": {"username": "bob"}, **WHEN}
    if kind == "issue":
        gitlab.add_issue(WEB, 1, "Loud", "2026-09-01T10:00:00Z", author=ALICE, description="Only text", notes=[note])
    else:
        gitlab.add_merge_request(WEB, 1, "Fix", "2026-09-01T11:00:00Z", description="x", changes=[], commits=[],
                                 notes=[note])
    await harness.sync()
    assert _file_id(SPEC) in db.records


async def test_internal_notes_are_dropped_on_issues_and_kept_on_merge_requests(harness, gitlab, db) -> None:
    """Merge requests are read by Reporters and up, who may read internal notes; issues are read by Guests.
    An internal system note is dropped on both."""
    build_acme(gitlab)
    notes = [
        {"id": 40, "body": "INTERNAL comment 4471", "internal": True, "author": {"username": "alice"}, **WHEN},
        {"id": 41, "body": "INTERNAL system mentioned in secret-group/vault#9", "internal": True, "system": True,
         "author": {"username": "alice"}, **WHEN},
        {"id": 42, "body": "public comment", "author": {"username": "alice"}, **WHEN},
    ]
    gitlab.add_issue(WEB, 1, "I", "2026-09-01T10:00:00Z", author=ALICE, description="d", notes=notes)
    gitlab.add_merge_request(WEB, 1, "M", "2026-09-01T11:00:00Z", description="d", changes=[], commits=[], notes=notes)
    connector = await harness.sync()

    issue = (await body_of(await connector.stream_record(db.records[ISSUE]))).decode()
    mr = (await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))]))).decode()

    assert "public comment" in issue
    assert "INTERNAL" not in issue
    assert "public comment" in mr
    assert "INTERNAL comment 4471" in mr
    assert "secret-group/vault#9" not in mr
