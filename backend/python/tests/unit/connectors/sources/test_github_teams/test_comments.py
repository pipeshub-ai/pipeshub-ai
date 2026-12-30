"""Unit tests for github_teams CommentsHelper.

Covers:
- clean_github_content: image vs. file attachment extraction; non-attachment
  links left untouched.
- embed_images_as_base64: fetches image bytes via ``ds_call(get_img_bytes)``.
- build_pr_comment_and_diff_blocks: review comments on the same file path are
  grouped into a single 2D comment thread (the personal connector's original
  per-comment-thread bug this module fixes).
- fetch_attachment_content: streams the attachment URL directly and bypasses
  ``ds_call``, which expects a response envelope rather than a generator.
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.pr_links import Linked
from app.connectors.core.base.error.stream_errors import (
    SOURCE_REFUSAL_HEADER,
    to_stream_error,
)
from app.connectors.sources.github_teams import comments as comments_module
from app.connectors.sources.github_teams.comments import (
    CommentsHelper,
    _file_type_from_url,
    _image_format_from_bytes,
    _is_github_attachment_url,
)
from app.connectors.sources.github_teams.constants import PR_DIFF_TEXT_MAX_BYTES
from app.models.blocks import GroupSubType
from app.models.entities import FileRecord
from app.sources.external.github.github_async import UploadNotOfRepositoryError
from tests.support.cpu_budget import thread_cpu
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    ok_response,
)

pytestmark = pytest.mark.anyio


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


class TestIsGithubAttachmentUrl:
    def test_valid_attachment_url(self) -> None:
        assert _is_github_attachment_url("https://github.com/user-attachments/files/1/x.pdf") is True

    def test_valid_image_asset_url(self) -> None:
        assert _is_github_attachment_url("https://github.com/user-attachments/assets/1", image_only=True) is True

    def test_non_attachment_url_rejected(self) -> None:
        assert _is_github_attachment_url("https://example.com/whatever") is False

    def test_wrong_host_rejected(self) -> None:
        assert _is_github_attachment_url("https://evil.com/user-attachments/files/1/x.pdf") is False

    @pytest.mark.parametrize("url", [
        # httpx resolves the dot segments, so each of these would reach another github.com path.
        "https://github.com/user-attachments/files/../../victim/private/raw/main/secrets.env",
        "https://github.com/user-attachments/assets/../../victim/private/raw/main/x.png",
        "https://github.com/user-attachments/files/%2e%2e/%2E%2E/victim/private/raw/main/x",
        "https://github.com/user-attachments/files/1/..",
        "https://github.com/user-attachments/files/1/a%5c..%5cb",
        "https://github.com/user-attachments/files/1/2/x.pdf",
        "https://github.com/user-attachments/other/1",
    ])
    def test_a_url_that_can_leave_user_attachments_is_rejected(self, url: str) -> None:
        assert _is_github_attachment_url(url) is False

    def test_look_alike_host_rejected(self) -> None:
        assert _is_github_attachment_url("https://github.com.evil.example/user-attachments/assets/x") is False

    def test_plain_http_rejected(self) -> None:
        assert _is_github_attachment_url("http://github.com/user-attachments/assets/x") is False


class TestCleanGithubContent:
    async def test_extracts_image_and_leaves_regular_links(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        text = (
            "See screenshot ![shot](https://github.com/user-attachments/assets/42) "
            "and read the [docs](https://example.com/docs)."
        )
        cleaned, attachments = await helper.clean_github_content(text)

        assert len(attachments) == 1
        assert attachments[0]["type"] == "image"
        assert attachments[0]["href"] == "https://github.com/user-attachments/assets/42"
        # Non-attachment markdown link must survive untouched.
        assert "[docs](https://example.com/docs)" in cleaned

    async def test_extracts_file_attachment_link(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        text = "Log file: [crash.log](https://github.com/user-attachments/files/9/crash.log)"
        cleaned, attachments = await helper.clean_github_content(text)

        assert len(attachments) == 1
        assert attachments[0]["type"] == "log"
        assert attachments[0]["filename"] == "crash.log"
        assert "[crash.log](https://github.com/user-attachments/files/9/crash.log)" not in cleaned

    @pytest.mark.parametrize(("opener", "count"), [('<img src="', 240), ("![](", 1_200), ("[](", 1_500)])
    async def test_openers_with_nothing_to_close_them_are_read_in_linear_time(self, opener: str, count: int) -> None:
        text = opener * count
        with thread_cpu() as cpu:
            assert await CommentsHelper(make_mock_connector()).clean_github_content(text) == (text, [])
        assert cpu.seconds < 5, "trying every pair of openers takes over 10 s"

    async def test_empty_text_returns_empty(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        cleaned, attachments = await helper.clean_github_content("")
        assert cleaned == ""
        assert attachments == []


class TestEmbedImagesAsBase64:
    async def test_fetches_image_via_ds_call(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.return_value = ok_response(b"\x89PNG\r\n\x1a\n" + b"0" * 20)

        text = "![shot](https://github.com/user-attachments/assets/1)"
        result = await helper.embed_images_as_base64(text)

        c.runtime.ds_call.assert_awaited_once()
        assert "data:image/png;base64," in result

    async def test_image_format_sniffed_from_bytes_not_url(self) -> None:
        """user-attachments asset URLs are extension-less, so a URL-based guess
        labels every image png; the bytes are the only reliable source."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 20
        c.runtime.ds_call.return_value = ok_response(jpeg)

        result = await helper.embed_images_as_base64(
            "![shot](https://github.com/user-attachments/assets/1)"
        )

        assert "data:image/jpeg;base64," in result

    async def test_oversized_image_skipped(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        from app.connectors.sources.github_teams import comments as comments_mod
        c.runtime.ds_call.return_value = ok_response(b"0" * (comments_mod._MAX_IMAGE_BYTES + 1))

        text = "![shot](https://github.com/user-attachments/assets/1)"
        result = await helper.embed_images_as_base64(text)

        assert "data:image" not in result


def _parent_ticket() -> FileRecord:
    return FileRecord(
        id="parent-uuid", org_id="org-1", record_name="Issue 2", record_type="TICKET",
        version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
        external_record_id="1/issues/2", external_record_group_id="1-work-items",
        is_file=False, weburl="https://github.com/acme/widgets/issues/2",
    )


_PDF_ATTACHMENT = {
    "type": "file", "filename": "spec.pdf",
    "href": "https://github.com/user-attachments/files/9/spec.pdf",
}


class TestAttachmentDependentNode:
    """Chat citation enrichment reads isDependentNode/parentNodeId off the
    record doc, so attachments must carry them — with the parent's TRUE id."""

    async def test_new_parent_uses_built_uuid(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)

        updates = await helper.make_file_records_from_list([_PDF_ATTACHMENT], _parent_ticket())

        (update,) = updates
        assert update.record.is_dependent_node is True
        assert update.record.parent_node_id == "parent-uuid"
        assert update.record.weburl == "https://github.com/acme/widgets/issues/2"

    async def test_existing_parent_uses_db_id_not_discarded_uuid(self) -> None:
        """For an issue already in the DB the processor discards the freshly
        built uuid, so parent_node_id must come from the stored record."""
        c = make_mock_connector()
        c.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=[SimpleNamespace(id="db-parent-id"), None],
        )
        helper = CommentsHelper(c)

        updates = await helper.make_file_records_from_list([_PDF_ATTACHMENT], _parent_ticket())

        assert updates[0].record.parent_node_id == "db-parent-id"


def _attachment_record(source_url: str | None = None) -> FileRecord:
    # Streaming reads the source URL from external_record_id; weburl points at
    # the parent issue/PR page and must never be fetched.
    return FileRecord(
        id="rec-1", org_id="org-1", record_name="x.pdf", record_type="FILE",
        version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
        external_record_id=source_url or "", is_file=True,
        weburl="https://github.com/acme/widgets/issues/1",
    )


class TestFetchAttachmentContent:
    async def test_streams_chunks_without_buffering(self) -> None:
        """The content must arrive as multiple chunks: buffering the whole body
        defeats the size ceiling and the eager-first-chunk error surfacing."""
        c = make_mock_connector()
        helper = CommentsHelper(c)

        async def fake_stream(weburl: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            yield b"chunk-1"
            yield b"chunk-2"

        c.data_source.get_attachment_files_content = fake_stream
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")

        chunks = [chunk async for chunk in helper.fetch_attachment_content(record)]

        assert chunks == [b"chunk-1", b"chunk-2"]

    async def test_upstream_error_is_wrapped_with_record_context(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)

        async def failing_stream(weburl: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            raise ValueError("over the limit")
            yield b""  # pragma: no cover - marks this an async generator

        c.data_source.get_attachment_files_content = failing_stream
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")

        with pytest.raises(Exception, match="rec-1"):
            [chunk async for chunk in helper.fetch_attachment_content(record)]

    async def test_raises_when_no_source_url(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        record = _attachment_record()
        with pytest.raises(HTTPException) as exc:
            [chunk async for chunk in helper.fetch_attachment_content(record)]
        # Our stored metadata is incomplete; GitHub has not said the attachment
        # is gone, so this must not claim a deletion.
        assert exc.value.status_code == HttpStatusCode.UNPROCESSABLE_ENTITY.value

    async def test_streams_from_external_id_not_weburl(self) -> None:
        """weburl is the parent issue/PR page for humans; bytes must come from
        the attachment URL stored in external_record_id."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        fetched: list[str] = []

        async def fake_stream(url: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            fetched.append(url)
            yield b"x"

        c.data_source.get_attachment_files_content = fake_stream
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")

        [chunk async for chunk in helper.fetch_attachment_content(record)]

        assert fetched == ["https://github.com/user-attachments/files/1/x.pdf"]


def _review_comment(
    *, rc_id: int, path: str, body: str = "c", in_reply_to: int | None = None, login: str = "alice",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=rc_id,
        body=body,
        path=path,
        in_reply_to_id=in_reply_to,
        user=SimpleNamespace(id=rc_id * 100, login=login),
        html_url=f"https://github.com/x/y/pull/1#r{rc_id}",
        updated_at=None,
        created_at=None,
    )


def _pr_blocks_fixture() -> tuple[FileRecord, SimpleNamespace]:
    record = FileRecord(
        id="rec-1", org_id="org-1", record_name="PR #1", record_type="PULL_REQUEST",
        version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
        external_record_id="ext-pr-1", is_file=False,
    )
    pull_request = SimpleNamespace(
        head=SimpleNamespace(sha=None), html_url="https://github.com/acme/widgets/pull/1",
    )
    return record, pull_request


def _dt(day: int) -> datetime.datetime:
    return datetime.datetime(2026, 1, day, tzinfo=datetime.timezone.utc)


def _conv_comment(cid: int, body: str, created: datetime.datetime | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=cid, body=body, created_at=created, updated_at=created,
        user=SimpleNamespace(id=cid, login="alice"),
        html_url="https://github.com/x/y/pull/1",
    )


def _review(rid: int, body: str, submitted: datetime.datetime | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=rid, body=body, submitted_at=submitted, created_at=None, updated_at=None,
        user=SimpleNamespace(id=rid, login="bob"),
        html_url="https://github.com/x/y/pull/1",
    )


class TestImagePlacement:
    """Images must land where the author put them, block-level.

    Appending them after the prose reorders the content and divorces each
    screenshot from the sentence describing it. Inline (no blank line) the data
    URI stays in the paragraph's TEXT block and the record dies on the
    validator's TEXT_DATA_CONTAINS_BASE64_IMAGE check.
    """

    _PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"0" * 20
    _URL = "https://github.com/user-attachments/assets/1"

    async def test_image_stays_between_the_text_around_it(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.return_value = ok_response(self._PNG)

        result = await helper.embed_images_as_base64(
            f"before text\n\n![shot]({self._URL})\n\nafter text"
        )

        before, _, rest = result.partition("![shot](data:image/png;base64,")
        assert before.strip() == "before text"
        assert rest.endswith("\n\nafter text")

    async def test_image_is_block_level(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.return_value = ok_response(self._PNG)

        result = await helper.embed_images_as_base64(f"prose ![shot]({self._URL}) more")

        assert "\n\n![shot](data:image/png;base64," in result
        assert "prose![" not in result

    async def test_unfetchable_image_degrades_to_alt_text(self) -> None:
        """Every path must consume the placeholder — a leaked sentinel would be
        indexed as gibberish."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.return_value = failed_response("403 forbidden")

        result = await helper.embed_images_as_base64(f"before\n\n![my shot]({self._URL})\n\nafter")

        assert "my shot" in result
        from app.connectors.sources.github_teams import comments as comments_mod

        # Reference the constants: the sentinels are invisible private-use
        # characters, so literals here could silently become no-op assertions.
        assert comments_mod._IMG_TOKEN_OPEN not in result
        assert comments_mod._IMG_TOKEN_CLOSE not in result
        assert "data:image" not in result


class TestBlockGroupParenting:
    async def test_commits_group_hangs_under_the_description(self) -> None:
        """It previously took a single overloaded index argument and ended up
        with no parent at all — a second root beside the description."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_pull_commits": ok_response([
                SimpleNamespace(
                    commit=SimpleNamespace(message="c1", committer=SimpleNamespace(date=None)),
                    html_url="https://github.com/x/y/commit/1", sha="abc",
                ),
            ]),
        })

        blocks, commits_bg = await helper.build_pr_commit_blocks(
            "acme", "widgets", 1, index=1, parent_index=0,
        )

        assert commits_bg.index == 1
        assert commits_bg.parent_index == 0
        assert [b.parent_index for b in blocks] == [1]

    async def test_review_interleaves_with_conversation_comments(self) -> None:
        """Two endpoints, one conversation: emitting all comments then all
        reviews puts a reply ahead of the review it answers."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([
                _conv_comment(1, "before", _dt(1)), _conv_comment(3, "after", _dt(3)),
            ]),
            "get_pull_reviews": ok_response([_review(9, "review", _dt(2))]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record, start_index=1,
        )

        assert [bg.data.split("\n\n", 1)[1] for bg in block_groups] == ["before", "review", "after"]
        # Attribution is part of the indexed data, not only the group name.
        assert block_groups[0].data.startswith("**Comment by alice on 2026-01-01:**")
        assert block_groups[1].data.startswith("**Review by bob on 2026-01-02:**")
        assert {bg.parent_index for bg in block_groups} == {0}

    async def test_issue_comments_are_ordered_oldest_first(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([
                _conv_comment(2, "second", _dt(2)),
                _conv_comment(1, "first", _dt(1)),
                _conv_comment(3, "undated", None),
            ]),
        })
        record, _ = _pr_blocks_fixture()

        block_groups, _ = await helper.build_issue_comment_blocks(
            "acme", "widgets", 1, parent_index=0, record=record,
        )

        # An undated comment must sort first, not raise on None vs datetime.
        assert [bg.data.split("\n\n", 1)[1] for bg in block_groups] == ["undated", "first", "second"]
        # No created date -> attribution without the "on <date>" clause.
        assert block_groups[0].data.startswith("**Comment by alice:**")


class TestReviewCommentThreading:
    async def test_reply_chain_forms_one_thread(self) -> None:
        """A reply (in_reply_to_id -> root) belongs in the root's thread."""
        c = make_mock_connector()
        helper = CommentsHelper(c)

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([
                _review_comment(rc_id=1, path="src/main.py", body="first"),
                _review_comment(rc_id=2, path="src/main.py", body="reply", in_reply_to=1),
            ]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="src/main.py", status="modified", patch="@@ diff @@"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _remaining = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        file_change_groups = [bg for bg in block_groups if bg.name == "File change: src/main.py"]
        assert len(file_change_groups) == 1
        comments = file_change_groups[0].comments
        assert len(comments) == 1  # one thread...
        assert len(comments[0]) == 2  # ...containing the root and its reply.

    async def test_each_file_group_says_what_changed_as_data_beside_its_markdown(self) -> None:
        """`data` stays the markdown string; the change itself is a typed slot readers need not parse."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="src/main.py", status="modified", patch="@@ -1 +1 @@\n-a\n+b",
                                additions=1, deletions=1),
                SimpleNamespace(filename="src/new.py", status="renamed", previous_filename="src/old.py",
                                patch="@@", additions=0, deletions=0),
                SimpleNamespace(filename="img.png", status="added", patch=None),  # binary: no counts given
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        meta = {bg.file_change_metadata.path: bg.file_change_metadata for bg in block_groups
                if bg.file_change_metadata}
        assert (meta["src/main.py"].status, meta["src/main.py"].additions, meta["src/main.py"].deletions) == (
            "modified", 1, 1)
        assert (meta["src/new.py"].previous_path, meta["src/new.py"].additions) == ("src/old.py", 0)
        assert (meta["img.png"].additions, meta["img.png"].deletions) == (None, None)
        assert all(isinstance(bg.data, str) for bg in block_groups if bg.file_change_metadata)

    async def test_the_pr_is_linked_to_the_code_files_it_changed(self) -> None:
        """MODIFIES is written here, where the file list is read; code files are named by repo id and path."""
        c = make_mock_connector()
        c.data_entities_processor.on_pr_file_changes = AsyncMock(return_value=Linked(1, 0))
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="src/main.py", status="modified", patch="@@", additions=1, deletions=0),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        record.external_record_group_id = "1001-pull-requests"

        await helper.build_pr_comment_and_diff_blocks("acme", "widgets", 1, pull_request, parent_index=0,
                                                      record=record)

        pr, changes, external_id = c.data_entities_processor.on_pr_file_changes.await_args.args
        assert pr is record and [ch.path for ch in changes] == ["src/main.py"]
        assert external_id("src/main.py") == "/1001/blob/src/main.py"

    async def test_a_failed_link_write_does_not_fail_the_pr(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.on_pr_file_changes = AsyncMock(side_effect=RuntimeError("graph down"))
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([SimpleNamespace(filename="a.py", status="added", patch="@@")]),
        })
        record, pull_request = _pr_blocks_fixture()
        record.external_record_group_id = "1001-pull-requests"

        groups, _ = await helper.build_pr_comment_and_diff_blocks("acme", "widgets", 1, pull_request,
                                                                  parent_index=0, record=record)
        assert any(g.file_change_metadata for g in groups)

    async def test_independent_comments_on_same_path_are_separate_threads(self) -> None:
        """Two unrelated comments on one file are two conversations, not one."""
        c = make_mock_connector()
        helper = CommentsHelper(c)

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([
                _review_comment(rc_id=1, path="src/main.py"),
                _review_comment(rc_id=2, path="src/main.py"),
            ]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="src/main.py", status="modified", patch="@@"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _remaining = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        group = next(bg for bg in block_groups if bg.name == "File change: src/main.py")
        assert len(group.comments) == 2
        assert all(len(thread) == 1 for thread in group.comments)

    async def test_review_comment_text_is_part_of_the_file_group_data(self) -> None:
        """`comments` is UI metadata that docling never parses — the inline
        review text must also land in the group's `data` (after the diff, with
        author attribution) or it is unsearchable."""
        c = make_mock_connector()
        helper = CommentsHelper(c)

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([
                _review_comment(rc_id=1, path="src/main.py", body="root text"),
                _review_comment(rc_id=2, path="src/main.py", body="reply text", in_reply_to=1),
            ]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="src/main.py", status="modified", patch="@@ diff @@"),
                SimpleNamespace(filename="untouched.py", status="modified", patch="@@ other @@"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _remaining = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        data = next(bg for bg in block_groups if bg.name == "File change: src/main.py").data
        assert "Review comments on this file:" in data
        assert "**Review comment by alice:**\n\nroot text" in data
        assert "**Reply by alice:**\n\nreply text" in data
        assert data.index("Diff:") < data.index("Review comments on this file:")
        assert data.index("root text") < data.index("reply text")

        # A file with no inline comments gets no empty section.
        other = next(bg for bg in block_groups if bg.name == "File change: untouched.py").data
        assert "Review comments" not in other

    async def test_secrets_in_diffs_and_comments_are_redacted(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        key = "AKIAIOSFODNN7EXAMPLA"

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([_conv_comment(1, f"leaked {key}", _dt(1))]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([
                _review_comment(rc_id=2, path="cfg.py", body=f"use {key}"),
            ]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="cfg.py", status="modified", patch=f"+AWS_KEY = '{key}'"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        dumped = "".join(bg.model_dump_json() for bg in block_groups)
        assert key not in dumped
        assert "«REDACTED:aws-access-key»" in dumped

    async def test_review_comments_carry_author_identity(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([
                _review_comment(rc_id=1, path="src/main.py", login="bob"),
            ]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="src/main.py", status="modified", patch="@@"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _remaining = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        group = next(bg for bg in block_groups if bg.name == "File change: src/main.py")
        comment = group.comments[0][0]
        assert comment.author_name == "bob"
        assert comment.thread_id == "1"

    async def test_comment_without_path_persists_no_orphan_file_records(self) -> None:
        """Attachments must not be built before the path guard — the FileRecords
        they produce get persisted, leaving no block referencing them."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        helper.make_block_comment_of_attachments = AsyncMock(return_value=([], ["orphan"]))

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([
                _review_comment(rc_id=1, path=None, body="![img](x.png)"),
            ]),
            "get_pull_file_changes": ok_response([]),
        })
        record, pull_request = _pr_blocks_fixture()

        _block_groups, remaining = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        helper.make_block_comment_of_attachments.assert_not_awaited()
        assert remaining == []


class TestImageFormatAndUrlGuards:
    def test_webp_and_svg_are_sniffed_from_bytes(self) -> None:
        webp = b"RIFF" + b"xxxx" + b"WEBP" + b"0" * 8
        assert _image_format_from_bytes(webp) == "webp"
        assert _image_format_from_bytes(b"<svg xmlns='x'></svg>") == "svg+xml"
        assert _image_format_from_bytes(b"not-an-image") is None

    def test_unparseable_url_is_rejected(self) -> None:
        class _Boom:
            def __str__(self) -> str:
                raise RuntimeError("cannot stringify")

        assert _is_github_attachment_url(_Boom()) is False  # type: ignore[arg-type]

    def test_file_type_from_url_uses_filename_then_path_then_host(self) -> None:
        assert _file_type_from_url("https://x/a", "crash.log") == "log"
        assert _file_type_from_url("https://github.com/user-attachments/files/9/spec.pdf") == "pdf"
        assert _file_type_from_url("https://github.com/user-attachments/assets/1") == "image"
        assert _file_type_from_url("https://github.com/user-attachments/files/9/noext") == "file"
        assert _file_type_from_url("https://example.com/x") == "unknown"


class TestCleanGithubHtmlAndNonAttachment:
    async def test_html_img_is_extracted(self) -> None:
        helper = CommentsHelper(make_mock_connector())
        cleaned, attachments = await helper.clean_github_content(
            '<img src="https://github.com/user-attachments/assets/9" alt="shot">'
        )
        assert attachments[0]["type"] == "image"
        assert attachments[0]["href"].endswith("/assets/9")
        assert "img" not in cleaned.lower()

    async def test_non_github_markdown_image_is_left_alone(self) -> None:
        helper = CommentsHelper(make_mock_connector())
        text = "![shot](https://example.com/pic.png)"
        cleaned, attachments = await helper.clean_github_content(text)
        assert attachments == []
        assert text in cleaned

    async def test_non_github_html_img_is_left_alone(self) -> None:
        helper = CommentsHelper(make_mock_connector())
        text = '<img src="https://example.com/pic.png" alt="shot">'
        cleaned, attachments = await helper.clean_github_content(text)
        assert attachments == []
        assert "example.com" in cleaned


class TestEmbedEmptyAndSkip:
    async def test_empty_body_returns_empty(self) -> None:
        helper = CommentsHelper(make_mock_connector())
        assert await helper.embed_images_as_base64("") == ""

    async def test_file_attachment_without_slot_is_not_embedded(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        result = await helper.embed_images_as_base64(
            "[crash.log](https://github.com/user-attachments/files/9/crash.log)"
        )
        c.runtime.ds_call.assert_not_awaited()
        assert "crash.log" not in result or "data:image" not in result


class TestEmbedImageException:
    async def test_fetch_exception_degrades_to_alt_text(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(side_effect=RuntimeError("network"))
        helper = CommentsHelper(c)

        result = await helper.embed_images_as_base64(
            "![shot](https://github.com/user-attachments/assets/1)"
        )

        assert "shot" in result
        assert "data:image" not in result


class TestFetchAttachmentContentSizeLimit:
    async def test_value_error_becomes_413(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)

        async def too_big(weburl: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            raise ValueError("over the limit")
            yield b""  # pragma: no cover

        c.data_source.get_attachment_files_content = too_big
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")

        with pytest.raises(HTTPException) as exc:
            [chunk async for chunk in helper.fetch_attachment_content(record)]
        assert exc.value.status_code == 413

    async def test_source_status_error_propagates_unwrapped(self) -> None:
        """The SDK error must reach the router intact: re-wrapping it in a bare
        Exception erased the status and turned every download failure into a 500."""
        import httpx

        c = make_mock_connector()
        helper = CommentsHelper(c)
        request = httpx.Request("GET", "https://github.com/user-attachments/files/1/x.pdf")
        response = httpx.Response(HttpStatusCode.FORBIDDEN.value, request=request)

        async def boom(weburl: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            raise httpx.HTTPStatusError("forbidden", request=request, response=response)
            yield b""  # pragma: no cover

        c.data_source.get_attachment_files_content = boom
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")

        with pytest.raises(httpx.HTTPStatusError) as exc:
            [chunk async for chunk in helper.fetch_attachment_content(record)]
        assert to_stream_error(exc.value).status_code == HttpStatusCode.FORBIDDEN.value


class TestAttachmentRecordBuilding:
    async def test_image_and_missing_href_are_skipped(self) -> None:
        helper = CommentsHelper(make_mock_connector())
        updates = await helper.make_file_records_from_list(
            [
                {"type": "image", "href": "https://github.com/user-attachments/assets/1"},
                {"type": "pdf", "href": None, "filename": "x.pdf"},
            ],
            _parent_ticket(),
        )
        assert updates == []

    async def test_child_records_reuse_existing_and_create_new(self) -> None:
        c = make_mock_connector()
        existing = SimpleNamespace(id="att-1", record_name="spec.pdf", is_deleted=False)
        c.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=[existing, None]
        )
        helper = CommentsHelper(c)
        text = (
            "[spec.pdf](https://github.com/user-attachments/files/9/spec.pdf) "
            "[new.log](https://github.com/user-attachments/files/8/new.log)"
        )

        children, remaining = await helper.make_child_records_of_attachments(text, _parent_ticket())

        assert [child.child_id for child in children] == ["att-1"] or len(children) == 2
        assert any(child.child_name == "spec.pdf" for child in children)
        assert remaining  # newly created attachment

    async def test_block_comment_attachments_reuse_existing(self) -> None:
        c = make_mock_connector()
        existing = SimpleNamespace(id="att-1", record_name="spec.pdf", is_deleted=False)
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        helper = CommentsHelper(c)
        text = "[spec.pdf](https://github.com/user-attachments/files/9/spec.pdf)"

        attachments, remaining = await helper.make_block_comment_of_attachments(text, _parent_ticket())

        assert attachments[0].id == "att-1"
        assert remaining == []


    async def test_an_attachment_in_the_trash_is_written_again_under_its_own_id(self) -> None:
        """Linked again after it was removed (trash on): written again so the processor
        brings it back and indexes it, and the parent's blocks point at that record."""
        c = make_mock_connector()
        trashed = SimpleNamespace(id="att-1", record_name="spec.pdf", is_deleted=True)
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=trashed)
        helper = CommentsHelper(c)
        text = "[spec.pdf](https://github.com/user-attachments/files/9/spec.pdf)"

        children, remaining = await helper.make_child_records_of_attachments(text, _parent_ticket())
        attachments, review_remaining = await helper.make_block_comment_of_attachments(text, _parent_ticket())

        assert [u.record.id for u in remaining] == ["att-1"] and [ch.child_id for ch in children] == ["att-1"]
        assert [u.record.id for u in review_remaining] == ["att-1"] and attachments[0].id == "att-1"


class TestCommentBlockFailures:
    async def test_conversation_fetch_failure_raises(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": failed_response(
                "server error", status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value
            ),
        })
        record, pull_request = _pr_blocks_fixture()

        with pytest.raises(HTTPException) as exc:
            await helper.build_pr_comment_and_diff_blocks(
                "acme", "widgets", 1, pull_request, parent_index=0, record=record,
            )
        assert exc.value.status_code == HttpStatusCode.BAD_GATEWAY.value

    async def test_issue_comment_fetch_failure_raises(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": failed_response(
                "unauthorized", status_code=HttpStatusCode.UNAUTHORIZED.value
            ),
        })
        helper = CommentsHelper(c)
        record, _ = _pr_blocks_fixture()

        # A revoked token must read as "reconnect" (409), never as a deleted item.
        with pytest.raises(HTTPException) as exc:
            await helper.build_issue_comment_blocks("acme", "widgets", 1, 0, record)
        assert exc.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_reviews_failure_fails_the_stream(self) -> None:
        """Review text is part of the PR's indexed content. Building the PR without
        it would index it as complete and, its revision unchanged, never again."""
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([_conv_comment(1, "hello", _dt(1))]),
            "get_pull_reviews": failed_response("503", status_code=503),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([]),
        })
        record, pull_request = _pr_blocks_fixture()

        with pytest.raises(HTTPException) as exc:
            await helper.build_pr_comment_and_diff_blocks(
                "acme", "widgets", 1, pull_request, parent_index=0, record=record,
            )
        assert exc.value.status_code >= 500

    async def test_review_comments_failure_fails_the_stream(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": failed_response("502", status_code=502),
            "get_pull_file_changes": ok_response([]),
        })
        record, pull_request = _pr_blocks_fixture()

        with pytest.raises(HTTPException):
            await helper.build_pr_comment_and_diff_blocks(
                "acme", "widgets", 1, pull_request, parent_index=0, record=record,
            )

    async def test_file_changes_failure_raises(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": failed_response(
                "not found", status_code=HttpStatusCode.NOT_FOUND.value
            ),
        })
        record, pull_request = _pr_blocks_fixture()

        with pytest.raises(HTTPException) as exc:
            await helper.build_pr_comment_and_diff_blocks(
                "acme", "widgets", 1, pull_request, parent_index=0, record=record,
            )
        assert exc.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_file_without_name_is_skipped(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename=None, status="modified", patch="@@"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )
        assert not any(bg.name and bg.name.startswith("File change") for bg in block_groups)

    async def test_file_without_diff_is_named_and_not_fetched(self) -> None:
        # GitHub leaves ``patch`` out when a diff is too large to show. The
        # group says so; get_file_contents is not mocked, so a fetch fails the test.
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="a.py", status="modified", patch=None, size=10,
                                additions=900, deletions=0),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        pull_request.head = SimpleNamespace(sha="abc")

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )
        group = next(bg for bg in block_groups if bg.name == "File change: a.py")
        assert group.data == "[modified file]\n\nDiff too large to show."

    async def test_file_with_diff_is_not_fetched_or_inlined(self) -> None:
        # The diff and review comments describe the change; the whole file at
        # the PR head is not indexed again inside every PR that touches it.
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="a.py", status="modified", patch="@@ -1 +1 @@\n-a\n+b"),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        pull_request.head = SimpleNamespace(sha="abc")

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )

        group = next(bg for bg in block_groups if bg.name == "File change: a.py")
        assert group.data == "[modified file]\n\nDiff:\n```diff\n@@ -1 +1 @@\n-a\n+b\n```"
        assert group.sub_type == GroupSubType.PR_FILE_CHANGE

    async def test_removed_file_without_diff_is_not_fetched(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="gone.bin", status="removed", patch=None),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        pull_request.head = SimpleNamespace(sha="abc")

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )
        group = next(bg for bg in block_groups if bg.name == "File change: gone.bin")
        assert "Full File Content" not in group.data

    async def test_pure_rename_is_not_fetched_or_inlined(self) -> None:
        # A rename with no line changes has no diff because nothing changed;
        # its whole text would be the same file indexed once more.
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(
                    filename="src/new_name.py", previous_filename="src/old_name.py",
                    status="renamed", patch=None, additions=0, deletions=0,
                ),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        pull_request.head = SimpleNamespace(sha="abc")

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )
        group = next(bg for bg in block_groups if bg.name == "File change: src/new_name.py")
        # GitHub counts a binary's lines as 0/0 even when it changed, so the
        # record names the old path and claims nothing about the content.
        assert group.data == "[renamed file]\n\nRenamed from src/old_name.py."

    async def test_pure_copy_names_its_source_and_is_not_fetched(self) -> None:
        group = await _single_file_group(SimpleNamespace(
            filename="src/copy.py", previous_filename="src/original.py",
            status="copied", patch=None, additions=0, deletions=0,
        ))
        assert group.data == "[copied file]\n\nCopied from src/original.py."
        assert "no textual diff available" not in group.data

    async def test_renamed_file_with_diff_records_its_old_path(self) -> None:
        # A search for the old path should still find the PR that moved it.
        group = await _single_file_group(SimpleNamespace(
            filename="src/new.py", previous_filename="src/old.py",
            status="renamed", patch="@@ -1 +1 @@\n-a\n+b", additions=1, deletions=1,
        ))
        assert group.data == "[renamed file]\n\nRenamed from src/old.py.\n\nDiff:\n```diff\n@@ -1 +1 @@\n-a\n+b\n```"

    async def test_mode_change_without_diff_says_so(self) -> None:
        group = await _single_file_group(SimpleNamespace(
            filename="bin/run.sh", status="changed", patch=None, additions=0, deletions=0,
        ))
        assert group.data == "[changed file]\n\nFile mode or type changed."

    async def test_mode_only_change_is_not_called_too_large(self) -> None:
        # GitHub lists a file made executable as modified, 0/0, with no patch;
        # an edited binary looks the same, so the label names both.
        group = await _single_file_group(SimpleNamespace(
            filename="mvnw", status="modified", patch=None, additions=0, deletions=0,
            sha="1b9a3b1b4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e",
        ))
        assert group.data == "[modified file]\n\nBinary content or file mode changed."

    async def test_empty_added_file_says_empty(self) -> None:
        group = await _single_file_group(SimpleNamespace(
            filename=".gitkeep", status="added", patch=None, additions=0, deletions=0,
            sha="e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
        ))
        assert group.data == "[added file]\n\nEmpty file."

    async def test_added_binary_file_says_binary(self) -> None:
        group = await _single_file_group(SimpleNamespace(
            filename="logo.png", status="added", patch=None, additions=0, deletions=0,
            sha="5f4dcc3b5aa765d61d8327deb882cf99a1b2c3d4",
        ))
        assert group.data == "[added file]\n\nBinary file."

    async def test_removed_file_without_lines_is_binary_or_empty(self) -> None:
        group = await _single_file_group(SimpleNamespace(
            filename="old.bin", status="removed", patch=None, additions=0, deletions=0,
        ))
        assert group.data == "[removed file]\n\nBinary or empty file."

    async def test_file_with_one_count_missing_keeps_the_generic_label(self) -> None:
        # A missing count is unknown, so the listing is not trusted for a label.
        group = await _single_file_group(SimpleNamespace(
            filename="gen/big.py", status="modified", patch=None, additions=900,
        ))
        assert group.data == "[modified file]\n\n(no textual diff available — binary or too large)"

    async def test_file_with_lines_but_no_diff_is_too_large(self) -> None:
        group = await _single_file_group(SimpleNamespace(
            filename="dist/app.min.js", status="added", patch=None, additions=1823, deletions=0,
        ))
        assert group.data == "[added file]\n\nDiff too large to show."

    async def test_renamed_file_with_changes_but_no_diff_is_not_fetched(self) -> None:
        # Renamed and edited, with a diff too large for GitHub to show.
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(
                    filename="gen/new.py", previous_filename="gen/old.py",
                    status="renamed", patch=None, additions=4000, deletions=3000,
                ),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        pull_request.head = SimpleNamespace(sha="abc")

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )
        group = next(bg for bg in block_groups if bg.name == "File change: gen/new.py")
        assert group.data == (
            "[renamed file]\n\nRenamed from gen/old.py.\n\n"
            "Diff too large to show."
        )

    async def test_binary_file_without_diff_is_not_fetched(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_comments": ok_response([]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([
                SimpleNamespace(filename="logo.png", status="added", patch=None),
            ]),
        })
        record, pull_request = _pr_blocks_fixture()
        pull_request.head = SimpleNamespace(sha="abc")

        block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
            "acme", "widgets", 1, pull_request, parent_index=0, record=record,
        )
        group = next(bg for bg in block_groups if bg.name == "File change: logo.png")
        assert "Full File Content" not in group.data
        assert "no textual diff available" in group.data

    async def test_commit_fetch_failure_fails_the_stream(self) -> None:
        c = make_mock_connector()
        helper = CommentsHelper(c)
        c.runtime.ds_call.side_effect = _dispatch(c, {"get_pull_commits": failed_response("500", status_code=500)})

        with pytest.raises(HTTPException):
            await helper.build_pr_commit_blocks("acme", "widgets", 1, index=1, parent_index=0)


async def _single_file_group(file: SimpleNamespace) -> object:
    """The file-change group for a PR with one changed file; any contents
    request fails the test, since ``get_file_contents`` is not mocked."""
    c = make_mock_connector()
    helper = CommentsHelper(c)
    c.runtime.ds_call.side_effect = _dispatch(c, {
        "list_issue_comments": ok_response([]),
        "get_pull_reviews": ok_response([]),
        "get_pull_review_comments": ok_response([]),
        "get_pull_file_changes": ok_response([file]),
    })
    record, pull_request = _pr_blocks_fixture()
    pull_request.head = SimpleNamespace(sha="abc")
    block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
        "acme", "widgets", 1, pull_request, parent_index=0, record=record,
    )
    return next(bg for bg in block_groups if bg.name == f"File change: {file.filename}")


def _dispatch(c: object, mapping: dict[str, object]) -> object:
    by_identity = {getattr(c.data_source, name): response for name, response in mapping.items()}

    def _fn(method: object, *args: object, **kwargs: object) -> object:
        if method in by_identity:
            return by_identity[method]
        raise AssertionError(f"unmocked ds_call for {method!r}")

    return _fn


async def _pr_file_groups(
    files: list[SimpleNamespace], *, review_comments: list[SimpleNamespace] | None = None,
) -> dict[str, object]:
    """The file-change groups of a PR with *files*, by file name."""
    c = make_mock_connector()
    helper = CommentsHelper(c)
    c.runtime.ds_call.side_effect = _dispatch(c, {
        "list_issue_comments": ok_response([]),
        "get_pull_reviews": ok_response([]),
        "get_pull_review_comments": ok_response(review_comments or []),
        "get_pull_file_changes": ok_response(files),
    })
    record, pull_request = _pr_blocks_fixture()
    pull_request.head = SimpleNamespace(sha="abc")
    block_groups, _ = await helper.build_pr_comment_and_diff_blocks(
        "acme", "widgets", 1, pull_request, parent_index=0, record=record,
    )
    return {
        bg.name.removeprefix("File change: "): bg
        for bg in block_groups if bg.name and bg.name.startswith("File change: ")
    }


def _changed(name: str, patch: str | None, status: str = "modified") -> SimpleNamespace:
    lines = patch.count("\n") + 1 if patch else 0
    return SimpleNamespace(filename=name, status=status, patch=patch, additions=lines, deletions=lines)


class TestPullRequestDiffLimit:
    """A PR's diff text is capped, so one whose diff deletes or re-adds the whole
    repository is indexed without its bulk instead of failing in storage."""

    async def test_a_file_past_the_limit_is_named_without_its_text(self, monkeypatch) -> None:
        monkeypatch.setattr(comments_module, "PR_DIFF_TEXT_MAX_BYTES", 100)
        groups = await _pr_file_groups(
            [_changed("a.py", "a" * 60), _changed("b.py", "b" * 60), _changed("c.py", "c" * 30)],
            review_comments=[_review_comment(rc_id=1, path="b.py", body="why this change?")],
        )

        assert set(groups) == {"a.py", "b.py", "c.py"}
        assert groups["a.py"].data == "[modified file]\n\nDiff:\n```diff\n" + "a" * 60 + "\n```"
        # b.py doesn't fit in what a.py left; c.py, smaller, still does.
        assert "b" * 60 not in groups["b.py"].data
        assert "Diff: omitted (1 lines added, 1 removed; this pull request's changes exceed" in groups["b.py"].data
        assert "https://github.com/acme/widgets/pull/1/files" in groups["b.py"].data
        assert "why this change?" in groups["b.py"].data
        assert groups["c.py"].data == "[modified file]\n\nDiff:\n```diff\n" + "c" * 30 + "\n```"

    async def test_a_whole_repository_diff_stays_within_the_limit(self) -> None:
        # The shape of apache/airflow#68316: a commit that deleted the
        # repository, which GitHub lists as 3,000 removed files.
        patch = "@@ -1,200 +0,0 @@\n" + "-    total = total + compute(item)\n" * 200
        files = [_changed(f"src/f{i}.py", patch, status="removed") for i in range(3000)]
        groups = await _pr_file_groups(files)

        assert len(groups) == 3000
        with_text = sum(patch in g.data for g in groups.values())
        assert with_text == PR_DIFF_TEXT_MAX_BYTES // len(patch.encode())
        assert sum("Diff: omitted" in g.data for g in groups.values()) == 3000 - with_text


class TestAttachmentIndexingFilter:
    """Attachments follow their parent's indexing filter at the single
    construction point (_attachment_file_update) — the stream-time comment
    path used to skip the filter, so with manual indexing on, indexing an
    issue silently auto-queued every PDF in its comments."""

    _ATTACH = {
        "type": "pdf",
        "href": "https://github.com/user-attachments/files/1/doc.pdf",
        "filename": "doc.pdf",
    }

    @staticmethod
    def _parent(record_type: str) -> FileRecord:
        return FileRecord(
            id="rec-1", org_id="org-1", record_name="parent", record_type=record_type,
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="ext-1", external_record_group_id="1-work-items", is_file=False,
        )

    def test_ticket_attachment_respects_issues_filter(self) -> None:
        c = make_mock_connector()
        c.issues._issues_indexing_enabled = MagicMock(return_value=False)
        helper = CommentsHelper(c)

        ru = helper._attachment_file_update(self._ATTACH, self._parent("TICKET"), None, None)

        assert ru.record.indexing_status == "AUTO_INDEX_OFF"

    def test_pr_attachment_respects_prs_filter(self) -> None:
        c = make_mock_connector()
        c.pull_requests._prs_indexing_enabled = MagicMock(return_value=False)
        helper = CommentsHelper(c)

        ru = helper._attachment_file_update(self._ATTACH, self._parent("PULL_REQUEST"), None, None)

        assert ru.record.indexing_status == "AUTO_INDEX_OFF"

    def test_attachment_indexes_normally_when_filter_enabled(self) -> None:
        c = make_mock_connector()
        c.issues._issues_indexing_enabled = MagicMock(return_value=True)
        helper = CommentsHelper(c)

        ru = helper._attachment_file_update(self._ATTACH, self._parent("TICKET"), None, None)

        assert ru.record.indexing_status != "AUTO_INDEX_OFF"


class TestAttachmentMetByTwoWritersAtOnce:
    """The issue or pull request sync and the stream of the same issue (indexing reads
    it while the sync goes on) can each look for an attachment before either has stored
    it. Each then created its own record, so the graph held two records for one upload.
    The next full sync rewrote the one its lookup found and unlinked the other, which
    lost its parent issue and the access it inherits."""

    BODY = f"[spec.pdf]({_PDF_ATTACHMENT['href']})"

    async def test_the_sync_and_the_stream_store_one_record(self) -> None:
        c = make_mock_connector()
        stored_parent = _parent_ticket()
        # The sync builds the issue afresh; the processor swaps in the stored id later.
        synced_parent = stored_parent.model_copy(update={"id": "freshly-built"})
        # Both writers look before either has stored the attachment.
        c.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_record_id: (
                stored_parent if external_record_id == stored_parent.external_record_id else None))
        helper = CommentsHelper(c)

        synced = await helper.make_file_records_from_list([_PDF_ATTACHMENT], synced_parent)
        children, streamed = await helper.make_child_records_of_attachments(self.BODY, stored_parent)
        stored = {update.record.id: update.record for update in [*synced, *streamed]}

        assert [r.external_record_id for r in stored.values()] == [
            f"{_PDF_ATTACHMENT['href']}#{stored_parent.external_record_id}"
        ], f"one attachment stored as {len(stored)} records: {sorted(stored)}"
        assert [child.child_id for child in children] == list(stored)

    async def test_a_new_attachment_gets_the_same_id_from_every_writer(self) -> None:
        async def ids(helper: CommentsHelper) -> list[str]:
            listed = await helper.make_file_records_from_list([_PDF_ATTACHMENT], _parent_ticket())
            _, from_body = await helper.make_child_records_of_attachments(self.BODY, _parent_ticket())
            _, from_review = await helper.make_block_comment_of_attachments(self.BODY, _parent_ticket())
            return [u.record.id for u in [*listed, *from_body, *from_review]]

        first = await ids(CommentsHelper(make_mock_connector()))
        second = await ids(CommentsHelper(make_mock_connector()))
        assert first == second
        assert len(set(first)) == 1

    async def test_a_stored_attachment_keeps_its_id(self) -> None:
        c = make_mock_connector()
        stored = SimpleNamespace(id="stored-node", source_created_at=1, is_deleted=False)
        c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=[None, stored])
        helper = CommentsHelper(c)

        (update,) = await helper.make_file_records_from_list([_PDF_ATTACHMENT], _parent_ticket())

        assert update.record.id == "stored-node"


def _repo_lookup_then(c: MagicMock, repo: object, other: object = None) -> None:
    """ds_call answers the repository lookup with ``repo`` and anything else with ``other``."""
    def _call(method: object, *args: object, **kwargs: object) -> object:
        if method is c.data_source.get_repo_by_id:
            return repo
        return other
    c.runtime.ds_call.side_effect = _call


class TestTokenOnlyForNonPublicRepos:
    """A public repository's own uploads need no token, so the token would only fetch
    someone else's upload and show it to that repository's readers."""

    _RECORD = SimpleNamespace(external_record_group_id="42-work-items")

    @pytest.mark.parametrize(("repo", "expected"), [
        (SimpleNamespace(visibility="public"), False),
        (SimpleNamespace(visibility="private"), True),
        (SimpleNamespace(visibility="internal"), True),
        (SimpleNamespace(private=False), False),
        (SimpleNamespace(private=True), True),
    ])
    async def test_token_follows_the_citing_repository(self, repo: object, expected: bool) -> None:
        c = make_mock_connector()
        _repo_lookup_then(c, ok_response(repo))
        assert await CommentsHelper(c)._with_token(self._RECORD) is expected

    async def test_a_failed_repository_lookup_raises_its_source_error(self) -> None:
        """Without the token a private upload answers 404 and would read as deleted;
        with it the upload could reach the wrong people. Neither is safe to guess."""
        c = make_mock_connector()
        _repo_lookup_then(c, failed_response("rate limited", status_code=429))
        with pytest.raises(HTTPException) as exc:
            await CommentsHelper(c)._with_token(self._RECORD)
        assert exc.value.status_code == 429

    async def test_no_token_without_a_repository_id(self) -> None:
        c = make_mock_connector()
        assert await CommentsHelper(c)._with_token(None) is False
        c.runtime.ds_call.assert_not_called()

    async def test_an_attachment_is_not_reported_gone_when_the_lookup_fails(self) -> None:
        c = make_mock_connector()
        _repo_lookup_then(c, failed_response("unavailable", status_code=503))
        record = SimpleNamespace(
            id="f1", external_record_group_id="42-work-items",
            external_record_id="https://github.com/user-attachments/files/1/a.pdf",
        )
        with pytest.raises(HTTPException) as exc:
            async for _ in CommentsHelper(c).fetch_attachment_content(record):
                pass
        assert exc.value.status_code != HttpStatusCode.NOT_FOUND.value
        c.data_source.get_attachment_files_content.assert_not_called()

    async def test_an_image_in_a_public_issue_is_fetched_without_the_token(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response(b"\x89PNG\r\n\x1a\n0"))
        text = await CommentsHelper(c).embed_images_as_base64(
            "![s](https://github.com/user-attachments/assets/1)", self._RECORD,
        )
        image_call = c.runtime.ds_call.call_args_list[-1]
        assert image_call.args[0] is c.data_source.get_img_bytes
        assert image_call.kwargs["with_token"] is False
        assert "base64" in text

    @pytest.mark.parametrize(("scope", "with_token"), [("team", False), ("personal", True)])
    async def test_an_image_of_a_private_repository_is_read_only_where_its_creator_reads_alone(
        self, scope: str, with_token: bool,
    ) -> None:
        c = make_mock_connector()
        c.scope = scope
        c.runtime.get_repo_by_id = AsyncMock(return_value=ok_response(SimpleNamespace(visibility="private")))
        c.runtime.ds_call = AsyncMock(return_value=failed_response("HTTP 404", status_code=404))
        text = await CommentsHelper(c).embed_images_as_base64(
            "![the login page](https://github.com/user-attachments/assets/1)", self._RECORD,
        )
        assert c.runtime.ds_call.call_args.kwargs["with_token"] is with_token
        assert text.strip() == "the login page"

    @pytest.mark.parametrize(("scope", "repository_id"), [("team", 42), ("personal", None)])
    async def test_a_file_must_be_the_repository_s_own_unless_its_creator_reads_alone(
        self, scope: str, repository_id: int | None,
    ) -> None:
        c = make_mock_connector()
        c.scope = scope
        c.runtime.get_repo_by_id = AsyncMock(return_value=ok_response(SimpleNamespace(visibility="private")))
        asked: list[int | None] = []

        async def fake_stream(weburl: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            asked.append(repository_id)
            yield b"x"

        c.data_source.get_attachment_files_content = fake_stream
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")
        record.external_record_group_id = "42-pull-requests"
        assert [chunk async for chunk in CommentsHelper(c).fetch_attachment_content(record)] == [b"x"]
        assert asked == [repository_id]

    async def test_a_file_of_another_repository_is_refused_as_github_refuses_it(self) -> None:
        c = make_mock_connector()
        c.runtime.get_repo_by_id = AsyncMock(return_value=ok_response(SimpleNamespace(visibility="private")))

        async def foreign(weburl: str, **_: object):  # noqa: ANN202
            raise UploadNotOfRepositoryError("another repository's")
            yield b""  # pragma: no cover - marks this an async generator

        c.data_source.get_attachment_files_content = foreign
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")
        record.external_record_group_id = "42-work-items"
        with pytest.raises(HTTPException) as refused:
            [chunk async for chunk in CommentsHelper(c).fetch_attachment_content(record)]
        assert refused.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert refused.value.headers == {SOURCE_REFUSAL_HEADER: "1"}, "indexing would report a fault, not a refusal"

    async def test_a_file_in_a_private_issue_is_fetched_with_the_token(self) -> None:
        c = make_mock_connector()
        _repo_lookup_then(c, ok_response(SimpleNamespace(visibility="private")))
        seen: list[bool] = []

        async def fake_stream(weburl: str, max_bytes: int | None = None, with_token: bool = False, repository_id: int | None = None):  # noqa: ANN202
            seen.append(with_token)
            yield b"x"

        c.data_source.get_attachment_files_content = fake_stream
        record = _attachment_record("https://github.com/user-attachments/files/1/x.pdf")
        record.external_record_group_id = "42-work-items"
        assert [chunk async for chunk in CommentsHelper(c).fetch_attachment_content(record)] == [b"x"]
        assert seen == [True]

    async def test_a_stored_url_that_leaves_user_attachments_is_not_fetched(self) -> None:
        c = make_mock_connector()
        c.data_source.get_attachment_files_content = MagicMock()
        record = _attachment_record("https://github.com/user-attachments/files/../../victim/private/raw/main/x")
        with pytest.raises(HTTPException):
            [chunk async for chunk in CommentsHelper(c).fetch_attachment_content(record)]
        c.data_source.get_attachment_files_content.assert_not_called()
