"""What indexing reads back: issue and merge request content, attachments, reindex and pickers."""

from __future__ import annotations

import asyncio
import base64
import functools
import gc
import json
import logging
import re
import threading
import tracemalloc
import zlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from gitlab_server_fake import REPORTER, Reply
from gitlab_world import ALICE, WEB, blob, build_acme, web_mr_ids

from app.connectors.core.base.data_processor.pr_links import Linked
from tests.support.log_capture import assert_event_absent, logged_line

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
    # /diffs is served with every patch expanded, which the deprecated /changes
    # only did with access_raw_diffs; the diff is one page of 20.
    assert not [r for r in streamed if r.path.endswith("/merge_requests/1/changes")]
    diff_calls = [r for r in streamed if r.path.endswith("/merge_requests/1/diffs")]
    assert [r.params.get("per_page") for r in diff_calls] == ["20"]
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

# -- merge request commits and diffs are read in the worker and capped ---------------------------------------


def _commits(n: int) -> list[dict]:
    return [{"id": f"{i:040x}", "title": f"commit-title-{i}", "message": f"commit-message-{i}",
             "web_url": f"https://gitlab.example.com/c/{i}", "committed_date": "2026-09-01T10:00:00Z"}
            for i in range(n)]


@functools.cache
def _patch(size: int) -> str:
    """One shared str per size, so a fixture of thousands of large patches holds one copy."""
    line = "+" + "x" * 99 + "\n"
    return "@@ -0,0 +1,1 @@\n" + line * (size // len(line))


def _file(i: int, size: int) -> dict:
    return {"old_path": f"f{i}.txt", "new_path": f"f{i}.txt", "a_mode": "100644", "b_mode": "100644", "diff": _patch(size),
            "new_file": False, "renamed_file": False, "deleted_file": False,
            "too_large": False, "collapsed": False, "generated_file": False}


def _drop_total(gitlab, pattern: str) -> None:
    """What gitlab.com does for a collection above 10,000 items: no X-Total and no X-Total-Pages."""
    original = gitlab.handle

    def handle(method, raw_path, query, headers, body, host="gitlab.example.com") -> Reply:
        reply = original(method, raw_path, query, headers, body, host=host)
        if re.search(pattern, raw_path):
            return Reply(reply.status, reply.body,
                         {k: v for k, v in reply.headers.items() if k.lower() not in ("x-total", "x-total-pages")})
        return reply

    gitlab.handle = handle


PAGE_2 = r"(?:^|&)page=2(?:&|$)"         # not the "page=2" inside "per_page=20"


class _Held:
    """Holds the first request to a matching path in its thread until ``release`` is set (10 s at most).

    Releasing it from the event loop proves the request is not running on the loop: a request on the loop would
    block it, the release would come only after the 10 s, and ``released_in_time`` would be false.
    """

    def __init__(self, gitlab, pattern: str, query: str = "") -> None:
        self.arrived, self.release = threading.Event(), threading.Event()
        self.released_in_time: bool | None = None
        original = gitlab.handle

        def handle(method, raw_path, q, headers, body, host="gitlab.example.com") -> Reply:
            if re.search(pattern, raw_path) and re.search(query, q) and not self.arrived.is_set():
                self.arrived.set()
                self.released_in_time = self.release.wait(10)
            return original(method, raw_path, q, headers, body, host=host)

        gitlab.handle = handle

    async def wait_arrived(self) -> None:
        assert await asyncio.to_thread(self.arrived.wait, 10), "the request never came"


def _signal_when_done(connector, name: str, mr_iid: int) -> threading.Event:
    """Set once the data source's ``name`` call for merge request ``mr_iid`` returns, in whatever thread it ran."""
    done = threading.Event()
    method = getattr(connector.data_source, name)

    @functools.wraps(method)
    def wrapped(*args: object, **kwargs: object) -> object:
        try:
            return method(*args, **kwargs)
        finally:
            if kwargs.get("mr_iid") == mr_iid:
                done.set()

    setattr(connector.data_source, name, wrapped)
    return done


async def _stream(connector, db, iid: int = 1) -> dict:
    return json.loads(await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(iid)))])))


def _commit_blocks(blocks: dict) -> list[dict]:
    return [b for b in blocks["blocks"] if b["sub_type"] == "commit"]


async def test_merge_request_commits_are_read_in_the_worker(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Big MR", "2026-09-01T11:00:00Z", commits=_commits(45))
    connector = await harness.sync()
    before = len(gitlab.requests)

    blocks = await _stream(connector, db)

    calls = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/commits")]
    assert len(calls) == 1 and calls[0].params["per_page"] == "100"
    assert all(r.thread.startswith("gitlab-") for r in gitlab.requests[before:] if "/merge_requests/1/" in r.path)
    assert len(_commit_blocks(blocks)) == 45


async def test_a_merge_request_with_thousands_of_commits_indexes_the_newest_250(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Huge", "2026-09-01T11:00:00Z", commits=_commits(2506))
    connector = await harness.sync()
    held = _Held(gitlab, r"/merge_requests/1/commits$")
    before = len(gitlab.requests)

    stream = asyncio.create_task(_stream(connector, db))
    await held.wait_arrived()
    held.release.set()                                   # the loop runs while a worker holds the request
    blocks = await stream

    assert held.released_in_time, "the commits request blocked the event loop"
    calls = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/commits")]
    assert len(calls) <= 3
    assert {r.thread.split("_")[0].split("-")[0] for r in calls} == {"gitlab"}
    commits = _commit_blocks(blocks)
    texts = [b["data"] for b in commits]
    assert texts[:250] == [f"commit-message-{i}" for i in range(250)]       # GitLab lists newest first
    assert texts[250] == "This merge request has more than 250 commits; the newest 250 are indexed."
    assert len(commits) == 251


async def test_commits_are_indexed_when_gitlab_gives_no_total(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Huge MR", "2026-09-01T11:00:00Z", commits=_commits(15))
    connector = await harness.sync()
    _drop_total(gitlab, r"/commits$")

    blocks = await _stream(connector, db)

    assert [b["data"] for b in _commit_blocks(blocks)] == [f"commit-message-{i}" for i in range(15)]


async def test_a_failed_commit_page_fails_the_stream_in_the_worker(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Big MR", "2026-09-01T11:00:00Z", commits=_commits(250))
    connector = await harness.sync()
    gitlab.fail("GET", r"/merge_requests/1/commits$", 500, skip=1)
    before = len(gitlab.requests)

    with pytest.raises(HTTPException) as failure:
        await _stream(connector, db)

    assert failure.value.status_code == 502          # the stream fails (and is retried by the indexer)
    commit_calls = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/commits")]
    assert commit_calls and all(r.thread.startswith("gitlab-") for r in commit_calls)


async def test_a_large_diff_is_capped_and_names_the_rest(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Vendored deps", "2026-09-01T11:00:00Z",
                             changes=[_file(i, 150_000) for i in range(40)])
    connector = await harness.sync()
    before = len(gitlab.requests)

    body = await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))]))

    blocks = json.loads(body)
    assert len(body) <= 2_500_000
    files = [g for g in blocks["block_groups"] if g.get("sub_type") == "pr_file_change"]
    assert len(files) == 13
    rest = next(g for g in blocks["block_groups"] if g["name"] == "files not indexed")
    assert "27 more files" in rest["data"] and "diff of this merge request was cut" in rest["data"]
    assert rest["data"].count("- f") == 27
    diff_calls = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/diffs")]
    assert len(diff_calls) == 2                       # 40 files at 20 a page


# What the connector itself allocates to build one record. The fake's replies are encoded once, before tracing
# starts, and replayed from memory, so only the client (python-gitlab, requests, JSON), the connector and the
# record are in the trace; the fake's own encoding would hide a regression in them.
# Each replayed body is read again inside the trace, as `requests` reads a socket (10 KB chunks, then a join):
# without that read the test missed 2.3 MB that production pays per page of 20 x 150 KB diffs (live: 12.37 MB).
# The bound depends on the width of the patch text, not on the merge request's size. With ASCII patches the three
# reference shapes (40 x 150 KB, 1,000 x 50 KB, 5,000 x 1 KB) stay at most 13 MB, whatever is in the titles, commits
# or paths (one emoji once doubled the peak: the record was built as one Python str). Python holds a patch with an
# emoji in it at 4 bytes a character (CJK at 2) while its page is read, so emoji in every patch reaches about 31 MB:
# the pages in flight, not the merge request's size. Past the shapes the peak grows only by python-gitlab holding its
# previous page beside the kept patches and by the names of files not indexed, so 5,000 files near GitLab's 200 KB
# patch limit stay at most 24 MB, or 53 MB with emoji in every patch.
MEMORY_GATE = 13_000_000
WIDE_PATCH_MEMORY_GATE = 31_000_000
WORST_CASE_MEMORY_GATE = 24_000_000
WIDE_PATCH_WORST_CASE_MEMORY_GATE = 53_000_000
# A title is cut at 1,000 bytes like a message, so a one-line message is kept twice: about 3.2 MB for 250 commits.
RECORD_BOUND_WITH_TITLES = 3_200_000
_SOCKET_CHUNK = 10 * 1024          # requests.models.CONTENT_CHUNK_SIZE


class _Replay:
    """``gitlab`` answers from a table of replies once ``recording`` is switched off."""

    def __init__(self, gitlab) -> None:
        self.table: dict[tuple[str, str], Reply] = {}
        self.recording = True
        self.misses = 0
        original = getattr(gitlab, "_handle_before_replay", gitlab.handle)
        gitlab._handle_before_replay = original

        def handle(method, raw_path, query, headers, body, host="gitlab.example.com") -> Reply:
            key = (raw_path, query)
            if self.recording:
                reply = original(method, raw_path, query, headers, body, host=host)
                # Kept compressed: thousands of large pages would otherwise sit in memory for the whole test.
                self.table[key] = Reply(reply.status, zlib.compress(reply.body, 1), reply.headers)
                return reply
            if key not in self.table:
                self.misses += 1
                return original(method, raw_path, query, headers, body, host=host)
            reply = self.table[key]
            # Read in socket-sized chunks, then joined, as requests reads a body: the client's read is in the trace.
            inflate, tail, chunks = zlib.decompressobj(), reply.body, []
            while not inflate.eof:
                chunks.append(inflate.decompress(tail, _SOCKET_CHUNK))
                tail = inflate.unconsumed_tail
            return Reply(reply.status, b"".join(chunks), reply.headers)

        gitlab.handle = handle


async def _build_peak(connector, db, gitlab, iid: int = 1) -> tuple[int, int]:
    """(bytes of the record, peak traced bytes) of streaming merge request ``iid``, the fake's encoding excluded
    and the client's read of each body included."""
    replay = _Replay(gitlab)
    record = db.records[next(iter(web_mr_ids(iid)))]
    await body_of(await connector.stream_record(record))              # one untraced pass fills the table
    replay.recording = False
    gc.collect()
    tracemalloc.start()
    try:
        body = await body_of(await connector.stream_record(record))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert replay.misses == 0, "a request was not in the replay table, so the fake's cost is in the trace"
    return len(body), peak


@pytest.mark.parametrize(("n", "size", "in_commit", "in_diff", "gate"), [
    (40, 150_000, "", "", MEMORY_GATE),
    (1_000, 50_000, "", "", MEMORY_GATE),
    (5_000, 1_000, "", "", MEMORY_GATE),
    (40, 150_000, "😀", "", MEMORY_GATE),          # 4 bytes a character in a Python str
    (40, 150_000, "", "🚀", MEMORY_GATE),
    (40, 150_000, "修正", "", MEMORY_GATE),         # 2 bytes a character
    (5_000, 204_000, "😀修正", "🚀", WORST_CASE_MEMORY_GATE),
], ids=["40x150KB", "1000x50KB", "5000x1KB", "40x150KB-emoji-in-commit", "40x150KB-emoji-in-diff",
        "40x150KB-cjk-in-commit", "5000x204KB-wide-worst"])
@pytest.mark.timeout(240)
async def test_the_memory_to_build_one_merge_request_does_not_grow_with_its_size(
    harness, gitlab, db, n, size, in_commit, in_diff, gate,
) -> None:
    files, commits = [_file(i, size) for i in range(n)], _commits(250)
    if in_commit:
        commits[0] = {**commits[0], "message": f"fix {in_commit}"}
    if in_diff:
        files[0] = {**files[0], "diff": files[0]["diff"] + f"+// {in_diff}\n"}
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Vendored deps", "2026-09-01T11:00:00Z", changes=files, commits=commits)
    connector = await harness.sync()

    record_bytes, peak = await _build_peak(connector, db, gitlab)

    print(f"memory: {n} x {size} B {in_commit!r} {in_diff!r}: record {record_bytes:,} B, peak {peak:,} B")
    assert record_bytes <= 2_500_000
    assert peak <= gate, f"peak {peak:,} B for {n} files of {size:,} B (gate {gate:,})"


@pytest.mark.timeout(480)
async def test_emoji_in_every_patch_costs_a_bounded_peak_however_many_files(harness, gitlab, db) -> None:
    """From the third page on, the kept patches (up to 2 MiB of UTF-8, so up to 8 MiB as str) sit beside the page held
    and the page read, so the peak steps up once and is then the same for 60 files as for 1,000."""
    wide = _file(0, 150_000)["diff"] + "+// 🚀\n"          # one shared str: the fake's own copies stay small
    build_acme(gitlab)
    for iid, n in ((1, 40), (2, 60), (3, 1_000)):
        gitlab.add_merge_request(WEB, iid, f"Emoji {n}", "2026-09-01T11:00:00Z",
                                 changes=[{**_file(i, 0), "diff": wide} for i in range(n)], commits=_commits(250))
    connector = await harness.sync()

    peaks = [(await _build_peak(connector, db, gitlab, iid))[1] for iid in (1, 2, 3)]

    print(f"memory, emoji in every patch: 40, 60, 1,000 files peak {peaks}")
    assert peaks[0] <= WIDE_PATCH_MEMORY_GATE, f"40 x 150 KB peak {peaks[0]:,} B"
    assert peaks[2] <= WIDE_PATCH_WORST_CASE_MEMORY_GATE, f"1,000 x 150 KB peak {peaks[2]:,} B"
    assert peaks[2] <= peaks[1] + 1_000_000, f"the peak grew from {peaks[1]:,} B to {peaks[2]:,} B with the files"


async def test_a_diff_of_400_files_keeps_300_and_names_100(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Many files", "2026-09-01T11:00:00Z",
                             changes=[_file(i, 200) for i in range(400)])
    connector = await harness.sync()
    before = len(gitlab.requests)

    blocks = await _stream(connector, db)

    files = [g for g in blocks["block_groups"] if g.get("sub_type") == "pr_file_change"]
    assert [g["file_change_metadata"]["path"] for g in files] == [f"f{i}.txt" for i in range(300)]
    rest = next(g for g in blocks["block_groups"] if g["name"] == "files not indexed")
    assert "100 more files" in rest["data"] and rest["data"].count("- f") == 100
    diff_calls = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/diffs")]
    assert [r.params["per_page"] for r in diff_calls] == ["20"] * 20


async def test_a_review_comment_on_an_omitted_file_is_kept(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(
        WEB, 1, "Many files", "2026-09-01T11:00:00Z", changes=[_file(i, 200) for i in range(305)],
        notes=[{"id": 1, "body": "Why this one?", "author": {"username": "bob"}, "system": False,
                "position": {"new_path": "f304.txt"}, **WHEN}],
    )
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    rest = next(g for g in blocks["block_groups"] if g["name"] == "files not indexed")
    assert [c["text"] for thread in rest["comments"] for c in thread] == ["Why this one?"]


async def test_a_review_comment_on_a_file_past_the_named_ones_is_kept(harness, gitlab, db) -> None:
    """Long paths fill the name budget, so file 999 is neither kept nor named; its review comment still stays."""
    deep = "d/" * 500
    build_acme(gitlab)
    gitlab.add_merge_request(
        WEB, 1, "Long paths", "2026-09-01T11:00:00Z",
        changes=[_entry(i, _sized(50), path=f"{deep}f{i}.txt") for i in range(1_000)],
        notes=[{"id": 1, "body": "Past the names", "author": {"username": "bob"}, "system": False,
                "position": {"new_path": f"{deep}f999.txt"}, **WHEN}],
    )
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    rest = _not_indexed(blocks)
    assert [c["text"] for thread in rest["comments"] for c in thread] == ["Past the names"]


async def test_old_gitlab_falls_back_to_changes_with_the_same_caps(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Many files", "2026-09-01T11:00:00Z", changes=[_file(i, 200) for i in range(320)])
    connector = await harness.sync()
    gitlab.fail("GET", r"/merge_requests/1/diffs$", 404)
    before = len(gitlab.requests)

    blocks = await _stream(connector, db)

    files = [g for g in blocks["block_groups"] if g.get("sub_type") == "pr_file_change"]
    assert len(files) == 300
    assert [r.params.get("access_raw_diffs") for r in gitlab.requests[before:]
            if r.path.endswith("/merge_requests/1/changes")] == ["true"]
    assert "20 more files" in next(g for g in blocks["block_groups"] if g["name"] == "files not indexed")["data"]


async def test_a_medium_patch_is_not_collapsed(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "Two files", "2026-09-01T11:00:00Z", changes=[_file(0, 60_000), _file(1, 200)])
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    first = next(g for g in blocks["block_groups"] if g["name"] == "block for file f0.txt")
    assert first["data"].count("+xxxx") > 500
    assert not [g for g in blocks["block_groups"] if g["name"] == "files not indexed"]


# -- the caps at their edges, and what a capped merge request still says ---------------------------------------

MIB2 = 2 * 1024 * 1024


def _entry(i: int, diff: str, *, path: str | None = None, **flags) -> dict:
    p = path or f"f{i}.txt"
    entry = {"old_path": p, "new_path": p, "a_mode": "100644", "b_mode": "100644", "diff": diff,
             "new_file": False, "renamed_file": False, "deleted_file": False,
             "too_large": False, "collapsed": False, "generated_file": False}
    entry.update(flags)
    return entry


def _sized(size: int) -> str:
    """A patch of exactly ``size`` UTF-8 bytes."""
    head = "@@ -0,0 +1 @@\n"
    return head + "+" * (size - len(head))


def _commit_texts(blocks: dict) -> list[str]:
    return [b["data"] for b in blocks["blocks"] if b["sub_type"] == "commit"]


def _kept_files(blocks: dict) -> list[dict]:
    return [g for g in blocks["block_groups"] if g.get("sub_type") == "pr_file_change"]


def _not_indexed(blocks: dict) -> dict | None:
    return next((g for g in blocks["block_groups"] if g["name"] == "files not indexed"), None)


@pytest.mark.parametrize(("n", "requests", "more"), [(0, 1, False), (100, 1, False), (101, 2, False),
                                                     (249, 3, False), (250, 3, False), (251, 3, True)])
async def test_the_commit_cap_at_its_edges(harness, gitlab, db, n, requests, more) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", commits=_commits(n))
    connector = await harness.sync()
    before = len(gitlab.requests)

    texts = _commit_texts(await _stream(connector, db))

    calls = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/commits")]
    assert len(calls) == requests, [c.params for c in calls]
    kept = min(n, 250)
    assert texts[:kept] == [f"commit-message-{i}" for i in range(kept)]
    if more:
        assert texts[kept:] == ["This merge request has more than 250 commits; the newest 250 are indexed."]
    else:
        assert len(texts) == kept                      # exactly 250 commits is not "more than 250"


@pytest.mark.parametrize(("n", "kept"), [(300, 300), (301, 300)])
async def test_the_file_cap_at_its_edge(harness, gitlab, db, n, kept) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(50)) for i in range(n)])
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    assert len(_kept_files(blocks)) == kept
    rest = _not_indexed(blocks)
    if n == kept:
        assert rest is None
    else:
        assert "Diff not indexed: 1 more files" in rest["data"] and "- f300.txt" in rest["data"]


@pytest.mark.parametrize(("extra", "kept"), [(0, 4), (1, 3)])
async def test_the_byte_cap_at_its_edge(harness, gitlab, db, extra, kept) -> None:
    """Four patches adding up to exactly 2 MiB are all kept; one byte more and the fourth is named."""
    build_acme(gitlab)
    q = MIB2 // 4
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             changes=[_entry(0, _sized(q)), _entry(1, _sized(q)), _entry(2, _sized(q)),
                                      _entry(3, _sized(q + extra))])
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    assert len(_kept_files(blocks)) == kept
    assert (_not_indexed(blocks) is None) == (kept == 4)


async def test_a_non_ascii_patch_is_measured_in_bytes_not_characters(harness, gitlab, db) -> None:
    build_acme(gitlab)
    cjk = "@@ -0,0 +1 @@\n+" + "漢" * 300_000          # 900 KB of UTF-8, 300 k characters
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             changes=[_entry(0, cjk), _entry(1, cjk), _entry(2, cjk)])
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    assert len(_kept_files(blocks)) == 2               # two of 900 KB fit; the third would pass 2 MiB


async def test_long_commit_messages_are_cut_so_the_record_stays_bounded(harness, gitlab, db) -> None:
    """About 3 MB with 250 squash-style messages of 8.4 KB on a capped diff (4.97 MB before the cut)."""
    from app.connectors.sources.gitlab.merge_requests import (
        MR_COMMIT_MESSAGE_BYTES,
        MR_COMMIT_MESSAGE_CUT,
    )

    message = "squashed: " + "change line\n" * 700
    commits = [{**c, "message": message} for c in _commits(250)]
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             changes=[_entry(i, _sized(7_000)) for i in range(400)], commits=commits)
    connector = await harness.sync()

    body = await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))]))

    assert len(body) <= 3_000_000, f"record {len(body):,} B"
    texts = _commit_texts(json.loads(body))
    assert len(texts) == 250
    assert all(t == message[:MR_COMMIT_MESSAGE_BYTES] + MR_COMMIT_MESSAGE_CUT for t in texts)


@pytest.mark.parametrize(("message", "kept"), [
    ("m" * 1_000, "m" * 1_000),                    # at the cap: whole, no marker
    ("m" * 1_001, "m" * 1_000),                    # one byte over: cut
    ("m" * 999 + "é", "m" * 999),                  # 1,001 bytes, 1,000 characters: measured in bytes
], ids=["at-cap", "one-over", "non-ascii"])
async def test_the_commit_message_cut_at_its_edge(harness, gitlab, db, message, kept) -> None:
    from app.connectors.sources.gitlab.merge_requests import (
        MR_COMMIT_MESSAGE_BYTES,
        MR_COMMIT_MESSAGE_CUT,
    )

    assert MR_COMMIT_MESSAGE_BYTES == 1_000
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             commits=[{**c, "message": message} for c in _commits(1)])
    connector = await harness.sync()

    [text] = _commit_texts(await _stream(connector, db))

    assert text == (message if kept == message else kept + MR_COMMIT_MESSAGE_CUT)
    # The marker is what a reader and the indexer see; pinned as text, not through the imported constant.
    assert text.endswith("\n\n[commit message cut: the rest is not indexed]") == (kept != message)


async def test_a_secret_across_the_commit_message_cut_is_still_redacted(harness, gitlab, db) -> None:
    """Redaction runs on the whole message before the cut, so the half of a token before the cut is not left."""
    from app.connectors.sources.gitlab.merge_requests import MR_COMMIT_MESSAGE_BYTES

    token = "glpat-" + "A1b2C3d4E5f6G7h8I9j0"
    message = "x " * ((MR_COMMIT_MESSAGE_BYTES - 10) // 2) + token + " tail" * 100
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             commits=[{**c, "message": message} for c in _commits(1)])
    connector = await harness.sync()

    [text] = _commit_texts(await _stream(connector, db))

    assert "glpat-" not in text and "A1b2C3" not in text


def _commit_titles(blocks: dict) -> list[str]:
    return [b["name"] for b in blocks["blocks"] if b["sub_type"] == "commit"]


@pytest.mark.parametrize("pad", [0, 968], ids=["short", "across-the-cut"])  # 968: the token starts 20 bytes before the cut
async def test_a_secret_in_a_commit_title_never_reaches_the_record(harness, gitlab, db, pad) -> None:
    """GitLab's title is the message's whole first line, so a token on that line was in the record's ``name``.
    Redaction runs before the cut, so a token the cut would split is still found."""
    token = "glpat-" + "A1b2C3d4E5f6G7h8I9j0"
    line = "deploy with " + "x " * (pad // 2) + token + " tail" * 50
    commits = [{**c, "title": line, "message": f"{line}\n\nbody"} for c in _commits(1)]
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", commits=commits)
    connector = await harness.sync()

    body = await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))]))

    assert b"A1b2C3" not in body and b"glpat-" not in body
    [title] = _commit_titles(json.loads(body))
    assert title.startswith("deploy with ")


@pytest.mark.parametrize(("title", "kept"), [
    ("t" * 1_000, "t" * 1_000),
    ("t" * 1_001, "t" * 1_000),
    ("t" * 999 + "漢", "t" * 999),                 # 1,002 bytes: the split character is dropped
], ids=["at-cap", "one-over", "non-ascii"])
async def test_a_long_commit_title_is_cut_like_a_message(harness, gitlab, db, title, kept) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             commits=[{**c, "title": title} for c in _commits(1)])
    connector = await harness.sync()

    [name] = _commit_titles(await _stream(connector, db))

    assert name == (title if kept == title else kept + "\n\n[commit message cut: the rest is not indexed]")


async def test_a_commit_with_no_title_does_not_fail_the_merge_request(harness, gitlab, db) -> None:
    commits = _commits(2)
    commits[0] = {**commits[0], "title": None}
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", commits=commits)
    connector = await harness.sync()

    titles = _commit_titles(await _stream(connector, db))

    assert sorted(titles) == sorted(["", commits[1]["title"]])


async def test_the_record_is_written_with_two_space_indentation(harness, gitlab, db) -> None:
    """The record's size bounds above were measured on this layout."""
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_file(0, 300)], commits=_commits(2))
    connector = await harness.sync()

    body = await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))]))

    assert body == json.dumps(json.loads(body), indent=2, ensure_ascii=False).encode()


async def test_single_line_commit_messages_keep_the_record_bounded(harness, gitlab, db) -> None:
    """250 one-line messages of 8.4 KB, so the title is as long as the message (5.03 MB uncut)."""
    line = "squashed: " + "change line " * 700
    commits = [{**c, "title": line, "message": line} for c in _commits(250)]
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z",
                             changes=[_entry(i, _sized(7_000)) for i in range(400)], commits=commits)
    connector = await harness.sync()

    body = await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(1)))]))

    print(f"single-line messages: record {len(body):,} B")
    assert len(body) <= RECORD_BOUND_WITH_TITLES, f"record {len(body):,} B"


async def test_files_beyond_the_cap_keep_their_changed_by_links(harness, gitlab, db) -> None:
    """Only the diff text of a file beyond the 300 is dropped. A re-index replaces the merge request's links as a
    whole, so every changed file must still be handed over, with its status."""
    build_acme(gitlab)
    files = [_entry(i, _sized(50)) for i in range(1_000)]   # 700 beyond the cap: every one is linked
    files[310] = _entry(310, "", path="pkg/new.py", old_path="pkg/old.py", renamed_file=True)
    files[311] = _entry(311, "", new_file=True)
    files[312] = _entry(312, "", deleted_file=True)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=files)
    connector = await harness.sync()
    connector.repos.synced_project_path = AsyncMock(return_value="acme/web")
    connector.data_entities_processor.on_pr_file_changes = AsyncMock(return_value=Linked(0, 0))

    blocks = await _stream(connector, db)

    assert len(_kept_files(blocks)) == 300             # the record still carries 300 diffs
    _, changes, _ = connector.data_entities_processor.on_pr_file_changes.await_args.args
    assert sorted(c.path for c in changes) == sorted(f["new_path"] for f in files)
    by_path = {c.path: c for c in changes}
    assert (by_path["pkg/new.py"].status, by_path["pkg/new.py"].previous_path) == ("renamed", "pkg/old.py")
    assert by_path["f311.txt"].status == "added" and by_path["f312.txt"].status == "removed"
    assert by_path["f999.txt"].status == "modified"


async def _record_size(connector, db, iid: int) -> int:
    return len(await body_of(await connector.stream_record(db.records[next(iter(web_mr_ids(iid)))])))


async def test_omitted_names_add_a_bounded_amount_to_the_record(harness, gitlab, db) -> None:
    """A vendoring merge request: 6,000 files with 110-character paths. The names listed in the record have a byte
    budget; past it they are only counted. The record is compared with the one for just the kept files (what the
    diff text and the 250 commits cost on their own), so the names are what is measured."""
    build_acme(gitlab)
    pad = "node_modules/@some-scope/some-package-name/dist/esm/components/internal/very/deep/folder/"
    files = [_entry(i, _sized(7_000), path=f"{pad}module_{i:05d}.js") for i in range(6000)]
    gitlab.add_merge_request(WEB, 1, "Vendor", "2026-09-01T11:00:00Z", changes=files, commits=_commits(250))
    gitlab.add_merge_request(WEB, 2, "Vendor", "2026-09-01T11:00:00Z", changes=files[:299], commits=_commits(250))
    connector = await harness.sync()

    with_names, without = await _record_size(connector, db, 1), await _record_size(connector, db, 2)

    assert len(_kept_files(await _stream(connector, db, 1))) == 299
    assert with_names - without <= 110_000, f"{with_names - without:,} bytes of names and count"
    text = _not_indexed(await _stream(connector, db, 1))["data"]
    assert text.count("\n- ") < 1_000 and "... and " in text.splitlines()[-1]


async def test_very_long_paths_of_omitted_files_are_bounded_in_the_record_and_in_memory(harness, gitlab, db) -> None:
    """Git paths can be 4 KB. 5,000 more files with 3,400-byte paths add a bounded amount: their names are kept to
    a byte budget and the rest only counted."""
    build_acme(gitlab)
    files = [_entry(i, _sized(500), path=f"{'d/' * 1700}{i:05d}.js") for i in range(5_300)]
    gitlab.add_merge_request(WEB, 1, "Deep", "2026-09-01T11:00:00Z", changes=files, commits=_commits(250))
    gitlab.add_merge_request(WEB, 2, "Deep", "2026-09-01T11:00:00Z", changes=files[:300], commits=_commits(250))
    connector = await harness.sync()

    record_bytes, peak = await _build_peak(connector, db, gitlab, 1)
    base_bytes, base_peak = await _build_peak(connector, db, gitlab, 2)

    assert record_bytes - base_bytes <= 110_000, f"{record_bytes - base_bytes:,} bytes of names and count"
    assert peak - base_peak <= 2_500_000, f"{peak - base_peak:,} B for 5,000 omitted files (peak {peak:,} B)"


async def test_without_a_total_the_omitted_count_is_a_lower_bound(harness, gitlab, db) -> None:
    """Above 10,000 files GitLab sends no X-Total. The record must not present the count it reached as exact."""
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(20)) for i in range(10_500)])
    connector = await harness.sync()
    _drop_total(gitlab, r"/diffs$")

    text = _not_indexed(await _stream(connector, db))["data"]

    assert "Diff not indexed: at least 5" in text and " more files." not in text.splitlines()[0]
    assert "5001 more files" not in text


async def test_with_a_total_the_omitted_count_is_exact(harness, gitlab, db) -> None:
    build_acme(gitlab)
    # Under GitLab's 10,000-item cap, above which it leaves X-Total out (the fake does too).
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(20)) for i in range(9_500)])
    connector = await harness.sync()

    text = _not_indexed(await _stream(connector, db))["data"]

    assert text.startswith("Diff not indexed: 9200 more files.")


OLD_GITLAB_WARNING = "GitLab has no /diffs endpoint (404); reading the deprecated /changes"


async def test_the_old_gitlab_warning_is_logged_once_with_the_stream_ids(harness, gitlab, db, caplog) -> None:
    """Once per connector run, not per merge request; and from the worker thread, with the ids the stream bound."""
    from app.utils.logging_fields import current_log_fields, log_fields

    build_acme(gitlab)
    for iid in (1, 2, 3):
        gitlab.add_merge_request(WEB, iid, f"MR{iid}", "2026-09-01T11:00:00Z", changes=[_entry(0, _sized(50))])
    connector = await harness.sync()
    gitlab.fail("GET", r"/merge_requests/\d/diffs$", 404)
    seen: list[dict] = []
    name = "app.sources.external.gitlab.gitlab_data_source"

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if "no /diffs endpoint" in record.getMessage():
                seen.append(dict(current_log_fields()))

    grab = Grab()
    logging.getLogger(name).addHandler(grab)
    try:
        with caplog.at_level(logging.WARNING, logger=name):
            for iid in (1, 2, 3):
                with log_fields(connector_id="c-1", record_id=f"rec-{iid}"):
                    await _stream(connector, db, iid)
    finally:
        logging.getLogger(name).removeHandler(grab)

    assert [f.get("record_id") for f in seen] == ["rec-1"], seen
    assert seen[0].get("connector_id") == "c-1"
    logged_line(caplog.records, logging.WARNING, "no /diffs endpoint")


# -- what a switch to /diffs must not change, and how the stream fails ---------------------------------------------

SPECIAL = [
    _entry(0, "", path="logo.png"),                                                         # binary: empty patch
    _entry(1, "Binary files a/b.bin and b/b.bin differ\n", path="b.bin"),
    _entry(2, "", path="new/name.py", old_path="old/name.py", renamed_file=True),          # pure rename
    _entry(3, "@@ -1 +1 @@\n-a\n+b\n", path="moved/x.py", old_path="was/x.py", renamed_file=True),
    _entry(4, "", path="huge.sql", too_large=True),                                         # too large at GitLab
    _entry(5, "", path="collapsed.txt", collapsed=True),
    _entry(6, "", path="gone.txt", deleted_file=True, b_mode="0"),
    _entry(7, "", path="script.sh", b_mode="100755"),                                        # mode change only
]


async def test_special_files_render_as_they_did_from_changes(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[dict(f) for f in SPECIAL])
    connector = await harness.sync()

    blocks = await _stream(connector, db)

    got = {g["name"]: g["data"] for g in _kept_files(blocks)}
    assert got["block for file logo.png"] == "Existing file\n\nDiff content\n\n(no textual diff available)"
    assert "Binary files a/b.bin and b/b.bin differ" in got["block for file b.bin"]
    assert got["block for file new/name.py"] == "Existing file\n\nRenamed from old/name.py."
    assert "Renamed from was/x.py." in got["block for file moved/x.py"] and "+b" in got["block for file moved/x.py"]
    assert got["block for file huge.sql"].endswith("[TRUNCATED] Diff")
    assert "(no textual diff available)" in got["block for file collapsed.txt"]
    assert got["block for file gone.txt"].startswith("[Deleted file]")
    assert "File mode changed from 100644 to 100755." in got["block for file script.sh"]
    assert _not_indexed(blocks) is None
    meta = {g["file_change_metadata"]["path"]: g["file_change_metadata"] for g in _kept_files(blocks)}
    assert meta["new/name.py"]["previous_path"] == "old/name.py"


async def test_an_omitted_renamed_file_keeps_its_review_comment(harness, gitlab, db) -> None:
    build_acme(gitlab)
    files = [_entry(i, _sized(50)) for i in range(300)]
    files.append(_entry(300, _sized(50), path="pkg/new.py", old_path="pkg/old.py", renamed_file=True))
    gitlab.add_merge_request(
        WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=files,
        notes=[{"id": 9, "body": "on-renamed", "author": {"username": "bob"}, "system": False,
                "position": {"new_path": "pkg/new.py", "old_path": "pkg/old.py"}, **WHEN}])
    connector = await harness.sync()

    rest = _not_indexed(await _stream(connector, db))

    assert "- pkg/new.py" in rest["data"]
    assert [c["text"] for t in rest["comments"] for c in t] == ["on-renamed"]


async def test_no_gitlab_request_of_an_mr_stream_runs_on_the_event_loop(harness, gitlab, db) -> None:
    """Notes (paged), commits and diffs of one stream, not only /commits."""
    build_acme(gitlab)
    notes = [{"id": i, "body": f"n{i}", "author": {"username": "bob"}, "system": False, **WHEN} for i in range(1, 160)]
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", notes=notes, commits=_commits(260),
                             changes=[_entry(i, _sized(50)) for i in range(250)])
    connector = await harness.sync()
    before = len(gitlab.requests)

    await _stream(connector, db)

    seen = gitlab.requests[before:]
    on_loop = sorted({(r.path, r.params.get("page")) for r in seen if not r.thread.startswith("gitlab-")})
    assert seen and on_loop == [], on_loop


async def test_a_held_diff_page_does_not_hold_the_loop(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(30)) for i in range(300)])
    connector = await harness.sync()
    held = _Held(gitlab, r"/diffs$", query=PAGE_2)

    stream = asyncio.create_task(_stream(connector, db))
    await held.wait_arrived()
    held.release.set()
    await stream

    assert held.released_in_time, "a diff page blocked the event loop"


async def test_a_failed_diff_page_fails_the_stream_rather_than_a_short_record(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(50)) for i in range(250)])
    connector = await harness.sync()
    gitlab.fail("GET", r"/merge_requests/1/diffs$", 500, skip=1)

    with pytest.raises(HTTPException) as failure:
        await _stream(connector, db)
    assert failure.value.status_code >= 500


async def test_a_deleted_merge_request_answers_404_without_the_old_gitlab_warning(harness, gitlab, db, caplog) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(0, _sized(50))])
    connector = await harness.sync()
    gitlab.fail("GET", r"/merge_requests/1/(diffs|changes)$", 404)

    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as failure:
        await _stream(connector, db)
    assert failure.value.status_code == 404
    assert_event_absent(caplog.records, OLD_GITLAB_WARNING)


async def test_a_404_on_a_later_diff_page_fails_the_stream_without_reading_changes(harness, gitlab, db, caplog) -> None:
    """Page 1 proved /diffs exists: a later 404 (the merge request went away mid-read) is a failure, not old GitLab."""
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(50)) for i in range(100)])
    connector = await harness.sync()
    gitlab.fail("GET", r"/merge_requests/1/diffs$", 404, skip=1)
    before = len(gitlab.requests)

    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as failure:
        await _stream(connector, db)
    assert failure.value.status_code == 404
    assert not [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/changes")]
    assert_event_absent(caplog.records, OLD_GITLAB_WARNING)


async def test_a_cancelled_stream_requests_no_further_diff_page(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", changes=[_entry(i, _sized(50)) for i in range(100)])
    connector = await harness.sync()
    held = _Held(gitlab, r"/merge_requests/1/diffs$", query=PAGE_2)
    done = _signal_when_done(connector, "list_merge_request_diffs", 1)
    before = len(gitlab.requests)

    task = asyncio.create_task(_stream(connector, db, 1))
    await held.wait_arrived()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    held.release.set()
    assert await asyncio.to_thread(done.wait, 10), "the abandoned diff read never returned"

    pages = [r for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/diffs")]
    assert len(pages) == 2, [r.params.get("page") for r in pages]   # of 5: none after the page in flight


async def test_cancelling_a_stream_mid_fetch_leaves_the_worker_usable(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z", commits=_commits(260))
    gitlab.add_merge_request(WEB, 2, "MR2", "2026-09-01T11:00:00Z", commits=_commits(3))
    connector = await harness.sync()
    entered, release = threading.Event(), threading.Event()
    original = gitlab.handle

    def handle(method, raw_path, query, headers, body, host="gitlab.example.com") -> Reply:
        if raw_path.endswith("/merge_requests/1/commits") and "page=2" in query:
            entered.set()
            release.wait(10)
        return original(method, raw_path, query, headers, body, host=host)

    gitlab.handle = handle
    done = _signal_when_done(connector, "list_merge_requests_commits", 1)
    before = len(gitlab.requests)
    task = asyncio.create_task(_stream(connector, db, 1))
    assert await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    blocks = await _stream(connector, db, 2)             # the pool is not wedged
    assert await asyncio.to_thread(done.wait, 10), "the abandoned commits read never returned"
    assert len(_commit_texts(blocks)) == 3
    pages = [r.params.get("page") for r in gitlab.requests[before:] if r.path.endswith("/merge_requests/1/commits")]
    assert len(pages) <= 3, pages                        # the abandoned worker reads at most its bounded pages


async def test_concurrent_streams_do_not_mix_commits_or_diffs(harness, gitlab, db) -> None:
    build_acme(gitlab)
    for iid in range(1, 9):
        gitlab.add_merge_request(
            WEB, iid, f"MR{iid}", "2026-09-01T11:00:00Z",
            commits=[{**c, "message": f"mr{iid}-{c['message']}"} for c in _commits(120 + iid)],
            changes=[_entry(i, _sized(40), path=f"mr{iid}/f{i}.txt") for i in range(290 + 3 * iid)])
    connector = await harness.sync()

    results = await asyncio.gather(*[_stream(connector, db, iid) for iid in range(1, 9)])

    for iid, blocks in enumerate(results, start=1):
        texts = _commit_texts(blocks)
        assert len(texts) == 120 + iid and all(t.startswith(f"mr{iid}-") for t in texts)
        paths = [g["file_change_metadata"]["path"] for g in _kept_files(blocks)]
        n = 290 + 3 * iid
        assert len(paths) == min(n, 300) and all(p.startswith(f"mr{iid}/") for p in paths)
        rest = _not_indexed(blocks)
        if n > 300:
            assert rest and f"Diff not indexed: {n - 300} more files" in rest["data"]
            assert all(line.startswith(f"- mr{iid}/") for line in rest["data"].splitlines()[1:])
        else:
            assert rest is None
