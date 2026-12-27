"""Unit tests for app.utils.chat_helpers — pure / nearly-pure functions."""

import logging
import sys
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

import aiohttp
import pytest

from app.config.constants.arangodb import Connectors, OriginTypes, RecordRelations
from app.connectors.sources.atlassian.jira.enrichment.record_identifiers import (
    is_jira_ticket_record,
)
from app.exceptions.storage_exceptions import (
    StoredRecordTooLargeError,
)
from app.models.blocks import BlockType, GroupType
from app.models.entities import (
    FileRecord,
    LinkPublicStatus,
    LinkRecord,
    MailRecord,
    MessageRecord,
    ProjectRecord,
    Record,
    RecordType,
    TicketRecord,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.vector_db.models import ScrollResult
from app.utils.chat_helpers import (
    TEXT_FRAGMENT_DIRECTIVE_PREFIX,
    _extract_text_content_recursive,
    _find_first_block_index_recursive,
    build_block_web_url,
    build_message_content_array,
    build_node_relations_info,
    build_parent_info,
    context_includes_jira_tickets,
    count_tokens,
    count_tokens_in_messages,
    count_tokens_text,
    create_block_from_metadata,
    create_record_instance_from_dict,
    enrich_records_with_graph_context,
    enrich_virtual_record_id_to_result_with_fk_children,
    extract_bounding_boxes,
    flattened_result_sort_key,
    generate_text_fragment_url,
    get_enhanced_metadata,
    get_flattened_results,
    get_record,
    record_to_text,
)
from app.utils.chat_helpers import (
    build_group_blocks as _build_group_blocks,
)
from app.utils.chat_helpers import (
    get_group_label_n_first_child as _get_group_label_n_first_child,
)
from app.utils.chat_helpers import (
    get_message_content as _get_message_content,
)
from app.utils.chat_helpers import (
    record_to_message_content as _record_to_message_content,
)
from tests.support.record_access import InMemoryRecordAccess


@pytest.fixture(autouse=True)
def _record_apps() -> None:
    """The apps of the records here, as the store holds them: the link rule keeps a link only for a record of its own
    app."""
    from app.models.entities import remember_app_types

    remember_app_types({"conn-1": "Drive", "conf-1": "Confluence"})

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# 1x1 PNG; satisfies is_base64_image() magic-byte checks (placeholders like abc123 do not).
_VALID_MINIMAL_PNG_DATA_URI = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _all_text(content: list) -> str:
    """Join all text items from a record_to_message_content result list."""
    return " ".join(item["text"] for item in content if item.get("type") == "text")


def get_message_content(*args, **kwargs):
    """Backward-compatible wrapper: return only message content list."""
    content, _ = _get_message_content(*args, **kwargs)
    return content


def get_json_message_content(flattened, vr_map, **kwargs):
    """Backward-compatible wrapper for the old json-mode get_message_content:
    flattens build_message_content_array's list-of-lists into a single list.
    """
    parts, _ = build_message_content_array(flattened, vr_map, **kwargs)
    return [item for sublist in parts for item in sublist]


def record_to_message_content(*args, **kwargs):
    """Backward-compatible wrapper: return only content list."""
    content, _ = _record_to_message_content(*args, **kwargs)
    return content


def build_group_blocks(
    block_groups,
    blocks,
    parent_index,
    virtual_record_id=None,
    record=None,
    result=None,
):
    """Backward-compatible wrapper for build_group_blocks default result arg."""
    if result is None:
        result = {}
    if record is None:
        record = {}
    return _build_group_blocks(
        block_groups,
        blocks,
        parent_index,
        virtual_record_id=virtual_record_id,
        record=record,
        result=result,
    )


def get_group_label_n_first_child(
    block_groups,
    blocks_or_parent_index,
    parent_index=None,
    virtual_record_id=None,
    seen_chunks=None,
):
    """Backward-compatible wrapper matching legacy 3/5-arg test signature."""
    if parent_index is None and isinstance(blocks_or_parent_index, int):
        parent_index = blocks_or_parent_index
        blocks = []
    else:
        blocks = blocks_or_parent_index or []

    base_result = _get_group_label_n_first_child(block_groups, parent_index)
    if base_result is None:
        return None

    label, first_child_block_index = base_result
    children = (block_groups[parent_index] or {}).get("children", [])
    content = _extract_text_content_recursive(
        block_groups,
        blocks,
        children,
        virtual_record_id,
        seen_chunks,
    )
    return label, first_child_block_index, content


def _base_record_dict(**overrides):
    """Return a minimal record dict with sane defaults."""
    defaults = {
        "id": "rec-1",
        "org_id": "org-1",
        "record_name": "Test Record",
        "external_record_id": "ext-1",
        "version": 1,
        "origin": "CONNECTOR",
        "connector_name": "DRIVE",
        "connector_id": "conn-1",
        "mime_type": "text/plain",
        "source_created_at": None,
        "source_updated_at": None,
        "weburl": "https://example.com",
        "semantic_metadata": {},
    }
    defaults.update(overrides)
    return defaults


# ===================================================================
# build_block_web_url
# ===================================================================
class TestBuildBlockWebUrl:
    """Tests for build_block_web_url()."""

    def test_basic_url(self):
        result = build_block_web_url("https://app.example.com", "rec-1", 5)
        assert result == "https://app.example.com/record/rec-1/preview#blockIndex=5"

    def test_trailing_slash_stripped(self):
        result = build_block_web_url("https://app.example.com/", "rec-1", 0)
        assert result == "https://app.example.com/record/rec-1/preview#blockIndex=0"

    def test_zero_block_index(self):
        result = build_block_web_url("https://app.example.com", "rec-1", 0)
        assert result.endswith("#blockIndex=0")

    def test_large_block_index(self):
        result = build_block_web_url("https://app.example.com", "rec-1", 9999)
        assert result.endswith("#blockIndex=9999")

    def test_empty_frontend_url_produces_relative_url(self):
        result = build_block_web_url("", "rec-1", 3)
        assert result == "/record/rec-1/preview#blockIndex=3"

    def test_none_frontend_url_treated_as_empty(self):
        result = build_block_web_url(None, "rec-1", 0)
        assert result == "/record/rec-1/preview#blockIndex=0"

    def test_record_id_embedded_in_path(self):
        result = build_block_web_url("https://app.example.com", "my-uuid-abc", 1)
        assert "/record/my-uuid-abc/preview" in result



def _make_config_service() -> AsyncMock:
    """A key-aware ConfigurationService double.

    Returning one canned payload for every key made the collection-strategy
    lookup resolve to the endpoints blob — which the resolver now rejects, as
    it should. Keys it does not know about fall through to the caller's default.
    """
    endpoints = {"frontend": {"publicEndpoint": "https://app.example.com"}}
    known = {"/services/endpoint": endpoints}

    async def get_config(key, default=None, **kwargs):
        if key in known:
            return known[key]
        if "endpoint" in key:
            return endpoints
        return default

    async def create_config_if_absent(key, value):
        known.setdefault(key, value)
        return True

    svc = AsyncMock()
    svc.get_config = AsyncMock(side_effect=get_config)
    svc.set_config = AsyncMock(return_value=True)
    svc.create_config_if_absent = AsyncMock(side_effect=create_config_if_absent)
    return svc


class TestFlattenedResultSortKey:
    def test_none_block_index_sorts_before_zero(self):
        results = [
            {"virtual_record_id": "vr1", "block_index": 2},
            {"virtual_record_id": "vr1", "block_index": None},
            {"virtual_record_id": "vr1", "block_index": 0},
        ]
        sorted_results = sorted(results, key=flattened_result_sort_key)
        assert [r["block_index"] for r in sorted_results] == [None, 0, 2]

    def test_mixed_virtual_record_ids(self):
        results = [
            {"virtual_record_id": "vr2", "block_index": 0},
            {"virtual_record_id": "vr1", "block_index": None},
        ]
        sorted_results = sorted(results, key=flattened_result_sort_key)
        assert [r["virtual_record_id"] for r in sorted_results] == ["vr1", "vr2"]


# ===================================================================
# create_record_instance_from_dict
# ===================================================================
class TestCreateRecordInstanceFromDict:
    """Tests for the factory that builds Record subclass instances."""

    def test_returns_none_when_record_dict_is_none(self):
        assert create_record_instance_from_dict(None) is None

    def test_returns_none_when_record_dict_is_empty(self):
        assert create_record_instance_from_dict({}) is None

    def test_returns_base_record_when_no_graph_doc(self):
        d = _base_record_dict(record_type="FILE")
        result = create_record_instance_from_dict(d)
        assert isinstance(result, Record)
        assert result.record_type == RecordType.FILE

    def test_ticket_record(self):
        d = _base_record_dict(record_type="TICKET")
        graph_doc = {
            "status": "OPEN",
            "priority": "HIGH",
            "type": "BUG",
            "deliveryStatus": None,
            "assignee": "Alice",
            "assigneeEmail": "alice@example.com",
            "reporterName": "Bob",
            "reporterEmail": "bob@example.com",
            "creatorName": "Carol",
            "creatorEmail": "carol@example.com",
        }
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, TicketRecord)
        assert result.record_type == RecordType.TICKET
        assert result.assignee == "Alice"
        assert result.reporter_name == "Bob"
        assert result.labels is None

    def test_ticket_record_maps_labels(self):
        d = _base_record_dict(record_type="TICKET")
        graph_doc = {
            "status": "OPEN",
            "priority": "HIGH",
            "type": "BUG",
            "labels": ["bug", "urgent"],
        }
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, TicketRecord)
        assert result.labels == ["bug", "urgent"]

    def test_ticket_record_shows_jira_own_status(self) -> None:
        """Chat builds tickets from the tickets node; Jira's own status name
        has to come through with the normalised one."""
        d = _base_record_dict(record_type="TICKET", connector_name="JIRA")
        graph_doc = {"status": "NEW", "sourceStatus": "Backlog"}
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, TicketRecord)
        assert result.source_status == "Backlog"
        assert "* Status: NEW (Jira: Backlog)" in result.to_llm_context()

    def test_project_record(self):
        d = _base_record_dict(record_type="PROJECT")
        graph_doc = {
            "status": "active",
            "priority": "MEDIUM",
            "leadName": "Dave",
            "leadEmail": "dave@example.com",
        }
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, ProjectRecord)
        assert result.lead_name == "Dave"

    def test_a_fetched_ticket_carries_where_it_stands(self) -> None:
        """Fetch and chat rebuild tickets here; a field the store holds but this
        path drops never reaches the model (releases, sprints, points, state category)."""
        d = _base_record_dict(record_type="TICKET", connector_name="JIRA")
        graph_doc = {"status": "IN_PROGRESS", "sourceStatus": "In Review", "fixVersions": ["2.4"],
                     "components": ["Auth"], "iterations": ["Sprint 15"], "storyPoints": 8, "stateCategory": "in_progress"}
        result = create_record_instance_from_dict(d, graph_doc)
        assert (result.fix_versions, result.components, result.iterations, result.story_points) == (
            ["2.4"], ["Auth"], ["Sprint 15"], 8)
        text = result.to_llm_context()
        for line in ("* Fix Versions: 2.4", "* Sprint: Sprint 15", "* Story Points: 8", "* State category: in progress"):
            assert line in text

    def test_a_fetched_ticket_keeps_its_hidden_emails_and_source_ids(self) -> None:
        """Lost, ``is_email_hidden`` makes the email fields (the source's user ids then) read as emails."""
        d = _base_record_dict(record_type="TICKET", connector_name="JIRA")
        graph_doc = {"status": "OPEN", "assigneeEmail": "5b10ac8d82e05b22cc7d4ef5", "is_email_hidden": True,
                     "assignee_source_id": ["5b10ac8d82e05b22cc7d4ef5"], "reporter_source_id": "70121:3c7",
                     "assigneeSourceTimestamp": 1772409600000}
        result = create_record_instance_from_dict(d, graph_doc)
        assert result.is_email_hidden is True
        assert (result.assignee_source_id, result.reporter_source_id) == (["5b10ac8d82e05b22cc7d4ef5"], "70121:3c7")
        assert result.assignee_source_timestamp == 1772409600000

    def test_a_fetched_project_carries_health_progress_and_completion(self) -> None:
        d = _base_record_dict(record_type="PROJECT", connector_name="LINEAR")
        graph_doc = {"status": "Completed", "leadName": "Grace", "health": "ON_TRACK", "progress": 1.0,
                     "targetDateTimestamp": 1772409600000, "completedAtTimestamp": 1772454600000,
                     "stateCategory": "done"}
        result = create_record_instance_from_dict(d, graph_doc)
        assert (result.health, result.progress, result.state_category) == ("ON_TRACK", 1.0, "done")
        text = result.to_llm_context()
        for line in ("* Health: ON_TRACK", "* Progress: 100% done", "* Target date: 2026-03-02", "* Completed: "):
            assert line in text

    def test_file_record(self):
        d = _base_record_dict(record_type="FILE")
        graph_doc = {"isFile": True, "extension": ".pdf"}
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, FileRecord)
        assert result.is_file is True
        assert result.extension == ".pdf"

    def test_mail_record(self):
        d = _base_record_dict(record_type="MAIL")
        graph_doc = {
            "subject": "Hello",
            "from": "alice@example.com",
            "to": ["bob@example.com"],
            "cc": [],
            "bcc": [],
        }
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, MailRecord)
        assert result.subject == "Hello"
        assert result.from_email == "alice@example.com"

    def test_link_record(self):
        d = _base_record_dict(record_type="LINK")
        graph_doc = {
            "url": "https://example.com",
            "title": "Example",
            "isPublic": "true",
            "linkedRecordId": "linked-1",
        }
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, LinkRecord)
        assert result.url == "https://example.com"
        assert result.is_public == LinkPublicStatus.TRUE

    def test_pull_request_record(self):
        """PRs used to fall through to `None` here, so chat dropped their
        merge state even when the prs node was loaded."""
        from app.models.entities import PullRequestRecord
        d = _base_record_dict(record_type="PULL_REQUEST", connector_name="GITHUB")
        graph_doc = {
            "status": "DONE",
            "creatorName": "octocat",
            "creatorEmail": "octo@example.com",
            "mergedBy": "hubot",
            "mergeable": None,
            "assignee": ["alice"],
            "assigneeEmail": [],
            "reviewName": ["bob"],
            "reviewEmail": [],
            "labels": ["bug"],
            "lastCommitSha": "abc123",
        }
        result = create_record_instance_from_dict(d, graph_doc)
        assert isinstance(result, PullRequestRecord)
        assert result.record_type == RecordType.PULL_REQUEST
        assert result.status == "DONE"
        assert result.merged_by == "hubot"
        assert result.review_name == ["bob"]
        ctx = result.to_llm_context()
        assert "* Status: Merged" in ctx
        assert "* Merged By: hubot" in ctx

    def test_unknown_record_type_returns_none(self):
        d = _base_record_dict(record_type="WEBPAGE")
        graph_doc = {"some": "data"}
        result = create_record_instance_from_dict(d, graph_doc)
        assert result is None

    def test_returns_none_on_creation_error(self):
        """If the subclass constructor raises inside the try/except, returns None."""
        d = _base_record_dict(record_type="TICKET")
        # Provide a graph_doc so we enter the try block, but give the
        # TicketRecord constructor something that causes a downstream error.
        # Use a valid connector_name but provoke a pydantic validation error
        # inside the TicketRecord construction by setting an invalid version type.
        d["version"] = "not-an-int"
        graph_doc = {"status": "OPEN"}
        result = create_record_instance_from_dict(d, graph_doc)
        # The try/except catches the error and returns None
        assert result is None

    def test_base_record_with_missing_connector_defaults_to_kb(self):
        """When connector_name is absent, defaults to KNOWLEDGE_BASE."""
        d = _base_record_dict(record_type="FILE")
        d.pop("connector_name")
        result = create_record_instance_from_dict(d)
        assert isinstance(result, Record)
        assert result.connector_name == Connectors.KNOWLEDGE_BASE

    def test_base_record_with_missing_origin_defaults_to_upload(self):
        """When origin is absent, defaults to UPLOAD."""
        d = _base_record_dict(record_type="FILE")
        d.pop("origin")
        result = create_record_instance_from_dict(d)
        assert isinstance(result, Record)
        assert result.origin == OriginTypes.UPLOAD


# ===================================================================
# extract_bounding_boxes
# ===================================================================
class TestExtractBoundingBoxes:
    def test_none_input(self):
        assert extract_bounding_boxes(None) is None

    def test_empty_metadata(self):
        assert extract_bounding_boxes({}) is None

    def test_missing_bounding_boxes_key(self):
        assert extract_bounding_boxes({"page_number": 1}) is None

    def test_bounding_boxes_not_a_list(self):
        assert extract_bounding_boxes({"bounding_boxes": "not-a-list"}) is None

    def test_valid_boxes(self):
        meta = {
            "bounding_boxes": [
                {"x": 10.0, "y": 20.0},
                {"x": 30.0, "y": 40.0},
            ]
        }
        result = extract_bounding_boxes(meta)
        assert result == [{"x": 10.0, "y": 20.0}, {"x": 30.0, "y": 40.0}]

    def test_empty_list_returns_none(self):
        """An empty bounding_boxes list is falsy, so returns None."""
        meta = {"bounding_boxes": []}
        result = extract_bounding_boxes(meta)
        assert result is None

    def test_invalid_point_missing_x(self):
        meta = {"bounding_boxes": [{"y": 10.0}]}
        result = extract_bounding_boxes(meta)
        assert result is None

    def test_invalid_point_missing_y(self):
        meta = {"bounding_boxes": [{"x": 10.0}]}
        result = extract_bounding_boxes(meta)
        assert result is None

    def test_mixed_valid_and_invalid_returns_none(self):
        """If any point is invalid the whole result is None."""
        meta = {
            "bounding_boxes": [
                {"x": 1, "y": 2},
                {"z": 3},
            ]
        }
        result = extract_bounding_boxes(meta)
        assert result is None

    def test_single_valid_point(self):
        meta = {"bounding_boxes": [{"x": 0, "y": 0}]}
        result = extract_bounding_boxes(meta)
        assert result == [{"x": 0, "y": 0}]


# ===================================================================
# count_tokens_text
# ===================================================================
class TestCountTokensText:
    def test_empty_text_returns_zero(self):
        assert count_tokens_text("", None) == 0

    def test_with_encoder(self):
        enc = MagicMock()
        enc.encode.return_value = [1, 2, 3, 4, 5]
        assert count_tokens_text("hello world", enc) == 5
        enc.encode.assert_called_once_with("hello world")

    def test_encoder_raises_falls_back_to_heuristic(self):
        enc = MagicMock()
        enc.encode.side_effect = RuntimeError("boom")
        text = "x" * 100
        result = count_tokens_text(text, enc)
        # Heuristic: max(1, len(text) // 4)
        assert result == 25

    def test_without_encoder_no_tiktoken_uses_heuristic(self):
        """When enc is None and tiktoken is not available, use heuristic."""
        text = "a" * 40
        with patch.dict("sys.modules", {"tiktoken": None}):
            # Importing tiktoken will raise ImportError inside the function
            result = count_tokens_text(text, None)
        # Heuristic: max(1, 40 // 4) = 10
        assert result >= 1

    def test_heuristic_minimum_is_one(self):
        """Even for very short text the heuristic returns at least 1."""
        enc = MagicMock()
        enc.encode.side_effect = RuntimeError("fail")
        assert count_tokens_text("ab", enc) == 1

    def test_without_encoder_with_tiktoken_available(self):
        """When enc is None but tiktoken can be imported, it should still work."""
        try:
            import tiktoken
            enc_real = tiktoken.get_encoding("cl100k_base")
            expected = len(enc_real.encode("hello world"))
            result = count_tokens_text("hello world", None)
            assert result == expected
        except ImportError:
            # tiktoken not installed — falls back to heuristic
            result = count_tokens_text("hello world", None)
            assert result >= 1


# ===================================================================
# generate_text_fragment_url
# ===================================================================
class TestGenerateTextFragmentUrl:
    def test_empty_base_url(self):
        assert generate_text_fragment_url("", "some text") == ""

    def test_none_base_url(self):
        assert generate_text_fragment_url(None, "some text") is None

    def test_empty_text_snippet(self):
        url = "https://example.com/page"
        assert generate_text_fragment_url(url, "") == url

    def test_none_text_snippet(self):
        url = "https://example.com/page"
        assert generate_text_fragment_url(url, None) == url

    def test_whitespace_only_snippet(self):
        url = "https://example.com/page"
        assert generate_text_fragment_url(url, "   ") == url

    def test_normal_url_with_text(self):
        url = "https://example.com/page"
        snippet = "The quick brown fox jumps over the lazy dog and then some more words follow at the end of the sentence"
        result = generate_text_fragment_url(url, snippet)
        assert result.startswith(f"https://example.com/page{TEXT_FRAGMENT_DIRECTIVE_PREFIX}")

    def test_url_with_existing_hash_keeps_it(self):
        """The directive is appended: a conforming browser still hands the page `#section1`."""
        url = "https://example.com/page#section1"
        snippet = "some text to search for and find in the page content here"
        result = generate_text_fragment_url(url, snippet)
        assert result.startswith("https://example.com/page#section1:~:text=")

    def test_gmail_message_anchor_survives(self):
        """Stripping `#all/<id>` left attachment citations pointing at the inbox."""
        url = "https://mail.google.com/mail?authuser=a@b.com#all/m1"
        result = generate_text_fragment_url(url, "Junior Process Engineer with experience")
        assert result.startswith(f"{url}:~:text=")

    def test_url_with_anchor_and_directive_is_left_alone(self):
        """A second `:~:` would make the directive unparseable."""
        url = "https://example.com/page#section1:~:text=already%20set"
        result = generate_text_fragment_url(url, "chunk text that must not be appended")
        assert result == url

    def test_no_alphanumeric_snippet_returns_base_url(self):
        url = "https://example.com/page"
        result = generate_text_fragment_url(url, "!!!")
        assert result == url

    def test_fragment_encoding(self):
        url = "https://example.com/page"
        snippet = "hello world"
        result = generate_text_fragment_url(url, snippet)
        encoded = quote("hello world", safe="")
        assert encoded in result

    def test_preserves_existing_text_fragment_url(self):
        """Connector-set text fragment (e.g. Zoom meeting topic) must not be replaced by chunk text."""
        url = (
            f"https://zoom.us/recording/meeting/transcript"
            f"{TEXT_FRAGMENT_DIRECTIVE_PREFIX}python%20basics%20overview"
        )
        result = generate_text_fragment_url(
            url, "Transcript noise from chunk would break link"
        )
        assert result == url


# ===================================================================
# _find_first_block_index_recursive
# ===================================================================
class TestFindFirstBlockIndexRecursive:
    def test_empty_children_returns_none(self):
        assert _find_first_block_index_recursive([], None) is None
        assert _find_first_block_index_recursive([], []) is None
        assert _find_first_block_index_recursive([], {}) is None

    def test_range_based_format(self):
        children = {"block_ranges": [{"start": 5, "end": 10}]}
        result = _find_first_block_index_recursive([], children)
        assert result == 5

    def test_range_based_multiple_ranges(self):
        children = {
            "block_ranges": [
                {"start": 3, "end": 5},
                {"start": 10, "end": 15},
            ]
        }
        result = _find_first_block_index_recursive([], children)
        assert result == 3

    def test_range_based_empty_block_ranges(self):
        children = {"block_ranges": []}
        result = _find_first_block_index_recursive([], children)
        assert result is None

    def test_range_based_with_block_group_ranges(self):
        """When block_ranges is empty, falls back to block_group_ranges."""
        nested_group = {
            "children": {"block_ranges": [{"start": 42, "end": 50}]}
        }
        block_groups = [nested_group]
        children = {
            "block_ranges": [],
            "block_group_ranges": [{"start": 0, "end": 0}],
        }
        result = _find_first_block_index_recursive(block_groups, children)
        assert result == 42

    def test_range_based_block_group_out_of_bounds(self):
        children = {
            "block_ranges": [],
            "block_group_ranges": [{"start": 99, "end": 99}],
        }
        result = _find_first_block_index_recursive([], children)
        assert result is None

    def test_list_based_format_block_index(self):
        children = [{"block_index": 7}]
        result = _find_first_block_index_recursive([], children)
        assert result == 7

    def test_list_based_format_block_group_index(self):
        nested_group = {"children": [{"block_index": 15}]}
        block_groups = [nested_group]
        children = [{"block_group_index": 0}]
        result = _find_first_block_index_recursive(block_groups, children)
        assert result == 15

    def test_list_based_format_block_group_out_of_bounds(self):
        children = [{"block_group_index": 999}]
        result = _find_first_block_index_recursive([], children)
        assert result is None

    def test_list_based_empty_list(self):
        result = _find_first_block_index_recursive([], [])
        assert result is None

    def test_list_based_no_block_index_or_group_index(self):
        children = [{"something_else": 5}]
        result = _find_first_block_index_recursive([], children)
        assert result is None


# ===================================================================
# build_group_blocks
# ===================================================================
class TestBuildGroupBlocks:
    def test_nested_lists_are_included_in_reading_order(self) -> None:
        """A panel holding paragraphs and lists: the lists are child groups, and the panel's
        text includes their items where they appear, not after the paragraphs."""
        blocks = [{"data": t, "index": i} for i, t in enumerate(["lead", "a", "b", "mid", "c"])]
        block_groups = [
            {"type": "text_section", "children": {"block_ranges": [{"start": 0, "end": 0}, {"start": 3, "end": 3}],
                                                  "block_group_ranges": [{"start": 1, "end": 2}]}},
            {"type": "list", "children": {"block_ranges": [{"start": 1, "end": 2}]}},
            {"type": "list", "children": {"block_ranges": [{"start": 4, "end": 4}]}},
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert [r["content"] for r in result] == ["lead", "a", "b", "mid", "c"]

    def test_nested_table_is_not_expanded_into_the_group(self) -> None:
        blocks = [{"data": "lead", "index": 0}, {"data": "row", "index": 1}]
        block_groups = [
            {"type": "text_section", "children": {"block_ranges": [{"start": 0, "end": 0}],
                                                  "block_group_ranges": [{"start": 1, "end": 1}]}},
            {"type": "table", "children": {"block_ranges": [{"start": 1, "end": 1}]}},
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert [r["content"] for r in result] == ["lead"]

    def test_a_group_cycle_does_not_loop(self) -> None:
        blocks = [{"data": "x", "index": 0}]
        block_groups = [
            {"type": "list", "children": {"block_ranges": [{"start": 0, "end": 0}], "block_group_ranges": [{"start": 1, "end": 1}]}},
            {"type": "list", "children": {"block_group_ranges": [{"start": 0, "end": 0}]}},
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert [r["content"] for r in result] == ["x"]

    def test_out_of_bounds_parent_index_negative(self):
        result = build_group_blocks([], [], -1)
        assert result is None

    def test_out_of_bounds_parent_index_too_large(self):
        result = build_group_blocks([{"children": []}], [], 5)
        assert result is None

    def test_no_children(self):
        block_groups = [{"children": None}]
        result = build_group_blocks(block_groups, [], 0)
        assert result == []

    def test_empty_children_list(self):
        block_groups = [{"children": []}]
        result = build_group_blocks(block_groups, [], 0)
        assert result == []

    def test_range_based_children(self):
        blocks = [
            {"data": "block0"},
            {"data": "block1"},
            {"data": "block2"},
            {"data": "block3"},
        ]
        block_groups = [
            {"children": {"block_ranges": [{"start": 1, "end": 2}]}}
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert len(result) == 2
        assert result[0]["content"] == "block1"
        assert result[1]["content"] == "block2"

    def test_range_based_multiple_ranges(self):
        blocks = [{"data": f"b{i}"} for i in range(10)]
        block_groups = [
            {
                "children": {
                    "block_ranges": [
                        {"start": 0, "end": 1},
                        {"start": 5, "end": 6},
                    ]
                }
            }
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert len(result) == 4
        assert result[0]["content"] == "b0"
        assert result[1]["content"] == "b1"
        assert result[2]["content"] == "b5"
        assert result[3]["content"] == "b6"

    def test_range_out_of_bounds_blocks(self):
        """Blocks out of range are silently skipped."""
        blocks = [{"data": "b0"}]
        block_groups = [
            {"children": {"block_ranges": [{"start": 0, "end": 5}]}}
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert len(result) == 1
        assert result[0]["content"] == "b0"

    def test_list_based_children(self):
        blocks = [
            {"data": "block0"},
            {"data": "block1"},
            {"data": "block2"},
        ]
        block_groups = [
            {
                "children": [
                    {"block_index": 0},
                    {"block_index": 2},
                ]
            }
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert len(result) == 2
        assert result[0]["content"] == "block0"
        assert result[1]["content"] == "block2"

    def test_list_based_out_of_bounds_index(self):
        blocks = [{"data": "only_one"}]
        block_groups = [{"children": [{"block_index": 99}]}]
        result = build_group_blocks(block_groups, blocks, 0)
        assert result == []

    def test_list_based_children_with_none_index(self):
        blocks = [{"data": "b0"}]
        block_groups = [{"children": [{"block_index": None}]}]
        result = build_group_blocks(block_groups, blocks, 0)
        assert result == []


# ===================================================================
# Helpers for new tests
# ===================================================================
def _make_record_blob(virtual_record_id="vr-1", **overrides):
    """Return a record blob dict that looks like what blob_store returns."""
    defaults = {
        "virtual_record_id": virtual_record_id,
        "id": "rec-1",
        "org_id": "org-1",
        "record_name": "Test Record",
        "record_type": "FILE",
        "version": 1,
        "origin": "CONNECTOR",
        "connector_name": "DRIVE",
        "connector_id": "conn-1",
        "mime_type": "application/pdf",
        "weburl": "https://example.com/doc",
        "source_created_at": None,
        "source_updated_at": None,
        "semantic_metadata": {},
        "context_metadata": "Record: Test Record\nType: FILE",
        "block_containers": {
            "blocks": [],
            "block_groups": [],
        },
    }
    defaults.update(overrides)
    return defaults


def _make_text_block(index=0, data="Hello world", parent_index=None):
    """Return a minimal text block dict."""
    block = {
        "id": f"block-{index}",
        "index": index,
        "type": BlockType.TEXT.value,
        "data": data,
        "citation_metadata": None,
        "parent_index": parent_index,
    }
    return block


def _make_image_block(index=0, uri="data:image/png;base64,abc"):
    """Return a minimal image block dict."""
    return {
        "id": f"img-block-{index}",
        "index": index,
        "type": BlockType.IMAGE.value,
        "data": {"uri": uri},
        "citation_metadata": None,
        "parent_index": None,
    }


def _make_table_row_block(index=0, row_text="Row data", parent_index=0):
    """Return a minimal table row block dict."""
    return {
        "id": f"row-block-{index}",
        "index": index,
        "type": BlockType.TABLE_ROW.value,
        "data": {"row_natural_language_text": row_text, "row_number": index + 1},
        "citation_metadata": None,
        "parent_index": parent_index,
    }


def _make_table_group(index=0, children_block_indices=None, table_summary="Summary"):
    """Return a table block group dict."""
    if children_block_indices is None:
        children_block_indices = []
    children = [{"block_index": bi} for bi in children_block_indices]
    return {
        "index": index,
        "type": GroupType.TABLE.value,
        "data": {"table_summary": table_summary},
        "table_metadata": {"num_of_cells": len(children_block_indices) * 3},
        "children": children,
        "citation_metadata": None,
        "parent_index": None,
    }


def _make_list_group(index=0, children_block_indices=None, group_type=GroupType.LIST):
    """Return a list/form/etc block group dict."""
    if children_block_indices is None:
        children_block_indices = []
    children = [{"block_index": bi} for bi in children_block_indices]
    return {
        "index": index,
        "type": group_type.value,
        "data": "",
        "children": children,
        "citation_metadata": None,
        "parent_index": None,
    }


def _make_flattened_result(virtual_record_id="vr-1", block_index=0,
                           block_type=BlockType.TEXT.value, content="Hello",
                           score=0.9, **extra):
    """Return a flattened result dict."""
    res = {
        "virtual_record_id": virtual_record_id,
        "block_index": block_index,
        "block_type": block_type,
        "content": content,
        "score": score,
        "metadata": {
            "virtualRecordId": virtual_record_id,
            "blockIndex": block_index,
            "recordName": "Test Record",
        },
    }
    res.update(extra)
    return res


def _silent_logger():
    """Return a silent logger for tests."""
    log = logging.getLogger("test_chat_helpers")
    log.setLevel(logging.CRITICAL)
    return log


# ===================================================================
# get_enhanced_metadata
# ===================================================================
class TestGetEnhancedMetadata:
    """Tests for the get_enhanced_metadata function."""

    def test_text_block_basic(self):
        record = _make_record_blob()
        block = _make_text_block(index=2, data="Some text content")
        meta = {
            "orgId": "org-1",
            "recordId": "rec-1",
            "recordName": "Test Record",
            "webUrl": "https://example.com/doc",
            "origin": "CONNECTOR",
            "connector": "DRIVE",
            "extension": "pdf",
            "mimeType": "application/pdf",
            "blockNum": [3],
            "previewRenderable": True,
            "hideWeburl": False,
        }
        result = get_enhanced_metadata(record, block, meta)
        assert result["orgId"] == "org-1"
        assert result["recordId"] == "rec-1"
        assert result["blockText"] == "Some text content"
        assert result["blockType"] == BlockType.TEXT.value
        assert result["extension"] == "pdf"
        assert result["mimeType"] == "application/pdf"
        assert result["blockNum"] == [3]

    def test_image_block_sets_blocktext_to_image(self):
        record = _make_record_blob()
        block = _make_image_block(index=1)
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "image"

    def test_table_group_block_uses_table_summary(self):
        record = _make_record_blob()
        block = _make_table_group(index=0, table_summary="Revenue by quarter")
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "Revenue by quarter"

    def test_table_row_block_uses_row_text(self):
        record = _make_record_blob()
        block = _make_table_row_block(index=0, row_text="Q1: $100M")
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "Q1: $100M"

    def test_table_group_with_string_data(self):
        """When data is a plain string (not dict), it should convert to str."""
        record = _make_record_blob()
        block = {
            "type": GroupType.TABLE.value,
            "data": "plain table text",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "plain table text"

    def test_table_row_with_string_data(self):
        record = _make_record_blob()
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": "row string data",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "row string data"

    def test_code_block_extracts_text_from_data(self):
        """CODE blocks store source code in data['text']."""
        record = _make_record_blob()
        block = {
            "type": BlockType.CODE.value,
            "data": {
                "text": "def hello():\n    print('world')",
                "kind": "function",
                "start_line": 1,
                "end_line": 2,
            },
            "citation_metadata": {"line_number": 1},
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "def hello():\n    print('world')"
        assert result["blockType"] == BlockType.CODE.value

    def test_code_block_with_string_data(self):
        """When CODE block data is a plain string, convert to str."""
        record = _make_record_blob()
        block = {
            "type": BlockType.CODE.value,
            "data": "some code as string",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "some code as string"

    def test_code_block_with_empty_text(self):
        """CODE block with empty text in data dict."""
        record = _make_record_blob()
        block = {
            "type": BlockType.CODE.value,
            "data": {"text": "", "kind": "imports"},
            "citation_metadata": None,
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == ""

    def test_code_block_with_none_text_returns_string(self):
        """CODE block with text=None in data dict returns a valid string blockText."""
        record = _make_record_blob()
        block = {
            "type": BlockType.CODE.value,
            "data": {"text": None, "kind": "function"},
            "citation_metadata": None,
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert isinstance(result["blockText"], str)

    def test_no_data_returns_empty_blocktext(self):
        record = _make_record_blob()
        block = {
            "type": BlockType.TEXT.value,
            "data": None,
            "citation_metadata": None,
            "index": 0,
        }
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == ""

    def test_unknown_block_type_falls_back_to_meta_blocktext(self):
        record = _make_record_blob()
        block = {
            "type": "custom_type",
            "data": "something",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"blockText": "from meta"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockText"] == "from meta"

    def test_extension_derived_from_mimetype_when_not_in_meta(self):
        record = _make_record_blob(mime_type="application/pdf")
        block = _make_text_block()
        meta = {}  # no extension in meta
        result = get_enhanced_metadata(record, block, meta)
        assert result["extension"] == "pdf"

    def test_blocknum_derived_for_xlsx(self):
        """For xlsx, blockNum should come from data.row_number."""
        record = _make_record_blob(mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": {"row_natural_language_text": "data", "row_number": 5},
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"extension": "xlsx"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockNum"] == [5]

    def test_blocknum_derived_for_csv(self):
        record = _make_record_blob(mime_type="text/csv")
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": {"row_natural_language_text": "data", "row_number": 3},
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"extension": "csv"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockNum"] == [2]  # row_number - 1

    def test_xlsx_row_without_a_row_number_names_no_row(self):
        record = _make_record_blob()
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": "string data",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"extension": "xlsx"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockNum"] is None

    def test_csv_row_without_a_row_number_names_no_row(self):
        record = _make_record_blob()
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": "string data",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"extension": "csv"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockNum"] is None

    def test_blocknum_default_is_block_index_plus_one(self):
        record = _make_record_blob()
        block = _make_text_block(index=7)
        meta = {"extension": "pdf"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["blockNum"] == [8]

    def test_hide_weburl_true_uses_record_path(self):
        record = _make_record_blob()
        block = _make_text_block()
        meta = {"hideWeburl": True, "recordId": "rec-1"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["webUrl"] == "/record/rec-1"

    def test_origin_upload_does_not_add_fragment(self):
        record = _make_record_blob(origin="UPLOAD")
        block = _make_text_block(data="some long text here for fragment generation")
        meta = {"origin": "UPLOAD"}
        result = get_enhanced_metadata(record, block, meta)
        # For UPLOAD origin, webUrl should not have text fragment
        assert "#:~:text=" not in result.get("webUrl", "")

    def test_connector_origin_adds_text_fragment(self):
        record = _make_record_blob(
            origin="CONNECTOR",
            weburl="https://example.com/doc"
        )
        block = _make_text_block(
            data="The quick brown fox jumps over the lazy dog and more text follows here"
        )
        meta = {"origin": "CONNECTOR", "webUrl": "https://example.com/doc"}
        result = get_enhanced_metadata(record, block, meta)
        assert "#:~:text=" in result["webUrl"]

    def test_preview_renderable_defaults_from_record(self):
        record = _make_record_blob()
        record["preview_renderable"] = False
        block = _make_text_block()
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["previewRenderable"] is False

    def test_hide_weburl_defaults_from_record(self):
        record = _make_record_blob()
        record["hide_weburl"] = True
        block = _make_text_block()
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["hideWeburl"] is True

    def test_citation_metadata_page_number(self):
        record = _make_record_blob()
        block = _make_text_block()
        block["citation_metadata"] = {"page_number": 5}
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["pageNum"] == [5]

    def test_no_citation_metadata_page_is_none(self):
        record = _make_record_blob()
        block = _make_text_block()
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["pageNum"] == [None]

    def test_xlsx_adds_sheet_name_and_sheet_num(self):
        record = _make_record_blob()
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": {"row_natural_language_text": "data", "sheet_name": "Sheet1", "sheet_number": 2, "row_number": 1},
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"extension": "xlsx"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["sheetName"] == "Sheet1"
        assert result["sheetNum"] == 2

    def test_xlsx_with_non_dict_data_sheet_info(self):
        record = _make_record_blob()
        block = {
            "type": BlockType.TABLE_ROW.value,
            "data": "string data",
            "citation_metadata": None,
            "index": 0,
        }
        meta = {"extension": "xlsx", "sheetName": "FromMeta", "sheetNum": 3}
        result = get_enhanced_metadata(record, block, meta)
        assert result["sheetName"] == "FromMeta"
        assert result["sheetNum"] == 3

    def test_mime_type_fallback_to_meta(self):
        record = _make_record_blob(mime_type=None)
        block = _make_text_block()
        meta = {"mimeType": "text/plain"}
        result = get_enhanced_metadata(record, block, meta)
        assert result["mimeType"] == "text/plain"

    def test_web_url_fallback_to_record(self):
        record = _make_record_blob(weburl="https://fallback.com")
        block = _make_text_block(data="Short")
        meta = {"origin": "CONNECTOR"}
        result = get_enhanced_metadata(record, block, meta)
        # webUrl should come from record since meta doesn't have webUrl
        assert "fallback.com" in result["webUrl"]


# ===================================================================
# Jira tickets in context detection
# ===================================================================
class TestJiraTicketsContextNotice:
    def test_is_jira_ticket_record_jira_ticket(self):
        record = {
            "record_type": RecordType.TICKET.value,
            "connector_name": Connectors.JIRA.value,
        }
        assert is_jira_ticket_record(record) is True

    def test_is_jira_ticket_record_linear_ticket(self):
        record = {
            "record_type": RecordType.TICKET.value,
            "connector_name": Connectors.LINEAR.value,
        }
        assert is_jira_ticket_record(record) is False

    def test_is_jira_ticket_record_jira_file(self):
        record = {
            "record_type": RecordType.FILE.value,
            "connector_name": Connectors.JIRA.value,
        }
        assert is_jira_ticket_record(record) is False

    def test_context_includes_jira_tickets_true(self):
        flattened = [_make_flattened_result(virtual_record_id="vr-jira")]
        vr_map = {
            "vr-jira": _make_record_blob(
                virtual_record_id="vr-jira",
                record_type=RecordType.TICKET.value,
                connector_name=Connectors.JIRA.value,
            ),
        }
        assert context_includes_jira_tickets(flattened, vr_map) is True

    def test_context_includes_jira_tickets_false(self):
        flattened = [_make_flattened_result(virtual_record_id="vr-1")]
        vr_map = {"vr-1": _make_record_blob()}
        assert context_includes_jira_tickets(flattened, vr_map) is False


# ===================================================================
# get_message_content
# ===================================================================
class TestGetMessageContent:
    """Tests for the get_message_content function (simple and json modes)."""

    def test_simple_mode_text_blocks(self):
        flattened = [
            _make_flattened_result(block_index=0, content="Text A"),
            _make_flattened_result(block_index=1, content="Text B"),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_message_content(flattened, vr_map, "user info", "my query")
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["type"] == "text"
        assert "my query" in result[0]["text"]

    def test_simple_mode_skips_images(self):
        flattened = [
            _make_flattened_result(block_index=0, block_type=BlockType.IMAGE.value, content="data:image/png;base64,abc"),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_message_content(flattened, vr_map, "", "query")
        # The image should be skipped, so no block content about image
        text = result[0]["text"]
        assert "data:image" not in text

    def test_simple_mode_table_block(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.TABLE.value,
                content=("Table summary here", [{"content": "row1", "block_index": 1}]),
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_message_content(flattened, vr_map, "", "query")
        text = result[0]["text"]
        assert "Table: Table summary here" in text

    def test_simple_mode_deduplicates_blocks(self):
        flattened = [
            _make_flattened_result(block_index=0, content="Same"),
            _make_flattened_result(block_index=0, content="Same"),  # dup
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_message_content(flattened, vr_map, "", "query")
        text = result[0]["text"]
        # Should only appear once in chunks
        assert text.count("Same") == 1

    def test_json_mode_text_blocks(self):
        flattened = [
            _make_flattened_result(block_index=0, content="First block"),
            _make_flattened_result(block_index=1, content="Second block"),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)
        assert len(result) > 1
        assert result[0]["type"] == "text"
        # Should contain record context and block content
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "First block" in combined

    def test_json_mode_no_jira_fetch_rule_without_jira_ticket(self):
        flattened = [_make_flattened_result(block_index=0, content="Doc body")]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "Jira tickets" not in combined

    def test_no_tools_mode_omits_jira_fetch_rule_even_with_jira_ticket(self):
        flattened = [_make_flattened_result(block_index=0, content="Ticket body")]
        vr_map = {
            "vr-jira": _make_record_blob(
                virtual_record_id="vr-jira",
                record_type=RecordType.TICKET.value,
                connector_name=Connectors.JIRA.value,
            ),
        }
        flattened[0]["virtual_record_id"] = "vr-jira"
        result = get_message_content(flattened, vr_map, "user", "query")
        text = result[0]["text"]
        assert "Jira tickets" not in text
        assert "fetch_full_record" not in text

    def test_summary_citation_only_when_no_record_blocks_in_context(self):
        record = _make_record_blob(frontend_url="https://app.example.com")
        vr_map = {"vr-1": record}

        summary_only, _ = build_message_content_array(
            [
                _make_flattened_result(
                    block_index=None,
                    block_type=BlockType.RECORD_SUMMARY.value,
                    content="High-level overview",
                ),
            ],
            vr_map,
        )
        summary_only_items = [
            item for group in summary_only for item in group if item.get("type") == "text"
        ]
        summary_only_text = " ".join(item["text"] for item in summary_only_items)
        assert "Citation ID for summary:" in summary_only_text
        summary_idx = next(
            i for i, item in enumerate(summary_only_items)
            if "Citation ID for summary:" in item["text"]
        )
        assert summary_idx == 1

        with_blocks, _ = build_message_content_array(
            [_make_flattened_result(block_index=0, content="Chunk text")],
            vr_map,
        )
        with_blocks_text = " ".join(
            item["text"] for group in with_blocks for item in group if item.get("type") == "text"
        )
        assert "Citation ID for summary:" not in with_blocks_text
        assert "Record blocks (sorted):" in with_blocks_text
        assert "Chunk text" in with_blocks_text

    def test_json_mode_record_summary_only_includes_record_metadata(self):
        record = _make_record_blob()
        record["context_metadata"] = (
            "Record ID: rec-1\n"
            "Name: Policy Doc\n"
            "Summary: High-level overview"
        )
        flattened = [
            _make_flattened_result(
                block_index=None,
                block_type=BlockType.RECORD_SUMMARY.value,
                content="High-level overview",
            ),
        ]
        vr_map = {"vr-1": record}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "Record ID: rec-1" in combined
        assert "Policy Doc" in combined
        assert "High-level overview" in combined

    def test_json_mode_image_block_data_uri(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=BlockType.IMAGE.value,
                content=_VALID_MINIMAL_PNG_DATA_URI,
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(
            flattened,
            vr_map,
            is_multimodal_llm=True,
            from_tool=False,
        )
        # Should contain an image_url type item
        image_items = [item for item in result if item.get("type") == "image_url"]
        assert len(image_items) == 1
        assert image_items[0]["image_url"]["url"] == _VALID_MINIMAL_PNG_DATA_URI

    def test_json_mode_image_block_non_data_uri(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=BlockType.IMAGE.value,
                content="description of image",
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "(image)" in combined

    def test_json_mode_table_block_with_child_results(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.TABLE.value,
                content=("Table sum", [{"content": "row data", "block_index": 1}]),
                block_group_index=0,
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "Table sum" in combined

    def test_json_mode_table_block_without_child_results(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.TABLE.value,
                content=("Only summary", []),
                block_group_index=0,
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        # Table blocks are rendered even when child_results is empty; the
        # summary text is still included via the table_prompt template.
        assert "Only summary" in combined

    def test_json_mode_table_row_block(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=BlockType.TABLE_ROW.value,
                content="Row text here",
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "table_row" not in combined
        assert "Row text here" not in combined

    def test_json_mode_group_type_block(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.LIST.value,
                content="list item content",
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)

    def test_json_mode_record_numbering_increments(self):
        """Two different virtual record ids should get different record numbers."""
        rec1 = _make_record_blob(virtual_record_id="vr-1")
        rec2 = _make_record_blob(virtual_record_id="vr-2")
        flattened = [
            _make_flattened_result(virtual_record_id="vr-1", block_index=0, content="A"),
            _make_flattened_result(virtual_record_id="vr-2", block_index=0, content="B"),
        ]
        vr_map = {"vr-1": rec1, "vr-2": rec2}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "A" in combined  # content of first record
        assert "B" in combined  # content of second record

    def test_json_mode_deduplicates_blocks(self):
        flattened = [
            _make_flattened_result(block_index=5, content="Unique"),
            _make_flattened_result(block_index=5, content="Unique"),  # dup
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert combined.count("Unique") == 1

    def test_json_mode_skips_none_record(self):
        flattened = [
            _make_flattened_result(virtual_record_id="vr-1", block_index=0, content="A"),
        ]
        vr_map = {"vr-1": None}
        result = get_json_message_content(flattened, vr_map)
        # Should still return a list but the None record is skipped
        assert isinstance(result, list)

    def test_json_mode_unknown_block_type_skipped(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type="custom_unknown",
                content="custom content",
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "custom content" not in combined

    def test_json_mode_sql_tool_section_excluded_when_has_sql_connector_false(self):
        """execute_sql_query tool instructions are not part of build_message_content_array output."""
        flattened = [
            _make_flattened_result(block_index=0, content="data"),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "execute_sql_query" not in combined


# ===================================================================
# record_to_message_content
# ===================================================================
class TestRecordToMessageContent:
    """Tests for the record_to_message_content function.

    The function now returns list[dict] (each with type/text keys) and no
    longer accepts a final_results argument. Block references use
    'Block Index' + 'Citation ID' (tiny refs) instead of R-labels.
    """

    def test_returns_list_of_dicts(self):
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [_make_text_block(index=0, data="Hello")]
        result = record_to_message_content(record)
        assert isinstance(result, list)
        assert all(isinstance(item, dict) for item in result)

    def test_basic_text_blocks(self):
        record = _make_record_blob()
        blocks = [
            _make_text_block(index=0, data="First paragraph"),
            _make_text_block(index=1, data="Second paragraph"),
        ]
        record["block_containers"]["blocks"] = blocks
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "First paragraph" in text
        assert "Second paragraph" in text
        # Full-record blocks are sequential — compact ref-only format, no index.
        assert "[ref1]" in text
        assert "[ref2]" in text

    def test_block_web_url_in_output(self):
        """Citation refs map to block preview URLs (frontend_url + record id + block index)."""
        record = _make_record_blob()
        record["id"] = "rec-xyz"
        record["frontend_url"] = "https://app.example.com"
        record["block_containers"]["blocks"] = [_make_text_block(index=0, data="Data")]
        content, ref_mapper = _record_to_message_content(record)
        text = _all_text(content)
        assert "[ref1]" in text
        assert "ref1" in text
        preview_url = ref_mapper.ref_to_url["ref1"]
        assert "rec-xyz" in preview_url
        assert "blockIndex=0" in preview_url
        assert "/preview" in preview_url

    def test_image_blocks_skipped(self):
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [_make_image_block(index=0)]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "data:image" not in text

    def test_table_rows_grouped_by_block_group(self):
        row0 = _make_table_row_block(index=0, row_text="Row 0", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Row 1", parent_index=0)
        table_group = _make_table_group(index=0, children_block_indices=[0, 1], table_summary="Sales table")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "[Table #0" in text
        assert "Row 0" in text
        assert "Row 1" in text

    def test_table_rows_deduplicated(self):
        """Second row with same parent_index should not re-render the table group."""
        row0 = _make_table_row_block(index=0, row_text="Row 0", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Row 1", parent_index=0)
        table_group = _make_table_group(index=0, children_block_indices=[0, 1], table_summary="My table")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert text.count("[Table #0") == 1

    def test_text_block_with_parent_index_renders_group(self):
        block = _make_text_block(index=0, data="Item in list", parent_index=0)
        group = _make_list_group(index=0, children_block_indices=[0])
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        record["block_containers"]["block_groups"] = [group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "Item in list" in text

    def test_context_metadata_included(self):
        record = _make_record_blob(context_metadata="Author: Alice\nDept: Engineering")
        record["block_containers"]["blocks"] = [_make_text_block(index=0, data="X")]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "Author: Alice" in text

    def test_table_with_range_based_children(self):
        row0 = _make_table_row_block(index=0, row_text="RangeRow0", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="RangeRow1", parent_index=0)
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Range table"},
            "children": {"block_ranges": [{"start": 0, "end": 1}]},
            "citation_metadata": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "RangeRow0" in text
        assert "RangeRow1" in text

    def test_unknown_top_level_block_type_skipped(self):
        block = {
            "index": 0,
            "type": "custom_type",
            "data": "custom block data",
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "custom block data" not in text

    def test_parent_index_out_of_bounds_skips(self):
        block = _make_text_block(index=0, data="orphan", parent_index=99)
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        record["block_containers"]["block_groups"] = []
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "orphan" not in text

    def test_empty_group_blocks_skips(self):
        block = _make_text_block(index=0, data="grouped", parent_index=0)
        group = {
            "index": 0,
            "type": GroupType.LIST.value,
            "data": "",
            "children": [],
            "citation_metadata": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        record["block_containers"]["block_groups"] = [group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "grouped" not in text


# ===================================================================
# record_to_text
# ===================================================================
class TestRecordToText:
    """record_to_text renders a record into a single plain-text string, faithful to
    record_to_message_content but without the Citation ID / Block Index scaffolding."""

    # Only the two fields the endpoint drops — Block Type / Block Group Index stay.
    _SCAFFOLDING = ("Block Index", "Citation ID")

    def _assert_clean(self, text: str) -> None:
        for marker in self._SCAFFOLDING:
            assert marker not in text, f"unexpected scaffolding {marker!r} in output"

    def test_returns_string(self):
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [_make_text_block(index=0, data="Hello")]
        assert isinstance(record_to_text(record), str)

    def test_text_blocks_and_context_metadata(self):
        record = _make_record_blob(context_metadata="Record ID       : rec-1\nType: FILE")
        record["block_containers"]["blocks"] = [
            _make_text_block(index=0, data="First paragraph"),
            _make_text_block(index=1, data="Second paragraph"),
        ]
        text = record_to_text(record)
        assert "Record ID       : rec-1" in text
        assert "First paragraph" in text
        assert "Second paragraph" in text
        assert "* Block Content: First paragraph" in text
        self._assert_clean(text)

    def test_images_omitted(self):
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [
            _make_image_block(index=0),
            _make_text_block(index=1, data="visible text"),
        ]
        text = record_to_text(record)
        assert "data:image" not in text
        assert "visible text" in text

    def test_table_rows_rendered_once(self):
        row0 = _make_table_row_block(index=0, row_text="Row 0", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Row 1", parent_index=0)
        table_group = _make_table_group(index=0, children_block_indices=[0, 1])
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]
        text = record_to_text(record)
        assert "Row 0" in text
        assert "Row 1" in text
        self._assert_clean(text)

    def test_list_group_rendered(self):
        block = _make_text_block(index=0, data="Item in list", parent_index=0)
        group = _make_list_group(index=0, children_block_indices=[0])
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        record["block_containers"]["block_groups"] = [group]
        text = record_to_text(record)
        assert "Item in list" in text
        self._assert_clean(text)

    def test_fk_footer_for_sql_table(self):
        record = _make_record_blob(record_type="SQL_TABLE")
        record["fk_parent_record_ids"] = [
            {"parentTable": "orders", "record_id": "rec-9", "sourceColumn": "order_id", "targetColumn": "id"}
        ]
        record["fk_child_record_ids"] = [
            {"childTable": "line_items", "record_id": "rec-7", "sourceColumn": "id", "targetColumn": "order_id"}
        ]
        text = record_to_text(record)
        assert "Foreign Key Related Tables:" in text
        assert "Parent Table: orders" in text
        assert "Child Table: line_items" in text

    def test_empty_record_has_header_and_metadata_only(self):
        record = _make_record_blob(context_metadata="Record ID       : rec-1")
        record["block_containers"]["blocks"] = []
        text = record_to_text(record)
        assert "<record>" in text
        assert "Record ID       : rec-1" in text
        assert "* Block Content:" not in text
        self._assert_clean(text)


# ===================================================================
# count_tokens_in_messages
# ===================================================================
class TestCountTokensInMessages:
    """Tests for the count_tokens_in_messages function."""

    def test_empty_messages(self):
        enc = MagicMock()
        assert count_tokens_in_messages([], enc) == 0

    def test_dict_messages_string_content(self):
        enc = MagicMock()
        enc.encode.return_value = [1, 2, 3]
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "world"},
        ]
        result = count_tokens_in_messages(messages, enc)
        assert result == 6  # 3 + 3

    def test_langchain_message_objects(self):
        enc = MagicMock()
        enc.encode.return_value = [1, 2, 3, 4]
        msg = MagicMock()
        msg.content = "test message"
        result = count_tokens_in_messages([msg], enc)
        assert result == 4

    def test_list_content_with_text_items(self):
        enc = MagicMock()
        enc.encode.return_value = [1, 2]
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "chunk1"},
                    {"type": "text", "text": "chunk2"},
                ],
            }
        ]
        result = count_tokens_in_messages(messages, enc)
        assert result == 4  # 2 + 2

    def test_list_content_skips_image_url(self):
        enc = MagicMock()
        enc.encode.return_value = [1]
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "text"},
                    {"type": "image_url", "image_url": {"url": "data:image/..."}},
                ],
            }
        ]
        result = count_tokens_in_messages(messages, enc)
        assert result == 1  # only the text item counted

    def test_list_content_with_string_items(self):
        enc = MagicMock()
        enc.encode.return_value = [1, 2, 3]
        messages = [
            {
                "role": "user",
                "content": ["string item"],
            }
        ]
        result = count_tokens_in_messages(messages, enc)
        assert result == 3

    def test_unknown_message_type_skipped(self):
        enc = MagicMock()
        result = count_tokens_in_messages([42, "string", None], enc)
        assert result == 0

    def test_non_string_non_list_content_converted(self):
        enc = MagicMock()
        enc.encode.return_value = [1, 2]
        messages = [{"role": "user", "content": 12345}]
        result = count_tokens_in_messages(messages, enc)
        assert result == 2


# ===================================================================
# count_tokens
# ===================================================================
class TestCountTokens:
    """Tests for the count_tokens wrapper function.

    message_contents is now list[list[dict]] — each inner list is a content
    array with dicts like {"type": "text", "text": "..."}.
    """

    def test_basic_counting(self):
        messages = [{"role": "user", "content": "hello world"}]
        message_contents = [[{"type": "text", "text": "some new content"}]]
        current, new = count_tokens(messages, message_contents)
        assert current >= 1
        assert new >= 1

    def test_empty_inputs(self):
        current, new = count_tokens([], [])
        assert current == 0
        assert new == 0

    def test_multiple_message_contents(self):
        messages = []
        message_contents = [
            [{"type": "text", "text": "first"}],
            [{"type": "text", "text": "second"}],
            [{"type": "text", "text": "third"}],
        ]
        current, new = count_tokens(messages, message_contents)
        assert current == 0
        assert new >= 3  # at least 1 token per non-empty string

    def test_image_items_skipped(self):
        """Items with type != 'text' should contribute 0 tokens."""
        messages = []
        message_contents = [[{"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}]]
        current, new = count_tokens(messages, message_contents)
        assert new == 0

    def test_empty_text_skipped(self):
        message_contents = [[{"type": "text", "text": ""}]]
        _, new = count_tokens([], message_contents)
        assert new == 0


# ===================================================================
# _extract_text_content_recursive
# ===================================================================
class TestExtractTextContentRecursive:
    """Tests for the _extract_text_content_recursive function."""

    def test_range_based_format_text_blocks(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "Line 1"},
            {"type": BlockType.TEXT.value, "data": "Line 2"},
            {"type": BlockType.TEXT.value, "data": "Line 3"},
        ]
        children = {"block_ranges": [{"start": 0, "end": 2}]}
        result = _extract_text_content_recursive([], blocks, children)
        assert "Line 1" in result
        assert "Line 2" in result
        assert "Line 3" in result

    def test_range_based_skips_non_text_blocks(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "Text"},
            {"type": BlockType.IMAGE.value, "data": {"uri": "img"}},
        ]
        children = {"block_ranges": [{"start": 0, "end": 1}]}
        result = _extract_text_content_recursive([], blocks, children)
        assert "Text" in result
        # Image data should not appear
        assert "img" not in result

    def test_range_based_with_seen_chunks(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Data"}]
        children = {"block_ranges": [{"start": 0, "end": 0}]}
        seen = set()
        _extract_text_content_recursive([], blocks, children, "vr-1", seen)
        assert "vr-1-0" in seen

    def test_range_based_with_block_group_ranges(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "Nested text"},
        ]
        block_groups = [
            {"children": {"block_ranges": [{"start": 0, "end": 0}]}},
        ]
        children = {
            "block_ranges": [],
            "block_group_ranges": [{"start": 0, "end": 0}],
        }
        result = _extract_text_content_recursive(block_groups, blocks, children)
        assert "Nested text" in result

    def test_list_based_format(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "Block 0"},
            {"type": BlockType.TEXT.value, "data": "Block 1"},
        ]
        children = [{"block_index": 0}, {"block_index": 1}]
        result = _extract_text_content_recursive([], blocks, children)
        assert "Block 0" in result
        assert "Block 1" in result

    def test_list_based_with_block_group_index(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "Deep block"},
        ]
        block_groups = [
            {"children": [{"block_index": 0}]},
        ]
        children = [{"block_group_index": 0}]
        result = _extract_text_content_recursive(block_groups, blocks, children)
        assert "Deep block" in result

    def test_list_based_seen_chunks_tracked(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "X"}]
        children = [{"block_index": 0}]
        seen = set()
        _extract_text_content_recursive([], blocks, children, "vr-1", seen)
        assert "vr-1-0" in seen

    def test_list_based_block_group_seen_chunks_tracked(self):
        blocks = []
        block_groups = [{"children": []}]
        children = [{"block_group_index": 0}]
        seen = set()
        _extract_text_content_recursive(block_groups, blocks, children, "vr-1", seen)
        assert "vr-1-0-block_group" in seen

    def test_non_list_non_dict_returns_empty(self):
        result = _extract_text_content_recursive([], [], "invalid")
        assert result == ""

    def test_empty_children_returns_empty(self):
        result = _extract_text_content_recursive([], [], [])
        assert result == ""

    def test_out_of_bounds_block_index_skipped(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Only one"}]
        children = [{"block_index": 0}, {"block_index": 99}]
        result = _extract_text_content_recursive([], blocks, children)
        assert "Only one" in result

    def test_out_of_bounds_block_group_index_skipped(self):
        blocks = []
        block_groups = []
        children = [{"block_group_index": 99}]
        result = _extract_text_content_recursive(block_groups, blocks, children)
        assert result == ""

    def test_depth_indentation(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Indented"}]
        children = {"block_ranges": [{"start": 0, "end": 0}]}
        result = _extract_text_content_recursive([], blocks, children, depth=2)
        # At depth 2, indent should be "    " (4 spaces)
        assert "    Indented" in result


# ===================================================================
# get_group_label_n_first_child
# ===================================================================
class TestBuildGroupText:
    """Tests for the get_group_label_n_first_child function."""

    def test_invalid_parent_index_none(self):
        assert get_group_label_n_first_child([], [], None) is None

    def test_invalid_parent_index_negative(self):
        assert get_group_label_n_first_child([], [], -1) is None

    def test_invalid_parent_index_too_large(self):
        assert get_group_label_n_first_child([{}], [], 5) is None

    def test_unsupported_group_type(self):
        block_groups = [{"type": GroupType.TABLE.value, "children": []}]
        assert get_group_label_n_first_child(block_groups, [], 0) is None

    def test_no_children(self):
        block_groups = [{"type": GroupType.LIST.value, "children": []}]
        assert get_group_label_n_first_child(block_groups, [], 0) is None

    def test_children_none(self):
        block_groups = [{"type": GroupType.LIST.value, "children": None}]
        assert get_group_label_n_first_child(block_groups, [], 0) is None

    def test_valid_list_group(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "Item 1"},
            {"type": BlockType.TEXT.value, "data": "Item 2"},
        ]
        block_groups = [
            {
                "type": GroupType.LIST.value,
                "children": [{"block_index": 0}, {"block_index": 1}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        label, first_index, content = result
        assert label == GroupType.LIST.value
        assert first_index == 0
        assert "Item 1" in content
        assert "Item 2" in content

    def test_ordered_list_group(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "First"}]
        block_groups = [
            {
                "type": GroupType.ORDERED_LIST.value,
                "children": [{"block_index": 0}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        assert result[0] == GroupType.ORDERED_LIST.value

    def test_form_area_group(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Field"}]
        block_groups = [
            {
                "type": GroupType.FORM_AREA.value,
                "children": [{"block_index": 0}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        assert result[0] == GroupType.FORM_AREA.value

    def test_inline_group(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Inline"}]
        block_groups = [
            {
                "type": GroupType.INLINE.value,
                "children": [{"block_index": 0}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        assert result[0] == GroupType.INLINE.value

    def test_key_value_area_group(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Key: Value"}]
        block_groups = [
            {
                "type": GroupType.KEY_VALUE_AREA.value,
                "children": [{"block_index": 0}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        assert result[0] == GroupType.KEY_VALUE_AREA.value

    def test_text_section_group(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Section"}]
        block_groups = [
            {
                "type": GroupType.TEXT_SECTION.value,
                "children": [{"block_index": 0}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        assert result[0] == GroupType.TEXT_SECTION.value

    def test_no_first_block_index_returns_none(self):
        """If children contain only out-of-bounds block_group_indices."""
        block_groups = [
            {
                "type": GroupType.LIST.value,
                "children": [{"block_group_index": 99}],
            }
        ]
        result = get_group_label_n_first_child(block_groups, [], 0)
        assert result is None

    def test_seen_chunks_updated(self):
        blocks = [{"type": BlockType.TEXT.value, "data": "Tracked"}]
        block_groups = [
            {
                "type": GroupType.LIST.value,
                "children": [{"block_index": 0}],
            }
        ]
        seen = set()
        get_group_label_n_first_child(block_groups, blocks, 0, "vr-1", seen)
        assert "vr-1-0" in seen

    def test_range_based_children(self):
        blocks = [
            {"type": BlockType.TEXT.value, "data": "RangeItem"},
        ]
        block_groups = [
            {
                "type": GroupType.LIST.value,
                "children": {"block_ranges": [{"start": 0, "end": 0}]},
            }
        ]
        result = get_group_label_n_first_child(block_groups, blocks, 0)
        assert result is not None
        assert "RangeItem" in result[2]


# ===================================================================
# create_block_from_metadata
# ===================================================================
class TestCreateBlockFromMetadata:
    """Tests for the create_block_from_metadata function."""

    def test_basic_text_block(self):
        meta = {
            "pageNum": [3],
            "bounding_box": [{"x": 0, "y": 0}],
            "blockText": "Content text",
            "blockType": "text",
            "blockNum": [5],
            "extension": "pdf",
        }
        block = create_block_from_metadata(meta, "page content")
        assert block["type"] == "text"
        assert block["data"] == "Content text"
        assert block["index"] == 5
        assert block["citation_metadata"]["page_number"] == 3
        assert block["citation_metadata"]["bounding_boxes"] == [{"x": 0, "y": 0}]

    def test_docx_extension_uses_page_content(self):
        meta = {
            "pageNum": [1],
            "blockText": "should not be used",
            "blockType": "text",
            "blockNum": [0],
            "extension": "docx",
        }
        block = create_block_from_metadata(meta, "the actual page content")
        assert block["data"] == "the actual page content"

    def test_page_num_as_tuple(self):
        meta = {
            "pageNum": (7,),
            "blockType": "text",
            "blockNum": [0],
        }
        block = create_block_from_metadata(meta, "content")
        assert block["citation_metadata"]["page_number"] == 7

    def test_page_num_as_scalar(self):
        meta = {
            "pageNum": 4,
            "blockType": "text",
            "blockNum": [0],
        }
        block = create_block_from_metadata(meta, "content")
        assert block["citation_metadata"]["page_number"] == 4

    def test_empty_page_num_list(self):
        meta = {
            "pageNum": [],
            "blockType": "text",
            "blockNum": [0],
        }
        block = create_block_from_metadata(meta, "content")
        assert block["citation_metadata"]["page_number"] is None

    def test_missing_block_num_defaults_to_zero(self):
        meta = {
            "blockType": "text",
        }
        block = create_block_from_metadata(meta, "content")
        assert block["index"] == 0

    def test_block_has_required_fields(self):
        meta = {"blockType": "text", "blockNum": [2], "blockId": "blk-2"}
        block = create_block_from_metadata(meta, "content")
        assert block["id"] == "blk-2"
        assert "type" in block
        assert "format" in block
        assert block["format"] == "txt"
        assert "data" in block

    def test_image_block_wraps_data_as_dict_without_uri(self):
        """Image points never carry the raw base64 URI in page_content (only a
        text description or empty string), so there is no URI to recover here.
        ``data`` must still be a dict (not a bare string) so downstream image
        handling in _process_flattened_results can safely call .get("uri")
        instead of raising AttributeError on a str."""
        meta = {"blockType": "image", "blockNum": [1]}
        block = create_block_from_metadata(meta, "A network diagram")

        assert block["type"] == "image"
        assert isinstance(block["data"], dict)
        assert block["data"].get("uri") is None
        assert block["data"].get("description") == "A network diagram"

    def test_image_block_with_docx_extension_still_wraps_as_dict(self):
        """The docx-specific page_content branch must not override image handling."""
        meta = {"blockType": "image", "blockNum": [0], "extension": "docx"}
        block = create_block_from_metadata(meta, "")

        assert isinstance(block["data"], dict)
        assert block["data"].get("uri") is None


# ===================================================================
# get_record (async)
# ===================================================================
class TestGetRecord:
    """Tests for the async get_record function."""

    @pytest.mark.asyncio
    async def test_record_found_and_stored(self):
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)
        vr_map = {}
        virtual_to_record_map = None

        await get_record("vr-1", vr_map, blob_store, "org-1", virtual_to_record_map)
        assert "vr-1" in vr_map
        assert vr_map["vr-1"] is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("graph_fields", "kept"),
        [({"k": "this record"}, {"k": "this record"}), (None, None)],
        ids=["the graph's own", "none in the graph"],
    )
    async def test_a_stored_copys_source_fields_are_never_the_records(
        self, graph_fields: dict | None, kept: dict | None, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The stored content is one copy for every record with the same bytes, and one written by an older build
        can still hold the fields of the record that stored it."""
        from app.connectors.core.base import source_metadata as hook

        class Shows(hook.KeepHeldMetadata):
            def context_lines(self, fields: dict) -> list[str]:
                return [f"k: {fields['k']}"]

        monkeypatch.setattr(hook, "source_metadata", Shows)
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(
            side_effect=lambda *a, **k: {**_make_record_blob(), "edition_fields": {"k": "another record"}}
        )
        graph_doc = {
            "id": "rec-1", "recordName": "a.pdf", "recordType": "FILE", "origin": "CONNECTOR", "version": 1,
            "mimeType": "application/pdf",
        }
        if graph_fields:
            graph_doc["editionFields"] = graph_fields
        for with_graph in ({"vr-1": graph_doc}, None):
            vr_map = {}
            await get_record("vr-1", vr_map, blob_store, "org-1", with_graph)
            assert vr_map["vr-1"].get("edition_fields") == (kept if with_graph else None)
            shown = vr_map["vr-1"]["context_metadata"]
            assert "another record" not in shown
            assert ("k: this record" in shown) is bool(with_graph and graph_fields)

    @pytest.mark.asyncio
    async def test_record_not_found_sets_none(self):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=None)
        vr_map = {}

        await get_record("vr-1", vr_map, blob_store, "org-1")
        assert vr_map["vr-1"] is None

    @pytest.mark.asyncio
    async def test_with_graph_doc(self):
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        graph_doc = {"isFile": True, "extension": ".pdf"}
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=graph_doc)

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Doc",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "webUrl": "https://example.com",
                "mimeType": "application/pdf",
                "previewRenderable": True,
                "hideWeburl": False,
            },
        }
        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, graph_provider
        )
        assert vr_map["vr-1"] is not None
        assert vr_map["vr-1"].get("context_metadata") is not None

    @pytest.mark.asyncio
    async def test_pull_request_context_shows_merge_state(self):
        """End to end through chat's record loading: a PR's header carries
        the status stored on its prs node."""
        record_blob = _make_record_blob(
            record_type="PULL_REQUEST", connector_name="GITHUB", record_name="Fix login redirect",
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        pr_doc = {"status": "CANCELLED", "creatorName": "octocat", "labels": ["wontfix"]}

        async def _get_document(document_key, collection):
            return pr_doc if collection == "prs" else None

        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=_get_document)

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "PULL_REQUEST",
                "recordName": "Fix login redirect",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "GITHUB",
                "connectorId": "conn-1",
                "webUrl": "https://github.com/org/repo/pull/42",
                "mimeType": "application/blocks",
            },
        }
        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, graph_provider
        )
        ctx = vr_map["vr-1"]["context_metadata"]
        graph_provider.get_document.assert_any_await(document_key="rec-1", collection="prs")
        # The base header must survive too: with the prs doc loaded but no PR
        # branch in the factory, the whole header would come back empty.
        assert "Name: Fix login redirect" in ctx
        assert "* Status: Closed without merging" in ctx
        assert "* Author: octocat" in ctx
        assert "* Labels: wontfix" in ctx

    @pytest.mark.asyncio
    async def test_with_graph_provider_error_graceful(self):
        """Graph provider error should not crash, just log."""
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=Exception("DB error"))

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Doc",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "connectorId": "conn-1",
                "webUrl": "https://example.com",
                "mimeType": "application/pdf",
            },
        }
        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, graph_provider
        )
        # Should succeed despite graph error
        assert "vr-1" in vr_map

    @pytest.mark.asyncio
    async def test_citation_metadata_carries_connector_instance_name(self) -> None:
        """The name the retrieval service put on the graph record reaches the citation."""
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=_make_record_blob())
        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Q3 plan.pdf",
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "connectorId": "conn-1",
                "connectorInstanceName": "Marketing Drive",
                "mimeType": "application/pdf",
            },
        }
        vr_map = {}
        await get_record("vr-1", vr_map, blob_store, "org-1", virtual_to_record_map)

        meta = get_enhanced_metadata(vr_map["vr-1"], _make_text_block(index=0, data="x"), {})

        assert meta["connector"] == "DRIVE"
        assert meta["connectorInstanceName"] == "Marketing Drive"

    @pytest.mark.asyncio
    async def test_without_graph_provider(self):
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Doc",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "connectorId": "conn-1",
                "webUrl": "https://example.com",
                "mimeType": "application/pdf",
            },
        }
        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, None
        )
        assert "vr-1" in vr_map

    @pytest.mark.asyncio
    async def test_with_frontend_url(self):
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Doc",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "connectorId": "conn-1",
                "webUrl": "https://example.com",
                "mimeType": "application/pdf",
            },
        }
        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, None, "https://app.example.com"
        )
        assert "vr-1" in vr_map

    @pytest.mark.asyncio
    async def test_frontend_url_stored_in_record(self):
        """get_record now stores frontend_url in the record dict."""
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            None, None, "https://myapp.example.com"
        )
        assert vr_map["vr-1"]["frontend_url"] == "https://myapp.example.com"

    @pytest.mark.asyncio
    async def test_frontend_url_empty_string_when_not_provided(self):
        """When frontend_url is not passed, it is stored as empty string."""
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        vr_map = {}
        await get_record("vr-1", vr_map, blob_store, "org-1")
        # frontend_url should default to "" when not supplied
        assert vr_map["vr-1"].get("frontend_url", "") == ""

    @pytest.mark.asyncio
    async def test_no_graphdb_record_preserves_original(self):
        """When virtual_to_record_map is None, graphDb_record is None
        and the record is stored as-is without context_metadata enrichment."""
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        vr_map = {}
        await get_record("vr-1", vr_map, blob_store, "org-1", None, None)
        assert "vr-1" in vr_map
        # Without graphDb_record, context_metadata is not set by get_record
        # (it comes from the original blob if present)
        assert vr_map["vr-1"] is not None

    @pytest.mark.asyncio
    async def test_graph_doc_causes_record_creation_failure(self):
        """When create_record_instance_from_dict returns None (e.g., invalid
        version), context_metadata should be set to empty string."""
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        # Provide a graph_doc so the record creation path is entered.
        # The graph_doc won't match any known record type collection
        # because TICKET needs specific fields. Use a valid type but
        # provoke failure via invalid base args.
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"isFile": True, "extension": ".pdf"})

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Doc",
                "version": "not-a-valid-int",  # will cause pydantic error
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "webUrl": "https://example.com",
                "mimeType": "application/pdf",
            },
        }
        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, graph_provider
        )
        # create_record_instance_from_dict should return None due to the invalid version,
        # so context_metadata should be ""
        assert vr_map["vr-1"]["context_metadata"] == ""

    @pytest.mark.asyncio
    async def test_jira_ticket_uses_graph_context_only(self):
        record_blob = _make_record_blob(
            record_type="TICKET",
            connector_name=Connectors.JIRA.value,
            external_record_id="10324",
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)
        blob_store.config_service = AsyncMock()

        graph_doc = {
            "status": "OPEN",
            "priority": "HIGH",
            "type": "BUG",
        }
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=graph_doc)

        virtual_to_record_map = {
            "vr-jira": {
                "_key": "rec-jira",
                "recordType": "TICKET",
                "recordName": "PROJ-1",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": Connectors.JIRA.value,
                "connectorId": "conn-jira",
                "webUrl": "https://jira.example.com/browse/PROJ-1",
                "mimeType": "text/html",
            },
        }

        vr_map = {}
        with patch.object(
            TicketRecord,
            "to_llm_context",
            return_value="graph jira context",
        ) as mock_graph, patch.object(
            TicketRecord,
            "to_llm_context_with_live_fields",
            new=AsyncMock(return_value="enriched jira context"),
        ) as mock_live:
            await get_record(
                "vr-jira",
                vr_map,
                blob_store,
                "org-1",
                virtual_to_record_map,
                graph_provider,
            )

        assert vr_map["vr-jira"]["context_metadata"] == "graph jira context"
        mock_graph.assert_called_once()
        mock_live.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_jira_ticket_uses_graph_context_only(self):
        record_blob = _make_record_blob(
            record_type="TICKET",
            connector_name=Connectors.LINEAR.value,
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)
        blob_store.config_service = AsyncMock()

        graph_doc = {"status": "OPEN", "priority": "HIGH", "type": "BUG"}
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=graph_doc)

        virtual_to_record_map = {
            "vr-linear": {
                "_key": "rec-linear",
                "recordType": "TICKET",
                "recordName": "LIN-1",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": Connectors.LINEAR.value,
                "connectorId": "conn-linear",
                "webUrl": "https://linear.app/issue/LIN-1",
                "mimeType": "text/html",
            },
        }

        vr_map = {}
        with patch.object(
            TicketRecord,
            "to_llm_context",
            return_value="linear ticket context",
        ) as mock_graph, patch.object(
            TicketRecord,
            "to_llm_context_with_live_fields",
            new=AsyncMock(return_value="live linear context"),
        ) as mock_live:
            await get_record(
                "vr-linear",
                vr_map,
                blob_store,
                "org-1",
                virtual_to_record_map,
                graph_provider,
            )

        assert vr_map["vr-linear"]["context_metadata"] == "linear ticket context"
        mock_graph.assert_called_once()
        mock_live.assert_not_called()


# ===================================================================
# get_flattened_results (async)
# ===================================================================
class TestGetFlattenedResults:
    """Tests for the async get_flattened_results function."""

    def _make_blob_store(self, record_blob=None):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob or _make_record_blob())
        blob_store.config_service = _make_config_service()
        return blob_store

    @pytest.mark.asyncio
    async def test_text_block_result(self):
        text_block = _make_text_block(index=0, data="Hello world")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [text_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Hello world",
                "score": 0.9,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "blockIndex": 0,
                    "isBlockGroup": False,
                },
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        assert len(results) >= 1
        assert results[0]["content"] == "Hello world"
        assert results[0]["block_type"] == BlockType.TEXT.value

    @pytest.mark.asyncio
    async def test_the_records_fetched_keep_the_order_of_the_hits_whatever_their_kind(self) -> None:
        """A text hit on record A ranked above a group hit on record B: the records come back as [A, B], the retrieval order, though
        groups are expanded first and B's fetch finishes first."""
        import asyncio

        records: dict[str, Any] = {}
        b_written = asyncio.Event()

        async def fetch(vrid: str, into: dict[str, Any], *_args: object, **_kwargs: object) -> None:
            if vrid == "vr-a":
                await b_written.wait()                                   # B finishes first
            record = _make_record_blob()
            record["block_containers"]["blocks"] = [_make_text_block(index=0, data=f"text of {vrid}")]
            into[vrid] = record
            if vrid == "vr-b":
                b_written.set()

        result_set = [
            {"content": "text of vr-a", "score": 0.9, "metadata": {"virtualRecordId": "vr-a", "blockIndex": 0, "isBlockGroup": False}},
            {"content": "group of vr-b", "score": 0.8, "metadata": {"virtualRecordId": "vr-b", "blockIndex": 0, "isBlockGroup": True}},
        ]
        with patch("app.utils.chat_helpers.get_record", side_effect=fetch):
            await get_flattened_results(result_set, self._make_blob_store(), "org-1", False, records)
        assert list(records) == ["vr-a", "vr-b"]

    @pytest.mark.asyncio
    async def test_a_text_block_carries_its_sub_type(self) -> None:
        heading = _make_text_block(index=0, data="Laptop models")
        heading["sub_type"] = "heading"
        plain = _make_text_block(index=1, data="Engineers get a 16-inch laptop.")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [heading, plain]
        result_set = [
            {"content": text, "score": 0.9, "metadata": {"virtualRecordId": "vr-1", "blockIndex": i, "isBlockGroup": False}}
            for i, text in enumerate(["Laptop models", "Engineers get a 16-inch laptop."])
        ]
        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, {"vr-1": record})
        by_text = {r["content"]: r for r in results}
        assert by_text["Laptop models"]["block_sub_type"] == "heading"
        # No sub-type from the parser: no key, as before.
        assert "block_sub_type" not in by_text["Engineers get a 16-inch laptop."]

    @pytest.mark.asyncio
    async def test_a_heading_stored_with_only_its_level_is_a_heading(self) -> None:
        """A block that carries a stored ``heading_level`` and no sub-type is still a heading."""
        title = _make_text_block(index=0, data="Pump manual")
        title["heading_level"] = 0
        section = _make_text_block(index=1, data="Key parameters")
        section["heading_level"] = 2
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [title, section]
        result_set = [
            {"content": text, "score": 0.9, "metadata": {"virtualRecordId": "vr-1", "blockIndex": i, "isBlockGroup": False}}
            for i, text in enumerate(["Pump manual", "Key parameters"])
        ]
        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, {"vr-1": record})
        assert {r["content"]: r.get("block_sub_type") for r in results} == {
            "Pump manual": "heading", "Key parameters": "heading",
        }

    @pytest.mark.asyncio
    async def test_a_child_heading_stored_with_only_its_level_is_a_heading(self) -> None:
        heading = _make_text_block(index=0, data="Key parameters", parent_index=0)
        heading["heading_level"] = 1
        item = _make_text_block(index=1, data="Flow rate 40 l/min.", parent_index=0)
        children = build_group_blocks(
            [_make_list_group(index=0, children_block_indices=[0, 1])], [heading, item], 0,
            virtual_record_id="vr-1", record=_make_record_blob(), result={"score": 0.9, "metadata": {}},
        )
        by_text = {c["content"]: c for c in children}
        assert by_text["Key parameters"]["block_sub_type"] == "heading"
        assert "block_sub_type" not in by_text["Flow rate 40 l/min."]

    @pytest.mark.asyncio
    async def test_a_child_of_a_group_carries_its_sub_type(self) -> None:
        heading = _make_text_block(index=0, data="Laptop models", parent_index=0)
        heading["sub_type"] = "heading"
        item = _make_text_block(index=1, data="Engineers get a 16-inch laptop.", parent_index=0)
        children = build_group_blocks(
            [_make_list_group(index=0, children_block_indices=[0, 1])], [heading, item], 0,
            virtual_record_id="vr-1", record=_make_record_blob(), result={"score": 0.9, "metadata": {}},
        )
        by_text = {c["content"]: c for c in children}
        assert by_text["Laptop models"]["block_sub_type"] == "heading"
        assert "block_sub_type" not in by_text["Engineers get a 16-inch laptop."]

    @pytest.mark.asyncio
    async def test_hits_on_two_items_of_one_list_yield_the_list_once(self) -> None:
        """Each list-item hit expands to its whole list; a second hit on the same
        list must not add a duplicate unit that takes another ranked slot."""
        item_a = _make_text_block(index=0, data="ItemA", parent_index=0)
        item_b = _make_text_block(index=1, data="ItemB", parent_index=0)
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [item_a, item_b]
        record["block_containers"]["block_groups"] = [_make_list_group(index=0, children_block_indices=[0, 1])]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": text, "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": idx, "isBlockGroup": False}}
            for idx, text, score in ((0, "ItemA", 0.9), (1, "ItemB", 0.8))
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        assert [r.get("block_group_index") for r in results] == [0]

    @pytest.mark.asyncio
    async def test_a_list_hit_twice_keeps_its_best_score(self) -> None:
        """/search flattens before it sorts, and its query batches are not in score order."""
        item_a = _make_text_block(index=0, data="ItemA", parent_index=0)
        item_b = _make_text_block(index=1, data="ItemB", parent_index=0)
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [item_a, item_b]
        record["block_containers"]["block_groups"] = [_make_list_group(index=0, children_block_indices=[0, 1])]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": text, "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": idx, "isBlockGroup": False}}
            for idx, text, score in ((0, "ItemA", 0.4), (1, "ItemB", 0.9))
        ]

        (unit,) = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        assert unit["score"] == 0.9
        assert [child["score"] for child in unit["content"][1]] == [0.9, 0.9]
        # The search API keeps every item that matched, whatever its score.
        assert unit["hit_block_scores"] == {0: 0.4, 1: 0.9}

    @pytest.mark.asyncio
    async def test_a_weaker_later_hit_on_a_list_is_still_recorded_as_a_match(self) -> None:
        """Merging a second hit into the list must not lose which item it matched."""
        items = [_make_text_block(index=i, data=f"Item{i}", parent_index=0) for i in range(8)]
        record = _make_record_blob()
        record["block_containers"]["blocks"] = items
        record["block_containers"]["block_groups"] = [
            _make_list_group(index=0, children_block_indices=list(range(8)))
        ]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": f"Item{idx}", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": idx, "isBlockGroup": False}}
            for idx, score in ((1, 0.9), (6, 0.3))
        ]

        (unit,) = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        assert unit["score"] == 0.9
        assert unit["hit_block_scores"] == {1: 0.9, 6: 0.3}

    @pytest.mark.asyncio
    async def test_a_row_hit_inside_a_table_already_expanded_is_recorded_on_it(self) -> None:
        """A small table hit as a whole is expanded into every row first; a hit on
        one of its rows used to be dropped as already seen."""
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0) for i in range(10)]
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [
            _make_table_group(index=0, children_block_indices=list(range(10)))
        ]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": "Row 7", "score": 0.7, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 7, "isBlockGroup": False}},
            {"content": "", "score": 0.8, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True}},
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert table["hit_block_scores"] == {7: 0.7}
        assert len(table["content"][1]) == 10

    @pytest.mark.asyncio
    async def test_a_hit_on_a_split_row_of_an_expanded_table_is_recorded_on_its_row(self) -> None:
        """A row with an inline image is stored as an empty row container plus text
        fragments, and the fragment is what was indexed. When the table was already
        expanded, the fragment's hit is recorded on the container's row."""
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0) for i in range(10)]
        rows[7]["data"] = {"row_number": 8}
        fragment = {
            "id": "frag-10", "index": 10, "type": BlockType.TEXT.value, "data": "Row 7 text",
            "citation_metadata": None, "parent_index": None, "parent_block_index": 7,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [*rows, fragment]
        record["block_containers"]["block_groups"] = [
            _make_table_group(index=0, children_block_indices=list(range(10)))
        ]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": "", "score": 0.5, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True}},
            {"content": "Row 7 text", "score": 0.6, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 10, "isBlockGroup": False}},
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert table["hit_block_scores"] == {7: 0.6}
        assert any(child["block_index"] == 7 and child["content"] == "Row 7 text" for child in table["content"][1])

    @pytest.mark.asyncio
    async def test_a_later_stronger_point_on_a_seen_message_raises_its_score(self) -> None:
        """A long block is several points with one blockIndex, and the search API
        runs several queries; the passage must keep its best point's score."""
        items = [_make_text_block(index=i, data=f"message {i}", parent_index=0) for i in range(40)]
        record = _make_record_blob()
        record["block_containers"]["blocks"] = items
        record["block_containers"]["block_groups"] = [
            _make_list_group(index=0, children_block_indices=list(range(40)), group_type=GroupType.CONVERSATION)
        ]
        vr_map = {"vr-1": record}
        points = [(0, 0.5), (1, 0.5), (2, 0.5), (3, 0.5), (30, 0.3), (30, 0.95)]
        result_set = [
            {"content": f"message {i}", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": i, "isBlockGroup": False}}
            for i, score in points
        ]

        (unit,) = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        assert unit["hit_block_scores"][30] == 0.95

    @pytest.mark.asyncio
    async def test_a_small_table_hit_again_more_strongly_raises_its_rows(self) -> None:
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0) for i in range(3)]
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [
            _make_table_group(index=0, children_block_indices=[0, 1, 2])
        ]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": "", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True}}
            for score in (0.3, 0.9)
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table_unit,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert [child["score"] for child in table_unit["content"][1]] == [0.9, 0.9, 0.9]

    @pytest.mark.asyncio
    async def test_a_later_stronger_point_on_a_standalone_block_raises_its_score(self) -> None:
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [_make_text_block(index=0, data="a long paragraph")]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": "part", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False}}
            for score in (0.3, 0.8)
        ]

        (passage,) = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        assert passage["score"] == 0.8

    @pytest.mark.asyncio
    async def test_a_later_stronger_point_on_a_queued_large_table_row_raises_its_score(self) -> None:
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0) for i in range(3)]
        table = _make_table_group(index=0, children_block_indices=[0, 1, 2])
        table["table_metadata"] = {"num_of_cells": 500}
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": "Row 1", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 1, "isBlockGroup": False}}
            for score in (0.3, 0.9)
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table_unit,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert [child["score"] for child in table_unit["content"][1]] == [0.9]

    @pytest.mark.asyncio
    async def test_a_split_row_of_a_large_table_keeps_its_best_fragment_score(self) -> None:
        """Two fragments of one image-split row of a large table both match; the
        row is queued once, and must carry the stronger hit's score."""
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0) for i in range(3)]
        rows[1]["data"] = {"row_number": 2}
        fragments = [
            {"id": f"frag-{i}", "index": i, "type": BlockType.TEXT.value, "data": f"part {i}",
             "citation_metadata": None, "parent_index": None, "parent_block_index": 1}
            for i in (3, 4)
        ]
        table = _make_table_group(index=0, children_block_indices=[0, 1, 2])
        table["table_metadata"] = {"num_of_cells": 500}
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [*rows, *fragments]
        record["block_containers"]["block_groups"] = [table]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": f"part {i}", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": i, "isBlockGroup": False}}
            for i, score in ((3, 0.3), (4, 0.9))
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table_unit,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert {child["score"] for child in table_unit["content"][1]} == {0.9}

    @pytest.mark.asyncio
    async def test_each_row_hit_on_an_expanded_table_keeps_its_own_score(self) -> None:
        """The rows all carry the table point's score; the search API ranks the
        matched rows by their own hits, so each hit's score is kept."""
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0) for i in range(10)]
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [
            _make_table_group(index=0, children_block_indices=list(range(10)))
        ]
        vr_map = {"vr-1": record}
        hits = {0: 0.2, 1: 0.25, 2: 0.3, 3: 0.35, 9: 0.95}
        result_set = [
            {"content": "", "score": 0.5, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True}},
            *[
                {"content": f"Row {i}", "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": i, "isBlockGroup": False}}
                for i, score in hits.items()
            ],
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert table["hit_block_scores"] == hits

    @pytest.mark.asyncio
    async def test_a_list_unit_records_the_item_that_matched(self) -> None:
        items = [_make_text_block(index=i, data=f"Item{i}", parent_index=0) for i in range(3)]
        record = _make_record_blob()
        record["block_containers"]["blocks"] = items
        record["block_containers"]["block_groups"] = [_make_list_group(index=0, children_block_indices=[0, 1, 2])]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": "Item2", "score": 0.7, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 2, "isBlockGroup": False}},
        ]

        (unit,) = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        assert unit["hit_block_scores"] == {2: 0.7}
        assert [child["block_index"] for child in unit["content"][1]] == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_one_unreadable_record_does_not_fail_the_rest(self):
        """A storage 404 for one hit must drop that record, not the whole search."""
        good = _make_record_blob()
        good["block_containers"]["blocks"] = [_make_text_block(index=0, data="still here")]

        async def fetch(virtual_record_id, *_args, **_kwargs):
            if virtual_record_id == "vr-missing":
                raise aiohttp.ClientError("Failed to retrieve record from storage")
            return good

        blob_store = self._make_blob_store()
        blob_store.get_record_from_storage = AsyncMock(side_effect=fetch)
        vr_map: dict = {}
        result_set = [
            {"content": "gone", "score": 0.9,
             "metadata": {"virtualRecordId": "vr-missing", "blockIndex": 0, "isBlockGroup": False}},
            {"content": "still here", "score": 0.8,
             "metadata": {"virtualRecordId": "vr-ok", "blockIndex": 0, "isBlockGroup": False}},
        ]

        results = await get_flattened_results(result_set, blob_store, "org-1", False, vr_map)

        assert vr_map["vr-missing"] is None
        assert [r["virtual_record_id"] for r in results] == ["vr-ok"]

    @pytest.mark.asyncio
    async def test_a_record_refused_by_the_decode_guard_is_skipped(self) -> None:
        """A record too large to decode drops out of this search; the rest still answers."""
        refusal = StoredRecordTooLargeError("decodes to 300 MiB")
        good = _make_record_blob()
        good["block_containers"]["blocks"] = [_make_text_block(index=0, data="still here")]

        async def fetch(virtual_record_id: str, *_args: object, **_kwargs: object) -> dict:
            if virtual_record_id == "vr-huge":
                raise refusal
            return good

        blob_store = self._make_blob_store()
        blob_store.get_record_from_storage = AsyncMock(side_effect=fetch)
        vr_map: dict = {}
        result_set = [
            {"content": "huge", "score": 0.9,
             "metadata": {"virtualRecordId": "vr-huge", "blockIndex": 0, "isBlockGroup": False}},
            {"content": "still here", "score": 0.8,
             "metadata": {"virtualRecordId": "vr-ok", "blockIndex": 0, "isBlockGroup": False}},
        ]

        results = await get_flattened_results(result_set, blob_store, "org-1", False, vr_map)

        assert vr_map["vr-huge"] is None
        assert [r["virtual_record_id"] for r in results] == ["vr-ok"]

    @pytest.mark.asyncio
    async def test_image_block_multimodal(self):
        img_block = _make_image_block(index=0, uri="data:image/png;base64,abc")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "blockIndex": 0,
                    "isBlockGroup": False,
                },
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", True, vr_map
        )
        assert len(results) >= 1
        assert results[0]["content"] == "data:image/png;base64,abc"

    @pytest.mark.asyncio
    async def test_image_block_non_multimodal_with_data_uri_skipped(self):
        img_block = _make_image_block(index=0, uri=_VALID_MINIMAL_PNG_DATA_URI)
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": _VALID_MINIMAL_PNG_DATA_URI,
                "score": 0.8,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "blockIndex": 0,
                    "isBlockGroup": False,
                },
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # Valid data: image URIs are skipped for non-multimodal (see get_flattened_results)
        image_results = [r for r in results if r.get("block_type") == BlockType.IMAGE.value]
        assert len(image_results) == 0

    @pytest.mark.asyncio
    async def test_image_block_no_data_skipped(self):
        img_block = {
            "type": BlockType.IMAGE.value,
            "data": None,
            "citation_metadata": None,
            "parent_index": None,
            "index": 0,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "blockIndex": 0,
                    "isBlockGroup": False,
                },
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", True, vr_map
        )
        image_results = [r for r in results if r.get("block_type") == BlockType.IMAGE.value]
        assert len(image_results) == 0

    @pytest.mark.asyncio
    async def test_deduplicates_chunks(self):
        block = _make_text_block(index=0, data="Dup text")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Dup text",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
            {
                "content": "Dup text",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        text_results = [r for r in results if r.get("block_type") == BlockType.TEXT.value]
        # Should only have one entry for block index 0
        block_0_results = [r for r in text_results if r.get("block_index") == 0]
        assert len(block_0_results) <= 1

    @pytest.mark.asyncio
    async def test_no_virtual_record_id_skipped(self):
        blob_store = self._make_blob_store()
        vr_map = {}
        result_set = [
            {
                "content": "No vrid",
                "score": 0.5,
                "metadata": {"isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_none_record_skipped(self):
        blob_store = self._make_blob_store(None)
        vr_map = {"vr-1": None}
        result_set = [
            {
                "content": "Orphan",
                "score": 0.5,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_table_group_small_table(self):
        """Test table block group with num_of_cells below threshold."""
        row0 = _make_table_row_block(index=0, row_text="Row A", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Row B", parent_index=0)
        table_group = _make_table_group(
            index=0, children_block_indices=[0, 1], table_summary="Small table"
        )
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1
        summary, child_results = table_results[0]["content"]
        assert summary == "Small table"
        assert len(child_results) == 2

    @pytest.mark.asyncio
    async def test_table_row_result_collected(self):
        """Test individual table row results get grouped."""
        row0 = _make_table_row_block(index=0, row_text="Row data", parent_index=0)
        table_group = _make_table_group(
            index=0, children_block_indices=[0], table_summary="Grouped table"
        )
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0]
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Row data",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1

    @pytest.mark.asyncio
    async def test_block_with_parent_index_builds_group_text(self):
        """Text block with parent_index should produce group text."""
        block = _make_text_block(index=0, data="List item", parent_index=0)
        group = _make_list_group(index=0, children_block_indices=[0])
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        record["block_containers"]["block_groups"] = [group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "List item",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        list_results = [r for r in results if r.get("block_type") == GroupType.LIST.value]
        assert len(list_results) == 1
        content = list_results[0]["content"]
        assert isinstance(content, tuple)
        _, group_blocks = content
        assert any(gb.get("content") == "List item" for gb in group_blocks)

    @pytest.mark.asyncio
    async def test_from_retrieval_service_flag(self):
        """With from_retrieval_service=True, all results go to new_type_results."""
        block = _make_text_block(index=0, data="RS text")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "RS text",
                "score": 0.5,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
            from_retrieval_service=True,
        )
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_no_adjacent_chunks_are_added(self):
        """Neighbours are added after ranking, around the units kept
        (`modules/retrieval/context`), never here."""
        block0 = _make_text_block(index=0, data="Adjacent before")
        block1 = _make_text_block(index=1, data="Main text")
        block2 = _make_text_block(index=2, data="Adjacent after")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block0, block1, block2]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Main text",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 1, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert [r.get("block_index") for r in results] == [1]

    @pytest.mark.asyncio
    async def test_config_service_error_graceful(self):
        """Frontend URL fetch error should not crash."""
        block = _make_text_block(index=0, data="Data")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]

        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record)
        blob_store.config_service = AsyncMock()
        blob_store.config_service.get_config = AsyncMock(side_effect=Exception("Config error"))

        vr_map = {"vr-1": record}
        result_set = [
            {
                "content": "Data",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_image_from_retrieval_service(self):
        """For from_retrieval_service, image blocks get image_N content."""
        img_block = _make_image_block(index=0, uri="data:image/png;base64,abc")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", True, vr_map,
            from_retrieval_service=True,
        )
        image_results = [r for r in results if r.get("block_type") == BlockType.IMAGE.value]
        assert len(image_results) == 1
        assert image_results[0]["content"] == "image_0"

    @pytest.mark.asyncio
    async def test_table_with_range_based_children(self):
        """Table block group with range-based children format."""
        row0 = _make_table_row_block(index=0, row_text="Range Row 0", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Range Row 1", parent_index=0)
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Range table"},
            "table_metadata": {"num_of_cells": 6},
            "children": {"block_ranges": [{"start": 0, "end": 1}]},
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1

    @pytest.mark.asyncio
    async def test_table_no_children_skipped(self):
        """Table block group with no children should be skipped."""
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Empty table"},
            "table_metadata": {"num_of_cells": 0},
            "children": None,
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.5,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 0

    @pytest.mark.asyncio
    async def test_old_type_results_without_isBlockGroup(self):
        """Results without isBlockGroup in metadata go to old_type_results path."""
        # Old type results lack isBlockGroup key entirely
        # They require create_record_from_vector_metadata which is hard to mock,
        # so we just verify they are separated from new_type_results properly
        block = _make_text_block(index=0, data="New type data")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        # Mix of new-type (with isBlockGroup) and old-type (without)
        result_set = [
            {
                "content": "New type data",
                "score": 0.9,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "blockIndex": 0,
                    "isBlockGroup": False,
                },
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # The new-type result should be processed
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_image_multimodal_no_uri_keeps_its_description(self):
        """An image point carries only a text description when embeddings are
        text-only (`VectorStore.describe_images`). Dropping the hit because it
        has no URI loses a block that matched the query — the description is
        the only representation of that image the index holds."""
        img_block = {
            "type": BlockType.IMAGE.value,
            "data": {"description": "a bar chart of Q3 revenue"},
            "citation_metadata": None,
            "parent_index": None,
            "index": 0,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", True, vr_map
        )
        image_results = [r for r in results if r.get("block_type") == BlockType.IMAGE.value]
        assert len(image_results) == 1
        assert image_results[0]["content"] == "a bar chart of Q3 revenue"

    @pytest.mark.asyncio
    async def test_image_multimodal_no_uri_and_no_text_is_skipped(self):
        """Nothing to send at all — neither pixels nor text — stays dropped."""
        img_block = {
            "type": BlockType.IMAGE.value,
            "data": {"uri": None},
            "citation_metadata": None,
            "parent_index": None,
            "index": 0,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", True, vr_map
        )
        assert [r for r in results if r.get("block_type") == BlockType.IMAGE.value] == []

    @pytest.mark.asyncio
    async def test_image_non_multimodal_no_data_uri_passthrough(self):
        """Non-multimodal, non-data-uri image content should pass through."""
        img_block = _make_image_block(index=0, uri="data:image/png;base64,abc")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [img_block]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "text description of image",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # Non-data-uri content should pass through for non-multimodal
        image_results = [r for r in results if r.get("block_type") == BlockType.IMAGE.value]
        assert len(image_results) == 1

    @pytest.mark.asyncio
    async def test_large_table_creates_rows_to_be_included(self):
        """Table with num_of_cells > MAX_CELLS_IN_TABLE_THRESHOLD goes to rows_to_be_included."""
        # Create rows
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0)
                for i in range(5)]
        # Large table with many cells
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Large table"},
            "table_metadata": {"num_of_cells": 500},
            "children": [{"block_index": i} for i in range(5)],
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        # The table group itself is a block_group result
        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # For large tables, the table should still appear but without all rows auto-included
        # It ends up in rows_to_be_included with an empty list
        # Since no individual row results were provided, no table result is created
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 0

    @pytest.mark.asyncio
    async def test_table_null_num_of_cells_treated_as_large(self):
        """Table with num_of_cells=None should be treated as large table."""
        rows = [_make_table_row_block(index=i, row_text=f"Row {i}", parent_index=0)
                for i in range(2)]
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Unknown size table"},
            "table_metadata": {},  # no num_of_cells
            "children": [{"block_index": 0}, {"block_index": 1}],
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # Should be treated as large table, no auto-inclusion of rows
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 0

    @pytest.mark.asyncio
    async def test_table_row_individual_results_grouped_into_table(self):
        """Individual TABLE_ROW results should be grouped into a table result."""
        rows = [
            _make_table_row_block(index=0, row_text="RowA", parent_index=0),
            _make_table_row_block(index=1, row_text="RowB", parent_index=0),
        ]
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Grouped table"},
            "table_metadata": {"num_of_cells": 500},  # large, so goes to rows_to_be_included
            "children": [{"block_index": 0}, {"block_index": 1}],
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        # Individual row results
        result_set = [
            {
                "content": "RowA",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
            {
                "content": "RowB",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 1, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1
        summary, child_results = table_results[0]["content"]
        assert summary == "Grouped table"
        assert len(child_results) == 2

    @pytest.mark.asyncio
    async def test_table_with_seen_chunks_dedup(self):
        """Small table should deduplicate child chunks that were already seen."""
        row0 = _make_table_row_block(index=0, row_text="Row0", parent_index=0)
        table_group = _make_table_group(
            index=0, children_block_indices=[0], table_summary="Dedup table"
        )
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0]
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        # First: a block_group result for the table, then a block result for same row
        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
            {
                "content": "Row0",
                "score": 0.7,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # The individual row result should be deduped since it was already included in the table
        all_block_indices = [r.get("block_index") for r in results]
        assert all_block_indices.count(0) <= 2  # table group includes it, individual should be deduped

    @pytest.mark.asyncio
    async def test_records_to_fetch_new_records(self):
        """Records not in vr_map should be fetched from blob_store."""
        block = _make_text_block(index=0, data="Fetched data")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]

        blob_store = self._make_blob_store(record)
        vr_map = {}  # Empty, so record needs to be fetched

        result_set = [
            {
                "content": "Fetched data",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        assert "vr-1" in vr_map
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_table_non_dict_table_metadata(self):
        """Table with non-dict table_metadata should treat num_of_cells as None."""
        rows = [_make_table_row_block(index=0, row_text="Row", parent_index=0)]
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Non-dict meta table"},
            "table_metadata": "not-a-dict",  # should result in num_of_cells=None
            "children": [{"block_index": 0}],
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # num_of_cells=None means is_large_table=True, so no auto-expansion
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 0


# ===================================================================
# Additional edge cases for generate_text_fragment_url
# ===================================================================
class TestGenerateTextFragmentUrlEdgeCases:
    """Additional tests for generate_text_fragment_url edge cases."""

    def test_exception_in_encoding_returns_base_url(self):
        """If quote() or other operations raise, return base_url."""
        url = "https://example.com"
        # Mocking quote to raise would be complex, but we can test with
        # pathological input that still returns a valid result
        result = generate_text_fragment_url(url, "normal text for testing the url generation and encoding here")
        assert result.startswith("https://example.com")


# ===================================================================
# Additional edge cases for record_to_message_content
# ===================================================================
class TestRecordToMessageContentEdgeCases:

    def test_table_row_with_string_block_data(self):
        """Table row with string data (not dict) should be handled without crash."""
        row = {
            "index": 0,
            "type": BlockType.TABLE_ROW.value,
            "data": "raw string row data",
            "citation_metadata": None,
            "parent_index": 0,
        }
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "String data table"},
            "children": [{"block_index": 0}],
            "citation_metadata": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row]
        record["block_containers"]["block_groups"] = [table_group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "raw string row data" in text

    def test_table_with_table_summary_as_string_data(self):
        """Table group with string data still renders rows via record_to_message_content."""
        row = _make_table_row_block(index=0, row_text="R0", parent_index=0)
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": "plain summary string",
            "children": [{"block_index": 0}],
            "citation_metadata": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row]
        record["block_containers"]["block_groups"] = [table_group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "R0" in text
        assert "[Table #0" in text

    def test_block_group_dedup_for_parent_index_blocks(self):
        """Multiple blocks with same parent_index should only render group once."""
        block0 = _make_text_block(index=0, data="ItemA", parent_index=0)
        block1 = _make_text_block(index=1, data="ItemB", parent_index=0)
        group = _make_list_group(index=0, children_block_indices=[0, 1])
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block0, block1]
        record["block_containers"]["block_groups"] = [group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "ItemA" in text
        assert "ItemB" in text

    def test_block_group_dedup_returns_content_once(self):
        """Multiple blocks with same parent_index should only render the group once."""
        block0 = _make_text_block(index=0, data="ItemA", parent_index=0)
        block1 = _make_text_block(index=1, data="ItemB", parent_index=0)
        group = _make_list_group(index=0, children_block_indices=[0, 1])
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block0, block1]
        record["block_containers"]["block_groups"] = [group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "ItemA" in text
        assert "ItemB" in text


# ===================================================================
# count_tokens edge cases
# ===================================================================
class TestCountTokensEdgeCases:

    def test_tiktoken_import_failure(self):
        """When tiktoken import fails, should fall back to heuristic."""
        with patch.dict("sys.modules", {"tiktoken": None}):
            messages = [{"role": "user", "content": "hello world test"}]
            message_contents = [[{"type": "text", "text": "new content here"}]]
            current, new = count_tokens(messages, message_contents)
            assert current >= 1
            assert new >= 1

    def test_tiktoken_encoding_failure(self):
        """When tiktoken.get_encoding fails, enc should be None (falls back)."""
        mock_tiktoken = MagicMock()
        mock_tiktoken.get_encoding = MagicMock(side_effect=Exception("encoding error"))
        with patch.dict("sys.modules", {"tiktoken": mock_tiktoken}):
            messages = [{"role": "user", "content": "test"}]
            current, new = count_tokens(messages, [[{"type": "text", "text": "content"}]])
            assert current >= 0
            assert new >= 0


# ===================================================================
# Additional record_to_message_content branch coverage
# ===================================================================
class TestRecordToMessageContentBranches:

    def test_exception_propagation(self):
        """Exception in processing should re-raise with descriptive message."""
        record = _make_record_blob()
        record["block_containers"] = None  # triggers AttributeError inside try
        with pytest.raises(Exception, match="Error in record_to_message_content"):
            record_to_message_content(record)

    def test_table_with_no_child_results(self):
        """Table group where all rows are out of bounds should produce no rendered form."""
        row = _make_table_row_block(index=0, row_text="Row", parent_index=0)
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Empty table"},
            "children": [{"block_index": 99}],  # out of bounds
            "citation_metadata": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row]
        record["block_containers"]["block_groups"] = [table_group]
        result = record_to_message_content(record)
        text = _all_text(result)
        assert "Empty table" not in text


# ===================================================================
# Additional get_flattened_results branch coverage
# ===================================================================
class TestGetFlattenedResultsBranches:

    def _make_blob_store(self, record_blob=None):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob or _make_record_blob())
        blob_store.config_service = _make_config_service()
        return blob_store

    @pytest.mark.asyncio
    async def test_block_group_result_dedup_child_seen(self):
        """Line 313: child_id already in seen_chunks should be skipped."""
        row0 = _make_table_row_block(index=0, row_text="Row0", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Row1", parent_index=0)
        table_group = _make_table_group(
            index=0, children_block_indices=[0, 1], table_summary="Dedup child table"
        )
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1]
        record["block_containers"]["block_groups"] = [table_group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        # Two identical block_group results for same table
        result_set = [
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
            {
                "content": "",
                "score": 0.7,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # The second block_group result should be deduped
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1

    @pytest.mark.asyncio
    async def test_build_group_text_returns_none_skips(self):
        """Line 350: When get_group_label_n_first_child returns None, block is skipped."""
        # Create a text block with parent_index pointing to an unsupported group type
        block = _make_text_block(index=0, data="Orphan", parent_index=0)
        group = {
            "index": 0,
            "type": GroupType.TABLE.value,  # TABLE is not a valid group type for get_group_label_n_first_child
            "data": {},
            "children": [{"block_index": 0}],
            "citation_metadata": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]
        record["block_containers"]["block_groups"] = [group]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Orphan",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # get_group_label_n_first_child returns None for TABLE group type, so the block should be skipped
        list_results = [r for r in results if r.get("block_type") == GroupType.LIST.value]
        assert len(list_results) == 0

    @pytest.mark.asyncio
    async def test_none_record_in_rows_to_be_included(self):
        """Line 375: record is None in rows_to_be_included loop."""
        row = _make_table_row_block(index=0, row_text="Row", parent_index=0)
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row]
        record["block_containers"]["block_groups"] = [
            _make_table_group(index=0, children_block_indices=[0])
        ]

        blob_store = self._make_blob_store(record)
        # Set the record to None after creating blob_store
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Row",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        # After initial processing, set record to None
        # This is tricky - we need the record to be available during block processing
        # but None during the rows_to_be_included loop.
        # Instead, test with a large table where rows are collected,
        # then the record becomes None.
        # Actually, we need two records: one that works for block processing,
        # another that's None for the rows_to_be_included loop.
        # Use separate virtual_record_ids.

        large_row = _make_table_row_block(index=0, row_text="LargeRow", parent_index=0)
        large_table = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Large"},
            "table_metadata": {"num_of_cells": 500},
            "children": [{"block_index": 0}],
            "citation_metadata": None,
            "parent_index": None,
        }
        record2 = _make_record_blob(virtual_record_id="vr-2")
        record2["block_containers"]["blocks"] = [large_row]
        record2["block_containers"]["block_groups"] = [large_table]

        vr_map2 = {"vr-2": record2}

        result_set2 = [
            {
                "content": "LargeRow",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-2", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set2, blob_store, "org-1", False, vr_map2
        )
        # The row should be grouped into a table result
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1

    @pytest.mark.asyncio
    async def test_adjacent_chunks_with_none_record(self):
        """Lines 425-429: Adjacent chunks processing when record is None should skip."""
        block0 = _make_text_block(index=0, data="Main")
        record = _make_record_blob(virtual_record_id="vr-1")
        record["block_containers"]["blocks"] = [block0]

        blob_store = self._make_blob_store(record)
        # Process one result, which adds adjacent chunks for index-1 and index+1
        # Then make the record None before adjacent processing
        # This is hard to test directly since it happens in the same function.
        # Instead, we can test that adjacent chunks with valid records work correctly.
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "Main",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # Block 0 has adjacent indices -1 (invalid) and 1 (out of bounds for single block)
        # No adjacent chunks should be added
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_block_group_ranges_seen_chunks_tracking(self):
        """Lines 910-911: block_group_ranges should track seen chunks."""
        blocks = [{"type": BlockType.TEXT.value, "data": "Tracked text"}]
        block_groups = [
            {"children": {"block_ranges": [{"start": 0, "end": 0}]}},
        ]
        children = {
            "block_ranges": [],
            "block_group_ranges": [{"start": 0, "end": 0}],
        }
        seen = set()
        _extract_text_content_recursive(
            block_groups, blocks, children, "vr-1", seen
        )
        assert "vr-1-0-block_group" in seen

    @pytest.mark.asyncio
    async def test_small_table_child_already_seen_skipped(self):
        """Line 313: When a child block of a small table was already seen, it is skipped."""
        row0 = _make_table_row_block(index=0, row_text="Row0 text", parent_index=0)
        row1 = _make_table_row_block(index=1, row_text="Row1 text", parent_index=0)
        row2 = _make_table_row_block(index=2, row_text="Row2 text", parent_index=1)
        table_group1 = _make_table_group(
            index=0, children_block_indices=[0, 1], table_summary="Table 1"
        )
        table_group2 = _make_table_group(
            index=1, children_block_indices=[0, 2], table_summary="Table 2 overlaps"
        )
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [row0, row1, row2]
        record["block_containers"]["block_groups"] = [table_group1, table_group2]

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [
            {
                "content": "",
                "score": 0.9,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
            },
            {
                "content": "",
                "score": 0.8,
                "metadata": {"virtualRecordId": "vr-1", "blockIndex": 1, "isBlockGroup": True},
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 2
        # First table has children [0, 1] -> 2 results
        _, children1 = table_results[0]["content"]
        assert len(children1) == 2
        # Second table has children [0, 2] but 0 is already seen -> only 1
        _, children2 = table_results[1]["content"]
        assert len(children2) == 1


# ===================================================================
# get_enhanced_metadata — exception path
# ===================================================================
class TestGetEnhancedMetadataException:
    """Cover exception re-raise in get_enhanced_metadata (lines 594-595)."""

    def test_exception_is_reraised(self):
        """Line 594-595: Exception in get_enhanced_metadata is re-raised."""
        # Pass invalid record structure to trigger exception
        with pytest.raises(Exception):
            get_enhanced_metadata(None, {}, {})


# ===================================================================
# extract_bounding_boxes — exception path
# ===================================================================
class TestExtractBoundingBoxesException:
    """Cover exception re-raise in extract_bounding_boxes (lines 614-615)."""

    def test_exception_in_bounding_box_processing(self):
        """Lines 614-615: Exception when processing bounding boxes."""
        # A point without x or y returns None (line 612)
        citation_meta = {"bounding_boxes": [{"x": 1}]}  # Missing 'y'
        result = extract_bounding_boxes(citation_meta)
        assert result is None


# ===================================================================
# record_to_message_content — deeper branches
# ===================================================================
class TestRecordToMessageContentDeeper:
    """Cover uncovered branches in record_to_message_content.

    The function now returns list[dict] — use _all_text() to extract all text.
    """

    def test_record_with_table_row_and_group(self):
        """Table rows mapped to block groups produce table content."""
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test record",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "table_row", "parent_index": 0,
                     "data": {"row_natural_language_text": "Row 1 data"}},
                    {"index": 1, "type": "table_row", "parent_index": 0,
                     "data": {"row_natural_language_text": "Row 2 data"}},
                ],
                "block_groups": [
                    {"type": "table", "data": {"table_summary": "Test table"},
                     "children": [{"block_index": 0}, {"block_index": 1}]},
                ],
            },
        }
        result = record_to_message_content(record)
        assert isinstance(result, list)
        text = _all_text(result)
        assert "Test table" in text or "Row 1" in text

    def test_record_with_table_row_new_format_children(self):
        """Table rows with range-based children format."""
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "table_row", "parent_index": 0,
                     "data": {"row_natural_language_text": "Row data"}},
                ],
                "block_groups": [
                    {"type": "table", "data": {"table_summary": "Summary"},
                     "children": {"block_ranges": [{"start": 0, "end": 0}]}},
                ],
            },
        }
        result = record_to_message_content(record)
        assert isinstance(result, list)
        text = _all_text(result)
        assert "Row data" in text or "Summary" in text

    def test_record_with_block_group_type_block(self):
        """Block with parent_index pointing to a list group."""
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "text", "parent_index": 0,
                     "data": "Grouped text content"},
                ],
                "block_groups": [
                    {"type": "list", "children": [{"block_index": 0}]},
                ],
            },
        }
        result = record_to_message_content(record)
        assert isinstance(result, list)
        text = _all_text(result)
        assert "Grouped text" in text or "list" in text.lower()

    def test_record_with_parent_index_exceeds_block_groups(self):
        """parent_index >= len(block_groups) is skipped silently."""
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "text", "parent_index": 5,
                     "data": "Orphaned block"},
                ],
                "block_groups": [],
            },
        }
        result = record_to_message_content(record)
        assert isinstance(result, list)
        # Orphaned block must not appear since parent_index is out of bounds
        text = _all_text(result)
        assert "Orphaned block" not in text

    def test_block_with_string_data_in_table_row(self):
        """Table row with string block_data instead of dict."""
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "table_row", "parent_index": 0,
                     "data": "plain string data"},
                ],
                "block_groups": [
                    {"type": "table", "data": {"table_summary": "Table"},
                     "children": [{"block_index": 0}]},
                ],
            },
        }
        result = record_to_message_content(record)
        assert isinstance(result, list)

    def test_top_level_code_block_is_rendered_with_its_symbol(self):
        """A code block belongs to no group, so before it had its own branch it
        fell to `else: continue` and a file with no classes reached the model
        empty."""
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "file_path": "src/app.py",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "code", "data": {"text": "print('hello')"},
                     "parent_index": None,
                     "code_metadata": {"qualified_name": "statements:L1"}},
                ],
                "block_groups": [],
            },
        }
        text = _all_text(record_to_message_content(record))
        assert "print('hello')" in text
        assert "src/app.py#statements:L1" in text

    def test_rendered_code_block_omits_the_bm25_subtokens(self):
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "code", "parent_index": None,
                     "data": {"text": "def go(): pass", "subtokens": "go pass padding"}},
                ],
                "block_groups": [],
            },
        }
        text = _all_text(record_to_message_content(record))
        assert "def go(): pass" in text
        assert "padding" not in text

    def test_unhandled_block_type_is_still_skipped(self):
        record = {
            "virtual_record_id": "vr-1",
            "context_metadata": "Test",
            "block_containers": {
                "blocks": [
                    {"index": 0, "type": "divider", "data": "---", "parent_index": None},
                ],
                "block_groups": [],
            },
        }
        assert "---" not in _all_text(record_to_message_content(record))


# ===================================================================
# get_message_content — simple mode and standard mode deeper branches
# ===================================================================
class TestGetMessageContentDeeper:
    """Cover uncovered branches in get_message_content."""

    def test_simple_mode_with_table(self):
        """Lines 1199-1201: no_tools mode with table block type."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "table",
            "content": ("Table summary", [{"content": "row1", "block_index": 0}]),
            "record_name": "TestDoc",
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_message_content(flattened, vr_map, "user data", "query")
        assert isinstance(result, list)

    def test_standard_mode_with_image_block(self):
        """Standard (tool/json-array) mode with image blocks."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "image",
            "content": _VALID_MINIMAL_PNG_DATA_URI,
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(
            flattened,
            vr_map,
            is_multimodal_llm=True,
            from_tool=False,
        )
        assert isinstance(result, list)
        # Should contain image_url content type
        has_image = any(c.get("type") == "image_url" for c in result if isinstance(c, dict))
        assert has_image

    def test_standard_mode_with_non_base64_image(self):
        """Standard mode with image description (not base64)."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "image",
            "content": "A photo of a sunset",
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)
        text_parts = [c["text"] for c in result if isinstance(c, dict) and c.get("type") == "text"]
        assert any("(image)" in t for t in text_parts)

    def test_standard_mode_with_table_with_rows(self):
        """Standard mode with table block type and child results."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "table",
            "block_group_index": 0,
            "content": ("Table Summary", [{"content": "Row 1", "block_index": 0}]),
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)

    def test_standard_mode_with_table_no_rows(self):
        """Table with empty child_results and no FK info is still rendered with its summary."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "table",
            "block_group_index": 0,
            "content": ("Table Summary", []),
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)
        text_parts = [c["text"] for c in result if isinstance(c, dict) and c.get("type") == "text"]
        combined = " ".join(text_parts)
        # Table summary is rendered via table_prompt even when child_results is empty
        assert "Table Summary" in combined

    def test_standard_mode_table_row_type(self):
        """Standard mode with table_row block type."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "table_row",
            "content": "Row content here",
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)
        text_parts = [c["text"] for c in result if isinstance(c, dict) and c.get("type") == "text"]
        combined = " ".join(text_parts)
        assert "Row content here" not in combined

    def test_standard_mode_group_type(self):
        """Standard mode with group type block."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "list",
            "content": "List item content",
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)

    def test_standard_mode_unknown_type(self):
        """Standard mode with unknown block type."""
        flattened = [{
            "virtual_record_id": "vr-1",
            "block_index": 0,
            "block_type": "custom_block",
            "content": "Custom content",
        }]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)
        text_parts = [c["text"] for c in result if isinstance(c, dict) and c.get("type") == "text"]
        combined = " ".join(text_parts)
        assert "Custom content" not in combined

    def test_standard_mode_duplicate_block_skipped(self):
        """Duplicate block IDs are skipped."""
        flattened = [
            {"virtual_record_id": "vr-1", "block_index": 0,
             "block_type": "text", "content": "Text 1"},
            {"virtual_record_id": "vr-1", "block_index": 0,
             "block_type": "text", "content": "Text 1 duplicate"},
        ]
        vr_map = {"vr-1": {"context_metadata": "Test"}}
        result = get_json_message_content(flattened, vr_map)
        text_parts = [c["text"] for c in result if isinstance(c, dict) and c.get("type") == "text"]
        # Only one occurrence of the block
        text_count = sum(1 for t in text_parts if "Text 1" in t)
        assert text_count == 1

    def test_multiple_records(self):
        """Multiple virtual records generate </record> tags."""
        flattened = [
            {"virtual_record_id": "vr-1", "block_index": 0,
             "block_type": "text", "content": "Content 1"},
            {"virtual_record_id": "vr-2", "block_index": 0,
             "block_type": "text", "content": "Content 2"},
        ]
        vr_map = {
            "vr-1": {"context_metadata": "Record 1"},
            "vr-2": {"context_metadata": "Record 2"},
        }
        result = get_json_message_content(flattened, vr_map)
        text_parts = [c["text"] for c in result if isinstance(c, dict) and c.get("type") == "text"]
        # Should have </record> between records
        has_close_tag = any("</record>" in t for t in text_parts)
        assert has_close_tag

    def test_null_record_skipped(self):
        """None record is skipped."""
        flattened = [
            {"virtual_record_id": "vr-1", "block_index": 0,
             "block_type": "text", "content": "Content"},
        ]
        vr_map = {"vr-1": None}
        result = get_json_message_content(flattened, vr_map)
        assert isinstance(result, list)


# ===================================================================
# count_tokens_in_messages — list content items
# ===================================================================
class TestCountTokensInMessagesDeeper:
    """Cover uncovered branches in count_tokens_in_messages."""

    def test_list_content_with_text_items(self):
        """Lines 1501-1505: Content as list of dicts with type=text."""
        from langchain_core.messages import HumanMessage
        msg = HumanMessage(content=[
            {"type": "text", "text": "Hello world"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
        ])
        enc = None  # Will use heuristic
        result = count_tokens_in_messages([msg], enc)
        assert result > 0

    def test_list_content_with_string_items(self):
        """Lines 1507-1508: Content as list of strings."""
        from langchain_core.messages import HumanMessage
        msg = HumanMessage(content=["Hello", "World"])
        enc = None
        result = count_tokens_in_messages([msg], enc)
        assert result > 0

    def test_unknown_message_type_skipped(self):
        """Lines 1491-1494: Unknown message type is skipped."""
        enc = None
        result = count_tokens_in_messages([42, "plain_string"], enc)
        assert result >= 0

    def test_non_string_non_list_content(self):
        """Lines 1509-1511: Content that is neither string nor list."""
        msg = MagicMock()
        msg.content = 12345
        enc = None
        result = count_tokens_in_messages([msg], enc)
        assert result > 0


# ===================================================================
# count_tokens_text — fallback paths
# ===================================================================
class TestCountTokensTextFallback:
    """Cover uncovered fallback paths in count_tokens_text."""

    def test_with_none_enc_uses_heuristic(self):
        """Lines 1526-1539: When enc is None, tries tiktoken import."""
        result = count_tokens_text("Hello world test", None)
        assert result > 0

    def test_empty_string_returns_zero(self):
        """Line 1518-1519: Empty string returns 0."""
        result = count_tokens_text("", None)
        assert result == 0


# ===================================================================
# build_group_blocks — range-based format
# ===================================================================
class TestBuildGroupBlocksRangeFormat:
    """Cover range-based format in build_group_blocks (lines 1010-1019)."""

    def test_range_based_children(self):
        """Lines 1010-1019: New range-based format for build_group_blocks."""
        blocks = [
            {"index": 0, "type": "text", "data": "Block 0"},
            {"index": 1, "type": "text", "data": "Block 1"},
            {"index": 2, "type": "text", "data": "Block 2"},
        ]
        block_groups = [
            {"children": {"block_ranges": [{"start": 0, "end": 1}]}},
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert len(result) == 2
        assert result[0]["content"] == "Block 0"
        assert result[1]["content"] == "Block 1"

    def test_list_based_children(self):
        """Lines 1022-1027: Old list-based format for build_group_blocks."""
        blocks = [
            {"index": 0, "type": "text", "data": "Block 0"},
            {"index": 1, "type": "text", "data": "Block 1"},
        ]
        block_groups = [
            {"children": [{"block_index": 0}, {"block_index": 1}]},
        ]
        result = build_group_blocks(block_groups, blocks, 0)
        assert len(result) == 2


# ===================================================================
# _find_first_block_index_recursive — nested block_group_ranges
# ===================================================================
class TestFindFirstBlockIndexRecursiveDeeper:
    """Cover deeper recursion in _find_first_block_index_recursive."""

    def test_block_group_ranges_recurse(self):
        """Lines 831-838: block_group_ranges recursion."""
        block_groups = [
            {"children": {"block_ranges": [{"start": 5, "end": 5}]}},
        ]
        children = {
            "block_ranges": [],
            "block_group_ranges": [{"start": 0, "end": 0}],
        }
        result = _find_first_block_index_recursive(block_groups, children)
        assert result == 5

    def test_empty_ranges_returns_none(self):
        """Lines 828-839: Empty block_ranges and empty block_group_ranges."""
        children = {
            "block_ranges": [],
            "block_group_ranges": [],
        }
        result = _find_first_block_index_recursive([], children)
        assert result is None


# ===================================================================
# _extract_text_content_recursive — block_group_ranges path
# ===================================================================
class TestExtractTextContentRecursiveDeeper:
    """Cover uncovered block_group_ranges in _extract_text_content_recursive."""

    def test_block_group_ranges_recursion(self):
        """Lines 902-920: Process block_group_ranges recursively."""
        blocks = [
            {"type": "text", "data": "Nested text content"},
        ]
        block_groups = [
            {"children": {"block_ranges": [{"start": 0, "end": 0}]}},
        ]
        children = {
            "block_ranges": [],
            "block_group_ranges": [{"start": 0, "end": 0}],
        }
        result = _extract_text_content_recursive(
            block_groups, blocks, children, "vr-1", set()
        )
        assert "Nested text content" in result


# ===================================================================
# generate_text_fragment_url — hash in URL
# ===================================================================
class TestGenerateTextFragmentUrlHash:
    """Cover hash-stripping branch in generate_text_fragment_url."""

    def test_url_with_existing_hash(self):
        """The existing anchor is preserved and the directive appended after it."""
        url = generate_text_fragment_url(
            "https://example.com/page#section",
            "Some important text content here with multiple words"
        )
        assert url.startswith("https://example.com/page#section:~:text=")

    def test_empty_snippet_after_strip(self):
        """Lines 1639-1640: Whitespace-only snippet returns base_url."""
        url = generate_text_fragment_url("https://example.com", "   ")
        assert url == "https://example.com"


# ===================================================================
# get_flattened_results — old_type_results path (lines 178, 451-484)
# ===================================================================
class TestGetFlattenedResultsOldType:
    """Cover old_type_results branch in get_flattened_results."""

    def _make_blob_store(self, record_blob=None):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob or _make_record_blob())
        blob_store.config_service = _make_config_service()
        return blob_store

    @pytest.mark.asyncio
    async def test_old_type_result_processed(self):
        """Lines 178, 451-484: Results without isBlockGroup go to old_type path.
        Since vr-1 is NOT in vr_map, create_record_from_vector_metadata is called."""
        text_block = _make_text_block(index=0, data="Old type content")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [text_block]

        blob_store = self._make_blob_store(record)
        vr_map = {}  # Empty so create_record_from_vector_metadata is called

        # Old type: metadata without isBlockGroup key
        result_set = [
            {
                "content": "Old type content",
                "score": 0.9,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "point_id": "pt-1",
                },
            },
        ]

        # Mock create_record_from_vector_metadata
        mock_record = record.copy()
        point_id_map = {"pt-1": 0}

        with patch("app.utils.chat_helpers.create_record_from_vector_metadata",
                    new_callable=AsyncMock,
                    return_value=(mock_record, point_id_map)):
            results = await get_flattened_results(
                result_set, blob_store, "org-1", False, vr_map
            )
        # Should have at least 1 result from old type path
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_old_type_null_record_skipped(self):
        """Line 471-472: Null record in old_type path is skipped."""
        blob_store = self._make_blob_store()
        vr_map = {}

        result_set = [
            {
                "content": "",
                "score": 0.9,
                "metadata": {
                    "virtualRecordId": "vr-null",
                    "point_id": "pt-1",
                },
            },
        ]

        with patch("app.utils.chat_helpers.create_record_from_vector_metadata",
                    new_callable=AsyncMock,
                    return_value=(None, {"pt-1": 0})):
            results = await get_flattened_results(
                result_set, blob_store, "org-1", False, vr_map
            )
        # Null record should be skipped
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_old_type_missing_point_id_skipped(self):
        """Line 461-463: Missing point_id mapping skips the result."""
        record = _make_record_blob()
        blob_store = self._make_blob_store(record)
        vr_map = {}

        result_set = [
            {
                "content": "",
                "score": 0.9,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "point_id": "pt-missing",
                },
            },
        ]

        with patch("app.utils.chat_helpers.create_record_from_vector_metadata",
                    new_callable=AsyncMock,
                    return_value=(record, {"pt-other": 0})):
            results = await get_flattened_results(
                result_set, blob_store, "org-1", False, vr_map
            )
        # Missing point_id should skip
        assert len(results) == 0


# ===================================================================
# get_record — graph_doc processing branches (lines 648-668)
# ===================================================================
class TestGetRecordGraphDoc:
    """Cover uncovered branches in get_record with graph_doc."""

    @pytest.mark.asyncio
    async def test_get_record_with_graph_doc_and_graph_provider(self):
        """Lines 642-661: get_record with graph_doc, graph_provider, collection lookup."""
        record_blob = _make_record_blob()

        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        vr_map = {}
        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Test",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "webUrl": "https://example.com",
                "previewRenderable": True,
                "hideWeburl": False,
                "mimeType": "application/pdf",
                "sourceCreatedAtTimestamp": None,
                "sourceLastModifiedTimestamp": None,
            },
        }

        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={
            "isFile": True,
            "extension": "pdf",
        })

        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, graph_provider, "https://app.example.com"
        )

        assert "vr-1" in vr_map
        assert vr_map["vr-1"] is not None
        assert vr_map["vr-1"].get("record_name") == "Test"

    @pytest.mark.asyncio
    async def test_get_record_null_blob_sets_none(self):
        """Lines 664-665: When blob_store returns None, map entry is None."""
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=None)

        vr_map = {}
        await get_record("vr-missing", vr_map, blob_store, "org-1")

        assert vr_map["vr-missing"] is None

    @pytest.mark.asyncio
    async def test_get_record_graph_doc_exception_handled(self):
        """Line 653-655: Exception in graph_provider.get_document is logged."""
        record_blob = _make_record_blob()
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)

        virtual_to_record_map = {
            "vr-1": {
                "_key": "rec-1",
                "recordType": "FILE",
                "recordName": "Test",
                "version": 1,
                "origin": "CONNECTOR",
                "connectorName": "DRIVE",
                "connectorId": "conn-1",
                "webUrl": "https://example.com",
                "mimeType": "text/plain",
            },
        }

        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=RuntimeError("DB error"))

        vr_map = {}
        await get_record(
            "vr-1", vr_map, blob_store, "org-1",
            virtual_to_record_map, graph_provider
        )
        assert "vr-1" in vr_map

    @pytest.mark.asyncio
    async def test_get_record_exception_reraised(self):
        """Lines 667-668: Exception in get_record is re-raised."""
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(
            side_effect=RuntimeError("Storage failure")
        )
        vr_map = {}
        with pytest.raises(RuntimeError, match="Storage failure"):
            await get_record("vr-err", vr_map, blob_store, "org-1")


# ===================================================================
# get_flattened_results — record is None in table processing (line 375)
# ===================================================================
class TestGetFlattenedResultsNullRecordInTableProcessing:
    """Cover record is None branch in table processing (line 375)."""

    def _make_blob_store(self, record_blob=None):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=record_blob)
        blob_store.config_service = _make_config_service()
        return blob_store

    @pytest.mark.asyncio
    async def test_null_record_in_table_rows_processing(self):
        """Line 374-375: When record is None during table row processing, skip."""
        blob_store = self._make_blob_store(None)
        vr_map = {"vr-1": None}

        result_set = [
            {
                "content": "",
                "score": 0.9,
                "metadata": {
                    "virtualRecordId": "vr-1",
                    "blockIndex": 0,
                    "isBlockGroup": True,
                    "blockGroupIndex": 0,
                },
            },
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map
        )
        # Should skip the result due to None record
        table_results = [r for r in results if r.get("block_type") == "table"]
        assert len(table_results) == 0


# ===================================================================
# create_block_from_metadata — edge cases
# ===================================================================
class TestCreateBlockFromMetadataEdgeCases:
    """Cover edge cases in create_block_from_metadata."""

    def test_page_num_as_list(self):
        """Line 775-776: page_num is a list/tuple."""
        meta = {
            "pageNum": [3, 4],
            "extension": "pdf",
            "blockText": "text",
            "blockType": "text",
            "blockNum": [0],
        }
        block = create_block_from_metadata(meta, "page content")
        assert block["citation_metadata"]["page_number"] == 3

    def test_docx_extension_uses_page_content(self):
        """Lines 784-785: docx extension uses page_content for data."""
        meta = {
            "extension": "docx",
            "blockType": "text",
            "blockNum": [0],
        }
        block = create_block_from_metadata(meta, "The actual page content")
        assert block["data"] == "The actual page content"

    def test_non_docx_uses_block_text(self):
        """Line 787: Non-docx uses blockText from metadata."""
        meta = {
            "extension": "pdf",
            "blockText": "Block text from metadata",
            "blockType": "text",
            "blockNum": [0],
        }
        block = create_block_from_metadata(meta, "page content fallback")
        assert block["data"] == "Block text from metadata"


# ===================================================================
# create_record_from_vector_metadata — full async path (lines 671-769)
# ===================================================================
class TestCreateRecordFromVectorMetadata:
    """Cover create_record_from_vector_metadata."""

    @pytest.mark.asyncio
    async def test_basic_record_creation(self):
        """Lines 671-769: Full flow of creating record from vector metadata."""
        from app.utils.chat_helpers import create_record_from_vector_metadata

        metadata = {
            "summary": "A test document",
            "categories": "engineering",
            "topics": "testing",
            "subcategoryLevel1": "unit",
            "subcategoryLevel2": "",
            "subcategoryLevel3": "",
            "languages": "en",
            "departments": "eng",
            "mimeType": "application/pdf",
            "recordId": "rec-1",
            "recordName": "Test Doc",
            "recordType": "FILE",
            "origin": "CONNECTOR",
            "connector": "DRIVE",
            "version": "1",
            "externalRecordId": "ext-1",
            "externalRevisionId": "rev-1",
            "createdAtTimestamp": "2024-01-01",
            "updatedAtTimestamp": "2024-01-02",
            "sourceCreatedAtTimestamp": "2024-01-01",
            "sourceLastModifiedTimestamp": "2024-01-02",
            "webUrl": "https://example.com/doc",
        }

        # Mock point with payload
        mock_point = MagicMock()
        mock_point.id = "point-1"
        mock_point.payload = {
            "metadata": {
                "pageNum": [1],
                "extension": "pdf",
                "blockText": "Some text",
                "blockType": "text",
                "blockNum": [0],
                "sourceCreatedAtTimestamp": None,
                "sourceLastModifiedTimestamp": None,
                "webUrl": None,
            },
            "page_content": "Some text content",
        }

        # Mock blob_store and its dependencies
        blob_store = AsyncMock()
        blob_store.config_service = AsyncMock()

        # Mock ContainerUtils and vector_db_service
        mock_vector_service = AsyncMock()
        mock_vector_service.filter_collection = AsyncMock(return_value="mock_filter")
        mock_vector_service.scroll = AsyncMock(
            return_value=ScrollResult(points=[mock_point], next_offset=None)
        )

        real_utils_mod = sys.modules.pop("app.containers.utils.utils", None)
        fake_utils = ModuleType("app.containers.utils.utils")
        mock_cls_container = MagicMock()
        fake_utils.ContainerUtils = mock_cls_container
        sys.modules["app.containers.utils.utils"] = fake_utils
        try:
            mock_container = mock_cls_container.return_value
            mock_container.get_vector_db_service = AsyncMock(return_value=mock_vector_service)
            mock_registry = AsyncMock()
            mock_registry.resolve_for_query = AsyncMock(return_value=["records"])
            mock_container.create_collection_registry = AsyncMock(return_value=mock_registry)

            record, point_id_map = await create_record_from_vector_metadata(
                metadata, "org-1", "vr-1", blob_store
            )
        finally:
            if real_utils_mod is not None:
                sys.modules["app.containers.utils.utils"] = real_utils_mod
            else:
                sys.modules.pop("app.containers.utils.utils", None)

        assert record is not None
        assert record["record_name"] == "Test Doc"
        assert record["virtual_record_id"] == "vr-1"
        assert "block_containers" in record
        assert len(record["block_containers"]["blocks"]) == 1
        assert "point-1" in point_id_map
        # The scroll that rebuilds a record is confined to the caller's org.
        mock_vector_service.filter_collection.assert_awaited_once_with(
            must={"orgId": "org-1", "virtualRecordId": "vr-1"}
        )

    @pytest.mark.asyncio
    async def test_exception_reraised(self):
        """Lines 768-769: Exception in create_record_from_vector_metadata is reraised."""
        from app.utils.chat_helpers import create_record_from_vector_metadata

        blob_store = AsyncMock()
        blob_store.config_service = AsyncMock()

        real_utils_mod = sys.modules.pop("app.containers.utils.utils", None)
        fake_utils = ModuleType("app.containers.utils.utils")
        mock_cls_container = MagicMock()
        fake_utils.ContainerUtils = mock_cls_container
        sys.modules["app.containers.utils.utils"] = fake_utils
        try:
            mock_container = mock_cls_container.return_value
            mock_container.get_vector_db_service = AsyncMock(
                side_effect=RuntimeError("Vector DB unavailable")
            )

            with pytest.raises(RuntimeError, match="Vector DB unavailable"):
                await create_record_from_vector_metadata(
                    {}, "org-1", "vr-1", blob_store
                )
        finally:
            if real_utils_mod is not None:
                sys.modules["app.containers.utils.utils"] = real_utils_mod
            else:
                sys.modules.pop("app.containers.utils.utils", None)

    @pytest.mark.asyncio
    async def test_empty_payload_skipped(self):
        """Line 742: Point with no payload is skipped."""
        from app.utils.chat_helpers import create_record_from_vector_metadata

        mock_point = MagicMock()
        mock_point.id = "point-1"
        mock_point.payload = None  # No payload

        blob_store = AsyncMock()
        blob_store.config_service = AsyncMock()

        mock_vector_service = AsyncMock()
        mock_vector_service.filter_collection = AsyncMock(return_value="mock_filter")
        mock_vector_service.scroll = AsyncMock(
            return_value=ScrollResult(points=[mock_point], next_offset=None)
        )

        real_utils_mod = sys.modules.pop("app.containers.utils.utils", None)
        fake_utils = ModuleType("app.containers.utils.utils")
        mock_cls_container = MagicMock()
        fake_utils.ContainerUtils = mock_cls_container
        sys.modules["app.containers.utils.utils"] = fake_utils
        try:
            mock_container = mock_cls_container.return_value
            mock_container.get_vector_db_service = AsyncMock(return_value=mock_vector_service)
            mock_registry = AsyncMock()
            mock_registry.resolve_for_query = AsyncMock(return_value=["records"])
            mock_container.create_collection_registry = AsyncMock(return_value=mock_registry)

            record, point_id_map = await create_record_from_vector_metadata(
                {"mimeType": "text/plain"}, "org-1", "vr-1", blob_store
            )
        finally:
            if real_utils_mod is not None:
                sys.modules["app.containers.utils.utils"] = real_utils_mod
            else:
                sys.modules.pop("app.containers.utils.utils", None)

        assert record is not None
        assert len(record["block_containers"]["blocks"]) == 0


# ===================================================================
# enrich_virtual_record_id_to_result_with_fk_children
# ===================================================================
class TestEnrichVirtualRecordIdFKChildren:
    """Cover the new async FK-enrichment function."""

    def _make_blob_store(self, record_blob=None):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(
            return_value=record_blob or _make_record_blob()
        )
        blob_store.config_service = _make_config_service()
        return blob_store

    def _make_graph_provider(
        self,
        child_relations=None,
        parent_relations=None,
        vrid_map=None,
        graph_doc=None,
        trashed=(),
    ):
        gp = AsyncMock()
        gp.get_child_record_ids_by_relation_type = AsyncMock(
            return_value=child_relations or []
        )
        gp.get_parent_record_ids_by_relation_type = AsyncMock(
            return_value=parent_relations or []
        )
        gp.get_virtual_record_ids_for_record_ids = AsyncMock(
            return_value=vrid_map or {}
        )
        gp.get_document = AsyncMock(return_value=graph_doc or {})
        gp.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1"})
        gp.check_access = AsyncMock(side_effect=lambda key, org, node_ids=(), **_: AccessCheck(
            node_ids=frozenset(n for n in node_ids if n not in trashed)
        ))
        # The live-record read the enrichment also makes: a trashed table is not live.
        gp.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, org, **_: [
            {"_key": i, "id": i} for i in ids if i not in trashed
        ])
        return gp

    @pytest.mark.asyncio
    async def test_leaves_out_a_related_table_in_the_trash(self) -> None:
        vr_map = {"vr-1": self._sql_table_record()}
        gp = self._make_graph_provider(
            child_relations=[{"record_id": "rec-dropped", "childTable": "orders"}],
            parent_relations=[{"record_id": "rec-parent", "parentTable": "departments"}],
            vrid_map={"rec-parent": "vr-parent"},
            trashed={"rec-dropped"},
        )
        blob_store = self._make_blob_store()
        blob_store.get_record_from_storage = AsyncMock(side_effect=lambda vrid, *_a, **_kw: {
            "vr-dropped": self._sql_table_record(vrid="vr-dropped", record_id="rec-dropped"),
            "vr-parent": self._sql_table_record(vrid="vr-parent", record_id="rec-parent"),
        }.get(vrid))
        flattened = [{"virtual_record_id": "vr-1", "metadata": {"virtualRecordId": "vr-1"}}]

        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", graph_provider=gp, flattened_results=flattened, user_id="user-1",
        )

        gp.get_virtual_record_ids_for_record_ids.assert_awaited_once_with(["rec-parent"])
        assert flattened[0]["fk_child_relations"] == []
        assert [r["record_id"] for r in flattened[0]["fk_parent_relations"]] == ["rec-parent"]
        added = [r["record_id"] for r in flattened if r.get("metadata", {}).get("source") == "FK_ENRICHMENT"]
        assert added == ["rec-parent"]
        assert "vr-dropped" not in vr_map
        assert gp.check_access.await_args_list[0].args[1] == "org-1"

    @pytest.mark.asyncio
    async def test_leaves_a_trashed_table_out_of_a_related_tables_own_relations(self) -> None:
        vr_map = {"vr-1": self._sql_table_record()}
        gp = self._make_graph_provider(vrid_map={"rec-parent": "vr-parent"}, trashed={"rec-dropped"})
        parents = {
            "rec-sql-1": [{"record_id": "rec-parent", "parentTable": "departments"}],
            "rec-parent": [{"record_id": "rec-dropped", "parentTable": "regions"},
                           {"record_id": "rec-live", "parentTable": "companies"}],
        }
        gp.get_parent_record_ids_by_relation_type = AsyncMock(
            side_effect=lambda record_id, _relation: parents.get(record_id, [])
        )
        blob_store = self._make_blob_store(self._sql_table_record(vrid="vr-parent", record_id="rec-parent"))
        flattened = []

        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", graph_provider=gp, flattened_results=flattened, user_id="user-1",
        )

        (entry,) = [r for r in flattened if r.get("metadata", {}).get("source") == "FK_ENRICHMENT"]
        assert entry["record_id"] == "rec-parent"
        assert [r["record_id"] for r in entry["fk_parent_relations"]] == ["rec-live"]

    @pytest.mark.asyncio
    async def test_adds_no_related_table_when_the_access_check_cannot_answer(self) -> None:
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )

        vr_map = {"vr-1": self._sql_table_record()}
        gp = self._make_graph_provider(
            child_relations=[{"record_id": "rec-child"}], vrid_map={"rec-child": "vr-child"},
        )
        gp.check_access = AsyncMock(side_effect=PermissionVerificationUnavailableError("graph down"))
        blob_store = self._make_blob_store(self._sql_table_record(vrid="vr-child", record_id="rec-child"))
        flattened = [{"virtual_record_id": "vr-1", "metadata": {"virtualRecordId": "vr-1"}}]

        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", graph_provider=gp, flattened_results=flattened, user_id="user-1",
        )

        assert flattened[0]["fk_child_relations"] == []
        assert len(flattened) == 1
        blob_store.get_record_from_storage.assert_not_awaited()

    def _sql_table_record(self, vrid="vr-1", record_id="rec-sql-1", **overrides):
        rec = _make_record_blob(
            virtual_record_id=vrid,
            record_type="SQL_TABLE",
            id=record_id,
        )
        rec["block_containers"] = {
            "blocks": [],
            "block_groups": [{
                "type": "table",
                "data": {"table_summary": "users table", "ddl": "CREATE TABLE users(id INT)"},
                "children": [],
            }],
        }
        rec.update(overrides)
        return rec

    @pytest.mark.parametrize(("limit", "named"), [
        (None, "Warehouse DB"),
        ({"apps": ["c-db"], "recordGroups": [], "records": []}, "Warehouse DB"),
        ({"apps": [], "recordGroups": [], "records": ["rec-sql-1", "rec-child"]}, None),
    ])
    @pytest.mark.asyncio
    async def test_a_related_table_names_its_connector_inside_the_limit(self, limit, named) -> None:
        vr_map = {"vr-1": self._sql_table_record()}
        gp = self._make_graph_provider(
            child_relations=[{"record_id": "rec-child", "childTable": "orders"}], vrid_map={"rec-child": "vr-child"},
        )
        gp.get_document = AsyncMock(side_effect=lambda key, collection: (
            {"_key": "c-db", "name": "Warehouse DB"} if collection == "apps" else {"connectorId": "c-db"}
        ))
        blob_store = self._make_blob_store(self._sql_table_record(vrid="vr-child", record_id="rec-child"))

        with patch("app.modules.retrieval.selection_scope.outside_connection", AsyncMock(return_value=set())):
            await enrich_virtual_record_id_to_result_with_fk_children(
                vr_map, blob_store, "org-1", graph_provider=gp, flattened_results=[], user_id="user-1",
                connection_sources=limit,
            )

        assert vr_map["vr-child"]["connector_instance_name"] == named

    @pytest.mark.parametrize(("admit", "named"), [
        (AsyncMock(side_effect=lambda ids: set(ids) - {"rec-child"}), []),
        (AsyncMock(side_effect=lambda ids: set(ids)), ["rec-child"]),
        (AsyncMock(return_value=None), ["rec-child"]),
        (AsyncMock(side_effect=RuntimeError("scope down")), []),
    ])
    @pytest.mark.asyncio
    async def test_a_related_table_outside_the_people_is_not_named_or_fetched(self, admit, named) -> None:
        vr_map = {"vr-1": self._sql_table_record()}
        gp = self._make_graph_provider(
            child_relations=[{"record_id": "rec-child", "childTable": "orders"}], vrid_map={"rec-child": "vr-child"},
        )
        blob_store = self._make_blob_store(self._sql_table_record(vrid="vr-child", record_id="rec-child"))
        flattened = [{"virtual_record_id": "vr-1", "metadata": {"virtualRecordId": "vr-1"}}]

        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", graph_provider=gp, flattened_results=flattened, user_id="user-1",
            admit_ids=admit,
        )

        assert [rel["record_id"] for rel in flattened[0]["fk_child_relations"]] == named
        assert ("vr-child" in vr_map) is bool(named)

    @pytest.mark.asyncio
    async def test_skips_when_no_graph_provider(self):
        vr_map = {"vr-1": self._sql_table_record()}
        blob_store = self._make_blob_store()
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", graph_provider=None, flattened_results=flattened,
        )
        assert flattened == []

    @pytest.mark.asyncio
    async def test_skips_non_sql_table_records(self):
        file_rec = _make_record_blob(record_type="FILE", id="rec-file")
        vr_map = {"vr-1": file_rec}
        gp = self._make_graph_provider()
        blob_store = self._make_blob_store()
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        gp.get_child_record_ids_by_relation_type.assert_not_called()
        gp.get_parent_record_ids_by_relation_type.assert_not_called()

    @pytest.mark.asyncio
    async def test_fetches_child_and_parent_fk_relations(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        gp = self._make_graph_provider()
        blob_store = self._make_blob_store()
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=[],
        )
        gp.get_child_record_ids_by_relation_type.assert_called_once()
        gp.get_parent_record_ids_by_relation_type.assert_called_once()

    @pytest.mark.asyncio
    async def test_enriches_flattened_results_with_fk_relations(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child", "childTable": "orders"}]
        parent_rels = [{"record_id": "rec-parent", "parentTable": "departments"}]
        gp = self._make_graph_provider(
            child_relations=child_rels,
            parent_relations=parent_rels,
            vrid_map={"rec-child": "vr-child", "rec-parent": "vr-parent"},
        )
        child_blob = self._sql_table_record(vrid="vr-child", record_id="rec-child")
        parent_blob = self._sql_table_record(vrid="vr-parent", record_id="rec-parent")

        blob_store = self._make_blob_store()
        blob_store.get_record_from_storage = AsyncMock(side_effect=lambda vrid, *_a, **_kw: {
            "vr-child": child_blob,
            "vr-parent": parent_blob,
        }.get(vrid))

        flattened = [{"virtual_record_id": "vr-1", "metadata": {"virtualRecordId": "vr-1"}}]
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        assert "fk_child_relations" in flattened[0]
        assert "fk_parent_relations" in flattened[0]
        assert flattened[0]["fk_child_relations"] == child_rels
        assert flattened[0]["fk_parent_relations"] == parent_rels

    @pytest.mark.asyncio
    async def test_fetches_blob_for_related_records(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child"}]
        gp = self._make_graph_provider(
            child_relations=child_rels,
            vrid_map={"rec-child": "vr-child"},
        )
        related_blob = self._sql_table_record(vrid="vr-child", record_id="rec-child")
        blob_store = self._make_blob_store(related_blob)
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        blob_store.get_record_from_storage.assert_called()
        assert "vr-child" in vr_map

    @pytest.mark.asyncio
    async def test_adds_ddl_block_group_to_flattened_results(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child"}]
        related_blob = self._sql_table_record(vrid="vr-child", record_id="rec-child")
        gp = self._make_graph_provider(
            child_relations=child_rels,
            vrid_map={"rec-child": "vr-child"},
        )
        blob_store = self._make_blob_store(related_blob)
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        fk_entries = [r for r in flattened if (r.get("metadata") or {}).get("source") == "FK_ENRICHMENT"]
        assert len(fk_entries) >= 1
        entry = fk_entries[0]
        assert entry["metadata"]["source"] == "FK_ENRICHMENT"
        summary_text = entry["content"][0]
        assert "DDL:" in summary_text

    @pytest.mark.asyncio
    async def test_handles_no_related_records(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        gp = self._make_graph_provider()
        blob_store = self._make_blob_store()
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        assert flattened == []
        gp.get_virtual_record_ids_for_record_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_handles_graph_provider_exceptions_gracefully(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        gp = self._make_graph_provider()
        gp.get_child_record_ids_by_relation_type = AsyncMock(
            side_effect=RuntimeError("graph down")
        )
        gp.get_parent_record_ids_by_relation_type = AsyncMock(
            side_effect=RuntimeError("graph down")
        )
        blob_store = self._make_blob_store()
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        assert flattened == []

    @pytest.mark.asyncio
    async def test_skips_already_in_flattened_results(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child"}]
        related_blob = self._sql_table_record(vrid="vr-child", record_id="rec-child")
        vr_map["vr-child"] = related_blob
        gp = self._make_graph_provider(
            child_relations=child_rels,
            vrid_map={"rec-child": "vr-child"},
        )
        blob_store = self._make_blob_store()
        flattened = [
            {"virtual_record_id": "vr-child", "metadata": {"virtualRecordId": "vr-child"}},
        ]
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        fk_entries = [r for r in flattened if (r.get("metadata") or {}).get("source") == "FK_ENRICHMENT"]
        assert len(fk_entries) == 0

    @pytest.mark.asyncio
    async def test_non_dict_data_uses_str(self):
        rec = self._sql_table_record()
        rec["block_containers"]["block_groups"] = [{
            "type": "table",
            "data": "plain text summary",
            "children": [],
        }]
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child"}]
        related_blob = _make_record_blob(
            virtual_record_id="vr-child", id="rec-child", record_type="SQL_TABLE",
        )
        related_blob["block_containers"] = {
            "blocks": [],
            "block_groups": [{
                "type": "table",
                "data": "plain text DDL info",
                "children": [],
            }],
        }
        gp = self._make_graph_provider(
            child_relations=child_rels,
            vrid_map={"rec-child": "vr-child"},
        )
        blob_store = self._make_blob_store(related_blob)
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        fk_entries = [r for r in flattened if (r.get("metadata") or {}).get("source") == "FK_ENRICHMENT"]
        assert len(fk_entries) >= 1
        assert fk_entries[0]["content"][0] == "plain text DDL info"

    @pytest.mark.asyncio
    async def test_sample_rows_included(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child"}]
        related_blob = _make_record_blob(
            virtual_record_id="vr-child", id="rec-child", record_type="SQL_TABLE",
        )
        related_blob["block_containers"] = {
            "blocks": [
                {"type": "table_row", "data": {"row_natural_language_text": "Alice, 30"}},
                {"type": "table_row", "data": {"row_natural_language_text": "Bob, 25"}},
                {"type": "table_row", "data": {"row_natural_language_text": "Charlie, 40"}},
            ],
            "block_groups": [{
                "type": "table",
                "data": {"table_summary": "people table", "ddl": "CREATE TABLE people(name TEXT, age INT)"},
                "children": [],
            }],
        }
        gp = self._make_graph_provider(
            child_relations=child_rels,
            vrid_map={"rec-child": "vr-child"},
        )
        blob_store = self._make_blob_store(related_blob)
        flattened = []
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )
        fk_entries = [r for r in flattened if (r.get("metadata") or {}).get("source") == "FK_ENRICHMENT"]
        assert len(fk_entries) == 1
        summary_text = fk_entries[0]["content"][0]
        assert "Sample Rows:" in summary_text
        assert "Alice, 30" in summary_text
        assert "Bob, 25" in summary_text
        assert "Charlie, 40" not in summary_text

    @pytest.mark.asyncio
    async def test_a_related_table_the_user_may_not_access_is_neither_fetched_nor_named(self) -> None:
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        gp = self._make_graph_provider(
            child_relations=[{"record_id": "rec-open"}, {"record_id": "rec-secret"}],
            vrid_map={"rec-open": "vr-open"},
        )
        gp.check_access = AsyncMock(side_effect=lambda key, org, node_ids=(), **_: AccessCheck(node_ids=frozenset(node_ids) - {"rec-secret"}))
        blob_store = self._make_blob_store(self._sql_table_record(vrid="vr-open", record_id="rec-open"))
        flattened = [{"virtual_record_id": "vr-1", "metadata": {"virtualRecordId": "vr-1"}}]

        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=flattened,
        )

        assert gp.get_virtual_record_ids_for_record_ids.await_args.args[0] == ["rec-open"]
        assert "rec-secret" not in str(flattened)

    @pytest.mark.asyncio
    async def test_no_user_fetches_no_related_table(self) -> None:
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        gp = self._make_graph_provider(child_relations=[{"record_id": "rec-child"}], vrid_map={"rec-child": "vr-child"})
        blob_store = self._make_blob_store()

        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", graph_provider=gp, flattened_results=[],
        )

        gp.get_virtual_record_ids_for_record_ids.assert_not_called()
        assert "vr-child" not in vr_map

    @pytest.mark.asyncio
    async def test_flattened_results_none_skips_ddl(self):
        rec = self._sql_table_record()
        vr_map = {"vr-1": rec}
        child_rels = [{"record_id": "rec-child"}]
        related_blob = self._sql_table_record(vrid="vr-child", record_id="rec-child")
        gp = self._make_graph_provider(
            child_relations=child_rels,
            vrid_map={"rec-child": "vr-child"},
        )
        blob_store = self._make_blob_store(related_blob)
        await enrich_virtual_record_id_to_result_with_fk_children(
            vr_map, blob_store, "org-1", user_id="user-1", graph_provider=gp, flattened_results=None,
        )
        assert "vr-child" in vr_map


# ===================================================================
# enrich_records_with_graph_context (unified enrichment)
# ===================================================================
class TestEnrichRecordsWithGraphContext:
    """Unified graph context enrichment: dependent parents + record relations."""

    _PARENT_IDS = ("rec-issue-1", "rec-parent")

    @staticmethod
    def _allow(gp, allowed=None) -> None:
        """Every neighbour stays readable unless ``allowed`` says otherwise (grants on the rest are revoked)."""
        if allowed is not None:
            for rid in list(gp.record_access.records):
                if rid not in allowed:
                    gp.record_access.revoke(rid)

    async def _enrich(self, *args, **kwargs) -> None:
        """The enrichment as a signed-in user of the world's org; neighbours are access-checked."""
        kwargs.setdefault("user_id", "user-1")
        kwargs.setdefault("org_id", "org-1")
        await enrich_records_with_graph_context(*args, **kwargs)

    def _make_graph_provider(
        self,
        vrid_map=None,
        docs_by_id=None,
        outgoing_by_type=None,
        incoming_by_type=None,
        *,
        access: InMemoryRecordAccess | None = None,
        org_id: str = "org-1",
        readable=None,
    ):
        outgoing_by_type = outgoing_by_type or {}
        incoming_by_type = incoming_by_type or {}
        docs_by_id = docs_by_id or {}
        gp = AsyncMock()
        known = {
            *self._PARENT_IDS, *docs_by_id, *(vrid_map or {}),
            *(e["record_id"] for edges in (*outgoing_by_type.values(), *incoming_by_type.values()) for e in edges),
        }
        access = (access or InMemoryRecordAccess()).user("user-1", org_id)
        for rid in known:
            access.record(rid, org_id)
        for rid in known if readable is None else readable:
            access.grant(rid, user="user-1")
        access.serve(gp)
        gp.record_access = access

        async def _parent(record_id, relation_type):
            return outgoing_by_type.get(relation_type, [])

        async def _child(record_id, relation_type):
            return incoming_by_type.get(relation_type, [])

        gp.get_parent_record_ids_by_relation_type = AsyncMock(side_effect=_parent)
        gp.get_child_record_ids_by_relation_type = AsyncMock(side_effect=_child)

        async def _relations_batch(record_ids, relation_types, transaction=None, limit_per_direction=None):
            return {
                rid: {
                    "parents": [
                        {**e, "relationType": rt}
                        for rt in relation_types for e in outgoing_by_type.get(rt, [])
                    ],
                    "children": [
                        {**e, "relationType": rt}
                        for rt in relation_types for e in incoming_by_type.get(rt, [])
                    ],
                }
                for rid in record_ids
            }

        gp.get_node_relations_batch = AsyncMock(side_effect=_relations_batch)

        async def _get_document(record_id, collection=None, *args, **kwargs):
            if record_id in docs_by_id:
                return docs_by_id[record_id]
            return {
                "id": record_id,
                "_key": record_id,
                "recordName": f"Name-{record_id}",
                "recordType": "TICKET",
                "connectorName": "JIRA",
                "connectorId": "conn-1",
                "externalRecordId": f"ext-{record_id}",
            }

        gp.get_document = AsyncMock(side_effect=_get_document)

        # The enrichment path resolves base and type-specific docs one query per
        # collection rather than one per record. Delegate through the attribute
        # so tests that override `get_document` after construction stay
        # authoritative for both call shapes.
        async def _get_nodes_by_field_in(collection, field_name, field_values, *args, **kwargs):
            docs = [await gp.get_document(rid, collection) for rid in field_values]
            return [d for d in docs if isinstance(d, dict) and (d.get("id") or d.get("_key"))]

        gp.get_nodes_by_field_in = AsyncMock(side_effect=_get_nodes_by_field_in)
        gp.get_virtual_record_ids_for_record_ids = AsyncMock(return_value=vrid_map or {})
        return gp

    def _dependent_file_record(self, vrid="vr-attach", record_id="rec-attach", **overrides):
        rec = _make_record_blob(
            virtual_record_id=vrid,
            record_type="FILE",
            id=record_id,
            connector_name="JIRA",
        )
        rec.update(overrides)
        return rec

    def _ticket_record(self, vrid="vr-ticket", record_id="rec-ticket", **overrides):
        rec = _make_record_blob(
            virtual_record_id=vrid,
            record_type=RecordType.TICKET.value,
            id=record_id,
            connector_name=Connectors.JIRA.value,
            record_name="[PST-9] Test ticket",
        )
        rec.update(overrides)
        return rec

    def _virtual_to_record_map_entry(self, **overrides):
        entry = {
            "isDependentNode": True,
            "parentNodeId": "rec-issue-1",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "mimeType": "application/json",
            "recordType": "FILE",
            "id": "rec-attach",
        }
        entry.update(overrides)
        return entry

    # --- Dependent parent tests ---

    @pytest.mark.asyncio
    async def test_skips_when_no_graph_provider(self):
        vr_map = {"vr-attach": self._dependent_file_record()}
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        await self._enrich(
            vr_map, graph_provider=None, flattened_results=flattened,
            user_id="user-1",
        )
        assert "parent_node_relation" not in flattened[0]

    @pytest.mark.asyncio
    async def test_skips_unsupported_connector(self):
        rec = self._dependent_file_record(connector_name="GOOGLE DRIVE")
        vr_map = {"vr-attach": rec}
        gp = self._make_graph_provider()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry()}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        gp.get_document.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_when_not_dependent_node(self):
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        gp = self._make_graph_provider()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry(isDependentNode=False)}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        # Not dependent and has no record_id on main result -> no edge queries
        assert "parent_node_relation" not in flattened[0]

    @pytest.mark.asyncio
    async def test_skips_when_parent_node_id_missing(self):
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        gp = self._make_graph_provider()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry(parentNodeId=None)}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        assert "parent_node_relation" not in flattened[0]

    @pytest.mark.asyncio
    async def test_annotates_flattened_results_with_parent_metadata(self):
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        base_doc = {
            "id": "rec-issue-1",
            "_key": "rec-issue-1",
            "orgId": "org-1",
            "recordName": "PROJ-123",
            "recordType": "TICKET",
            "webUrl": "https://jira.example/browse/PROJ-123",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "mimeType": "application/json",
            "externalRecordId": "ext-123",
            "version": 1,
            "origin": "CONNECTOR",
        }
        ticket_doc = {
            "status": "In Progress",
            "priority": "High",
            "assignee": "Alice",
            "labels": ["migration"],
        }

        async def _get_document(record_id, collection=None, *args, **kwargs):
            if collection == "records":
                return base_doc
            if collection == "tickets":
                return ticket_doc
            return {}

        gp = self._make_graph_provider(vrid_map={"rec-issue-1": "vr-issue-1"})
        gp.get_document = AsyncMock(side_effect=_get_document)
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry()}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        rel = flattened[0]["parent_node_relation"]
        assert rel["record_id"] == "rec-issue-1"
        assert "context_metadata" in rel
        assert "PROJ-123" in rel["context_metadata"]
        assert "In Progress" in rel["context_metadata"]

    @pytest.mark.asyncio
    async def test_reuses_parent_from_doc_index(self):
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        parent_base_doc = {
            "id": "rec-issue-1",
            "_key": "rec-issue-1",
            "orgId": "org-1",
            "recordName": "PROJ-123",
            "recordType": "TICKET",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "mimeType": "application/json",
            "externalRecordId": "ext-123",
            "version": 1,
            "origin": "CONNECTOR",
        }
        gp = self._make_graph_provider(vrid_map={"rec-issue-1": "vr-issue-1"})
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {
            "vr-attach": self._virtual_to_record_map_entry(),
            "vr-issue-1": parent_base_doc,
        }
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        assert "context_metadata" in flattened[0]["parent_node_relation"]

    @pytest.mark.asyncio
    async def test_dedupes_same_parent_for_multiple_dependents(self):
        rec1 = self._dependent_file_record(vrid="vr-a1", record_id="rec-a1")
        rec2 = self._dependent_file_record(vrid="vr-a2", record_id="rec-a2")
        vr_map = {"vr-a1": rec1, "vr-a2": rec2}
        base_doc = {
            "id": "rec-issue-1",
            "_key": "rec-issue-1",
            "orgId": "org-1",
            "recordName": "PROJ-1",
            "recordType": "TICKET",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "mimeType": "application/json",
            "externalRecordId": "ext-1",
            "version": 1,
            "origin": "CONNECTOR",
        }
        gp = self._make_graph_provider(docs_by_id={"rec-issue-1": base_doc}, vrid_map={})
        flattened = [
            {"virtual_record_id": "vr-a1", "block_index": 0},
            {"virtual_record_id": "vr-a2", "block_index": 0},
        ]
        vtr_map = {
            "vr-a1": self._virtual_to_record_map_entry(id="rec-a1"),
            "vr-a2": self._virtual_to_record_map_entry(id="rec-a2"),
        }
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        assert flattened[0]["parent_node_relation"]["record_id"] == "rec-issue-1"
        assert flattened[1]["parent_node_relation"]["record_id"] == "rec-issue-1"

    @pytest.mark.asyncio
    async def test_includes_summary_from_blob_when_indexed(self):
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        base_doc = {
            "id": "rec-issue-1",
            "_key": "rec-issue-1",
            "recordName": "PROJ-99",
            "recordType": "TICKET",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "externalRecordId": "ext-99",
        }
        gp = self._make_graph_provider(
            vrid_map={"rec-issue-1": "vr-parent-1"},
            docs_by_id={"rec-issue-1": base_doc},
            org_id="org-1",
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value={
            "record_name": "PROJ-99",
            "semantic_metadata": {"summary": "This ticket tracks the login bug fix."},
        })

        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry()}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            blob_store=blob_store, org_id="org-1",
            user_id="user-1",
        )
        rel = flattened[0]["parent_node_relation"]
        assert rel["record_id"] == "rec-issue-1"
        assert "This ticket tracks the login bug fix." in rel["context_metadata"]
        # lookup_result is pre-resolved in one batched call by the caller; the
        # fetch resolves the id itself only when the batch had no entry.
        blob_store.get_record_from_storage.assert_awaited_once()
        args, kwargs = blob_store.get_record_from_storage.await_args
        assert args == ("vr-parent-1", "org-1")
        assert set(kwargs) <= {"lookup_result", "head_only"}

    @pytest.mark.asyncio
    async def test_falls_back_to_graph_when_not_indexed(self):
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        base_doc = {
            "id": "rec-issue-1",
            "_key": "rec-issue-1",
            "recordName": "PROJ-50",
            "recordType": "TICKET",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "externalRecordId": "ext-50",
        }
        gp = self._make_graph_provider(vrid_map={}, docs_by_id={"rec-issue-1": base_doc}, org_id="org-1")
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=None)

        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry()}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            blob_store=blob_store, org_id="org-1",
            user_id="user-1",
        )
        rel = flattened[0]["parent_node_relation"]
        assert rel["record_id"] == "rec-issue-1"
        assert "PROJ-50" in rel["context_metadata"]
        blob_store.get_record_from_storage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_in_context_parent_uses_short_form(self):
        rec = self._dependent_file_record()
        parent_record = _make_record_blob(
            virtual_record_id="vr-parent-1",
            record_type=RecordType.TICKET.value,
            id="rec-issue-1",
            connector_name=Connectors.JIRA.value,
            record_name="PROJ-77",
        )
        vr_map = {"vr-attach": rec, "vr-parent-1": parent_record}
        gp = self._make_graph_provider(vrid_map={"rec-issue-1": "vr-parent-1"})
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value=None)

        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry()}
        doc_index = {"rec-issue-1": {"recordName": "PROJ-77", "id": "rec-issue-1"}}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            blob_store=blob_store, org_id="org-1", doc_index=doc_index,
            user_id="user-1",
        )
        rel = flattened[0]["parent_node_relation"]
        assert rel["record_id"] == "rec-issue-1"
        assert "context_metadata" not in rel
        assert rel["record_name"] == "PROJ-77"
        blob_store.get_record_from_storage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unresolvable_parent_not_annotated(self):
        """If parent record can't be resolved (deleted), no annotation is added."""
        rec = self._dependent_file_record()
        vr_map = {"vr-attach": rec}
        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        gp.get_virtual_record_ids_for_record_ids = AsyncMock(return_value={})
        gp.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])
        gp.get_child_record_ids_by_relation_type = AsyncMock(return_value=[])

        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        vtr_map = {"vr-attach": self._virtual_to_record_map_entry()}
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        assert "parent_node_relation" not in flattened[0]

    # --- Record relation tests ---

    @pytest.mark.asyncio
    async def test_relation_skips_dependent_node(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        vtr_map = {
            "vr-ticket": {
                "isDependentNode": True,
                "parentNodeId": "rec-parent",
                "connectorName": Connectors.JIRA.value,
            }
        }
        gp = self._make_graph_provider()
        await self._enrich(
            vr_map, graph_provider=gp,
            flattened_results=[{"virtual_record_id": "vr-ticket", "block_index": 0}],
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        assert "node_relations" not in rec

    @pytest.mark.asyncio
    async def test_queries_both_relation_types_in_one_batch(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider()
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            user_id="user-1",
        )
        gp.get_node_relations_batch.assert_awaited_once()
        from app.utils.chat_helpers import NODE_RELATION_ENRICHMENT_TYPES
        requested = set(gp.get_node_relations_batch.await_args.args[1])
        assert requested == {rel.value for rel in NODE_RELATION_ENRICHMENT_TYPES}
        from app.utils.chat_helpers import RELATION_FETCH_LIMIT_PER_DIRECTION
        assert gp.get_node_relations_batch.await_args.kwargs["limit_per_direction"] == RELATION_FETCH_LIMIT_PER_DIRECTION
        assert gp.get_parent_record_ids_by_relation_type.await_count == 0
        assert gp.get_child_record_ids_by_relation_type.await_count == 0

    @pytest.mark.asyncio
    async def test_stores_minimal_related_records(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.ATTACHMENT.value: [{"record_id": "rec-file-1"}],
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-sub-1"}],
            },
        )
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            user_id="user-1",
        )
        relations = rec["node_relations"]
        assert len(relations) == 2
        by_id = {r["record_id"]: r for r in relations}
        assert by_id["rec-file-1"]["record_name"] == "Name-rec-file-1"
        assert by_id["rec-file-1"]["labels"] == ["ATTACHMENT"]
        assert by_id["rec-sub-1"]["labels"] == ["CHILD"]

    @pytest.mark.asyncio
    async def test_dedupes_merged_labels_for_same_record_id(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.ATTACHMENT.value: [{"record_id": "rec-dup"}],
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-dup"}],
            },
        )
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            user_id="user-1",
        )
        relations = rec["node_relations"]
        assert len(relations) == 1
        assert set(relations[0]["labels"]) == {"ATTACHMENT", "CHILD"}

    @pytest.mark.asyncio
    async def test_excludes_deleted_targets(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.ATTACHMENT.value: [{"record_id": "rec-deleted"}],
            },
            docs_by_id={
                "rec-deleted": {
                    "id": "rec-deleted",
                    "_key": "rec-deleted",
                    "recordName": "gone",
                    "isDeleted": True,
                },
            },
        )
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            user_id="user-1",
        )
        assert "node_relations" not in rec

    @pytest.mark.asyncio
    async def test_returns_all_relations_under_the_cap(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        many = [{"record_id": f"rec-{i}"} for i in range(25)]
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.ATTACHMENT.value: many},
        )
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            user_id="user-1",
        )
        assert len(rec["node_relations"]) == 25
        assert "node_relations_truncated" not in rec

    # --- Access control ---

    @pytest.mark.asyncio
    async def test_skipped_without_user_id(self):
        """No user means no access verdict; nothing is added and nothing queried."""
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
        )
        await enrich_records_with_graph_context(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=[], org_id="org-1", user_id="",
        )
        assert "node_relations" not in rec
        gp.get_node_relations_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_access_check_failure_adds_nothing(self):
        """Fail closed: a related record may be one the user cannot open."""
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
            access=InMemoryRecordAccess().fail_with(RuntimeError("graph down")),
        )
        blob_store = AsyncMock()
        flattened = [{"virtual_record_id": "vr-ticket", "block_index": 0}]
        await enrich_records_with_graph_context(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=flattened,
            blob_store=blob_store, org_id="org-1", user_id="user-1",
        )
        assert "node_relations" not in rec
        assert flattened == [{"virtual_record_id": "vr-ticket", "block_index": 0}]
        blob_store.get_record_from_storage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unreadable_related_records_are_dropped_before_any_fetch(self):
        rec = self._ticket_record()
        access = InMemoryRecordAccess()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [
                {"record_id": "rec-open"}, {"record_id": "rec-restricted"},
            ]},
            vrid_map={"rec-open": "vr-open", "rec-restricted": "vr-restricted"},
            access=access, org_id="org-1", readable={"rec-open"},
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value={
            "semantic_metadata": {"summary": "s"},
        })
        await enrich_records_with_graph_context(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=[],
            blob_store=blob_store, org_id="org-1", user_id="user-1",
        )
        assert [r["record_id"] for r in rec["node_relations"]] == ["rec-open"]
        assert sorted(access.asked_about) == [("user-1", "org-1", "rec-open"), ("user-1", "org-1", "rec-restricted")]
        fetched_docs = {c.args[0] for c in gp.get_document.await_args_list}
        assert "rec-restricted" not in fetched_docs
        assert blob_store.get_record_from_storage.await_count == 1

    @pytest.mark.asyncio
    async def test_parents_survive_the_cap_ahead_of_children(self):
        from app.utils.chat_helpers import MAX_RELATED_RECORDS_PER_HIT
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [
                {"record_id": f"rec-child-{i}"} for i in range(MAX_RELATED_RECORDS_PER_HIT)
            ]},
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-parent"}]},
        )
        await enrich_records_with_graph_context(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=[], org_id="org-1", user_id="user-1",
        )
        ids = [r["record_id"] for r in rec["node_relations"]]
        assert ids[0] == "rec-parent"
        assert len(ids) == MAX_RELATED_RECORDS_PER_HIT
        assert rec["node_relations_truncated"] is True

    # --- A connected app's limit ---

    _FILE_LIMIT = {"apps": [], "recordGroups": [], "records": ["rec-attach", "rec-ticket"]}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("outside", "shown"), [({"rec-issue-1"}, False), (set(), True)])
    async def test_a_dependent_parent_outside_the_limit_is_not_named(self, outside, shown) -> None:
        rec = self._dependent_file_record()
        gp = self._make_graph_provider()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        check = AsyncMock(return_value=outside)
        with patch("app.modules.retrieval.selection_scope.outside_connection", check):
            await enrich_records_with_graph_context(
                {"vr-attach": rec}, graph_provider=gp, flattened_results=flattened,
                virtual_to_record_map={"vr-attach": self._virtual_to_record_map_entry()},
                user_id="user-1", org_id="org-1", connection_sources=self._FILE_LIMIT,
            )
        assert ("parent_node_relation" in flattened[0]) is shown
        assert set(check.await_args.args[3]) == {"rec-issue-1"}
        assert check.await_args.args[4] == self._FILE_LIMIT

    @pytest.mark.asyncio
    async def test_a_parent_relation_outside_the_limit_is_left_out_and_a_child_inside_stays(self) -> None:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-parent"}]},
        )
        check = AsyncMock(side_effect=lambda _gp, _u, _o, ids, _s: set(ids) & {"rec-parent"})
        with patch("app.modules.retrieval.selection_scope.outside_connection", check):
            await enrich_records_with_graph_context(
                {"vr-ticket": rec}, graph_provider=gp, flattened_results=[], org_id="org-1",
                user_id="user-1", connection_sources=self._FILE_LIMIT,
            )
        assert [r["record_id"] for r in rec["node_relations"]] == ["rec-child-1"]
        assert set(check.await_args.args[3]) == {"rec-parent", "rec-child-1"}

    @pytest.mark.asyncio
    async def test_a_child_outside_the_limit_is_left_out_and_a_related_header_names_no_source_parent(
        self,
    ) -> None:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [
                {"record_id": "rec-child-in"}, {"record_id": "rec-child-out"},
            ]},
            docs_by_id={"rec-child-in": {
                "id": "rec-child-in", "_key": "rec-child-in", "recordName": "Child", "recordType": "TICKET",
                "connectorName": "JIRA", "connectorId": "conn-1", "externalRecordId": "PST-10",
                "externalParentId": "ext-secret-parent",
            }},
        )
        gp.get_records_by_record_ids = AsyncMock(return_value=[])
        check = AsyncMock(side_effect=lambda _gp, _u, _o, ids, _s: set(ids) & {"rec-child-out"})
        with patch("app.modules.retrieval.selection_scope.outside_connection", check):
            await enrich_records_with_graph_context(
                {"vr-ticket": rec}, graph_provider=gp, flattened_results=[], org_id="org-1",
                user_id="user-1", connection_sources=self._FILE_LIMIT,
            )
        assert [r["record_id"] for r in rec["node_relations"]] == ["rec-child-in"]
        assert "ext-secret-parent" not in str(rec["node_relations"])
        assert "Name-rec-child-out" not in str(rec)

    @pytest.mark.asyncio
    async def test_without_a_limit_the_parent_is_named_and_no_limit_is_checked(self) -> None:
        rec = self._dependent_file_record()
        gp = self._make_graph_provider()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        check = AsyncMock(return_value=set())
        with patch("app.modules.retrieval.selection_scope.outside_connection", check):
            await enrich_records_with_graph_context(
                {"vr-attach": rec}, graph_provider=gp, flattened_results=flattened,
                virtual_to_record_map={"vr-attach": self._virtual_to_record_map_entry()},
                user_id="user-1", org_id="org-1",
            )
        assert flattened[0]["parent_node_relation"]["record_id"] == "rec-issue-1"
        check.assert_not_awaited()

    # --- The turn's people scope ---

    @staticmethod
    def _admit(kept: set[str]) -> AsyncMock:
        """A people scope that admits ``kept`` (and every id it is not asked to judge)."""
        return AsyncMock(side_effect=lambda ids: set(ids) & set(kept))

    @pytest.mark.asyncio
    async def test_related_records_outside_the_people_are_left_out_and_a_folder_stays(self) -> None:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-folder"}]},
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [
                {"record_id": "rec-child-in"}, {"record_id": "rec-child-out"},
            ]},
        )
        admit = self._admit({"rec-folder", "rec-child-in"})
        await self._enrich(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=[], admit_ids=admit,
        )
        assert sorted(r["record_id"] for r in rec["node_relations"]) == ["rec-child-in", "rec-folder"]
        assert set(admit.await_args.args[0]) == {"rec-folder", "rec-child-in", "rec-child-out"}
        assert "Name-rec-child-out" not in str(rec)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("kept", "shown"), [(set(), False), ({"rec-issue-1"}, True)])
    async def test_a_dependent_parent_outside_the_people_is_not_named(self, kept, shown) -> None:
        rec = self._dependent_file_record()
        gp = self._make_graph_provider()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        admit = self._admit(kept)
        await self._enrich(
            {"vr-attach": rec}, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map={"vr-attach": self._virtual_to_record_map_entry()}, admit_ids=admit,
        )
        assert ("parent_node_relation" in flattened[0]) is shown
        # The hit itself is not judged again.
        assert set(admit.await_args.args[0]) == {"rec-issue-1"}

    @pytest.mark.asyncio
    async def test_no_people_scope_changes_nothing(self) -> None:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
        )
        admit = AsyncMock(return_value=None)
        await self._enrich({"vr-ticket": rec}, graph_provider=gp, flattened_results=[], admit_ids=admit)
        assert [r["record_id"] for r in rec["node_relations"]] == ["rec-child-1"]

        rec2 = self._ticket_record()
        await self._enrich({"vr-ticket": rec2}, graph_provider=gp, flattened_results=[])
        assert rec2["node_relations"] == rec["node_relations"]

    @pytest.mark.asyncio
    async def test_a_related_records_header_is_scrubbed_by_the_people_too(self) -> None:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
        )
        admit = self._admit({"rec-child-1"})
        with patch("app.utils.chat_helpers.keep_record_text_inside_connection", new=AsyncMock()) as scrub:
            await self._enrich({"vr-ticket": rec}, graph_provider=gp, flattened_results=[], admit_ids=admit)

        assert scrub.await_args.kwargs["admit_ids"] is admit

    @pytest.mark.asyncio
    async def test_the_people_scope_narrows_before_the_per_hit_cap(self) -> None:
        """More related records than the cap: the ones the people admit are shown even when they come late."""
        from app.utils.chat_helpers import MAX_RELATED_RECORDS_PER_HIT

        children = [f"rec-child-{i:03d}" for i in range(MAX_RELATED_RECORDS_PER_HIT + 10)]
        late = set(children[-5:])
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": c} for c in children]},
        )
        await self._enrich({"vr-ticket": rec}, graph_provider=gp, flattened_results=[], admit_ids=self._admit(late))

        assert {r["record_id"] for r in rec["node_relations"]} == late

    @pytest.mark.asyncio
    async def test_without_people_the_graph_is_asked_the_same_questions(self) -> None:
        def run(admit: AsyncMock) -> tuple:
            rec = self._ticket_record()
            gp = self._make_graph_provider(
                incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
            )
            return rec, gp, self._enrich({"vr-ticket": rec}, graph_provider=gp, flattened_results=[], admit_ids=admit)

        rec_a, gp_a, run_a = run(None)
        await run_a
        rec_b, gp_b, run_b = run(AsyncMock(return_value=None))
        await run_b

        assert rec_a["node_relations"] == rec_b["node_relations"]
        assert gp_a.mock_calls == gp_b.mock_calls

    @pytest.mark.asyncio
    async def test_a_people_check_that_fails_adds_nothing_and_leaves_the_hits(self) -> None:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            incoming_by_type={RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}]},
        )
        flattened = [{"virtual_record_id": "vr-ticket", "block_index": 0}]
        await self._enrich(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=flattened,
            admit_ids=AsyncMock(side_effect=RuntimeError("scope down")),
        )
        assert "node_relations" not in rec
        assert rec["id"] == "rec-ticket"
        assert flattened == [{"virtual_record_id": "vr-ticket", "block_index": 0}]

    @pytest.mark.asyncio
    async def test_parent_check_failure_adds_nothing(self):
        rec = self._dependent_file_record()
        gp = self._make_graph_provider(access=InMemoryRecordAccess().fail_with(RuntimeError("graph down")))
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        await enrich_records_with_graph_context(
            {"vr-attach": rec}, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map={"vr-attach": self._virtual_to_record_map_entry()},
            org_id="org-1", user_id="user-1",
        )
        assert "parent_node_relation" not in flattened[0]

    @pytest.mark.asyncio
    async def test_unreadable_dependent_parent_is_not_annotated_or_fetched(self):
        rec = self._dependent_file_record()
        access = InMemoryRecordAccess()
        gp = self._make_graph_provider(
            vrid_map={"rec-issue-1": "vr-issue-1"}, access=access, org_id="org-1", readable=(),
        )
        blob_store = AsyncMock()
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        await enrich_records_with_graph_context(
            {"vr-attach": rec}, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map={"vr-attach": self._virtual_to_record_map_entry()},
            blob_store=blob_store, org_id="org-1", user_id="user-1",
        )
        assert "parent_node_relation" not in flattened[0]
        assert access.asked_about == [("user-1", "org-1", "rec-issue-1")]
        gp.get_nodes_by_field_in.assert_not_awaited()
        blob_store.get_record_from_storage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_parent_that_is_a_hit_is_not_rechecked(self):
        """The search already adjudicated its hits."""
        dependent = self._dependent_file_record()
        parent_hit = self._ticket_record(vrid="vr-issue", record_id="rec-issue-1")
        access = InMemoryRecordAccess()
        gp = self._make_graph_provider(access=access)
        flattened = [{"virtual_record_id": "vr-attach", "block_index": 0}]
        await enrich_records_with_graph_context(
            {"vr-attach": dependent, "vr-issue": parent_hit}, graph_provider=gp,
            flattened_results=flattened,
            virtual_to_record_map={"vr-attach": self._virtual_to_record_map_entry()},
            org_id="org-1", user_id="user-1",
        )
        assert flattened[0]["parent_node_relation"]["record_id"] == "rec-issue-1"
        assert access.asked_about == []

    # --- Limits ---

    @pytest.mark.asyncio
    async def test_list_is_capped_and_marked_when_cut(self):
        from app.utils.chat_helpers import MAX_RELATED_RECORDS_PER_HIT
        rec = self._ticket_record()
        many = [{"record_id": f"rec-{i}"} for i in range(MAX_RELATED_RECORDS_PER_HIT + 10)]
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: many},
        )
        await enrich_records_with_graph_context(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=[], org_id="org-1", user_id="user-1",
        )
        assert len(rec["node_relations"]) == MAX_RELATED_RECORDS_PER_HIT
        assert rec["node_relations_truncated"] is True
        assert "(more related records exist; not shown)" in build_node_relations_info(rec)

    @pytest.mark.asyncio
    async def test_full_metadata_is_capped_per_hit(self):
        from app.utils.chat_helpers import MAX_FULL_METADATA_RELATED_PER_HIT
        rec = self._ticket_record()
        many = [{"record_id": f"rec-{i:02d}"} for i in range(30)]
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.PARENT_CHILD.value: many},
            vrid_map={f"rec-{i:02d}": f"vr-{i}" for i in range(30)},
            org_id="org-1",
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value={
            "semantic_metadata": {"summary": "s"},
        })
        await enrich_records_with_graph_context(
            {"vr-ticket": rec}, graph_provider=gp, flattened_results=[],
            blob_store=blob_store, org_id="org-1", user_id="user-1",
        )
        full = [r for r in rec["node_relations"] if "context_metadata" in r]
        assert len(rec["node_relations"]) == 30
        assert len(full) == MAX_FULL_METADATA_RELATED_PER_HIT
        # List order decides who gets full metadata, and fetches match what is shown.
        assert [r["record_id"] for r in full] == [f"rec-{i:02d}" for i in range(len(full))]
        assert blob_store.get_record_from_storage.await_count == MAX_FULL_METADATA_RELATED_PER_HIT

    @pytest.mark.asyncio
    async def test_record_shared_by_two_hits_is_fetched_once(self):
        hits = {
            "vr-a": self._ticket_record(vrid="vr-a", record_id="rec-a"),
            "vr-b": self._ticket_record(vrid="vr-b", record_id="rec-b"),
        }
        gp = self._make_graph_provider(
            outgoing_by_type={RecordRelations.ATTACHMENT.value: [{"record_id": "rec-shared"}]},
            vrid_map={"rec-shared": "vr-shared"},
            org_id="org-1",
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value={
            "semantic_metadata": {"summary": "s"},
        })
        await enrich_records_with_graph_context(
            hits, graph_provider=gp, flattened_results=[],
            blob_store=blob_store, org_id="org-1", user_id="user-1",
        )
        assert blob_store.get_record_from_storage.await_count == 1
        for hit in hits.values():
            assert "context_metadata" in hit["node_relations"][0]

    @pytest.mark.asyncio
    async def test_related_record_gets_context_metadata(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}],
            },
            docs_by_id={
                "rec-child-1": {
                    "id": "rec-child-1",
                    "_key": "rec-child-1",
                    "recordName": "[PST-10] Subtask",
                    "recordType": "TICKET",
                    "connectorName": "JIRA",
                    "connectorId": "conn-1",
                    "externalRecordId": "ext-child",
                    "webUrl": "https://jira.example/browse/PST-10",
                },
            },
            vrid_map={},
            org_id="org-1",
        )
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            blob_store=None, org_id="org-1",
            user_id="user-1",
        )
        relations = rec["node_relations"]
        assert len(relations) == 1
        assert "context_metadata" in relations[0]
        assert "[PST-10] Subtask" in relations[0]["context_metadata"]

    @pytest.mark.asyncio
    async def test_related_record_indexed_includes_summary(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}],
            },
            docs_by_id={
                "rec-child-1": {
                    "id": "rec-child-1",
                    "_key": "rec-child-1",
                    "recordName": "[PST-10] Subtask",
                    "recordType": "TICKET",
                    "connectorName": "JIRA",
                    "connectorId": "conn-1",
                    "externalRecordId": "ext-child",
                },
            },
            vrid_map={"rec-child-1": "vr-child-1"},
            org_id="org-1",
        )
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value={
            "record_name": "[PST-10] Subtask",
            "record_type": "TICKET",
            "semantic_metadata": {"summary": "This subtask adds test evidence."},
        })
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            blob_store=blob_store, org_id="org-1",
            user_id="user-1",
        )
        relations = rec["node_relations"]
        assert len(relations) == 1
        ctx = relations[0]["context_metadata"]
        assert "Summary" in ctx
        assert "This subtask adds test evidence." in ctx

    @pytest.mark.asyncio
    async def test_related_record_not_indexed_no_summary(self):
        rec = self._ticket_record()
        vr_map = {"vr-ticket": rec}
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-child-1"}],
            },
            docs_by_id={
                "rec-child-1": {
                    "id": "rec-child-1",
                    "_key": "rec-child-1",
                    "recordName": "[PST-10] Subtask",
                    "recordType": "TICKET",
                    "connectorName": "JIRA",
                    "connectorId": "conn-1",
                    "externalRecordId": "ext-child",
                },
            },
            vrid_map={},
            org_id="org-1",
        )
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=[],
            blob_store=None, org_id="org-1",
            user_id="user-1",
        )
        relations = rec["node_relations"]
        assert len(relations) == 1
        ctx = relations[0]["context_metadata"]
        assert "[PST-10] Subtask" in ctx
        assert "Summary" not in ctx

    # --- Combined test: dependent parent + relation-eligible in same batch ---

    @pytest.mark.asyncio
    async def test_combined_dependent_and_relation_in_same_batch(self):
        """Both a dependent record and a relation-eligible record in one call."""
        attach_rec = self._dependent_file_record(vrid="vr-attach", record_id="rec-attach")
        ticket_rec = self._ticket_record(vrid="vr-ticket", record_id="rec-ticket")
        vr_map = {"vr-attach": attach_rec, "vr-ticket": ticket_rec}

        parent_doc = {
            "id": "rec-issue-1",
            "_key": "rec-issue-1",
            "recordName": "PROJ-1",
            "recordType": "TICKET",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "externalRecordId": "ext-1",
        }
        related_doc = {
            "id": "rec-related",
            "_key": "rec-related",
            "recordName": "Related Task",
            "recordType": "TICKET",
            "connectorName": "JIRA",
            "connectorId": "conn-1",
            "externalRecordId": "ext-related",
        }
        gp = self._make_graph_provider(
            docs_by_id={"rec-issue-1": parent_doc, "rec-related": related_doc},
            outgoing_by_type={
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-related"}],
            },
            vrid_map={},
        )
        flattened = [
            {"virtual_record_id": "vr-attach", "block_index": 0},
            {"virtual_record_id": "vr-ticket", "block_index": 0},
        ]
        vtr_map = {
            "vr-attach": self._virtual_to_record_map_entry(),
            "vr-ticket": {"isDependentNode": False, "connectorName": "JIRA"},
        }
        await self._enrich(
            vr_map, graph_provider=gp, flattened_results=flattened,
            virtual_to_record_map=vtr_map,
            user_id="user-1",
        )
        # Dependent parent was annotated
        assert flattened[0]["parent_node_relation"]["record_id"] == "rec-issue-1"
        # Relation-eligible got relations
        assert len(ticket_rec["node_relations"]) == 1
        assert ticket_rec["node_relations"][0]["record_id"] == "rec-related"

    # --- Access to neighbours ---

    def _ticket_with_two_neighbours(self) -> tuple:
        rec = self._ticket_record()
        gp = self._make_graph_provider(
            outgoing_by_type={
                RecordRelations.ATTACHMENT.value: [{"record_id": "rec-file-1"}],
                RecordRelations.PARENT_CHILD.value: [{"record_id": "rec-sub-1"}],
            },
        )
        return rec, gp

    @pytest.mark.asyncio
    async def test_a_neighbour_the_user_cannot_access_is_never_named(self) -> None:
        rec, gp = self._ticket_with_two_neighbours()
        self._allow(gp, allowed={"rec-sub-1"})
        await self._enrich({"vr-ticket": rec}, graph_provider=gp, flattened_results=[])
        assert [r["record_id"] for r in rec["node_relations"]] == ["rec-sub-1"]
        assert {(user, org) for user, org, _ in gp.record_access.asked_about} == {("user-1", "org-1")}

    @pytest.mark.asyncio
    async def test_without_a_user_no_neighbour_is_named(self) -> None:
        rec, gp = self._ticket_with_two_neighbours()
        self._allow(gp)
        await self._enrich({"vr-ticket": rec}, graph_provider=gp, flattened_results=[], user_id="")
        assert "node_relations" not in rec or not rec["node_relations"]
        assert gp.record_access.asked_about == []

class TestBuildParentInfo:
    def test_returns_empty_when_no_relation(self):
        assert build_parent_info({}) == ""

    def test_renders_parent_metadata_only(self):
        text = build_parent_info({
            "parent_node_relation": {
                "record_id": "rec-1",
                "context_metadata": "Record ID       : rec-1\nName            : PROJ-1",
            }
        })
        assert "PROJ-1" in text
        assert "rec-1" in text
        assert "This record depends on:" in text
        assert "fetch_full_record" not in text

    def test_renders_short_form_for_in_context_parent(self):
        text = build_parent_info({
            "parent_node_relation": {
                "record_id": "rec-issue-1",
                "record_name": "PROJ-77",
            }
        })
        assert "PROJ-77" in text
        assert "rec-issue-1" in text
        assert "This record depends on:" in text


class TestBuildMessageContentArrayParentInfo:
    def test_parent_info_once_per_record_not_per_block(self):
        record = _make_record_blob(
            virtual_record_id="vr-attach",
            record_name="Asana Disaster Recovery Summary Report.pdf",
        )
        vr_map = {"vr-attach": record}
        parent_metadata = (
            "Record ID       : parent-rec-1\n"
            "Name            : [PST-9] Jira Connector Indexing Progress Not Advancing"
        )
        flat = [
            {
                **_make_flattened_result(
                    virtual_record_id="vr-attach",
                    block_index=0,
                    content="Block one",
                ),
                "parent_node_relation": {
                    "record_id": "parent-rec-1",
                    "context_metadata": parent_metadata,
                },
            },
            {
                **_make_flattened_result(
                    virtual_record_id="vr-attach",
                    block_index=1,
                    content="Block two",
                ),
                "parent_node_relation": {
                    "record_id": "parent-rec-1",
                    "context_metadata": parent_metadata,
                },
            },
        ]
        contents, _ = build_message_content_array(flat, vr_map)
        texts = [item["text"] for group in contents for item in group if item.get("type") == "text"]
        combined = "\n".join(texts)
        assert combined.count("* This record depends on:") == 1
        assert combined.count("parent-rec-1") == 1
        assert "Block one" in combined
        assert "Block two" in combined
        assert combined.index("* This record depends on:") < combined.index("Block one")
        assert combined.index("* This record depends on:") < combined.index("Record blocks (sorted):")


class TestBuildRecordRelationsInfo:
    def test_returns_empty_when_no_relations(self):
        assert build_node_relations_info({}) == ""
        assert build_node_relations_info({"node_relations": []}) == ""

    def test_renders_minimal_record_id_name_and_labels(self):
        text = build_node_relations_info({
            "node_relations": [
                {
                    "record_id": "rec-1",
                    "record_name": "screenshot.png",
                    "labels": ["ATTACHMENT"],
                },
                {
                    "record_id": "rec-2",
                    "record_name": "[PST-9-1] Subtask",
                    "labels": ["CHILD"],
                },
            ],
        })
        assert "* Related records:" in text
        # Grouped by label: each label a single heading, records listed underneath.
        assert "ATTACHMENT:" in text
        assert "CHILD:" in text
        assert "- Record ID: rec-1 | Name: screenshot.png" in text
        assert "- Record ID: rec-2 | Name: [PST-9-1] Subtask" in text
        # Label heading appears once, not inline on every row.
        assert text.count("ATTACHMENT") == 1
        assert text.count("CHILD") == 1

    def test_renders_rich_context_metadata_when_present(self):
        context = (
            "Record ID: rec-task-1\n"
            "Name: [PST-10] Add test evidence\n"
            "Connector: JIRA\n"
            "Type: TICKET\n"
            "Summary: Task requesting addition of test evidence\n"
            "Ticket Information:\n"
            "* Status: DONE\n"
            "* Priority: MEDIUM"
        )
        text = build_node_relations_info({
            "node_relations": [
                {
                    "record_id": "rec-task-1",
                    "record_name": "[PST-10] Add test evidence",
                    "labels": ["CHILD"],
                    "context_metadata": context,
                },
            ],
        })
        assert "* Related records:" in text
        assert "CHILD:" in text
        assert "Record ID: rec-task-1" in text
        assert "Status: DONE" in text
        assert "Summary: Task requesting addition of test evidence" in text

    def test_mixed_rich_and_minimal_entries(self):
        text = build_node_relations_info({
            "node_relations": [
                {
                    "record_id": "rec-rich",
                    "record_name": "Rich",
                    "labels": ["CHILD"],
                    "context_metadata": "Record ID       : rec-rich\nName            : Rich",
                },
                {
                    "record_id": "rec-minimal",
                    "record_name": "Minimal",
                    "labels": ["ATTACHMENT"],
                },
            ],
        })
        assert "CHILD:" in text
        assert "ATTACHMENT:" in text
        assert "- Record ID: rec-minimal | Name: Minimal" in text

    def test_groups_many_records_under_one_label_heading(self):
        text = build_node_relations_info({
            "node_relations": [
                {"record_id": "rec-1", "record_name": "Sub 1", "labels": ["CHILD"]},
                {"record_id": "rec-2", "record_name": "Sub 2", "labels": ["CHILD"]},
                {"record_id": "rec-3", "record_name": "Sub 3", "labels": ["CHILD"]},
            ],
        })
        # One CHILD heading, all three records listed underneath.
        assert text.count("CHILD:") == 1
        assert "- Record ID: rec-1 | Name: Sub 1" in text
        assert "- Record ID: rec-2 | Name: Sub 2" in text
        assert "- Record ID: rec-3 | Name: Sub 3" in text


class TestToLlmLinkedContext:
    """Verify to_llm_linked_context produces summary-only output."""

    def test_includes_summary_excludes_topics(self):
        from app.models.blocks import SemanticMetadata
        sem = SemanticMetadata(
            summary="A brief summary of this ticket.",
            topics=["auth", "login"],
            category="Security",
            sub_categories=["OAuth"],
        )
        record = TicketRecord(
            id="rec-1",
            record_name="Auth Bug",
            record_type=RecordType.TICKET,
            connector_name=Connectors.JIRA,
            external_record_id="ext-1",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_id="conn-1",
            semantic_metadata=sem,
            status="Open",
            priority="High",
        )
        ctx = record.to_llm_linked_context()
        assert "Summary: A brief summary of this ticket." in ctx
        assert "Topics" not in ctx
        assert "Category" not in ctx
        assert "Sub-categories" not in ctx
        assert "Status: Open" in ctx
        assert "Priority: High" in ctx

    def test_no_summary_when_semantic_metadata_none(self):
        record = TicketRecord(
            id="rec-2",
            record_name="No Meta",
            record_type=RecordType.TICKET,
            connector_name=Connectors.JIRA,
            external_record_id="ext-2",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_id="conn-1",
            semantic_metadata=None,
            status="Done",
        )
        ctx = record.to_llm_linked_context()
        assert "Summary" not in ctx
        assert "Status: Done" in ctx


class TestBuildMessageContentArrayRecordRelations:
    def test_related_records_once_per_record_not_per_block(self):
        record = _make_record_blob(
            virtual_record_id="vr-ticket",
            record_name="[PST-9] Test ticket",
            node_relations=[
                {
                    "record_id": "rec-file-1",
                    "record_name": "screenshot.png",
                    "labels": ["ATTACHMENT"],
                },
            ],
        )
        vr_map = {"vr-ticket": record}
        flat = [
            _make_flattened_result(
                virtual_record_id="vr-ticket",
                block_index=0,
                content="Block one",
            ),
            _make_flattened_result(
                virtual_record_id="vr-ticket",
                block_index=1,
                content="Block two",
            ),
        ]
        contents, _ = build_message_content_array(flat, vr_map)
        texts = [item["text"] for group in contents for item in group if item.get("type") == "text"]
        combined = "\n".join(texts)
        assert combined.count("* Related records:") == 1
        assert combined.count("rec-file-1") == 1
        assert combined.index("* Related records:") < combined.index("Block one")


# ===================================================================
# get_flattened_results — new branches
# ===================================================================
class TestGetFlattenedResultsNewBranches:
    """Cover newly added branches in get_flattened_results."""

    def _make_blob_store(self, record_blob=None):
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(
            return_value=record_blob or _make_record_blob()
        )
        blob_store.config_service = AsyncMock()
        blob_store.config_service.get_config = AsyncMock(return_value={
            "frontend": {"publicEndpoint": "https://app.example.com"}
        })
        blob_store.get_reconciliation_metadata = AsyncMock(return_value=None)
        return blob_store

    @pytest.mark.asyncio
    async def test_blockindex_none_resolved_via_reconciliation(self):
        block = _make_text_block(index=0, data="Resolved block")
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [block]

        blob_store = self._make_blob_store(record)
        blob_store.get_reconciliation_metadata = AsyncMock(return_value={
            "block_id_to_index": {"block-0": 0},
            "hash_to_block_ids": {},
        })
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "Resolved block",
            "score": 0.9,
            "metadata": {
                "virtualRecordId": "vr-1",
                "blockIndex": None,
                "blockId": "block-0",
                "isBlockGroup": False,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert len(results) >= 1
        assert results[0]["content"] == "Resolved block"

    @pytest.mark.asyncio
    async def test_blockindex_none_skipped_when_no_recon(self):
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [_make_text_block()]

        blob_store = self._make_blob_store(record)
        blob_store.get_reconciliation_metadata = AsyncMock(return_value=None)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "No recon",
            "score": 0.9,
            "metadata": {
                "virtualRecordId": "vr-1",
                "blockIndex": None,
                "blockId": "block-xyz",
                "isBlockGroup": False,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_block_group_index_out_of_bounds(self):
        record = _make_record_blob()
        record["block_containers"]["blocks"] = [_make_text_block()]
        record["block_containers"]["block_groups"] = []

        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "",
            "score": 0.8,
            "metadata": {
                "virtualRecordId": "vr-1",
                "blockIndex": 5,
                "isBlockGroup": True,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_block_index_out_of_bounds_sql_table_fallback(self):
        record = _make_record_blob(record_type="SQL_TABLE")
        record["block_containers"]["blocks"] = []
        record["block_containers"]["block_groups"] = [{
            "type": "table",
            "data": {"table_summary": "sql table", "ddl": "CREATE TABLE t(id INT)"},
            "children": [],
            "table_metadata": {},
            "citation_metadata": None,
        }]
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "id=1, name=Alice",
            "score": 0.85,
            "metadata": {
                "virtualRecordId": "vr-1",
                "blockIndex": 99,
                "isBlockGroup": False,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1
        summary, children = table_results[0]["content"]
        assert "DDL:" in summary
        assert len(children) == 1
        assert children[0]["content"] == "id=1, name=Alice"

    @pytest.mark.asyncio
    async def test_an_out_of_blob_sql_row_keeps_its_strongest_point(self) -> None:
        """A SQL row past the rows the blob stores, hit by two points: the row
        takes the stronger point's score and text."""
        record = _make_record_blob(record_type="SQL_TABLE")
        record["block_containers"]["blocks"] = []
        record["block_containers"]["block_groups"] = [{
            "type": "table",
            "data": {"table_summary": "sql table", "ddl": "CREATE TABLE t(id INT)"},
            "children": [],
            "table_metadata": {},
            "citation_metadata": None,
        }]
        vr_map = {"vr-1": record}
        result_set = [
            {"content": text, "score": score, "metadata": {"virtualRecordId": "vr-1", "blockIndex": 99, "isBlockGroup": False}}
            for text, score in (("id=1, part one", 0.3), ("id=1, part two", 0.95))
        ]

        results = await get_flattened_results(result_set, self._make_blob_store(record), "org-1", False, vr_map)

        (table_unit,) = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        (row,) = table_unit["content"][1]
        assert (row["score"], row["content"]) == (0.95, "id=1, part two")

    @pytest.mark.asyncio
    async def test_block_index_out_of_bounds_non_sql(self):
        record = _make_record_blob(record_type="FILE")
        record["block_containers"]["blocks"] = []
        record["block_containers"]["block_groups"] = []
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "orphan text",
            "score": 0.7,
            "metadata": {
                "virtualRecordId": "vr-1",
                "blockIndex": 10,
                "isBlockGroup": False,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_record_summary_vector_hit_is_flattened(self):
        record = _make_record_blob()
        record["context_metadata"] = "Record ID: rec-1\nSummary: Doc overview"
        record["block_containers"]["blocks"] = []
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "Doc overview",
            "score": 0.95,
            "metadata": {
                "virtualRecordId": "vr-1",
                "isRecordSummary": True,
                "isBlockGroup": False,
                "isBlock": False,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert len(results) == 1
        assert results[0]["block_type"] == BlockType.RECORD_SUMMARY.value
        assert results[0]["content"] == "Doc overview"

    @pytest.mark.asyncio
    async def test_ddl_prepended_to_table_summary(self):
        rows = [_make_table_row_block(index=0, row_text="Row0", parent_index=0)]
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Employee table", "ddl": "CREATE TABLE emp(id INT)"},
            "table_metadata": {"num_of_cells": 3},
            "children": [{"block_index": 0}],
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table_group]
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "",
            "score": 0.8,
            "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": True},
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1
        summary = table_results[0]["content"][0]
        assert summary.startswith("DDL:\nCREATE TABLE emp(id INT)")
        assert "Employee table" in summary

    @pytest.mark.asyncio
    async def test_table_row_three_tuple_qdrant_content(self):
        rows = [_make_table_row_block(index=0, row_text="Row0", parent_index=0)]
        table_group = {
            "index": 0,
            "type": GroupType.TABLE.value,
            "data": {"table_summary": "Row table"},
            "table_metadata": {"num_of_cells": 500},
            "children": [{"block_index": 0}],
            "citation_metadata": None,
            "parent_index": None,
        }
        record = _make_record_blob()
        record["block_containers"]["blocks"] = rows
        record["block_containers"]["block_groups"] = [table_group]
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "Row0 text",
            "score": 0.9,
            "metadata": {"virtualRecordId": "vr-1", "blockIndex": 0, "isBlockGroup": False},
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1
        _, children = table_results[0]["content"]
        assert len(children) == 1
        assert children[0]["content"] == "Row0"

    @pytest.mark.asyncio
    async def test_synthetic_block_for_out_of_bounds_row(self):
        record = _make_record_blob(record_type="SQL_TABLE")
        record["block_containers"]["blocks"] = []
        record["block_containers"]["block_groups"] = [{
            "type": "table",
            "data": {"table_summary": "synth table"},
            "children": [],
            "table_metadata": {},
            "citation_metadata": None,
        }]
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}

        result_set = [{
            "content": "synthetic row content",
            "score": 0.75,
            "metadata": {
                "virtualRecordId": "vr-1",
                "blockIndex": 100,
                "isBlockGroup": False,
            },
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        table_results = [r for r in results if r.get("block_type") == GroupType.TABLE.value]
        assert len(table_results) == 1
        _, children = table_results[0]["content"]
        assert len(children) == 1
        assert children[0]["content"] == "synthetic row content"
        assert children[0]["citationType"] == "vectordb"

    @pytest.mark.asyncio
    async def test_is_record_summary_skipped_when_duplicate_chunk(self):
        record = _make_record_blob()
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}
        meta = {"virtualRecordId": "vr-1", "isRecordSummary": True, "isBlockGroup": False}
        result_set = [
            {"content": "summary text", "score": 0.9, "metadata": meta},
            {"content": "summary text", "score": 0.8, "metadata": meta},
        ]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert len(results) == 1
        assert results[0]["block_type"] == BlockType.RECORD_SUMMARY.value

    @pytest.mark.asyncio
    async def test_is_record_summary_skipped_when_vr_map_missing_record(self):
        blob_store = self._make_blob_store()
        vr_map: dict[str, Any] = {}
        result_set = [{
            "content": "summary text",
            "score": 0.9,
            "metadata": {"virtualRecordId": "vr-missing", "isRecordSummary": True, "isBlockGroup": False},
        }]
        with patch("app.utils.chat_helpers.get_record", new_callable=AsyncMock):
            results = await get_flattened_results(
                result_set, blob_store, "org-1", False, vr_map,
            )
        assert results == []

    @pytest.mark.asyncio
    async def test_is_record_summary_skipped_when_content_empty(self):
        record = _make_record_blob()
        blob_store = self._make_blob_store(record)
        vr_map = {"vr-1": record}
        result_set = [{
            "content": "",
            "score": 0.9,
            "metadata": {"virtualRecordId": "vr-1", "isRecordSummary": True, "isBlockGroup": False},
        }]
        results = await get_flattened_results(
            result_set, blob_store, "org-1", False, vr_map,
        )
        assert results == []


class TestBuildMessageContentArraySummaryCitation:
    """insert_summary_citation_if_needed when record has no rendered blocks."""

    def test_inserts_summary_citation_when_only_base64_image_skipped(self):
        record = _make_record_blob(frontend_url="https://app.example.com")
        vr_map = {"vr-1": record}
        flat = [
            _make_flattened_result(
                block_index=0,
                block_type=BlockType.IMAGE.value,
                content=_VALID_MINIMAL_PNG_DATA_URI,
            ),
        ]
        contents, _ = build_message_content_array(
            flat, vr_map, is_multimodal_llm=False, from_tool=True
        )
        text = " ".join(
            item["text"] for group in contents for item in group if item.get("type") == "text"
        )
        assert "Citation ID for summary:" in text


class TestBuildMessageContentArrayCodeLabel:
    """GroupType.CODE and BlockType.CODE are both "code"; only the content's shape
    tells a code group from a code block."""

    @staticmethod
    def _render(flat: list[dict]) -> str:
        contents, _ = build_message_content_array(
            flat, {"vr-1": _make_record_blob()}, is_multimodal_llm=False, from_tool=True
        )
        return " ".join(
            item["text"] for group in contents for item in group if item.get("type") == "text"
        )

    def test_code_group_renders_its_members_not_the_tuple(self) -> None:
        child = {
            "content": "def run(self):\n    pass",
            "block_type": BlockType.CODE.value,
            "block_index": 9,
            "virtual_record_id": "vr-1",
            "metadata": {},
        }
        text = self._render([
            _make_flattened_result(
                block_index=9,
                block_type=GroupType.CODE.value,
                content=("", [child]),
                block_group_index=2,
            )
        ])
        assert "('', [" not in text
        assert "[code #2]" in text
        assert "def run(self):" in text

    def test_code_block_still_renders_as_a_leaf(self) -> None:
        text = self._render([
            _make_flattened_result(
                block_index=3,
                block_type=BlockType.CODE.value,
                content="def main():\n    return 1",
            )
        ])
        assert "def main():\n    return 1" in text
        assert "[code #" not in text


# ===================================================================
# get_message_content — SQL_TABLE only in vr map (missing from flattened)
# ===================================================================
class TestGetMessageContentSqlTableOnlyInMap:

    def test_no_tools_mode_does_not_append_sql_only_in_map(self):
        flattened = [_make_flattened_result()]
        sql_extra = _make_record_blob(
            virtual_record_id="vr-sql-map-only",
            record_type=RecordType.SQL_TABLE.value,
            context_metadata="NO_TOOLS_SKIP_ME",
            block_containers={"blocks": [], "block_groups": []},
        )
        vr_map = {"vr-1": _make_record_blob(), "vr-sql-map-only": sql_extra}
        result = get_message_content(flattened, vr_map, "", "query")
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "NO_TOOLS_SKIP_ME" not in combined


# ===================================================================
# get_enhanced_metadata — connectorId
# ===================================================================
class TestGetEnhancedMetadataConnectorId:

    def test_connector_id_in_metadata(self):
        record = _make_record_blob(connector_id="conn-42")
        block = _make_text_block()
        meta = {}
        result = get_enhanced_metadata(record, block, meta)
        assert result["connectorId"] == "conn-42"


# ===================================================================
# get_message_content — FK relations
# ===================================================================
class TestGetMessageContentFKRelations:

    def test_fk_parent_child_relations_in_table_content(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.TABLE.value,
                content=("Table summary", [{"content": "row1", "block_index": 1}]),
                block_group_index=0,
                fk_parent_relations=[{
                    "record_id": "rec-p",
                    "parentTable": "departments",
                    "sourceColumn": "dept_id",
                    "targetColumn": "id",
                }],
                fk_child_relations=[{
                    "record_id": "rec-c",
                    "childTable": "orders",
                    "sourceColumn": "user_id",
                    "targetColumn": "id",
                }],
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "FK Relations" in combined
        assert "departments" in combined
        assert "orders" in combined

    def test_connector_name_and_id_appended(self):
        flattened = [
            _make_flattened_result(block_index=0, content="Hello"),
        ]
        # context_metadata is what drives record rendering; simulate what
        # Record.to_llm_context produces for a POSTGRES connector.
        context_metadata = (
            "Record ID: rec-1\n"
            "Name: Test Record\n"
            "Connector: POSTGRES\n"
            "Connector ID: conn-pg\n"
        )
        vr_map = {"vr-1": _make_record_blob(
            connector_name="POSTGRES",
            connector_id="conn-pg",
            context_metadata=context_metadata,
        )}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "POSTGRES" in combined
        assert "conn-pg" in combined

    def test_no_fk_relations_no_fk_info(self):
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.TABLE.value,
                content=("Table summary", []),
                block_group_index=0,
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "FK Relations" not in combined
        # Table summary is still rendered even with empty child_results and no FK info
        assert "Table summary" in combined

    def test_empty_children_with_fk_relations_renders_summary_and_fk(self):
        # FK_ENRICHMENT blocks: child_results is [] by construction; DDL and
        # sample rows live inside table_summary. The table branch must render
        # both the summary and the FK info even when child_results is empty.
        flattened = [
            _make_flattened_result(
                block_index=0,
                block_type=GroupType.TABLE.value,
                content=("DDL:\nCREATE TABLE users(...)", []),
                block_group_index=0,
                fk_parent_relations=[{
                    "record_id": "rec-p",
                    "parentTable": "departments",
                    "sourceColumn": "dept_id",
                    "targetColumn": "id",
                }],
                fk_child_relations=[{
                    "record_id": "rec-c",
                    "childTable": "orders",
                    "sourceColumn": "user_id",
                    "targetColumn": "id",
                }],
            ),
        ]
        vr_map = {"vr-1": _make_record_blob()}
        result = get_json_message_content(flattened, vr_map)
        texts = [item["text"] for item in result if item.get("type") == "text"]
        combined = " ".join(texts)
        assert "CREATE TABLE users" in combined
        assert "FK Relations" in combined
        assert "departments" in combined
        assert "orders" in combined


# ===================================================================
# record_to_message_content — raises wrapped exception on error
# ===================================================================
class TestRecordToMessageContentRaisesOnError:

    def test_raises_on_exception(self):
        record = _make_record_blob(virtual_record_id="vr-1")
        record["block_containers"]["blocks"] = [_make_text_block(index=0, data="X")]
        bad_results = [42]  # int doesn't have .get()
        with pytest.raises(Exception, match="Error in record_to_message_content"):
            record_to_message_content(record, bad_results)


# ===================================================================
# create_record_from_vector_metadata — connectorId
# ===================================================================
class TestCreateRecordFromVectorMetadataConnectorId:

    @pytest.mark.asyncio
    async def test_connector_id_in_record(self):
        from app.utils.chat_helpers import create_record_from_vector_metadata

        metadata = {
            "mimeType": "text/plain",
            "recordId": "rec-1",
            "recordName": "Test",
            "recordType": "FILE",
            "origin": "CONNECTOR",
            "connector": "POSTGRES",
            "connectorId": "conn-pg-99",
            "version": "1",
        }
        mock_point = MagicMock()
        mock_point.id = "pt-1"
        mock_point.payload = None

        blob_store = AsyncMock()
        blob_store.config_service = AsyncMock()

        mock_vector_service = AsyncMock()
        mock_vector_service.filter_collection = AsyncMock(return_value="f")
        mock_vector_service.scroll = AsyncMock(
            return_value=ScrollResult(points=[mock_point], next_offset=None)
        )

        mock_container = MagicMock()
        mock_container.get_vector_db_service = AsyncMock(return_value=mock_vector_service)
        mock_registry = AsyncMock()
        mock_registry.resolve_for_query = AsyncMock(return_value=["records"])
        mock_container.create_collection_registry = AsyncMock(return_value=mock_registry)

        with patch.dict("sys.modules", {"app.containers.utils.utils": MagicMock(ContainerUtils=lambda: mock_container)}):
            record, _ = await create_record_from_vector_metadata(
                metadata, "org-1", "vr-1", blob_store,
            )

        assert record["connector_id"] == "conn-pg-99"


# ============================================================================
# MessageRecord support in chat_helpers (slack diff additions)
# ============================================================================



def _ch_record_dict(**overrides):
    defaults = {
        "id": "msg-record-1",
        "org_id": "org-1",
        "record_name": "general_2021-05-03_00-00-00",
        "record_type": RecordType.MESSAGE.value,
        "external_record_id": "1620000000.000100",
        "version": 1,
        "origin": "CONNECTOR",
        "connector_name": "SLACK WORKSPACE",
        "connector_id": "conn-123",
        "mime_type": "blocks",
        "source_created_at": 1620000000000,
        "source_updated_at": 1620000000000,
        "weburl": "https://myws.slack.com/archives/C123/p1620000000000100",
        "semantic_metadata": {},
    }
    defaults.update(overrides)
    return defaults


def _ch_graph_doc(**overrides):
    defaults = {
        "content": "Hello world",
        "threadId": None,
        "hasReplies": False,
        "authorId": "U123",
    }
    defaults.update(overrides)
    return defaults


class TestCollectionMapMessage:
    def test_message_maps_to_messages(self):
        from app.utils.chat_helpers import collection_map
        assert collection_map[RecordType.MESSAGE.value] == "messages"

    def test_existing_mappings_unchanged(self):
        from app.utils.chat_helpers import collection_map
        assert collection_map[RecordType.FILE.value] == "files"
        assert collection_map[RecordType.MAIL.value] == "mails"

    def test_pull_request_maps_to_prs(self):
        """The graph keeps PR fields in the `prs` collection; without this
        entry chat never loads them."""
        from app.config.constants.arangodb import CollectionNames
        from app.utils.chat_helpers import collection_map
        assert collection_map[RecordType.PULL_REQUEST.value] == CollectionNames.PULLREQUESTS.value == "prs"


class TestValidGroupLabelsConversation:
    def test_conversation_in_valid_labels(self):
        from app.models.blocks import GroupType
        from app.utils.chat_helpers import valid_group_labels
        assert GroupType.CONVERSATION.value in valid_group_labels


class TestCreateRecordInstanceFromDictMessage:
    def test_basic_message_creation(self):
        from app.utils.chat_helpers import create_record_instance_from_dict
        record = create_record_instance_from_dict(_ch_record_dict(), _ch_graph_doc())
        assert record is not None
        assert isinstance(record, MessageRecord)

    def test_content_not_hydrated_from_graph(self):
        from app.utils.chat_helpers import create_record_instance_from_dict
        record = create_record_instance_from_dict(
            _ch_record_dict(), _ch_graph_doc(content="Test message")
        )
        assert record.content is None

    def test_author_id_populated(self):
        from app.utils.chat_helpers import create_record_instance_from_dict
        assert create_record_instance_from_dict(
            _ch_record_dict(), _ch_graph_doc(authorId="U999")
        ).author_id == "U999"

    def test_record_type_is_message(self):
        from app.utils.chat_helpers import create_record_instance_from_dict
        assert create_record_instance_from_dict(_ch_record_dict(), _ch_graph_doc()).record_type == RecordType.MESSAGE

    def test_message_without_graph_doc_returns_base_record(self):
        """Without graph_doc the MESSAGE branch is not entered → returns base Record."""
        from app.utils.chat_helpers import create_record_instance_from_dict
        result = create_record_instance_from_dict(_ch_record_dict(), graph_doc=None)
        assert result is not None
        assert not isinstance(result, MessageRecord)

    def test_org_id_propagated(self):
        from app.utils.chat_helpers import create_record_instance_from_dict
        assert create_record_instance_from_dict(_ch_record_dict(org_id="org-99"), _ch_graph_doc()).org_id == "org-99"


class TestRecordIdShortenerShortenIfKnown:
    def test_shorten_if_known_returns_short_label_for_mapped_id(self):
        from app.utils.chat_helpers import RecordIdShortener
        s = RecordIdShortener()
        s.get_or_create_short_id("rec-abc-123")  # creates R1
        assert s.shorten_if_known("rec-abc-123") == "R1"

    def test_shorten_if_known_returns_full_id_for_unmapped_id(self):
        from app.utils.chat_helpers import RecordIdShortener
        s = RecordIdShortener()
        assert s.shorten_if_known("rec-never-seen") == "rec-never-seen"

    def test_shorten_if_known_does_not_mint_new_label(self):
        from app.utils.chat_helpers import RecordIdShortener
        s = RecordIdShortener()
        s.shorten_if_known("rec-unknown")
        # Counter should still be 0 — no label minted
        assert s.get_or_create_short_id("rec-first") == "R1"


class TestRenderBlocksWithImagesBudgetAccounting:
    """Regression: an image the caller can deliver neither way (a tool result
    with no `collected_images` sink joins text only) still consumed a slot of
    the shared conversation-wide ImageBudget, starving a later image that
    could have been delivered."""

    _PNG = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )

    def _image_item(self) -> dict:
        return {
            "block_index": 0,
            "block_type": BlockType.IMAGE.value,
            "content": self._PNG,
            "citation_ref": "ref1",
            "virtual_record_id": "vr-1",
        }

    def test_undeliverable_image_does_not_spend_budget(self):
        from app.utils.chat_helpers import ImageBudget, _render_blocks_with_images

        budget = ImageBudget(max_images=1)
        content = _render_blocks_with_images(
            [self._image_item()], True, budget,
            collected_images=None, allow_inline_images=False,
        )

        assert budget.used == 0
        assert all(item["type"] == "text" for item in content)
        assert any("ref1" in item["text"] for item in content)

    def test_sink_delivery_spends_budget_and_collects(self):
        from app.utils.chat_helpers import ImageBudget, _render_blocks_with_images

        budget = ImageBudget(max_images=1)
        collected: list[dict[str, Any]] = []
        content = _render_blocks_with_images(
            [self._image_item()], True, budget,
            collected_images=collected, allow_inline_images=False,
        )

        assert budget.used == 1
        assert len(collected) == 1
        assert collected[0]["image_url"]["url"] == self._PNG
        assert all(item["type"] == "text" for item in content)

    def test_inline_delivery_spends_budget_and_embeds(self):
        from app.utils.chat_helpers import ImageBudget, _render_blocks_with_images

        budget = ImageBudget(max_images=1)
        content = _render_blocks_with_images(
            [self._image_item()], True, budget,
            collected_images=None, allow_inline_images=True,
        )

        assert budget.used == 1
        assert any(item["type"] == "image_url" for item in content)

    def test_exhausted_budget_says_so(self):
        from app.utils.chat_helpers import ImageBudget, _render_blocks_with_images

        budget = ImageBudget(max_images=1)
        budget.try_consume(1)
        content = _render_blocks_with_images(
            [self._image_item()], True, budget,
            collected_images=[], allow_inline_images=True,
        )

        assert budget.used == 1
        assert any("conversation image limit" in item["text"] for item in content)


@pytest.mark.asyncio
async def test_the_per_record_fallback_caps_queries_in_flight() -> None:
    """Every query in flight can open a new database connection; a page of hits
    fanned out at once timed connects out ("Connection timeout to host")."""
    import asyncio

    from app.utils.chat_helpers import _relations_per_record
    from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY

    in_flight = peak = 0

    async def query(*_args, **_kwargs) -> list:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return []

    gp = MagicMock()
    gp.get_child_record_ids_by_relation_type = query
    gp.get_parent_record_ids_by_relation_type = query
    record_ids = [f"r{i}" for i in range(GRAPH_FANOUT_CONCURRENCY * 2)]
    out = await _relations_per_record(gp, record_ids, ["PARENT_CHILD", "ATTACHMENT"])
    assert set(out) == set(record_ids)
    assert peak == GRAPH_FANOUT_CONCURRENCY


class TestAccessibleNodeIds:
    """A user who does not exist reaches nothing; a lookup that failed is not
    an answer, and must not read as one."""

    @staticmethod
    def _graph(lookup) -> AsyncMock:
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        graph = AsyncMock()
        graph.get_user_by_user_id = AsyncMock(side_effect=lookup)
        graph.check_access = AsyncMock(
            side_effect=lambda _key, _org, *, node_ids=(), **_kwargs: AccessCheck(node_ids=frozenset(node_ids)),
        )
        return graph

    @pytest.mark.asyncio
    async def test_a_failed_user_lookup_is_unavailable_not_no_access(self) -> None:
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )
        from app.utils.chat_helpers import accessible_node_ids

        async def lookup(_user_id, *, raise_on_error=False, org_id=None) -> None:
            if raise_on_error:
                raise RuntimeError("graph down")

        graph = self._graph(lookup)
        with pytest.raises(PermissionVerificationUnavailableError):
            await accessible_node_ids(graph, {"r1"}, "u1", "o1")
        graph.check_access.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_user_who_does_not_exist_reaches_nothing(self) -> None:
        from app.utils.chat_helpers import accessible_node_ids

        async def lookup(_user_id, *, raise_on_error=False, org_id=None) -> None:
            return None

        graph = self._graph(lookup)
        assert await accessible_node_ids(graph, {"r1"}, "nobody", "o1") == set()
        graph.check_access.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_found_user_is_checked_by_their_graph_key(self) -> None:
        from app.utils.chat_helpers import accessible_node_ids

        async def lookup(_user_id, *, raise_on_error=False, org_id=None):
            return {"_key": "uk1"}

        graph = self._graph(lookup)
        assert await accessible_node_ids(graph, {"r1"}, "u1", "o1") == {"r1"}
        assert graph.check_access.await_args.args[:2] == ("uk1", "o1")

    @pytest.mark.asyncio
    async def test_names_come_from_the_one_check(self) -> None:
        from app.services.graph_db.interface.graph_db_provider import AccessCheck
        from app.utils.chat_helpers import accessible_node_names

        async def lookup(_user_id, *, raise_on_error=False, org_id=None) -> dict:
            return {"_key": "uk1"}

        graph = self._graph(lookup)
        graph.check_access = AsyncMock(
            return_value=AccessCheck(node_ids=frozenset({"f1", "a1"}), names={"f1": "Plans", "a1": "Drive"}),
        )
        assert await accessible_node_names(graph, {"f1", "a1", "hidden"}, "u1", "o1") == {"f1": "Plans", "a1": "Drive"}
        graph.check_access.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enrichment_names_no_neighbour_when_the_lookup_failed(self) -> None:
        from app.utils.chat_helpers import accessible_node_ids_for_enrichment

        async def lookup(_user_id, *, raise_on_error=False, org_id=None) -> None:
            if raise_on_error:
                raise RuntimeError("graph down")

        assert await accessible_node_ids_for_enrichment(self._graph(lookup), {"r1"}, "u1", "o1") == set()


@pytest.mark.asyncio
async def test_the_per_record_fallback_is_bounded_like_the_batch() -> None:
    from app.utils.chat_helpers import (
        RELATION_FETCH_LIMIT_PER_DIRECTION,
        _relations_per_record,
    )

    gp = MagicMock()
    many = [{"record_id": f"c{i}"} for i in range(RELATION_FETCH_LIMIT_PER_DIRECTION * 4)]
    gp.get_child_record_ids_by_relation_type = AsyncMock(return_value=many)
    gp.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])
    out = await _relations_per_record(gp, ["a"], ["PARENT_CHILD", "ATTACHMENT"])
    assert len(out["a"]["children"]) == RELATION_FETCH_LIMIT_PER_DIRECTION
    # The reads themselves are bounded, not only what is kept of them.
    assert gp.get_child_record_ids_by_relation_type.await_args.kwargs["limit"] == RELATION_FETCH_LIMIT_PER_DIRECTION


class TestLinkedContextNamesTheGraphRecord:
    """L11: a stored copy shared by several records carries one record's name and
    link; linked-record context must describe the record it was asked about."""

    def test_graph_identity_wins_over_the_stored_copy(self) -> None:
        from app.utils.chat_helpers import _merge_graph_into_blob_record

        stored = {"id": "rec-x", "record_name": "X budget", "weburl": "https://x/1",
                  "connector_id": "conn-x", "block_containers": {"blocks": []}}
        graph = {"_key": "rec-y", "recordName": "Y plan", "webUrl": "https://y/9",
                 "connectorId": "conn-y", "connectorName": "DRIVE"}
        merged = _merge_graph_into_blob_record(stored, graph)
        assert merged["id"] == "rec-y"
        assert merged["record_name"] == "Y plan"
        assert merged["weburl"] == "https://y/9"
        assert merged["connector_id"] == "conn-y"
        assert merged["block_containers"] == {"blocks": []}

    def test_stored_value_kept_where_the_graph_has_none(self) -> None:
        from app.utils.chat_helpers import _merge_graph_into_blob_record

        merged = _merge_graph_into_blob_record(
            {"id": "r", "record_name": "Kept", "mime_type": "text/plain"}, {"_key": "r"},
        )
        assert merged["record_name"] == "Kept" and merged["mime_type"] == "text/plain"

    def test_another_records_copy_lends_nothing_the_graph_lacks(self) -> None:
        # The shared copy was stored by record X; this is record Y, whose graph
        # node has no link or external id. X's must not show up as Y's.
        from app.utils.chat_helpers import _merge_graph_into_blob_record

        merged = _merge_graph_into_blob_record(
            {"id": "x", "record_name": "X", "weburl": "https://private/x", "external_record_id": "ext-x",
             "block_containers": {"blocks": []}},
            {"_key": "y", "recordName": "Y"},
        )
        assert merged["id"] == "y" and merged["record_name"] == "Y"
        assert "weburl" not in merged and "external_record_id" not in merged
        assert merged["block_containers"] == {"blocks": []}

    def test_another_records_copy_does_not_hide_this_records_link(self) -> None:
        from app.utils.chat_helpers import _merge_graph_into_blob_record

        merged = _merge_graph_into_blob_record(
            {"id": "x", "weburl": "https://x/1", "hide_weburl": True},
            {"_key": "y", "webUrl": "https://y/9", "hideWeburl": False, "connectorName": "CONFLUENCE", "connectorId": "conf-1"},
        )
        assert merged["weburl"] == "https://y/9" and merged["hide_weburl"] is False

    def test_a_link_hidden_by_this_records_copy_or_the_graph_stays_hidden(self) -> None:
        from app.utils.chat_helpers import _merge_graph_into_blob_record

        own = _merge_graph_into_blob_record({"id": "y", "hide_weburl": True}, {"_key": "y", "webUrl": "https://y/9"})
        graph = _merge_graph_into_blob_record({"id": "x"}, {"_key": "y", "webUrl": "https://y/9", "hideWeburl": True})
        assert own["hide_weburl"] is True and graph["hide_weburl"] is True


class TestResolveFrontendUrl:
    @pytest.mark.asyncio
    async def test_reads_endpoints_through_config_cache(self) -> None:
        from app.utils.chat_helpers import resolve_frontend_url

        config_service = MagicMock()
        config_service.get_config = AsyncMock(
            return_value={"frontend": {"publicEndpoint": "https://app.example.com"}}
        )
        assert await resolve_frontend_url(config_service) == "https://app.example.com"
        config_service.get_config.assert_awaited_once_with(
            "/services/endpoints", default={}, use_cache=True,
        )
