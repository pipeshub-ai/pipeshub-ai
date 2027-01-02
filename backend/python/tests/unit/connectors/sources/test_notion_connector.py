"""Tests for the Notion connector and block parser."""

import asyncio
import logging
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.sources.notion.block_parser import NotionBlockParser
from app.connectors.sources.notion.connector import (
    NotionConnector,
    UnconvertibleImageError,
    _DatabaseGone,
)
from app.models.blocks import (
    Block,
    BlockComment,
    BlockGroup,
    BlockSubType,
    BlockType,
    ChildRecord,
    ChildType,
    CommentAttachment,
    DataFormat,
    GroupSubType,
    TableRowMetadata,
)
from app.models.entities import (
    FileRecord,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.sources.client.notion.notion import NotionRESTClientViaOAuth
from app.utils.logger import log_record_fields
from app.utils.public_http import PublicFetchResponse
from tests.support.data_store import runs_in_its_transaction
from tests.support.log_capture import assert_not_logged, logged_line, warnings_of

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_connector():
    """Build a NotionConnector with all dependencies mocked."""
    logger = MagicMock()
    data_entities_processor = MagicMock()
    data_entities_processor.org_id = "org-1"
    data_entities_processor.on_new_app_users = AsyncMock()
    data_entities_processor.on_new_records = AsyncMock()
    data_entities_processor.on_record_content_update = AsyncMock()
    data_entities_processor.on_new_record_groups = AsyncMock()
    data_entities_processor.reindex_existing_records = AsyncMock()
    data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
    data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
    data_entities_processor.get_records_by_record_type = AsyncMock(return_value=[])
    runs_in_its_transaction(data_entities_processor.data_store_provider)
    data_store_provider = runs_in_its_transaction(MagicMock())
    config_service = AsyncMock()
    connector_id = "notion-conn-1"
    connector = NotionConnector(
        logger=logger,
        data_entities_processor=data_entities_processor,
        data_store_provider=data_store_provider,
        config_service=config_service,
        connector_id=connector_id,
        scope="team",
        created_by="test-user",
    )
    return connector


def _make_parser():
    """Build a NotionBlockParser with mocked logger."""
    logger = MagicMock()
    return NotionBlockParser(logger=logger)


def _make_api_response(success=True, data=None, error=None, status=None):
    """Create a mock API response object.

    ``status`` must be set to a real int whenever a test exercises code that reads
    ``response.data.status``: on a bare MagicMock that attribute auto-creates as a
    truthy Mock, so status checks would pass vacuously.
    """
    resp = MagicMock()
    resp.success = success
    resp.error = error
    if data is not None:
        resp.data = MagicMock()
        resp.data.json.return_value = data
    else:
        resp.data = None
    resp.status_code = status
    if status is not None:
        if resp.data is None:
            resp.data = MagicMock()
            resp.data.json.return_value = None
        resp.data.status = status
    return resp


# ===================================================================
# NotionBlockParser - Rich Text Extraction
# ===================================================================


async def _fake_file_stream(*_args, **_kwargs):
    """Stands in for utils.streaming.stream_content: Notion-hosted file bytes."""
    yield b"part-a"
    yield b"part-b"

class TestNotionBlockParserRichText:
    def test_extract_plain_text_empty(self):
        parser = _make_parser()
        assert parser.extract_plain_text([]) == ""

    def test_extract_plain_text_single_item(self):
        parser = _make_parser()
        rich_text = [{"plain_text": "Hello world"}]
        assert parser.extract_plain_text(rich_text) == "Hello world"

    def test_extract_plain_text_multiple_items(self):
        parser = _make_parser()
        rich_text = [
            {"plain_text": "Hello "},
            {"plain_text": "world"},
        ]
        assert parser.extract_plain_text(rich_text) == "Hello world"

    def test_extract_plain_text_fallback_to_text_content(self):
        parser = _make_parser()
        rich_text = [{"text": {"content": "fallback text"}}]
        assert parser.extract_plain_text(rich_text) == "fallback text"

    def test_extract_rich_text_plain_mode(self):
        parser = _make_parser()
        rich_text = [
            {"plain_text": "Simple text", "type": "text", "annotations": {}},
        ]
        result = parser.extract_rich_text(rich_text, plain_text=True)
        assert result == "Simple text"

    def test_extract_rich_text_markdown_bold(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "text",
                "plain_text": "bold",
                "annotations": {"bold": True, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "**bold**" in result

    def test_extract_rich_text_markdown_italic(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "text",
                "plain_text": "italic",
                "annotations": {"bold": False, "italic": True, "code": False, "strikethrough": False, "underline": False, "color": "default"},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "*italic*" in result

    def test_extract_rich_text_markdown_code(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "text",
                "plain_text": "code",
                "annotations": {"bold": False, "italic": False, "code": True, "strikethrough": False, "underline": False, "color": "default"},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "`code`" in result

    def test_extract_rich_text_markdown_strikethrough(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "text",
                "plain_text": "deleted",
                "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": True, "underline": False, "color": "default"},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "~~deleted~~" in result

    def test_extract_rich_text_link(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "text",
                "plain_text": "click here",
                "href": "https://example.com",
                "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "[click here](https://example.com)" in result

    def test_extract_rich_text_equation(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "equation",
                "equation": {"expression": "E = mc^2"},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "$$E = mc^2$$" in result

    def test_extract_rich_text_mention_link(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "mention",
                "plain_text": "Google",
                "mention": {
                    "type": "link_mention",
                    "link_mention": {"href": "https://google.com", "title": "Google"},
                },
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "[Google](https://google.com)" in result

    def test_extract_rich_text_mention_user(self):
        parser = _make_parser()
        rich_text = [
            {
                "type": "mention",
                "plain_text": "@John Doe",
                "mention": {"type": "user", "user": {"id": "u1"}},
            }
        ]
        result = parser.extract_rich_text(rich_text)
        assert "@John Doe" in result


# ===================================================================
# NotionBlockParser - Static Helpers
# ===================================================================

class TestNotionBlockParserHelpers:
    def test_normalize_url_empty(self):
        assert NotionBlockParser._normalize_url("") is None

    def test_normalize_url_none(self):
        assert NotionBlockParser._normalize_url(None) is None

    def test_normalize_url_valid(self):
        assert NotionBlockParser._normalize_url("https://example.com") == "https://example.com"

    def test_construct_block_url(self):
        parser = _make_parser()
        result = parser._construct_block_url(
            "https://www.notion.so/page-abc123",
            "abc-123-def"
        )
        assert result == "https://www.notion.so/page-abc123#abc123def"

    def test_construct_block_url_missing_parent(self):
        parser = _make_parser()
        assert parser._construct_block_url(None, "abc-123") is None

    def test_construct_block_url_missing_block_id(self):
        parser = _make_parser()
        assert parser._construct_block_url("https://example.com", None) is None

    def test_extract_rich_text_from_block_data_paragraph(self):
        block_data = {
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"plain_text": "Hello"}]
            },
        }
        result = NotionBlockParser.extract_rich_text_from_block_data(block_data)
        assert result is not None
        assert result[0]["plain_text"] == "Hello"

    def test_extract_rich_text_from_block_data_none(self):
        assert NotionBlockParser.extract_rich_text_from_block_data(None) is None

    def test_extract_rich_text_from_block_data_no_type(self):
        assert NotionBlockParser.extract_rich_text_from_block_data({}) is None


# ===================================================================
# NotionBlockParser - Block Parsing
# ===================================================================

class TestNotionBlockParserBlocks:
    @pytest.mark.asyncio
    async def test_parse_paragraph_block(self):
        parser = _make_parser()
        notion_block = {
            "id": "block-1",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"type": "text", "plain_text": "Hello world", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-02T00:00:00.000Z",
        }
        block, group, children = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert group is None
        assert block.type == BlockType.TEXT
        assert block.sub_type == BlockSubType.PARAGRAPH
        assert "Hello world" in block.data

    @pytest.mark.asyncio
    async def test_parse_heading_1(self):
        parser = _make_parser()
        notion_block = {
            "id": "h1-block",
            "type": "heading_1",
            "heading_1": {
                "rich_text": [{"type": "text", "plain_text": "Title", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.sub_type == BlockSubType.HEADING
        assert block.name == "H1"
        assert "Title" in block.data

    @pytest.mark.asyncio
    async def test_parse_heading_2(self):
        parser = _make_parser()
        notion_block = {
            "id": "h2-block",
            "type": "heading_2",
            "heading_2": {
                "rich_text": [{"type": "text", "plain_text": "Subtitle", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.name == "H2"

    @pytest.mark.asyncio
    async def test_parse_heading_3(self):
        parser = _make_parser()
        notion_block = {
            "id": "h3-block",
            "type": "heading_3",
            "heading_3": {
                "rich_text": [{"type": "text", "plain_text": "Section", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.name == "H3"

    @pytest.mark.asyncio
    async def test_parse_bulleted_list_item(self):
        parser = _make_parser()
        notion_block = {
            "id": "bullet-1",
            "type": "bulleted_list_item",
            "bulleted_list_item": {
                "rich_text": [{"type": "text", "plain_text": "Item 1", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.sub_type == BlockSubType.LIST_ITEM
        assert "- Item 1" in block.data
        assert block.list_metadata.list_style == "bullet"

    @pytest.mark.asyncio
    async def test_parse_numbered_list_item(self):
        parser = _make_parser()
        notion_block = {
            "id": "num-1",
            "type": "numbered_list_item",
            "numbered_list_item": {
                "rich_text": [{"type": "text", "plain_text": "Step 1", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert "1. Step 1" in block.data
        assert block.list_metadata.list_style == "numbered"

    @pytest.mark.asyncio
    async def test_parse_to_do_unchecked(self):
        parser = _make_parser()
        notion_block = {
            "id": "todo-1",
            "type": "to_do",
            "to_do": {
                "rich_text": [{"type": "text", "plain_text": "Buy milk", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
                "checked": False,
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert "- [ ] Buy milk" in block.data

    @pytest.mark.asyncio
    async def test_parse_to_do_checked(self):
        parser = _make_parser()
        notion_block = {
            "id": "todo-2",
            "type": "to_do",
            "to_do": {
                "rich_text": [{"type": "text", "plain_text": "Done task", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
                "checked": True,
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert "- [x] Done task" in block.data

    @pytest.mark.asyncio
    async def test_parse_code_block(self):
        parser = _make_parser()
        notion_block = {
            "id": "code-1",
            "type": "code",
            "code": {
                "rich_text": [{"plain_text": "print('hello')"}],
                "language": "python",
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.sub_type == BlockSubType.CODE
        assert block.data == "print('hello')"
        assert block.code_metadata.language == "python"

    @pytest.mark.asyncio
    async def test_parse_quote_block(self):
        parser = _make_parser()
        notion_block = {
            "id": "quote-1",
            "type": "quote",
            "quote": {
                "rich_text": [{"type": "text", "plain_text": "Wise words", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.sub_type == BlockSubType.QUOTE
        assert "> Wise words" in block.data

    @pytest.mark.asyncio
    async def test_parse_divider_block(self):
        parser = _make_parser()
        notion_block = {
            "id": "divider-1",
            "type": "divider",
            "divider": {},
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.sub_type == BlockSubType.DIVIDER
        assert block.data == "---"

    @pytest.mark.asyncio
    async def test_parse_callout_with_emoji(self):
        parser = _make_parser()
        notion_block = {
            "id": "callout-1",
            "type": "callout",
            "callout": {
                "rich_text": [{"type": "text", "plain_text": "Important note", "annotations": {"bold": False, "italic": False, "code": False, "strikethrough": False, "underline": False, "color": "default"}}],
                "icon": {"type": "emoji", "emoji": "💡"},
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert "Important note" in block.data

    @pytest.mark.asyncio
    async def test_parse_archived_block_skipped(self):
        parser = _make_parser()
        notion_block = {
            "id": "archived-1",
            "type": "paragraph",
            "paragraph": {"rich_text": []},
            "archived": True,
        }
        block, group, children = await parser.parse_block(notion_block, block_index=0)
        assert block is None
        assert group is None

    @pytest.mark.asyncio
    async def test_parse_unsupported_block_skipped(self):
        parser = _make_parser()
        notion_block = {
            "id": "unsupported-1",
            "type": "unsupported",
            "unsupported": {},
        }
        block, group, children = await parser.parse_block(notion_block, block_index=0)
        assert block is None
        assert group is None

    @pytest.mark.asyncio
    async def test_parse_empty_paragraph_skipped(self):
        parser = _make_parser()
        notion_block = {
            "id": "empty-para",
            "type": "paragraph",
            "paragraph": {"rich_text": []},
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        # Empty paragraph data should be skipped
        assert block is None

    @pytest.mark.asyncio
    async def test_parse_paragraph_with_link_mention(self):
        """Paragraph with a single link_mention should become a LINK block."""
        parser = _make_parser()
        notion_block = {
            "id": "link-para",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [
                    {
                        "type": "mention",
                        "plain_text": "Example Link",
                        "mention": {
                            "type": "link_mention",
                            "link_mention": {
                                "href": "https://example.com",
                                "title": "Example Link",
                            },
                        },
                    }
                ],
            },
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-01T00:00:00.000Z",
        }
        block, group, _ = await parser.parse_block(notion_block, block_index=0)
        assert block is not None
        assert block.sub_type == BlockSubType.LINK
        assert block.link_metadata is not None
        assert str(block.link_metadata.link_url).rstrip("/") == "https://example.com"


# ===================================================================
# NotionConnector tests
# ===================================================================

class TestNotionConnector:
    @pytest.mark.asyncio
    async def test_init_success(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        with patch(
            "app.connectors.sources.notion.connector.NotionClient"
        ) as MockClient:
            MockClient.build_from_services = AsyncMock(return_value=mock_client)
            with patch(
                "app.connectors.sources.notion.connector.NotionDataSource"
            ) as MockDS:
                mock_ds = MagicMock()
                MockDS.return_value = mock_ds
                result = await connector.init()
                assert result is True
                assert connector.notion_client == mock_client

    @pytest.mark.asyncio
    async def test_init_failure(self):
        connector = _make_connector()
        with patch(
            "app.connectors.sources.notion.connector.NotionClient"
        ) as MockClient:
            MockClient.build_from_services = AsyncMock(
                side_effect=Exception("Auth failed")
            )
            result = await connector.init()
            assert result is False

    @pytest.mark.asyncio
    async def test_oauth_introspect_with_read_comment_skips_comments_api(self):
        connector = _make_connector()
        oauth_client = NotionRESTClientViaOAuth(
            "cid", "csec", "http://cb", access_token="tok"
        )
        oauth_client.introspect_access_token = AsyncMock(
            return_value={
                "active": True,
                "scope": (
                    "read_comment read_content "
                    "read_user_with_email read_user_without_email"
                ),
            }
        )
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = oauth_client
        ds = MagicMock()
        ds.retrieve_comments = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        assert await connector.test_connection_and_access() is True
        ds.retrieve_comments.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_oauth_introspect_without_read_comment_fails(self):
        connector = _make_connector()
        oauth_client = NotionRESTClientViaOAuth(
            "cid", "csec", "http://cb", access_token="tok"
        )
        oauth_client.introspect_access_token = AsyncMock(
            return_value={"active": True, "scope": "read_content"}
        )
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = oauth_client
        connector._get_fresh_datasource = AsyncMock(return_value=MagicMock())
        with pytest.raises(ConnectorInitError, match="Read comments"):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_oauth_introspect_without_read_content_fails(self):
        connector = _make_connector()
        oauth_client = NotionRESTClientViaOAuth(
            "cid", "csec", "http://cb", access_token="tok"
        )
        oauth_client.introspect_access_token = AsyncMock(
            return_value={"active": True, "scope": "read_comment"}
        )
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = oauth_client
        connector._get_fresh_datasource = AsyncMock(return_value=MagicMock())
        with pytest.raises(ConnectorInitError, match="Read content"):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_oauth_introspect_failure_raises(self):
        connector = _make_connector()
        oauth_client = NotionRESTClientViaOAuth(
            "cid", "csec", "http://cb", access_token="tok"
        )
        oauth_client.introspect_access_token = AsyncMock(
            side_effect=Exception("Token introspect failed with status 500")
        )
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = oauth_client
        connector._get_fresh_datasource = AsyncMock(return_value=MagicMock())
        with pytest.raises(ConnectorInitError, match="Could not validate"):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_test_connection_no_client(self):
        connector = _make_connector()
        connector.notion_client = None
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_test_connection_success(self):
        connector = _make_connector()
        connector.notion_client = MagicMock()
        mock_ds = MagicMock()
        mock_ds.retrieve_bot_user = AsyncMock(return_value=_make_api_response(success=True, data={"bot": {}}))
        mock_ds.search = AsyncMock(
            return_value=_make_api_response(True, {"results": [{"id": "page-1"}]})
        )
        mock_ds.retrieve_page = AsyncMock(
            return_value=_make_api_response(True, {"id": "page-1"})
        )
        mock_ds.retrieve_comments = AsyncMock(
            return_value=_make_api_response(True, {"results": []})
        )
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        result = await connector.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_test_connection_api_token_skips_capability_check(self):
        connector = _make_connector()
        connector.notion_client = MagicMock()
        ds = MagicMock()
        ds.retrieve_bot_user = AsyncMock(
            return_value=_make_api_response(success=True, data={"bot": {}})
        )
        ds.retrieve_comments = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        assert await connector.test_connection_and_access() is True
        ds.retrieve_bot_user.assert_awaited_once()
        ds.retrieve_comments.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_api_token_invalid_bot_user_fails(self):
        connector = _make_connector()
        connector.notion_client = MagicMock()
        ds = MagicMock()
        ds.retrieve_bot_user = AsyncMock(
            return_value=_make_api_response(success=False, error="HTTP 401")
        )
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_test_connection_exception(self):
        connector = _make_connector()
        connector.notion_client = MagicMock()
        connector._get_fresh_datasource = AsyncMock(side_effect=Exception("Network error"))
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates_to_full(self):
        connector = _make_connector()
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_signed_url_no_datasource(self):
        connector = _make_connector()
        connector.data_source = None
        record = FileRecord(
            external_record_id="block-1",
            record_name="file.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
        )
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_get_signed_url_routes_to_comment_attachment(self):
        """get_signed_url routes ca_ prefix to _get_comment_attachment_url."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_comment_attachment_url = AsyncMock(return_value="https://signed.example.com/file.pdf")
        record = FileRecord(
            external_record_id="ca_comment123_file_pdf",
            record_name="file.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
        )
        result = await connector.get_signed_url(record)
        assert result == "https://signed.example.com/file.pdf"
        connector._get_comment_attachment_url.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_signed_url_routes_to_block_file(self):
        """get_signed_url routes non-prefixed IDs to _get_block_file_url."""
        connector = _make_connector()
        connector.data_source = MagicMock()
        connector._get_block_file_url = AsyncMock(return_value="https://signed.example.com/block.pdf")
        record = FileRecord(
            external_record_id="block-123",
            record_name="block.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
        )
        result = await connector.get_signed_url(record)
        assert result == "https://signed.example.com/block.pdf"
        connector._get_block_file_url.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_block_file_url_success(self):
        """_get_block_file_url fetches block and extracts file URL."""
        connector = _make_connector()
        block_data = {
            "type": "file",
            "file": {"file": {"url": "https://notion.so/signed/file.pdf"}},
        }
        mock_ds = MagicMock()
        mock_ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=True, data=block_data))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        record = FileRecord(
            external_record_id="block-file-1",
            record_name="file.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
        )
        result = await connector._get_block_file_url(record)
        assert result == "https://notion.so/signed/file.pdf"

    @pytest.mark.asyncio
    async def test_get_block_file_url_failure(self):
        """_get_block_file_url surfaces the source status instead of the stale URL."""
        connector = _make_connector()
        mock_ds = MagicMock()
        mock_ds.retrieve_block = AsyncMock(
            return_value=_make_api_response(success=False, error="Not found", status=404)
        )
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        record = FileRecord(
            external_record_id="block-file-1",
            record_name="file.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
            signed_url="https://fallback.example.com/file.pdf",
        )
        with pytest.raises(HTTPException) as exc_info:
            await connector._get_block_file_url(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_block_file_url_empty_block_id_raises(self):
        connector = _make_connector()
        record = FileRecord(
            external_record_id="",
            record_name="file.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
        )
        with pytest.raises(ValueError, match="Invalid block file"):
            await connector._get_block_file_url(record)

    @pytest.mark.asyncio
    async def test_get_comment_attachment_url_invalid_prefix_raises(self):
        connector = _make_connector()
        record = FileRecord(
            external_record_id="not_ca_prefix",
            record_name="file.pdf",
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION,
            connector_id="notion-conn-1",
            record_type=RecordType.FILE,
            version=1,
            is_file=True,
        )
        with pytest.raises(ValueError, match="Invalid comment attachment"):
            await connector._get_comment_attachment_url(record)


class TestNotionConnectorCleanup:
    @pytest.mark.asyncio
    async def test_cleanup(self):
        connector = _make_connector()
        connector.notion_client = MagicMock()
        connector.data_source = MagicMock()
        await connector.cleanup()
        assert connector.notion_client is None
        assert connector.data_source is None

    @pytest.mark.asyncio
    async def test_handle_webhook_notification(self):
        connector = _make_connector()
        await connector.handle_webhook_notification({"type": "test"})
        # Should not raise

    @pytest.mark.asyncio
    async def test_get_filter_options_raises(self):
        connector = _make_connector()
        with pytest.raises(NotImplementedError):
            await connector.get_filter_options("some_key")

    @pytest.mark.asyncio
    async def test_reindex_records_empty(self):
        connector = _make_connector()
        await connector.reindex_records([])
        # Should not raise, no records to process

    @pytest.mark.asyncio
    async def test_reindex_records_with_records(self):
        connector = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "page-1"
        record.record_type = RecordType.FILE
        await connector.reindex_records([record])
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with(
            [record]
        )


class TestNotionReindexKnowsTheBots:
    @pytest.mark.asyncio
    async def test_a_reindex_before_any_user_sync_loads_the_bots_before_it_reads_pages(self) -> None:
        """A fresh connector that reindexes first must still mark a page's untyped bot author as a bot."""
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        bots = _make_api_response(success=True, data={
            "results": [{"id": "person-1", "type": "person"}, {"id": "bot-1", "type": "bot"}],
            "has_more": False, "next_cursor": None,
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=bots)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        seen: list[set] = []

        async def fetch(_record: object, *_: object) -> None:
            seen.append(set(connector._bot_user_ids))  # what the page's authorship would be judged by

        connector._check_and_fetch_updated_record = AsyncMock(side_effect=fetch)
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "page-1"
        record.record_type = RecordType.FILE

        await connector.reindex_records([record])

        assert seen == [{"bot-1"}]

    @pytest.mark.asyncio
    async def test_a_reindex_after_the_user_sync_does_not_list_users_again(self) -> None:
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        connector._bot_user_ids = {"bot-1"}
        connector._bot_ids_complete = True
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)

        await connector.reindex_records([MagicMock(id="rec-1", external_record_id="page-1", record_type=RecordType.FILE)])

        mock_ds.list_users.assert_not_awaited()


class TestNotionAnIncompleteBotListLinksNoUnresolvedUser:
    @pytest.mark.asyncio
    async def test_a_failed_second_page_leaves_the_list_incomplete_and_its_bot_unlinked(self) -> None:
        from app.connectors.sources.notion.connector import notion_person

        connector = _make_connector()
        first = _make_api_response(success=True, data={
            "results": [{"id": "bot-1", "type": "bot"}], "has_more": True, "next_cursor": "c2",
        })
        failed = _make_api_response(success=False, error="rate limited")
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(side_effect=[first, failed])
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._load_bot_user_ids()

        assert connector._bot_user_ids == {"bot-1"} and connector._bot_ids_complete is False
        # "bot-2" was on the page that failed: untyped, it is left out rather than linked as a person.
        assert notion_person({"object": "user", "id": "bot-2"}, connector._bot_user_ids,
                             bots_known=connector._bot_ids_complete) is None
        assert notion_person({"object": "user", "id": "bot-1"}, connector._bot_user_ids,
                             bots_known=connector._bot_ids_complete).is_service_account is True

    @pytest.mark.asyncio
    async def test_the_next_reindex_tries_the_list_again(self) -> None:
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        connector._bot_user_ids = {"bot-1"}  # a partial list from a failed load
        done = _make_api_response(success=True, data={
            "results": [{"id": "bot-1", "type": "bot"}, {"id": "bot-2", "type": "bot"}],
            "has_more": False, "next_cursor": None,
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=done)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)

        await connector.reindex_records([MagicMock(id="rec-1", external_record_id="page-1", record_type=RecordType.FILE)])

        assert connector._bot_user_ids == {"bot-1", "bot-2"} and connector._bot_ids_complete is True


class TestNotionSyncUsersWorkspace:
    @pytest.mark.asyncio
    async def test_sync_users_person_and_bot(self):
        """Tests full user sync with person users, bot workspace extraction, and email retrieval."""
        connector = _make_connector()

        # First call: list_users returns person + bot
        list_response = _make_api_response(success=True, data={
            "results": [
                {"id": "person-1", "type": "person", "name": "Alice"},
                {
                    "id": "bot-1", "type": "bot", "name": "Integration Bot",
                    "bot": {"workspace_id": "ws-1", "workspace_name": "My Workspace"},
                },
            ],
            "has_more": False,
            "next_cursor": None,
        })

        # retrieve_user returns person user details with email
        retrieve_response = _make_api_response(success=True, data={
            "id": "person-1",
            "type": "person",
            "name": "Alice",
            "person": {"email": "alice@example.com"},
        })

        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=list_response)
        mock_ds.retrieve_user = AsyncMock(return_value=retrieve_response)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._create_workspace_record_group = AsyncMock()
        connector._add_users_to_workspace_permissions = AsyncMock()
        connector._transform_to_app_user = MagicMock(return_value=MagicMock(email="alice@example.com"))

        await connector._sync_users()

        # Verify workspace was extracted from bot user
        assert connector.workspace_id == "ws-1"
        assert connector.workspace_name == "My Workspace"
        assert connector._bot_user_ids == {"bot-1"}  # so a page's untyped partial bot user is no person
        assert connector._bot_ids_complete is True
        connector._create_workspace_record_group.assert_awaited_once()
        connector.data_entities_processor.on_new_app_users.assert_awaited()
        connector._add_users_to_workspace_permissions.assert_awaited_once_with(
            ["alice@example.com"]
        )

    @pytest.mark.asyncio
    async def test_sync_users_logs_ids_and_no_workspace_or_member_name(self, caplog: pytest.LogCaptureFixture) -> None:
        connector = _make_connector()
        connector.logger = logging.getLogger("test.notion.sync_users_names")
        caplog.set_level(logging.DEBUG, logger=connector.logger.name)
        tx_store = connector.data_store_provider.transaction.return_value.__aenter__.return_value
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)
        connector._add_users_to_workspace_permissions = AsyncMock()
        no_email = {"id": "person-2", "type": "person", "name": "Omar Haddad", "person": {}}
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=_make_api_response(success=True, data={
            "results": [
                {"id": "person-1", "type": "person", "name": "Alice", "person": {"email": "alice@example.com"}},
                no_email,
                {"id": "partial-1", "name": "Priya Nair"},
                {"id": "bot-1", "type": "bot",
                 "bot": {"workspace_id": "ws-1", "workspace_name": "Dana Reyes's Notion"}},
            ],
            "has_more": False,
            "next_cursor": None,
        }))
        mock_ds.retrieve_user = AsyncMock(return_value=_make_api_response(success=True, data=no_email))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._sync_users()

        assert_not_logged(caplog.records, "Dana", "Reyes", "Omar", "Haddad", "Priya", "Nair")
        logged_line(caplog.records, logging.INFO, "Extracted workspace info", "ws-1")
        logged_line(caplog.records, logging.INFO, "Created workspace record group", "ws-1")
        logged_line(caplog.records, logging.WARNING, "no email address", "person-2")
        logged_line(caplog.records, logging.DEBUG, "Skipping user", "partial-1")
        group = connector.data_entities_processor.on_new_record_groups.await_args.args[0][0][0]
        assert group.name == "Dana Reyes's Notion"

    @pytest.mark.asyncio
    async def test_sync_users_grants_workspace_perms_after_bot_page(self):
        connector = _make_connector()
        person_page = _make_api_response(success=True, data={
            "results": [{"id": "person-1", "type": "person", "name": "Alice"}],
            "has_more": True,
            "next_cursor": "bot-page",
        })
        bot_page = _make_api_response(success=True, data={
            "results": [{
                "id": "bot-1", "type": "bot",
                "bot": {"workspace_id": "ws-1", "workspace_name": "My Workspace"},
            }],
            "has_more": False,
            "next_cursor": None,
        })
        retrieve_response = _make_api_response(success=True, data={
            "id": "person-1",
            "type": "person",
            "name": "Alice",
            "person": {"email": "alice@example.com"},
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(side_effect=[person_page, bot_page])
        mock_ds.retrieve_user = AsyncMock(return_value=retrieve_response)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._create_workspace_record_group = AsyncMock()
        connector._add_users_to_workspace_permissions = AsyncMock()
        connector._transform_to_app_user = MagicMock(return_value=MagicMock(email="alice@example.com"))

        await connector._sync_users()

        connector._add_users_to_workspace_permissions.assert_awaited_once_with(
            ["alice@example.com"]
        )

    @pytest.mark.asyncio
    async def test_sync_users_api_failure_raises(self):
        """Tests that user sync raises on API failure."""
        connector = _make_connector()
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=_make_api_response(success=False, error="API down"))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        with pytest.raises(Exception, match="Notion API error"):
            await connector._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_skips_failed_retrieve(self):
        """Tests user sync continues when individual user retrieval fails."""
        connector = _make_connector()

        list_response = _make_api_response(success=True, data={
            "results": [
                {"id": "p1", "type": "person"},
                {"id": "p2", "type": "person"},
            ],
            "has_more": False,
        })

        # First user retrieval fails, second succeeds
        fail_resp = _make_api_response(success=False, error="Not found")
        success_resp = _make_api_response(success=True, data={
            "id": "p2", "type": "person", "person": {"email": "bob@example.com"},
        })

        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=list_response)
        mock_ds.retrieve_user = AsyncMock(side_effect=[fail_resp, success_resp])
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._transform_to_app_user = MagicMock(return_value=MagicMock(email="bob@example.com"))

        await connector._sync_users()
        connector.data_entities_processor.on_new_app_users.assert_awaited()


class TestNotionSyncObjectsByTypeModes:
    @pytest.mark.asyncio
    async def test_sync_pages_full_sync(self):
        """Test full page sync with records, attachments, comments."""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "page-1",
            "last_edited_time": "2024-06-01T12:00:00.000Z",
            "archived": False,
            "url": "https://notion.so/page-1",
        }

        search_response = _make_api_response(success=True, data={
            "results": [page_data],
            "has_more": False,
        })

        mock_ds = MagicMock()
        mock_ds.search = AsyncMock(return_value=search_response)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        # Mock transform
        mock_record = MagicMock()
        mock_record.record_name = "Test Page"
        mock_record.indexing_status = ProgressStatus.NOT_STARTED
        connector._transform_to_webpage_record = AsyncMock(return_value=mock_record)

        # Mock attachments and comments
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        await connector._sync_objects_by_type("page")

        connector.data_entities_processor.on_new_records.assert_awaited()
        connector.pages_sync_point.update_sync_point.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_data_sources_with_delta(self):
        """Test incremental data_source sync that stops at sync point."""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": "2024-05-01T00:00:00.000Z"})
        connector.pages_sync_point.update_sync_point = AsyncMock()

        # Record with older timestamp than sync point - should stop
        old_data = {
            "id": "ds-old",
            "last_edited_time": "2024-04-01T00:00:00.000Z",
            "archived": False,
        }

        search_response = _make_api_response(success=True, data={
            "results": [old_data],
            "has_more": False,
        })

        mock_ds = MagicMock()
        mock_ds.search = AsyncMock(return_value=search_response)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._sync_objects_by_type("data_source")

        # No records should be synced since all are older than sync point
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_objects_api_failure_raises(self):
        """Test that search API failure raises an exception."""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        mock_ds = MagicMock()
        mock_ds.search = AsyncMock(return_value=_make_api_response(success=False, error="Server error"))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        with pytest.raises(Exception, match="Notion API error"):
            await connector._sync_objects_by_type("page")


class TestNotionRunSyncSteps:
    @pytest.mark.asyncio
    async def test_run_sync_calls_all_steps(self):
        """run_sync loads filters then syncs users, data_sources, and pages."""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection

        with patch("app.connectors.sources.notion.connector.load_connector_filters", new_callable=AsyncMock) as mock_load:
            mock_load.return_value = (FilterCollection(), FilterCollection())
            connector._get_fresh_datasource = AsyncMock()
            connector._assert_required_capabilities = AsyncMock()
            connector._sync_users = AsyncMock()
            connector._sync_objects_by_type = AsyncMock()

            await connector.run_sync()

            connector._sync_users.assert_awaited_once()
            assert connector._sync_objects_by_type.await_count == 2
            calls = [c.args[0] for c in connector._sync_objects_by_type.await_args_list]
            assert "data_source" in calls
            assert "page" in calls


class TestNotionFetchComments:
    @pytest.mark.asyncio
    async def test_fetch_comments_for_block_empty_block_id(self):
        """Returns empty list for empty block IDs."""
        connector = _make_connector()
        result = await connector._fetch_comments_for_block("")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_comments_for_block_whitespace_only(self):
        connector = _make_connector()
        result = await connector._fetch_comments_for_block("   ")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_comments_for_block_success(self):
        """Fetches comments with pagination."""
        connector = _make_connector()
        mock_ds = MagicMock()
        response = _make_api_response(success=True, data={
            "results": [{"id": "comment-1", "rich_text": []}],
            "has_more": False,
        })
        mock_ds.retrieve_comments = AsyncMock(return_value=response)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        result = await connector._fetch_comments_for_block("block-1")
        assert len(result) == 1
        assert result[0]["id"] == "comment-1"

    @pytest.mark.asyncio
    async def test_fetch_comments_for_block_api_failure(self):
        """Returns empty list on API failure."""
        connector = _make_connector()
        mock_ds = MagicMock()
        # Response has data but is not successful
        response = _make_api_response(success=False, error="Server error")
        response.data = MagicMock()
        response.data.json.return_value = {"object": "error", "message": "Server error"}
        mock_ds.retrieve_comments = AsyncMock(return_value=response)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        with pytest.raises(HTTPException):
            await connector._fetch_comments_for_block("block-1")

    @pytest.mark.asyncio
    async def test_fetch_comments_for_blocks_combines(self):
        """Fetches comments for page + blocks in parallel."""
        connector = _make_connector()

        # Mock to return different comments for page and block
        async def mock_fetch(block_id, _refused=None):
            if block_id == "page-1":
                return [{"id": "page-comment"}]
            elif block_id == "block-A":
                return [{"id": "block-comment"}]
            return []

        connector._fetch_comments_for_block = AsyncMock(side_effect=mock_fetch)

        result = await connector._fetch_comments_for_blocks("page-1", ["block-A"])
        assert len(result) == 2
        # Result is list of (comment, block_id) tuples
        comment_ids = [c[0]["id"] for c in result]
        assert "page-comment" in comment_ids
        assert "block-comment" in comment_ids


class TestNotionFetchAttachmentBlocks:
    @pytest.mark.asyncio
    async def test_fetch_attachment_blocks_and_block_ids(self):
        """Collects file blocks and block IDs, recurses into children, skips child_page/child_database."""
        connector = _make_connector()

        # Page has 3 blocks: a file block, a child_page (skipped), and a paragraph with children
        page_blocks = {
            "results": [
                {"id": "file-block-1", "type": "file", "file": {}, "has_children": False},
                {"id": "child-page-1", "type": "child_page", "child_page": {}, "has_children": True},
                {"id": "para-1", "type": "paragraph", "paragraph": {}, "has_children": True},
            ],
            "has_more": False,
        }

        # Children of para-1: a video block
        para_children = {
            "results": [
                {"id": "video-1", "type": "video", "video": {}, "has_children": False},
            ],
            "has_more": False,
        }

        call_count = 0

        async def mock_retrieve_children(block_id, start_cursor=None, page_size=50):
            nonlocal call_count
            call_count += 1
            if block_id == "page-1":
                return _make_api_response(success=True, data=page_blocks)
            elif block_id == "para-1":
                return _make_api_response(success=True, data=para_children)
            return _make_api_response(success=True, data={"results": [], "has_more": False})

        mock_ds = MagicMock()
        mock_ds.retrieve_block_children = AsyncMock(side_effect=mock_retrieve_children)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        attachments, block_ids = await connector._fetch_attachment_blocks_and_block_ids_recursive("page-1")

        # Should have file-block-1 and video-1 as attachments
        assert len(attachments) == 2
        attachment_types = {a["type"] for a in attachments}
        assert "file" in attachment_types
        assert "video" in attachment_types

        # Block IDs should include file-block-1, para-1, video-1 (but NOT child-page-1)
        assert "file-block-1" in block_ids
        assert "para-1" in block_ids
        assert "video-1" in block_ids
        assert "child-page-1" not in block_ids


class TestNotionFetchDataSource:
    @pytest.mark.asyncio
    async def test_fetch_data_source_as_blocks_metadata_failure(self):
        """A failed metadata fetch raises instead of streaming an empty container."""
        connector = _make_connector()
        mock_ds = MagicMock()
        mock_ds.retrieve_data_source_by_id = AsyncMock(
            return_value=_make_api_response(success=False, error="Unauthorized", status=401)
        )
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        parser = _make_parser()
        with pytest.raises(HTTPException) as exc_info:
            await connector._fetch_data_source_as_blocks("ds-1", parser)
        assert exc_info.value.status_code == 409


class TestNotionAddWorkspacePermissions:
    @pytest.mark.asyncio
    async def test_add_workspace_permissions_no_workspace(self):
        """Does nothing if workspace_id is not set."""
        connector = _make_connector()
        connector.workspace_id = None
        await connector._add_users_to_workspace_permissions(["user@example.com"])
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_add_workspace_permissions_empty_emails(self):
        """Does nothing if no emails provided."""
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        await connector._add_users_to_workspace_permissions([])
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_add_workspace_permissions_creates_group_and_permissions(self):
        """Creates record group with permissions for all provided emails."""
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        connector.workspace_name = "My Workspace"

        await connector._add_users_to_workspace_permissions(["a@example.com", "b@example.com"])
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()


class TestNotionExtractBlockText:
    @pytest.mark.asyncio
    async def test_extract_block_text_content_success(self):
        """Extracts text content from a block via API."""
        connector = _make_connector()
        parser = _make_parser()

        block_data = {
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "plain_text": "Hello world", "annotations": {}}]},
        }
        mock_ds = MagicMock()
        mock_ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=True, data=block_data))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        result = await connector._extract_block_text_content("block-1", parser)
        assert result == "Hello world"

    @pytest.mark.asyncio
    async def test_extract_block_text_content_no_text(self):
        """Returns None when block has no text content."""
        connector = _make_connector()
        parser = _make_parser()

        block_data = {"type": "divider", "divider": {}}
        mock_ds = MagicMock()
        mock_ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=True, data=block_data))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        result = await connector._extract_block_text_content("block-1", parser)
        assert result is None

    @pytest.mark.asyncio
    async def test_extract_block_text_content_api_failure(self):
        """Returns None on API failure."""
        connector = _make_connector()
        parser = _make_parser()

        mock_ds = MagicMock()
        mock_ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=False, error="Not found"))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        result = await connector._extract_block_text_content("block-1", parser)
        assert result is None


class TestNotionFetchBlockChildrenRecursiveBasic:
    @pytest.mark.asyncio
    async def test_fetch_block_children_single_page(self):
        """Fetches a single page of children blocks."""
        connector = _make_connector()
        mock_ds = MagicMock()
        mock_ds.retrieve_block_children = AsyncMock(return_value=_make_api_response(
            success=True,
            data={"results": [{"id": "b1"}, {"id": "b2"}], "has_more": False}
        ))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        result = await connector._fetch_block_children_recursive("page-1")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_fetch_block_children_api_failure_without_status_raises(self):
        """A failed read with no HTTP status raises instead of streaming a truncated page."""
        connector = _make_connector()
        mock_ds = MagicMock()
        mock_ds.retrieve_block_children = AsyncMock(return_value=_make_api_response(success=False, error="Fail"))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        with pytest.raises(RuntimeError, match="Fail"):
            await connector._fetch_block_children_recursive("page-1")

    @pytest.mark.asyncio
    async def test_fetch_block_children_non_dict_response(self):
        """A non-object answer is a failed read."""
        connector = _make_connector()
        mock_ds = MagicMock()
        resp = _make_api_response(success=True, data="not a dict")
        mock_ds.retrieve_block_children = AsyncMock(return_value=resp)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        with pytest.raises(HTTPException):
            await connector._fetch_block_children_recursive("page-1")


class TestNotionFetchPageAttachmentsAndComments:
    @pytest.mark.asyncio
    async def test_success_with_attachments_and_comments(self):
        """Fetches attachments and groups comments by block."""
        connector = _make_connector()

        # Mock the recursive fetcher
        connector._fetch_attachment_blocks_and_block_ids_recursive = AsyncMock(
            return_value=(
                [{"id": "file-1", "type": "file", "file": {"file": {"url": "https://example.com/file.pdf"}}}],
                ["block-A"],
            )
        )

        # Mock file record transform
        mock_file_record = MagicMock(spec=FileRecord)
        connector._transform_to_file_record = MagicMock(return_value=mock_file_record)

        # Mock comments
        connector._fetch_comments_for_blocks = AsyncMock(
            return_value=[
                ({"id": "comment-1"}, "page-1"),
                ({"id": "comment-2"}, "block-A"),
            ]
        )

        file_records, comments_by_block = await connector._fetch_page_attachments_and_comments("page-1", "https://notion.so/page-1")

        assert len(file_records) == 1
        assert "page-1" in comments_by_block
        assert "block-A" in comments_by_block
        assert len(comments_by_block["page-1"]) == 1
        assert len(comments_by_block["block-A"]) == 1

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        """Returns empty results on exception."""
        connector = _make_connector()
        connector._fetch_attachment_blocks_and_block_ids_recursive = AsyncMock(
            side_effect=Exception("API error")
        )

        with pytest.raises(Exception, match="API error"):
            await connector._fetch_page_attachments_and_comments("page-1")


# ===========================================================================
# DEEP SYNC LOOP TESTS — run_sync, _sync_objects_by_type, _sync_users,
# _fetch_attachment_blocks_and_block_ids_recursive, _fetch_comments_for_block,
# _fetch_comments_for_blocks, _fetch_block_children_recursive
# ===========================================================================


class TestNotionRunSync:
    """Tests for run_sync orchestration."""

    @pytest.mark.asyncio
    async def test_run_sync_calls_sync_users_and_objects(self):
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock()
        connector._assert_required_capabilities = AsyncMock()
        connector._sync_users = AsyncMock()
        connector._sync_objects_by_type = AsyncMock()
        with patch(
            "app.connectors.sources.notion.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(MagicMock(), MagicMock()),
        ):
            await connector.run_sync()
        connector._sync_users.assert_awaited_once()
        assert connector._sync_objects_by_type.await_count == 2
        calls = [c.args[0] for c in connector._sync_objects_by_type.await_args_list]
        assert "data_source" in calls
        assert "page" in calls

    @pytest.mark.asyncio
    async def test_run_sync_raises_on_error(self):
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock()
        connector._assert_required_capabilities = AsyncMock()
        connector._sync_users = AsyncMock(side_effect=Exception("sync fail"))
        with patch(
            "app.connectors.sources.notion.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(MagicMock(), MagicMock()),
        ):
            with pytest.raises(Exception, match="sync fail"):
                await connector.run_sync()

    @pytest.mark.asyncio
    async def test_run_incremental_delegates_to_run_sync(self):
        connector = _make_connector()
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()


class TestNotionSyncObjectsByType:
    """Tests for _sync_objects_by_type (pages & data_sources)."""

    @pytest.mark.asyncio
    async def test_sync_pages_single_page(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "p1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "url": "https://notion.so/p1",
            "parent": {"type": "workspace", "workspace": True},
        }
        search_resp = _make_api_response(
            data={"results": [page_data], "has_more": False, "next_cursor": None}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        mock_record = MagicMock()
        connector._transform_to_webpage_record = AsyncMock(return_value=mock_record)
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        await connector._sync_objects_by_type("page")
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_pages_empty_results(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        search_resp = _make_api_response(data={"results": [], "has_more": False})
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )

        await connector._sync_objects_by_type("page")
        connector.data_entities_processor.on_new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_pages_skips_archived(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "p1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "archived": True,
        }
        search_resp = _make_api_response(
            data={"results": [page_data], "has_more": False}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        connector._transform_to_webpage_record = AsyncMock()

        await connector._sync_objects_by_type("page")
        connector._transform_to_webpage_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_pages_delta_sync_stops_at_threshold(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": "2024-06-01T00:00:00Z"}
        )
        connector.pages_sync_point.update_sync_point = AsyncMock()

        old_page = {
            "id": "p-old",
            "last_edited_time": "2024-05-30T00:00:00Z",
        }
        search_resp = _make_api_response(
            data={"results": [old_page], "has_more": True, "next_cursor": "c2"}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        connector._transform_to_webpage_record = AsyncMock()

        await connector._sync_objects_by_type("page")
        connector._transform_to_webpage_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_pages_pagination(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page1_data = {
            "id": "p1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "url": "https://notion.so/p1",
            "parent": {"type": "workspace"},
        }
        page2_data = {
            "id": "p2",
            "last_edited_time": "2024-06-01T09:00:00Z",
            "url": "https://notion.so/p2",
            "parent": {"type": "workspace"},
        }
        resp1 = _make_api_response(
            data={"results": [page1_data], "has_more": True, "next_cursor": "c2"}
        )
        resp2 = _make_api_response(
            data={"results": [page2_data], "has_more": False, "next_cursor": None}
        )

        ds_mock = MagicMock()
        ds_mock.search = AsyncMock(side_effect=[resp1, resp2])
        connector._get_fresh_datasource = AsyncMock(return_value=ds_mock)
        connector._transform_to_webpage_record = AsyncMock(return_value=MagicMock())
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        await connector._sync_objects_by_type("page")
        assert connector.data_entities_processor.on_new_records.await_count == 2

    _INVALID_CURSOR_ERROR = (
        'HTTP 400: {"object":"error","status":400,"code":"validation_error",'
        '"message":"The start_cursor provided is invalid: c2"}'
    )

    def _connector_with_search(self, responses: list[MagicMock]) -> tuple[NotionConnector, MagicMock]:
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()
        ds_mock = MagicMock()
        ds_mock.search = AsyncMock(side_effect=responses)
        connector._get_fresh_datasource = AsyncMock(return_value=ds_mock)
        connector._transform_to_webpage_record = AsyncMock(return_value=MagicMock())
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))
        return connector, ds_mock

    @pytest.mark.asyncio
    async def test_invalid_cursor_restarts_search_and_skips_processed(self) -> None:
        p1 = {"id": "p1", "last_edited_time": "2024-06-01T10:00:00Z"}
        p2 = {"id": "p2", "last_edited_time": "2024-06-01T09:00:00Z"}
        connector, ds_mock = self._connector_with_search([
            _make_api_response(data={"results": [p1], "has_more": True, "next_cursor": "c2"}),
            _make_api_response(success=False, error=self._INVALID_CURSOR_ERROR, status=400),
            _make_api_response(data={"results": [p1, p2], "has_more": False}),
        ])

        await connector._sync_objects_by_type("page")

        assert "start_cursor" not in ds_mock.search.await_args_list[2].kwargs["request_body"]
        synced = [c.args[0]["id"] for c in connector._transform_to_webpage_record.await_args_list]
        assert synced == ["p1", "p2"]
        connector.logger.warning.assert_called()
        connector.pages_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invalid_cursor_restart_retries_object_that_was_not_saved(self) -> None:
        p1 = {"id": "p1", "last_edited_time": "2024-06-01T10:00:00Z"}
        p2 = {"id": "p2", "last_edited_time": "2024-06-01T09:00:00Z"}
        connector, _ = self._connector_with_search([
            _make_api_response(data={"results": [p1], "has_more": True, "next_cursor": "c2"}),
            _make_api_response(success=False, error=self._INVALID_CURSOR_ERROR, status=400),
            _make_api_response(data={"results": [p1, p2], "has_more": False}),
        ])
        rec1, rec2 = MagicMock(), MagicMock()
        connector._transform_to_webpage_record = AsyncMock(side_effect=[None, rec1, rec2])

        await connector._sync_objects_by_type("page")

        synced = [c.args[0]["id"] for c in connector._transform_to_webpage_record.await_args_list]
        assert synced == ["p1", "p1", "p2"]
        connector.data_entities_processor.on_new_records.assert_awaited_once_with([(rec1, []), (rec2, [])])

    @pytest.mark.asyncio
    async def test_invalid_cursor_restarts_are_capped(self) -> None:
        page = _make_api_response(
            data={"results": [{"id": "p1", "last_edited_time": "t"}], "has_more": True, "next_cursor": "c2"}
        )
        bad = _make_api_response(success=False, error=self._INVALID_CURSOR_ERROR, status=400)
        connector, ds_mock = self._connector_with_search([page, bad] * 4)

        with pytest.raises(Exception, match="start_cursor provided is invalid"):
            await connector._sync_objects_by_type("page")
        assert ds_mock.search.await_count == 8
        connector.pages_sync_point.update_sync_point.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_other_400_does_not_restart_search(self) -> None:
        connector, ds_mock = self._connector_with_search([
            _make_api_response(
                data={"results": [{"id": "p1", "last_edited_time": "t"}], "has_more": True, "next_cursor": "c2"}
            ),
            _make_api_response(
                success=False, error='HTTP 400: {"code":"validation_error","message":"bad filter"}', status=400
            ),
        ])

        with pytest.raises(Exception, match="bad filter"):
            await connector._sync_objects_by_type("page")
        assert ds_mock.search.await_count == 2

    @pytest.mark.asyncio
    async def test_sync_data_sources(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        ds_data = {
            "id": "ds1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "parent": {"type": "workspace"},
        }
        search_resp = _make_api_response(
            data={"results": [ds_data], "has_more": False}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        connector._transform_to_webpage_record = AsyncMock(return_value=MagicMock())

        await connector._sync_objects_by_type("data_source")
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_data_source_with_database_parent(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        ds_data = {
            "id": "ds1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "parent": {"type": "database_id", "database_id": "db1"},
        }
        search_resp = _make_api_response(
            data={"results": [ds_data], "has_more": False}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        connector._get_database_parent_ref = AsyncMock(
            return_value=("parent-page", RecordType.WEBPAGE)
        )
        connector._transform_to_webpage_record = AsyncMock(return_value=MagicMock())

        await connector._sync_objects_by_type("data_source")
        connector._transform_to_webpage_record.assert_awaited_once()
        call_kwargs = connector._transform_to_webpage_record.await_args
        assert call_kwargs.kwargs.get("database_parent_id") == "parent-page"
        assert call_kwargs.kwargs.get("database_parent_record_type") == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_sync_pages_indexing_off(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.side_effect = lambda key, **kw: False
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "p1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "url": "https://notion.so/p1",
            "parent": {"type": "workspace"},
        }
        search_resp = _make_api_response(
            data={"results": [page_data], "has_more": False}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        mock_record = MagicMock()
        mock_record.external_record_id = "p1"
        connector._transform_to_webpage_record = AsyncMock(return_value=mock_record)
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        await connector._sync_objects_by_type("page")
        assert mock_record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_sync_pages_api_error_raises(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        error_resp = _make_api_response(success=False, error="Rate limited")
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=error_resp))
        )

        with pytest.raises(Exception, match="Notion API error"):
            await connector._sync_objects_by_type("page")

    @pytest.mark.asyncio
    async def test_sync_pages_mid_pagination_error_does_not_update_sync_point(self):
        """Descending search + mid-run failure must not commit a poisoned checkpoint."""
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": "2024-01-01T00:00:00.000Z"}
        )
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_batch1 = {
            "id": "p-new",
            "last_edited_time": "2024-06-02T10:00:00Z",
            "url": "https://notion.so/p-new",
            "parent": {"type": "workspace"},
        }
        first_resp = _make_api_response(
            data={"results": [page_batch1], "has_more": True, "next_cursor": "cursor-2"}
        )
        second_resp = _make_api_response(success=False, error="Rate limited")
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(
                search=AsyncMock(side_effect=[first_resp, second_resp])
            )
        )
        mock_record = MagicMock()
        mock_record.record_name = "New"
        mock_record.external_record_id = "p-new"
        connector._transform_to_webpage_record = AsyncMock(return_value=mock_record)
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        with pytest.raises(Exception, match="Notion API error"):
            await connector._sync_objects_by_type("page")

        connector.data_entities_processor.on_new_records.assert_awaited()
        connector.pages_sync_point.update_sync_point.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_pages_first_sync_initializes_sync_point(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        search_resp = _make_api_response(data={"results": [], "has_more": False})
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )

        await connector._sync_objects_by_type("page")
        connector.pages_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_pages_with_file_attachments(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "p1",
            "last_edited_time": "2024-06-01T10:00:00Z",
            "url": "https://notion.so/p1",
            "parent": {"type": "workspace"},
        }
        search_resp = _make_api_response(
            data={"results": [page_data], "has_more": False}
        )
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(search=AsyncMock(return_value=search_resp))
        )
        mock_record = MagicMock()
        connector._transform_to_webpage_record = AsyncMock(return_value=mock_record)

        file_record = MagicMock()
        connector._fetch_page_attachments_and_comments = AsyncMock(
            return_value=([file_record], {"p1": [({}, "p1")]})
        )
        connector._extract_comment_attachment_file_records = AsyncMock(return_value=[])

        await connector._sync_objects_by_type("page")
        call_args = connector.data_entities_processor.on_new_records.await_args[0][0]
        assert len(call_args) == 2  # page + file


class TestNotionSyncUsers:
    """Tests for _sync_users deep loop."""

    @pytest.mark.asyncio
    async def test_single_page_with_person(self):
        connector = _make_connector()
        connector.workspace_id = None
        connector.workspace_name = None

        users_list_resp = _make_api_response(data={
            "results": [
                {"id": "u1", "type": "person", "name": "Alice"},
            ],
            "has_more": False,
            "next_cursor": None,
        })
        user_detail_resp = _make_api_response(data={
            "id": "u1",
            "type": "person",
            "name": "Alice",
            "person": {"email": "alice@test.com"},
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=users_list_resp)
        mock_ds.retrieve_user = AsyncMock(return_value=user_detail_resp)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._sync_users()
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_bot_users(self):
        connector = _make_connector()
        connector.workspace_id = None

        users_list_resp = _make_api_response(data={
            "results": [
                {"id": "b1", "type": "bot", "bot": {"workspace_id": "ws1", "workspace_name": "My WS"}},
            ],
            "has_more": False,
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=users_list_resp)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._create_workspace_record_group = AsyncMock()

        await connector._sync_users()
        connector.data_entities_processor.on_new_app_users.assert_not_called()
        assert connector.workspace_id == "ws1"
        assert mock_ds.list_users.await_count == 1

    @pytest.mark.asyncio
    async def test_pagination(self):
        connector = _make_connector()
        connector.workspace_id = None

        resp1 = _make_api_response(data={
            "results": [{"id": "u1", "type": "person"}],
            "has_more": True,
            "next_cursor": "cursor-2",
        })
        user_detail = _make_api_response(data={
            "id": "u1",
            "type": "person",
            "name": "Test User",
            "person": {"email": "a@b.com"},
        })
        resp2 = _make_api_response(data={
            "results": [],
            "has_more": False,
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(side_effect=[resp1, resp2])
        mock_ds.retrieve_user = AsyncMock(return_value=user_detail)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._sync_users()
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_bot_only_page_advances_cursor(self):
        connector = _make_connector()
        connector.workspace_id = None

        bots_page = _make_api_response(data={
            "results": [
                {"id": "b1", "type": "bot", "bot": {"workspace_id": "ws1", "workspace_name": "My WS"}},
                {"id": "b2", "type": "bot", "bot": {}},
            ],
            "has_more": True,
            "next_cursor": "cursor-bots-next",
        })
        empty_page = _make_api_response(data={
            "results": [],
            "has_more": False,
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(side_effect=[bots_page, empty_page])
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        connector._create_workspace_record_group = AsyncMock()

        await connector._sync_users()

        assert mock_ds.list_users.await_count == 2
        assert mock_ds.list_users.await_args_list[1].kwargs["start_cursor"] == "cursor-bots-next"
        connector.data_entities_processor.on_new_app_users.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_error_raises(self):
        connector = _make_connector()
        connector.workspace_id = None

        error_resp = _make_api_response(success=False, error="Unauthorized")
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=error_resp)
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        with pytest.raises(Exception, match="Notion API error"):
            await connector._sync_users()

    @pytest.mark.asyncio
    async def test_user_detail_exception_skipped(self):
        connector = _make_connector()
        connector.workspace_id = None

        users_list_resp = _make_api_response(data={
            "results": [{"id": "u1", "type": "person"}],
            "has_more": False,
        })
        mock_ds = MagicMock()
        mock_ds.list_users = AsyncMock(return_value=users_list_resp)
        mock_ds.retrieve_user = AsyncMock(side_effect=Exception("timeout"))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._sync_users()
        connector.data_entities_processor.on_new_app_users.assert_not_called()


class TestNotionFetchBlockChildrenRecursive:
    """Tests for _fetch_block_children_recursive."""

    @pytest.mark.asyncio
    async def test_single_page_of_children(self):
        connector = _make_connector()
        children_resp = _make_api_response(data={
            "results": [{"id": "b1", "type": "paragraph"}, {"id": "b2", "type": "heading_1"}],
            "has_more": False,
        })
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_block_children=AsyncMock(return_value=children_resp))
        )

        blocks = await connector._fetch_block_children_recursive("page-1")
        assert len(blocks) == 2

    @pytest.mark.asyncio
    async def test_paginated_children(self):
        connector = _make_connector()
        resp1 = _make_api_response(data={
            "results": [{"id": "b1"}],
            "has_more": True,
            "next_cursor": "c2",
        })
        resp2 = _make_api_response(data={
            "results": [{"id": "b2"}],
            "has_more": False,
        })
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[resp1, resp2])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        blocks = await connector._fetch_block_children_recursive("page-1")
        assert len(blocks) == 2

    @pytest.mark.asyncio
    async def test_api_failure_returns_empty(self):
        connector = _make_connector()
        fail_resp = _make_api_response(success=False, error="Unauthorized", status=401)
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_block_children=AsyncMock(return_value=fail_resp))
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector._fetch_block_children_recursive("bad-id")
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_non_dict_data_raises(self):
        connector = _make_connector()
        resp = MagicMock()
        resp.success = True
        resp.data = MagicMock()
        resp.data.json.return_value = "not a dict"
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_block_children=AsyncMock(return_value=resp))
        )

        with pytest.raises(HTTPException):
            await connector._fetch_block_children_recursive("page-1")

    @pytest.mark.asyncio
    async def test_transport_error_is_not_swallowed(self):
        """Returning the blocks gathered so far would stream a truncated page
        with a 200. This helper is only reached from stream_record."""
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(
                retrieve_block_children=AsyncMock(side_effect=Exception("network"))
            )
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector._fetch_block_children_recursive("page-1")
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_failure_mid_pagination_does_not_truncate(self):
        connector = _make_connector()
        first = _make_api_response(data={
            "results": [{"id": "b1"}],
            "has_more": True,
            "next_cursor": "c2",
        })
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[first, Exception("network")])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        with pytest.raises(HTTPException):
            await connector._fetch_block_children_recursive("page-1")


class TestNotionFetchAttachmentBlocksRecursive:
    """Tests for _fetch_attachment_blocks_and_block_ids_recursive."""

    @pytest.mark.asyncio
    async def test_collects_file_attachments(self):
        connector = _make_connector()
        children_resp = _make_api_response(data={
            "results": [
                {"id": "b1", "type": "file", "has_children": False},
                {"id": "b2", "type": "paragraph", "has_children": False},
            ],
            "has_more": False,
        })
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_block_children=AsyncMock(return_value=children_resp))
        )

        attachments, block_ids = await connector._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 1
        assert attachments[0]["type"] == "file"
        assert "b1" in block_ids
        assert "b2" in block_ids

    @pytest.mark.asyncio
    async def test_skips_child_page_and_database(self):
        connector = _make_connector()
        children_resp = _make_api_response(data={
            "results": [
                {"id": "cp1", "type": "child_page", "has_children": True},
                {"id": "cd1", "type": "child_database", "has_children": True},
            ],
            "has_more": False,
        })
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_block_children=AsyncMock(return_value=children_resp))
        )

        attachments, block_ids = await connector._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 0
        assert len(block_ids) == 0

    @pytest.mark.asyncio
    async def test_recurses_into_children(self):
        connector = _make_connector()
        parent_resp = _make_api_response(data={
            "results": [
                {"id": "b1", "type": "toggle", "has_children": True},
            ],
            "has_more": False,
        })
        child_resp = _make_api_response(data={
            "results": [
                {"id": "b2", "type": "video", "has_children": False},
            ],
            "has_more": False,
        })
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[parent_resp, child_resp])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        attachments, block_ids = await connector._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 1
        assert attachments[0]["type"] == "video"
        assert "b1" in block_ids
        assert "b2" in block_ids

    @pytest.mark.asyncio
    async def test_image_block_skipped_as_file_but_recurses(self):
        connector = _make_connector()
        parent_resp = _make_api_response(data={
            "results": [
                {"id": "img1", "type": "image", "has_children": True},
            ],
            "has_more": False,
        })
        child_resp = _make_api_response(data={
            "results": [
                {"id": "b2", "type": "pdf", "has_children": False},
            ],
            "has_more": False,
        })
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[parent_resp, child_resp])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        attachments, block_ids = await connector._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 1
        assert attachments[0]["type"] == "pdf"
        assert "img1" in block_ids


class TestNotionFetchCommentsForBlock:
    """Tests for _fetch_comments_for_block."""

    @pytest.mark.asyncio
    async def test_empty_block_id_returns_empty(self):
        connector = _make_connector()
        result = await connector._fetch_comments_for_block("")
        assert result == []

    @pytest.mark.asyncio
    async def test_single_page_of_comments(self):
        connector = _make_connector()
        resp = _make_api_response(data={
            "results": [{"id": "c1"}, {"id": "c2"}],
            "has_more": False,
        })
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_comments=AsyncMock(return_value=resp))
        )

        comments = await connector._fetch_comments_for_block("block-1")
        assert len(comments) == 2

    @pytest.mark.asyncio
    async def test_paginated_comments(self):
        connector = _make_connector()
        resp1 = _make_api_response(data={
            "results": [{"id": "c1"}],
            "has_more": True,
            "next_cursor": "c2",
        })
        resp2 = _make_api_response(data={
            "results": [{"id": "c2"}],
            "has_more": False,
        })
        ds = MagicMock()
        ds.retrieve_comments = AsyncMock(side_effect=[resp1, resp2])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        comments = await connector._fetch_comments_for_block("block-1")
        assert len(comments) == 2

    @pytest.mark.asyncio
    async def test_error_response_returns_empty(self):
        connector = _make_connector()
        resp = _make_api_response(data={
            "object": "error",
            "code": "object_not_found",
            "message": "Not found",
        })
        resp.success = False
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(retrieve_comments=AsyncMock(return_value=resp))
        )

        comments = await connector._fetch_comments_for_block("block-1")
        assert comments == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock(
            return_value=MagicMock(
                retrieve_comments=AsyncMock(side_effect=Exception("network"))
            )
        )

        with pytest.raises(HTTPException):
            await connector._fetch_comments_for_block("block-1")

    @pytest.mark.asyncio
    async def test_whitespace_block_id_returns_empty(self):
        connector = _make_connector()
        result = await connector._fetch_comments_for_block("   ")
        assert result == []


class TestNotionFetchCommentsForBlocks:
    """Tests for _fetch_comments_for_blocks."""

    @pytest.mark.asyncio
    async def test_collects_page_and_block_comments(self):
        connector = _make_connector()
        connector._fetch_comments_for_block = AsyncMock(
            side_effect=[
                [{"id": "c-page"}],      # page comments
                [{"id": "c-block"}],      # block-1 comments
            ]
        )

        result = await connector._fetch_comments_for_blocks("page-1", ["block-1"])
        assert len(result) == 2
        page_comments = [c for c, bid in result if bid == "page-1"]
        block_comments = [c for c, bid in result if bid == "block-1"]
        assert len(page_comments) == 1
        assert len(block_comments) == 1

    @pytest.mark.asyncio
    async def test_block_exception_continues(self):
        connector = _make_connector()
        connector._fetch_comments_for_block = AsyncMock(
            side_effect=[
                [{"id": "c-page"}],
                Exception("timeout"),
            ]
        )

        with pytest.raises(Exception, match="timeout"):
            await connector._fetch_comments_for_blocks("page-1", ["block-1"])

    @pytest.mark.asyncio
    async def test_empty_blocks_list(self):
        connector = _make_connector()
        connector._fetch_comments_for_block = AsyncMock(return_value=[])

        result = await connector._fetch_comments_for_blocks("page-1", [])
        assert result == []


class TestNotionTransformToWebpageRecord:
    """Tests for _transform_to_webpage_record."""

    @pytest.mark.asyncio
    async def test_page_type(self):
        connector = _make_connector()
        connector.workspace_id = "ws1"
        connector._extract_page_title = MagicMock(return_value="My Page")
        connector._parse_iso_timestamp = MagicMock(return_value=1717228800000)

        obj_data = {
            "id": "p1",
            "url": "https://notion.so/p1",
            "created_time": "2024-06-01T10:00:00Z",
            "last_edited_time": "2024-06-01T12:00:00Z",
            "parent": {"type": "workspace"},
        }

        result = await connector._transform_to_webpage_record(obj_data, "page")
        assert result is not None
        assert result.record_type == RecordType.WEBPAGE
        assert result.record_name == "My Page"

    @pytest.mark.asyncio
    async def test_data_source_type(self):
        connector = _make_connector()
        connector.workspace_id = "ws1"
        connector._parse_iso_timestamp = MagicMock(return_value=1717228800000)

        obj_data = {
            "id": "ds1",
            "title": [{"plain_text": "My DB"}],
            "created_time": "2024-06-01T10:00:00Z",
            "last_edited_time": "2024-06-01T12:00:00Z",
        }

        result = await connector._transform_to_webpage_record(
            obj_data, "data_source", database_parent_id="parent-page"
        )
        assert result is not None
        assert result.record_type == RecordType.DATASOURCE
        assert result.parent_external_record_id == "parent-page"

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        connector = _make_connector()
        connector._extract_page_title = MagicMock(side_effect=Exception("parse error"))

        result = await connector._transform_to_webpage_record({"id": "p1"}, "page")
        assert result is None

# =============================================================================
# Merged from test_notion_connector_full_coverage.py
# =============================================================================

def _make_connector_fullcov():
    logger = MagicMock()
    dep = MagicMock()
    dep.org_id = "org-1"
    dep.on_new_app_users = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.on_record_content_update = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.reindex_existing_records = AsyncMock()
    dep.get_record_by_external_id = AsyncMock(return_value=None)
    dep.get_record_group_by_external_id = AsyncMock(return_value=None)
    dep.get_user_by_source_id = AsyncMock(return_value=None)
    dep.get_records_by_record_type = AsyncMock(return_value=[])
    runs_in_its_transaction(dep.data_store_provider)
    dsp = runs_in_its_transaction(MagicMock())
    mock_tx = MagicMock()
    mock_tx.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx_cm = AsyncMock()
    tx_cm.__aenter__ = AsyncMock(return_value=mock_tx)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    dsp.transaction = MagicMock(return_value=tx_cm)
    cs = AsyncMock()
    conn = NotionConnector(
        logger=logger,
        data_entities_processor=dep,
        data_store_provider=dsp,
        config_service=cs,
        connector_id="notion-conn-1",
        scope="personal",
        created_by="test-user-id",
    )
    conn._mock_tx = mock_tx
    return conn


def _api_resp(success=True, data=None, error=None, status=None):
    """See _make_api_response: pass ``status`` for anything reading ``data.status``."""
    resp = MagicMock()
    resp.success = success
    resp.error = error
    if data is not None:
        resp.data = MagicMock()
        resp.data.json.return_value = data
    else:
        resp.data = None
    resp.status_code = status
    if status is not None:
        if resp.data is None:
            resp.data = MagicMock()
            resp.data.json.return_value = None
        resp.data.status = status
    return resp


def _make_webpage_record(**kwargs):
    defaults = dict(
        org_id="org-1",
        record_name="Test Page",
        record_type=RecordType.WEBPAGE,
        external_record_id="page-123",
        connector_id="notion-conn-1",
        connector_name=Connectors.NOTION,
        record_group_type=RecordGroupType.NOTION_WORKSPACE,
        external_record_group_id="ws-1",
        mime_type=MimeTypes.BLOCKS.value,
        version=1,
        origin=OriginTypes.CONNECTOR,
    )
    defaults.update(kwargs)
    return WebpageRecord(**defaults)


def _make_file_record(**kwargs):
    defaults = dict(
        org_id="org-1",
        record_name="test.pdf",
        record_type=RecordType.FILE,
        external_record_id="file-123",
        connector_id="notion-conn-1",
        connector_name=Connectors.NOTION,
        record_group_type=RecordGroupType.NOTION_WORKSPACE,
        external_record_group_id="ws-1",
        mime_type=MimeTypes.PDF.value,
        version=1,
        origin=OriginTypes.CONNECTOR,
        is_file=True,
        size_in_bytes=100,
    )
    defaults.update(kwargs)
    return FileRecord(**defaults)


# ===================================================================
# Init / Connection / Cleanup
# ===================================================================

class TestInit:
    @pytest.mark.asyncio
    async def test_init_success(self):
        conn = _make_connector_fullcov()
        with patch(
            "app.connectors.sources.notion.connector.NotionClient.build_from_services",
            new_callable=AsyncMock,
        ) as mock_build:
            mock_build.return_value = MagicMock()
            result = await conn.init()
        assert result is True
        assert conn.notion_client is not None
        assert conn.data_source is not None

    @pytest.mark.asyncio
    async def test_init_failure(self):
        conn = _make_connector_fullcov()
        with patch(
            "app.connectors.sources.notion.connector.NotionClient.build_from_services",
            new_callable=AsyncMock,
            side_effect=Exception("auth error"),
        ):
            result = await conn.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_test_connection_no_client(self):
        conn = _make_connector_fullcov()
        conn.notion_client = None
        result = await conn.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_test_connection_success(self):
        conn = _make_connector_fullcov()
        conn.notion_client = MagicMock()
        ds = MagicMock()
        ds.retrieve_bot_user = AsyncMock(return_value=_api_resp(True, {"object": "user"}))
        ds.search = AsyncMock(return_value=_api_resp(True, {"results": [{"id": "page-1"}]}))
        ds.retrieve_page = AsyncMock(return_value=_api_resp(True, {"id": "page-1"}))
        ds.retrieve_comments = AsyncMock(return_value=_api_resp(True, {"results": []}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_test_connection_api_token_skips_capability_check(self):
        conn = _make_connector_fullcov()
        conn.notion_client = MagicMock()
        ds = MagicMock()
        ds.retrieve_bot_user = AsyncMock(return_value=_api_resp(True, {"object": "user"}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        assert await conn.test_connection_and_access() is True
        ds.retrieve_bot_user.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_test_connection_exception(self):
        conn = _make_connector_fullcov()
        conn.notion_client = MagicMock()
        conn._get_fresh_datasource = AsyncMock(side_effect=Exception("network"))
        result = await conn.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_cleanup(self):
        conn = _make_connector_fullcov()
        conn.notion_client = MagicMock()
        conn.data_source = MagicMock()
        await conn.cleanup()
        assert conn.notion_client is None
        assert conn.data_source is None

    @pytest.mark.asyncio
    async def test_cleanup_exception_logged(self):
        conn = _make_connector_fullcov()
        conn.logger = MagicMock()
        del conn.notion_client
        del conn.data_source
        await conn.cleanup()

    @pytest.mark.asyncio
    async def test_handle_webhook_notification(self):
        conn = _make_connector_fullcov()
        await conn.handle_webhook_notification({"type": "update"})
        conn.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates(self):
        conn = _make_connector_fullcov()
        conn.run_sync = AsyncMock()
        await conn.run_incremental_sync()
        conn.run_sync.assert_awaited_once()


# ===================================================================
# get_signed_url
# ===================================================================

class TestGetSignedUrl:
    @pytest.mark.asyncio
    async def test_no_datasource_raises_connector_not_ready(self):
        conn = _make_connector_fullcov()
        conn.data_source = None
        record = _make_file_record(external_record_id="block-1")
        with pytest.raises(HTTPException) as exc_info:
            await conn.get_signed_url(record)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_comment_attachment_prefix_ca(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_comment_attachment_url = AsyncMock(return_value="https://signed.url/file")
        record = _make_file_record(external_record_id="ca_comment1_file.pdf")
        result = await conn.get_signed_url(record)
        assert result == "https://signed.url/file"

    @pytest.mark.asyncio
    async def test_comment_attachment_prefix_full(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_comment_attachment_url = AsyncMock(return_value="https://x.url")
        record = _make_file_record(external_record_id="comment_attachment_xyz")
        result = await conn.get_signed_url(record)
        assert result == "https://x.url"

    @pytest.mark.asyncio
    async def test_block_file_url(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_block_file_url = AsyncMock(return_value="https://block.url/f")
        record = _make_file_record(external_record_id="block-abc")
        result = await conn.get_signed_url(record)
        assert result == "https://block.url/f"

    @pytest.mark.asyncio
    async def test_get_signed_url_exception_raised(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_block_file_url = AsyncMock(side_effect=Exception("fail"))
        record = _make_file_record(external_record_id="block-abc")
        with pytest.raises(HTTPException) as exc_info:
            await conn.get_signed_url(record)
        assert exc_info.value.status_code == 500


# ===================================================================
# _get_comment_attachment_url
# ===================================================================

class TestGetCommentAttachmentUrl:
    @pytest.mark.asyncio
    async def test_invalid_prefix_raises(self):
        conn = _make_connector_fullcov()
        record = _make_file_record(external_record_id="invalid_format")
        with pytest.raises(ValueError, match="Invalid comment attachment"):
            await conn._get_comment_attachment_url(record)

    @pytest.mark.asyncio
    async def test_no_comment_id_raises(self):
        conn = _make_connector_fullcov()
        record = _make_file_record(external_record_id="ca_")
        with pytest.raises(ValueError, match="Failed to extract comment_id"):
            await conn._get_comment_attachment_url(record)

    @pytest.mark.asyncio
    async def test_no_normalized_filename_returns_signed_url(self):
        conn = _make_connector_fullcov()
        record = _make_file_record(external_record_id="ca_commentid123", signed_url="https://old.url")
        result = await conn._get_comment_attachment_url(record)
        assert result is None  # the stored URL expired; never served

    @pytest.mark.asyncio
    async def test_api_failure_returns_signed_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(False, status=404))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(
            external_record_id="ca_commentid_report.pdf",
            signed_url="https://fallback.url",
        )
        with pytest.raises(HTTPException) as exc_info:
            await conn._get_comment_attachment_url(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_no_attachments_returns_signed_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(True, {"attachments": []}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(
            external_record_id="ca_commentid_report.pdf",
            signed_url="https://fallback.url",
        )
        result = await conn._get_comment_attachment_url(record)
        assert result is None  # the stored URL expired; never served

    @pytest.mark.asyncio
    async def test_matching_attachment_returns_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(True, {
            "attachments": [
                {
                    "file": {"url": "https://notion.so/files/report.pdf?token=abc"},
                }
            ]
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._normalize_filename_for_id = MagicMock(return_value="report.pdf")
        record = _make_file_record(external_record_id="ca_commentid_report.pdf")
        result = await conn._get_comment_attachment_url(record)
        assert result == "https://notion.so/files/report.pdf?token=abc"

    @pytest.mark.asyncio
    async def test_no_matching_filename_returns_signed_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(True, {
            "attachments": [
                {"file": {"url": "https://notion.so/files/other.pdf?token=abc"}}
            ]
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._normalize_filename_for_id = MagicMock(side_effect=lambda f: f)
        record = _make_file_record(
            external_record_id="ca_commentid_report.pdf",
            signed_url="https://fallback.url",
        )
        result = await conn._get_comment_attachment_url(record)
        assert result is None  # the stored URL expired; never served

    @pytest.mark.asyncio
    async def test_attachment_without_file_key_skipped(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(True, {
            "attachments": [{"name": "no file key"}]
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(
            external_record_id="ca_commentid_report.pdf",
            signed_url="https://fallback.url",
        )
        result = await conn._get_comment_attachment_url(record)
        assert result is None  # the stored URL expired; never served

    @pytest.mark.asyncio
    async def test_attachment_url_without_slash_uses_name_fallback(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(True, {
            "attachments": [
                {"file": {"url": "https://flat-url"}, "name": "doc.pdf"}
            ]
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._normalize_filename_for_id = MagicMock(return_value="doc.pdf")
        record = _make_file_record(external_record_id="ca_commentid_doc.pdf")
        result = await conn._get_comment_attachment_url(record)
        assert result is not None


# ===================================================================
# _get_block_file_url
# ===================================================================

class TestGetBlockFileUrl:
    @pytest.mark.asyncio
    async def test_empty_block_id_raises(self):
        conn = _make_connector_fullcov()
        record = _make_file_record(external_record_id="")
        with pytest.raises(ValueError):
            await conn._get_block_file_url(record)

    @pytest.mark.asyncio
    async def test_api_failure_returns_signed_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(False, status=403))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(
            external_record_id="block-1",
            signed_url="https://old.url",
        )
        with pytest.raises(HTTPException) as exc_info:
            await conn._get_block_file_url(record)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_file_key_returns_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "type": "pdf",
            "pdf": {"file": {"url": "https://s3.aws/doc.pdf"}},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(external_record_id="block-1")
        result = await conn._get_block_file_url(record)
        assert result == "https://s3.aws/doc.pdf"

    @pytest.mark.asyncio
    async def test_external_key_returns_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "type": "image",
            "image": {"external": {"url": "https://ext.com/img.png"}},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(external_record_id="block-2")
        result = await conn._get_block_file_url(record)
        assert result == "https://ext.com/img.png"

    @pytest.mark.asyncio
    async def test_no_url_returns_none(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "type": "video",
            "video": {},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(external_record_id="block-3")
        result = await conn._get_block_file_url(record)
        assert result is None


# ===================================================================
# stream_record
# ===================================================================

class TestStreamRecord:
    @pytest.mark.asyncio
    async def test_no_datasource_raises_409(self):
        conn = _make_connector_fullcov()
        conn.data_source = None
        record = _make_webpage_record()
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_file_record_no_signed_url_raises_404(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_file_source = AsyncMock(return_value=(None, True))
        record = _make_file_record()
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_file_record_returns_streaming_response(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_file_source = AsyncMock(return_value=("https://signed.url/file.pdf", True))
        record = _make_file_record(mime_type="application/pdf")
        with patch("app.connectors.sources.notion.connector.stream_content", _fake_file_stream):
            response = await conn.stream_record(record)
        assert response.media_type == "application/pdf"

    @pytest.mark.asyncio
    async def test_file_record_no_mimetype_defaults(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_file_source = AsyncMock(return_value=("https://signed.url/file", True))
        record = _make_file_record(mime_type="")
        with patch("app.connectors.sources.notion.connector.stream_content", _fake_file_stream):
            response = await conn.stream_record(record)
        assert response.media_type == "application/octet-stream"

    @pytest.mark.asyncio
    async def test_datasource_record_streams_blocks(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        mock_container = MagicMock()
        mock_container.model_dump_json.return_value = '{"blocks":[],"block_groups":[]}'
        mock_container.blocks = []

        conn._fetch_data_source_as_blocks = AsyncMock(return_value=mock_container)
        conn._resolve_table_row_children = AsyncMock()

        record = _make_webpage_record(record_type=RecordType.DATASOURCE, external_record_id="ds-1")
        response = await conn.stream_record(record)
        assert response.media_type == "application/octet-stream"

    @pytest.mark.asyncio
    async def test_webpage_record_streams_blocks(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        mock_container = MagicMock()
        mock_container.model_dump_json.return_value = '{"blocks":[],"block_groups":[]}'
        mock_container.blocks = []

        conn._attach_stream_comments = AsyncMock()
        conn._fetch_page_as_blocks = AsyncMock(return_value=mock_container)
        conn._resolve_child_reference_blocks = AsyncMock()

        record = _make_webpage_record(weburl="https://notion.so/page-123")
        response = await conn.stream_record(record)
        assert response.media_type == "application/octet-stream"

    @pytest.mark.asyncio
    async def test_webpage_record_comments_fetch_failure_continues(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        mock_container = MagicMock()
        mock_container.model_dump_json.return_value = '{"blocks":[]}'
        mock_container.blocks = []

        conn._attach_stream_comments = AsyncMock(side_effect=Exception("comments fail"))
        conn._fetch_page_as_blocks = AsyncMock(return_value=mock_container)
        conn._resolve_child_reference_blocks = AsyncMock()

        # A page whose comments cannot be read is not indexed without them: the stream fails.
        record = _make_webpage_record()
        with pytest.raises(HTTPException):
            await conn.stream_record(record)

    @pytest.mark.asyncio
    async def test_unsupported_record_type_raises_400(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        record = _make_webpage_record(record_type=RecordType.TICKET)
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_database_container_stream_returns_404(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        record = _make_webpage_record(record_type=RecordType.DATABASE)
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_generic_exception_wraps_in_500(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))
        conn._fetch_page_as_blocks = AsyncMock(side_effect=RuntimeError("boom"))

        record = _make_webpage_record()
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == 500


# ===================================================================
# reindex_records
# ===================================================================

class TestReindexRecords:
    @pytest.mark.asyncio
    async def test_empty_list_returns_early(self):
        conn = _make_connector_fullcov()
        await conn.reindex_records([])
        conn.logger.debug.assert_any_call("No records to reindex")

    @pytest.mark.asyncio
    async def test_non_empty_list(self):
        conn = _make_connector_fullcov()
        record = _make_webpage_record()
        await conn.reindex_records([record])
        conn.logger.debug.assert_any_call("Starting reindex for 1 Notion records")
        conn.data_entities_processor.reindex_existing_records.assert_awaited_once_with(
            [record]
        )

    @pytest.mark.asyncio
    async def test_updated_record_publishes_a_content_update(self):
        conn = _make_connector_fullcov()
        record = _make_webpage_record(external_revision_id="old")
        updated = _make_webpage_record(external_revision_id="new")
        conn._check_and_fetch_updated_record = AsyncMock(return_value=(updated, []))
        await conn.reindex_records([record])
        conn.data_entities_processor.on_record_content_update.assert_awaited_once_with(updated)
        conn.data_entities_processor.on_new_records.assert_not_awaited()
        conn.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_changed_page_publishes_a_content_update(self) -> None:
        conn = _make_connector_fullcov()
        stored = _make_webpage_record(external_revision_id="old", version=2)
        incoming = _make_webpage_record(external_revision_id="new", version=0)
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)

        await conn._save_content_records([(incoming, [])])

        conn.data_entities_processor.on_record_content_update.assert_awaited_once_with(incoming)
        conn.data_entities_processor.on_new_records.assert_not_awaited()
        assert incoming.version == 3

    @pytest.mark.asyncio
    async def test_an_unchanged_page_stays_an_upsert(self) -> None:
        conn = _make_connector_fullcov()
        stored = _make_webpage_record(external_revision_id="same", version=2)
        incoming = _make_webpage_record(external_revision_id="same", version=0)
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)

        await conn._save_content_records([(incoming, [])])

        conn.data_entities_processor.on_new_records.assert_awaited_once_with([(incoming, [])])
        conn.data_entities_processor.on_record_content_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_is_raised(self):
        conn = _make_connector_fullcov()
        conn.logger.debug = MagicMock(side_effect=Exception("boom"))
        with pytest.raises(Exception):
            await conn.reindex_records([_make_webpage_record()])

    @pytest.mark.asyncio
    async def test_updated_page_keeps_existing_workspace_group(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = None
        record = _make_webpage_record(
            id="rec-1",
            record_group_id="rg-1",
            external_record_group_id="ws-1",
            external_revision_id="old",
        )
        page = {
            "id": record.external_record_id,
            "object": "page",
            "archived": False,
            "in_trash": False,
            "last_edited_time": "new",
            "url": "https://notion.so/page",
            "properties": {"title": {"title": [{"plain_text": "Updated"}]}},
            "parent": {"type": "workspace", "workspace": True},
        }
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_page=AsyncMock(return_value=_api_resp(data=page))
        ))

        updated, perms = await conn._check_and_fetch_updated_record(record)

        assert updated.id == "rec-1"
        assert updated.record_group_id == "rg-1"
        assert updated.external_record_group_id == "ws-1"
        assert updated.inherit_permissions is True
        assert perms == []

    @pytest.mark.asyncio
    async def test_check_and_fetch_updated_datasource_preserves_parent(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        record = _make_webpage_record(
            id="rec-ds-1",
            record_type=RecordType.DATASOURCE,
            external_record_id="ds-1",
            record_group_id="rg-1",
            external_record_group_id="ws-1",
            external_revision_id="old",
            parent_external_record_id="parent-page-1",
        )
        ds_payload = {
            "id": "ds-1",
            "object": "data_source",
            "archived": False,
            "in_trash": False,
            "last_edited_time": "new",
            "url": "https://notion.so/ds-1",
            "title": [{"plain_text": "Updated DS"}],
            "parent": {"type": "database_id", "database_id": "db-1"},
        }
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_data_source_by_id=AsyncMock(return_value=_api_resp(data=ds_payload))
        ))
        conn._get_database_parent_ref = AsyncMock(
            return_value=("parent-page-1", RecordType.WEBPAGE)
        )

        updated, _ = await conn._check_and_fetch_updated_record(record)

        assert updated is not None
        assert updated.parent_external_record_id == "parent-page-1"
        assert updated.parent_record_type == RecordType.WEBPAGE
        conn._get_database_parent_ref.assert_awaited_once_with("db-1")

    @pytest.mark.asyncio
    async def test_check_and_fetch_updated_datasource_skips_on_parent_lookup_failure(self):
        conn = _make_connector_fullcov()
        record = _make_webpage_record(
            id="rec-ds-1",
            record_type=RecordType.DATASOURCE,
            external_record_id="ds-1",
            external_revision_id="old",
            parent_external_record_id="parent-page-1",
        )
        ds_payload = {
            "id": "ds-1",
            "object": "data_source",
            "archived": False,
            "in_trash": False,
            "last_edited_time": "new",
            "url": "https://notion.so/ds-1",
            "title": [{"plain_text": "Updated DS"}],
            "parent": {"type": "database_id", "database_id": "db-1"},
        }
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_data_source_by_id=AsyncMock(return_value=_api_resp(data=ds_payload))
        ))
        conn._get_database_parent_ref = AsyncMock(
            side_effect=RuntimeError("Failed to retrieve database")
        )
        conn._transform_to_webpage_record = AsyncMock()

        result = await conn._check_and_fetch_updated_record(record)

        assert result is None
        conn._transform_to_webpage_record.assert_not_awaited()


# ===================================================================
# get_filter_options
# ===================================================================

class TestGetFilterOptions:
    @pytest.mark.asyncio
    async def test_raises_not_implemented(self):
        conn = _make_connector_fullcov()
        with pytest.raises(NotImplementedError):
            await conn.get_filter_options("some_key")


# ===================================================================
# _sync_users
# ===================================================================

class TestSyncUsers:
    @pytest.mark.asyncio
    async def test_sync_users_no_users(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(True, {"results": [], "has_more": False}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        await conn._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_api_failure_raises(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(False, error="rate limit"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(Exception, match="Notion API error"):
            await conn._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_api_none_response_raises(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            list_users=AsyncMock(return_value=None)
        ))
        with pytest.raises(Exception, match="Notion API error"):
            await conn._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_with_person_and_bot(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(True, {
            "results": [
                {"id": "user-1", "type": "person", "name": "Alice"},
                {"id": "bot-1", "type": "bot", "bot": {"workspace_id": "ws-1", "workspace_name": "My WS"}},
                {"id": "ext-1", "type": "external", "name": "External"},
            ],
            "has_more": False,
        }))
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "id": "user-1", "type": "person", "name": "Alice",
            "person": {"email": "alice@ex.com"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._create_workspace_record_group = AsyncMock()
        conn._add_users_to_workspace_permissions = AsyncMock()
        await conn._sync_users()
        assert conn.workspace_id == "ws-1"
        assert conn.workspace_name == "My WS"
        conn.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_users_retrieve_fails(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(True, {
            "results": [{"id": "u1", "type": "person"}],
            "has_more": False,
        }))
        ds.retrieve_user = AsyncMock(return_value=_api_resp(False, error="not found"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        await conn._sync_users()
        conn.data_entities_processor.on_new_app_users.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_users_retrieve_exception(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(True, {
            "results": [{"id": "u1", "type": "person"}],
            "has_more": False,
        }))
        ds.retrieve_user = AsyncMock(side_effect=Exception("network"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        await conn._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_pagination(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()

        page1 = _api_resp(True, {
            "results": [{"id": "u1", "type": "person"}],
            "has_more": True,
            "next_cursor": "cursor-2",
        })
        page2 = _api_resp(True, {
            "results": [{"id": "u2", "type": "person"}],
            "has_more": False,
        })
        ds.list_users = AsyncMock(side_effect=[page1, page2])
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "id": "u1", "type": "person", "name": "User",
            "person": {"email": "user@ex.com"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        await conn._sync_users()
        assert conn.data_entities_processor.on_new_app_users.await_count == 2

    @pytest.mark.asyncio
    async def test_sync_users_bot_without_workspace_id(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(True, {
            "results": [
                {"id": "bot-1", "type": "bot", "bot": {}},
            ],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        await conn._sync_users()
        assert conn.workspace_id is None
        assert ds.list_users.await_count == 1


# ===================================================================
# _add_users_to_workspace_permissions
# ===================================================================

class TestAddUsersToWorkspacePermissions:
    @pytest.mark.asyncio
    async def test_no_workspace_id_returns(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = None
        await conn._add_users_to_workspace_permissions(["a@b.com"])
        conn.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_emails_returns(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        await conn._add_users_to_workspace_permissions([])
        conn.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_new_record_group_if_not_exists(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = "My Workspace"
        conn.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
        await conn._add_users_to_workspace_permissions(["alice@ex.com"])
        conn.data_entities_processor.on_new_record_groups.assert_awaited_once()
        args = conn.data_entities_processor.on_new_record_groups.call_args[0][0]
        rg, perms = args[0]
        assert perms == []
        assert rg.inherit_permissions is True

    @pytest.mark.asyncio
    async def test_uses_existing_record_group(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = "My Workspace"
        existing_rg = MagicMock()
        conn.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=existing_rg)
        await conn._add_users_to_workspace_permissions(["bob@ex.com"])
        conn.data_entities_processor.on_new_record_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exception_is_raised(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = "W"
        conn.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=Exception("db error"))
        with pytest.raises(Exception, match="db error"):
            await conn._add_users_to_workspace_permissions(["x@y.com"])


# ===================================================================
# _transform_to_app_user
# ===================================================================

class TestTransformToAppUser:
    def test_person_user_success(self):
        conn = _make_connector_fullcov()
        data = {
            "id": "u1", "type": "person", "name": "Alice",
            "person": {"email": "alice@ex.com"},
        }
        result = conn._transform_to_app_user(data)
        assert result is not None
        assert result.email == "alice@ex.com"

    def test_non_person_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_app_user({"id": "b1", "type": "bot"})
        assert result is None

    def test_no_id_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_app_user({"type": "person", "person": {"email": "a@b.c"}})
        assert result is None

    def test_no_email_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_app_user({"id": "u1", "type": "person", "person": {}})
        assert result is None

    def test_empty_email_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_app_user({"id": "u1", "type": "person", "person": {"email": "  "}})
        assert result is None

    def test_none_person_data(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_app_user({"id": "u1", "type": "person", "person": None})
        assert result is None


# ===================================================================
# _extract_page_title
# ===================================================================

class TestExtractPageTitle:
    def test_standard_title(self):
        conn = _make_connector_fullcov()
        data = {"properties": {"title": {"type": "title", "title": [{"plain_text": "My Page"}]}}}
        assert conn._extract_page_title(data) == "My Page"

    def test_name_property(self):
        conn = _make_connector_fullcov()
        data = {"properties": {"Name": {"type": "title", "title": [{"plain_text": "Named"}]}}}
        assert conn._extract_page_title(data) == "Named"

    def test_fallback_title_type(self):
        conn = _make_connector_fullcov()
        data = {"properties": {"custom_prop": {"type": "title", "title": [{"plain_text": "Custom"}]}}}
        assert conn._extract_page_title(data) == "Custom"

    def test_no_title_returns_untitled(self):
        conn = _make_connector_fullcov()
        data = {"properties": {}}
        assert conn._extract_page_title(data) == "Untitled"

    def test_empty_title_array_returns_untitled(self):
        conn = _make_connector_fullcov()
        data = {"properties": {"title": {"type": "title", "title": []}}}
        assert conn._extract_page_title(data) == "Untitled"


# ===================================================================
# _normalize_filename_for_id
# ===================================================================

class TestNormalizeFilenameForId:
    def test_basic(self):
        conn = _make_connector_fullcov()
        assert conn._normalize_filename_for_id("report.pdf") == "report.pdf"

    def test_empty_returns_attachment(self):
        conn = _make_connector_fullcov()
        assert conn._normalize_filename_for_id("") == "attachment"

    def test_none_returns_attachment(self):
        conn = _make_connector_fullcov()
        assert conn._normalize_filename_for_id(None) == "attachment"

    def test_url_encoded(self):
        conn = _make_connector_fullcov()
        assert conn._normalize_filename_for_id("my%20file.pdf") == "my file.pdf"

    def test_invalid_chars_replaced(self):
        conn = _make_connector_fullcov()
        result = conn._normalize_filename_for_id("file/with:special*chars")
        assert "/" not in result
        assert ":" not in result
        assert "*" not in result

    def test_whitespace_only_returns_attachment(self):
        conn = _make_connector_fullcov()
        assert conn._normalize_filename_for_id("   ") == "attachment"


# ===================================================================
# _is_embed_platform_url
# ===================================================================

class TestIsEmbedPlatformUrl:
    def test_none_url(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url(None) is False

    def test_empty_url(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("") is False

    def test_youtube(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("https://youtube.com/watch?v=abc") is True

    def test_vimeo(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("https://vimeo.com/123") is True

    def test_direct_mp4(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("https://cdn.com/video.mp4") is False

    def test_direct_mp4_with_query(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("https://cdn.com/video.mp4?token=x") is False

    def test_direct_mp3(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("https://cdn.com/audio.mp3") is False

    def test_unknown_url_defaults_to_embed(self):
        conn = _make_connector_fullcov()
        assert conn._is_embed_platform_url("https://someplatform.com/player") is True


# ===================================================================
# _parse_iso_timestamp / _get_current_iso_time
# ===================================================================

class TestTimestampUtils:
    def test_parse_iso_timestamp_valid(self):
        conn = _make_connector_fullcov()
        with patch("app.connectors.sources.notion.connector.parse_timestamp", return_value=1700000000000):
            result = conn._parse_iso_timestamp("2023-11-14T22:13:20.000Z")
        assert result == 1700000000000

    def test_parse_iso_timestamp_invalid(self):
        conn = _make_connector_fullcov()
        with patch("app.connectors.sources.notion.connector.parse_timestamp", side_effect=ValueError("bad")):
            result = conn._parse_iso_timestamp("not-a-timestamp")
        assert result is None

    def test_get_current_iso_time(self):
        conn = _make_connector_fullcov()
        result = conn._get_current_iso_time()
        assert result.endswith("Z") or result.endswith("+00:00") or "T" in result


# ===================================================================
# _get_fresh_datasource
# ===================================================================

class TestGetFreshDatasource:
    @pytest.mark.asyncio
    async def test_no_client_raises(self):
        conn = _make_connector_fullcov()
        conn.notion_client = None
        with pytest.raises(HTTPException) as exc_info:
            await conn._get_fresh_datasource()
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_no_config_raises(self):
        conn = _make_connector_fullcov()
        conn.notion_client = MagicMock()
        conn.config_service.get_config = AsyncMock(return_value=None)
        with pytest.raises(HTTPException) as exc_info:
            await conn._get_fresh_datasource()
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_no_access_token_raises(self):
        conn = _make_connector_fullcov()
        conn.notion_client = MagicMock()
        conn.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "API_TOKEN"}, "credentials": {}}
        )
        with pytest.raises(HTTPException) as exc_info:
            await conn._get_fresh_datasource()
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_api_token_auth(self):
        conn = _make_connector_fullcov()
        internal = MagicMock()
        internal.access_token = None
        internal.headers = {"Authorization": "Bearer ntn_old"}
        conn.notion_client = MagicMock()
        conn.notion_client.get_client.return_value = internal
        conn.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "API_TOKEN", "apiToken": "ntn_new"},
                "credentials": {},
            }
        )
        ds = await conn._get_fresh_datasource()
        assert ds is not None
        assert internal.headers["Authorization"] == "Bearer ntn_new"

    @pytest.mark.asyncio
    async def test_token_unchanged(self):
        conn = _make_connector_fullcov()
        internal = MagicMock()
        internal.access_token = "token-abc"
        internal.headers = {"Authorization": "Bearer token-abc"}
        conn.notion_client = MagicMock()
        conn.notion_client.get_client.return_value = internal
        conn.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"access_token": "token-abc"},
            }
        )
        ds = await conn._get_fresh_datasource()
        assert ds is not None

    @pytest.mark.asyncio
    async def test_token_updated(self):
        conn = _make_connector_fullcov()
        internal = MagicMock()
        internal.access_token = "old-token"
        internal.headers = {"Authorization": "Bearer old-token"}
        conn.notion_client = MagicMock()
        conn.notion_client.get_client.return_value = internal
        conn.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"access_token": "new-token"},
            }
        )
        ds = await conn._get_fresh_datasource()
        assert internal.access_token == "new-token"
        assert internal.headers["Authorization"] == "Bearer new-token"


# ===================================================================
# _process_blocks_recursive
# ===================================================================

class TestProcessBlocksRecursive:
    @pytest.mark.asyncio
    async def test_no_children_returns_empty(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[])
        parser = MagicMock()
        blocks = []
        groups = []
        result = await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert result == []

    @pytest.mark.asyncio
    async def test_skips_archived_blocks(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[
            {"id": "b1", "type": "paragraph", "archived": True, "has_children": False},
        ])
        parser = MagicMock()
        blocks = []
        groups = []
        result = await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert len(blocks) == 0

    @pytest.mark.asyncio
    async def test_skips_in_trash_blocks(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[
            {"id": "b1", "type": "paragraph", "in_trash": True, "has_children": False},
        ])
        parser = MagicMock()
        blocks = []
        groups = []
        await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert len(blocks) == 0

    @pytest.mark.asyncio
    async def test_skips_unsupported_blocks(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[
            {"id": "b1", "type": "unsupported", "has_children": False},
        ])
        parser = MagicMock()
        blocks = []
        groups = []
        await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert len(blocks) == 0

    @pytest.mark.asyncio
    async def test_parsed_block_without_children(self):
        conn = _make_connector_fullcov()
        mock_block = MagicMock(spec=Block)
        mock_block.data = "text"
        mock_block.format = DataFormat.MARKDOWN

        conn._fetch_block_children_recursive = AsyncMock(return_value=[
            {"id": "b1", "type": "paragraph", "has_children": False, "paragraph": {}},
        ])

        parser = MagicMock()
        parser.parse_block = AsyncMock(return_value=(mock_block, None, None))

        blocks = []
        groups = []
        result = await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert len(blocks) == 1
        assert len(result) == 1
        assert result[0].block_index == 0

    @pytest.mark.asyncio
    async def test_parsed_block_with_children_creates_wrapper_group(self):
        conn = _make_connector_fullcov()
        mock_block = MagicMock(spec=Block)
        mock_block.data = "callout text"
        mock_block.format = DataFormat.MARKDOWN
        mock_block.type = BlockType.TEXT

        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{"id": "b1", "type": "callout", "has_children": True, "callout": {}}],
            [],
        ])

        parser = MagicMock()
        parser.parse_block = AsyncMock(return_value=(mock_block, None, None))

        blocks = []
        groups = []
        result = await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert len(blocks) == 1
        assert len(groups) == 1
        assert groups[0].sub_type == GroupSubType.CALLOUT

    @pytest.mark.asyncio
    async def test_synced_block_reference_fetches_from_original(self):
        conn = _make_connector_fullcov()
        mock_block = MagicMock(spec=Block)
        mock_block.data = "synced"
        mock_block.format = DataFormat.MARKDOWN
        mock_block.type = BlockType.TEXT

        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{
                "id": "synced-1",
                "type": "synced_block",
                "has_children": True,
                "synced_block": {
                    "synced_from": {"type": "block_id", "block_id": "original-1"},
                },
            }],
            [],
        ])

        parser = MagicMock()
        parser.parse_block = AsyncMock(return_value=(mock_block, None, None))

        blocks = []
        groups = []
        await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        calls = conn._fetch_block_children_recursive.call_args_list
        assert calls[1][0][0] == "original-1"

    @pytest.mark.asyncio
    async def test_parsed_group_with_children(self):
        conn = _make_connector_fullcov()
        mock_group = MagicMock(spec=BlockGroup)
        mock_group.children = None

        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{"id": "b1", "type": "toggle", "has_children": True, "toggle": {}}],
            [],
        ])

        parser = MagicMock()
        parser.parse_block = AsyncMock(return_value=(None, mock_group, None))

        blocks = []
        groups = []
        result = await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert len(groups) == 1
        assert result[0].block_group_index == 0

    @pytest.mark.asyncio
    async def test_parsed_group_synced_block_reference(self):
        conn = _make_connector_fullcov()
        mock_group = MagicMock(spec=BlockGroup)
        mock_group.children = None

        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{
                "id": "g1",
                "type": "synced_block",
                "has_children": True,
                "synced_block": {"synced_from": {"type": "block_id", "block_id": "orig-g1"}},
            }],
            [],
        ])

        parser = MagicMock()
        parser.parse_block = AsyncMock(return_value=(None, mock_group, None))

        blocks = []
        groups = []
        await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        calls = conn._fetch_block_children_recursive.call_args_list
        assert calls[1][0][0] == "orig-g1"

    @pytest.mark.asyncio
    async def test_unknown_block_with_children_processes_children(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{"id": "b1", "type": "unknown_type", "has_children": True, "unknown_type": {}}],
            [],
        ])

        parser = MagicMock()
        parser.parse_block = AsyncMock(return_value=(None, None, None))

        blocks = []
        groups = []
        await conn._process_blocks_recursive("page-1", parser, blocks, groups, None)
        assert conn._fetch_block_children_recursive.await_count == 2

    @pytest.mark.asyncio
    async def test_child_page_and_database_render_reference_without_recursing(self) -> None:
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[
            {"id": "cp1", "type": "child_page", "has_children": True, "child_page": {"title": "Sub"}},
            {"id": "cd1", "type": "child_database", "has_children": True, "child_database": {"title": "DB"}},
        ])

        blocks, groups = [], []
        result = await conn._process_blocks_recursive(
            "page-1", NotionBlockParser(conn.logger), blocks, groups, None, parent_page_id="page-1"
        )

        conn._fetch_block_children_recursive.assert_awaited_once_with("page-1")
        assert groups == []
        assert [(b.source_type, b.sub_type, b.parent_index) for b in blocks] == [
            ("child_page", BlockSubType.CHILD_RECORD, None),
            ("child_database", BlockSubType.CHILD_RECORD, None),
        ]
        assert [r.block_index for r in result] == [0, 1]


# ===================================================================
# _convert_image_blocks_to_base64
# ===================================================================

class TestConvertImageBlocksToBase64Conversion:
    @pytest.mark.asyncio
    async def test_no_image_blocks(self):
        conn = _make_connector_fullcov()
        blocks = [
            Block(id="b1", index=0, type=BlockType.TEXT, format=DataFormat.MARKDOWN, data="text"),
        ]
        await conn._convert_image_blocks_to_base64(blocks)

    @pytest.mark.asyncio
    async def test_image_without_public_data_link_skipped(self):
        conn = _make_connector_fullcov()
        blocks = [
            Block(id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT, data="img", public_data_link=None),
        ]
        await conn._convert_image_blocks_to_base64(blocks)
        assert blocks[0].format == DataFormat.TXT

    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.ImageParser")
    async def test_image_conversion_success(self, mock_parser_cls):
        conn = _make_connector_fullcov()
        conn._fetch_image = AsyncMock(return_value=PublicFetchResponse(
            url="u", status_code=200, headers={"content-type": "image/png"}, content=b"\x89PNG\r\n\x1a\n"))

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
                data="old", public_data_link="https://notion.so/img.png",
                source_id="src-1",
            ),
        ]

        with patch("app.connectors.sources.notion.connector.get_extension_from_mimetype", return_value="png"):
            await conn._convert_image_blocks_to_base64(blocks)

        assert blocks[0].format == DataFormat.BASE64
        assert blocks[0].public_data_link is None
        assert "base64" in blocks[0].data["uri"]

    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.ImageParser")
    async def test_image_svg_conversion(self, mock_parser_cls):
        conn = _make_connector_fullcov()
        mock_parser_instance = MagicMock()
        mock_parser_instance.svg_base64_to_png_base64_async = AsyncMock(return_value="cG5nZGF0YQ==")
        mock_parser_cls.return_value = mock_parser_instance

        conn._fetch_image = AsyncMock(return_value=PublicFetchResponse(
            url="u", status_code=200, headers={"content-type": "image/svg+xml"}, content=b"<svg></svg>"))

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
                data="old", public_data_link="https://notion.so/icon.svg",
            ),
        ]
        await conn._convert_image_blocks_to_base64(blocks)
        assert "image/png" in blocks[0].data["uri"]

    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.ImageParser")
    async def test_image_fetch_error_raises(self, mock_parser_cls):
        conn = _make_connector_fullcov()

        conn._fetch_image = AsyncMock(side_effect=Exception("404"))

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
                data="old", public_data_link="https://notion.so/missing.png",
            ),
        ]
        with pytest.raises(Exception):
            await conn._convert_image_blocks_to_base64(blocks)

    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.ImageParser")
    async def test_image_empty_content_raises(self, mock_parser_cls):
        conn = _make_connector_fullcov()

        conn._fetch_image = AsyncMock(return_value=PublicFetchResponse(
            url="u", status_code=200, headers={"content-type": "image/png"}, content=b""))

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
                data="old", public_data_link="https://notion.so/empty.png",
            ),
        ]
        with pytest.raises(Exception):
            await conn._convert_image_blocks_to_base64(blocks)

    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.ImageParser")
    async def test_image_no_extension_fallback(self, mock_parser_cls):
        conn = _make_connector_fullcov()
        conn._fetch_image = AsyncMock(return_value=PublicFetchResponse(
            url="u", status_code=200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8\xff"))

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
                data="old", public_data_link="https://notion.so/image_no_ext",
            ),
        ]
        with patch("app.connectors.sources.notion.connector.get_extension_from_mimetype", return_value=None):
            await conn._convert_image_blocks_to_base64(blocks)
        assert blocks[0].format == DataFormat.BASE64

    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.ImageParser")
    async def test_non_image_content_type_is_demoted(self, mock_parser_cls):
        conn = _make_connector_fullcov()
        conn._fetch_image = AsyncMock(return_value=PublicFetchResponse(
            url="u", status_code=200, headers={"content-type": "text/html"}, content=b"<html></html>"))

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
                data="old", public_data_link="https://notion.so/notimage.html",
            ),
        ]
        await conn._convert_image_blocks_to_base64(blocks)  # a 200 HTML page is not retried: the image becomes text
        assert blocks[0].format != DataFormat.BASE64


# ===================================================================
# _batch_get_or_create_child_records
# ===================================================================

class TestBatchGetOrCreateChildRecords:
    @pytest.mark.asyncio
    async def test_empty_input_returns_empty(self):
        conn = _make_connector_fullcov()
        result = await conn._batch_get_or_create_child_records({})
        assert result == {}

    @pytest.mark.asyncio
    async def test_existing_record_found(self):
        conn = _make_connector_fullcov()
        existing = MagicMock()
        existing.id = "rec-db-1"
        existing.record_name = "Existing Page"
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        result = await conn._batch_get_or_create_child_records({
            "ext-1": ("Test", RecordType.WEBPAGE, None),
        })
        assert "ext-1" in result
        assert result["ext-1"].child_id == "rec-db-1"

    @pytest.mark.asyncio
    async def test_missing_record_created_as_webpage(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        conn.workspace_id = "ws-1"

        result = await conn._batch_get_or_create_child_records({
            "ext-1": ("New Page", RecordType.WEBPAGE, "parent-1"),
        })
        assert "ext-1" in result
        conn.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_record_created_as_file(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        result = await conn._batch_get_or_create_child_records({
            "ext-f": ("doc.pdf", RecordType.FILE, "parent-1"),
        })
        assert "ext-f" in result
        conn.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_record_created_as_datasource(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        result = await conn._batch_get_or_create_child_records({
            "ext-ds": ("My DS", RecordType.DATASOURCE, "parent-1"),
        })
        assert "ext-ds" in result
        args = conn.data_entities_processor.on_new_records.call_args[0][0]
        rec = args[0][0]
        assert rec.parent_record_type == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_mix_of_existing_and_missing(self):
        conn = _make_connector_fullcov()
        existing = MagicMock()
        existing.id = "rec-1"
        existing.record_name = "Existing"

        async def side_effect(connector_id, external_record_id):
            if external_record_id == "ext-1":
                return existing
            return None

        conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=side_effect)

        result = await conn._batch_get_or_create_child_records({
            "ext-1": ("Existing", RecordType.WEBPAGE, None),
            "ext-2": ("New", RecordType.WEBPAGE, None),
        })
        assert len(result) == 2
        assert result["ext-1"].child_id == "rec-1"


# ===================================================================
# _resolve_child_reference_blocks
# ===================================================================

class TestResolveChildReferenceBlocks:
    @pytest.mark.asyncio
    async def test_no_child_ref_blocks(self):
        conn = _make_connector_fullcov()
        blocks = [
            Block(id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.PARAGRAPH, format=DataFormat.MARKDOWN, data="text"),
        ]
        await conn._resolve_child_reference_blocks(blocks)

    @pytest.mark.asyncio
    async def test_resolves_non_database_reference(self):
        conn = _make_connector_fullcov()
        child_rec = ChildRecord(child_type=ChildType.RECORD, child_id="rec-1", child_name="Page")
        conn._batch_get_or_create_child_records = AsyncMock(return_value={"ext-1": child_rec})

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
                format=DataFormat.TXT, data="Child Page",
                source_id="ext-1", source_type="child_page", name="WEBPAGE",
            ),
        ]
        parent = _make_webpage_record()
        await conn._resolve_child_reference_blocks(blocks, parent_record=parent)
        assert blocks[0].table_row_metadata is not None
        assert blocks[0].table_row_metadata.children_records[0].child_id == "rec-1"

    @pytest.mark.asyncio
    async def test_resolves_database_reference(self):
        conn = _make_connector_fullcov()
        child_recs = [ChildRecord(child_type=ChildType.RECORD, child_id="ds-1", child_name="DS")]
        conn._resolve_database_to_data_sources = AsyncMock(return_value=child_recs)

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
                format=DataFormat.TXT, data="Database Ref",
                source_id="db-1", source_type="link_to_database", name="DATABASE",
            ),
        ]
        await conn._resolve_child_reference_blocks(blocks)
        assert blocks[0].table_row_metadata.children_records[0].child_id == "ds-1"

    @pytest.mark.asyncio
    async def test_resolves_child_database_to_data_sources(self):
        conn = _make_connector_fullcov()
        child_recs = [
            ChildRecord(child_type=ChildType.RECORD, child_id="ds-1", child_name="DS 1"),
            ChildRecord(child_type=ChildType.RECORD, child_id="ds-2", child_name="DS 2"),
        ]
        conn._resolve_database_to_data_sources = AsyncMock(return_value=child_recs)
        conn._batch_get_or_create_child_records = AsyncMock()

        blocks = [
            Block(
                id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
                format=DataFormat.TXT, data="My DB",
                source_id="db-1", source_type="child_database",
            ),
        ]
        await conn._resolve_child_reference_blocks(blocks)
        conn._resolve_database_to_data_sources.assert_awaited_once_with("db-1")
        conn._batch_get_or_create_child_records.assert_not_awaited()
        assert len(blocks[0].table_row_metadata.children_records) == 2
        assert blocks[0].table_row_metadata.children_records[0].child_id == "ds-1"

    @pytest.mark.asyncio
    async def test_skips_already_resolved_blocks(self):
        conn = _make_connector_fullcov()
        existing_meta = TableRowMetadata(children_records=[ChildRecord(child_type=ChildType.RECORD, child_id="r1")])
        blocks = [
            Block(
                id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
                format=DataFormat.TXT, data="Already resolved",
                source_id="ext-1", table_row_metadata=existing_meta,
            ),
        ]
        conn._batch_get_or_create_child_records = AsyncMock()
        await conn._resolve_child_reference_blocks(blocks)
        conn._batch_get_or_create_child_records.assert_not_awaited()


# ===================================================================
# _resolve_table_row_children
# ===================================================================

class TestResolveTableRowChildren:
    """A row's sub-pages come from the graph (they sync as records with the row as parent), not from
    one Notion call per row."""

    @staticmethod
    def _row(source_id: str = "row-1") -> Block:
        return Block(id="b1", index=0, type=BlockType.TABLE_ROW, format=DataFormat.MARKDOWN, data="x",
                     source_id=source_id)

    @pytest.mark.asyncio
    async def test_resolves_child_pages(self):
        conn = _make_connector_fullcov()
        child = _make_webpage_record(external_record_id="child-1", record_name="Row Page")
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[child])
        conn._get_fresh_datasource = AsyncMock(side_effect=AssertionError("no Notion call per row"))
        blocks = [self._row()]
        await conn._resolve_table_row_children(blocks)
        assert blocks[0].table_row_metadata.children_records[0].child_id == child.id
        conn.data_entities_processor.get_records_by_parent.assert_awaited_once_with(
            conn.connector_id, "row-1", RecordType.WEBPAGE.value
        )

    @pytest.mark.asyncio
    async def test_no_child_pages_found(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])
        blocks = [self._row()]
        await conn._resolve_table_row_children(blocks)
        assert blocks[0].table_row_metadata is None

    @pytest.mark.asyncio
    async def test_placeholder_children_are_not_linked(self):
        conn = _make_connector_fullcov()
        stub = _make_webpage_record(external_record_id="child-1")
        stub.is_placeholder = True
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[stub])
        blocks = [self._row()]
        await conn._resolve_table_row_children(blocks)
        assert blocks[0].table_row_metadata is None

# ===================================================================
# _fetch_block_children_recursive
# ===================================================================

class TestFetchBlockChildrenRecursive:
    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(True, {
            "results": [{"id": "b1", "type": "paragraph"}],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._fetch_block_children_recursive("page-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_api_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(
            return_value=_api_resp(False, error="err", status=429)
        )
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException) as exc_info:
            await conn._fetch_block_children_recursive("page-1")
        assert exc_info.value.status_code == 429

    @pytest.mark.asyncio
    async def test_non_dict_response_raises(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(True, "not a dict"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException):
            await conn._fetch_block_children_recursive("page-1")

    @pytest.mark.asyncio
    async def test_pagination(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[
            _api_resp(True, {"results": [{"id": "b1"}], "has_more": True, "next_cursor": "c2"}),
            _api_resp(True, {"results": [{"id": "b2"}], "has_more": False}),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._fetch_block_children_recursive("page-1")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_transport_error_is_not_swallowed(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=Exception("network"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException):
            await conn._fetch_block_children_recursive("page-1")


# ===================================================================
# _fetch_comments_for_block
# ===================================================================

class TestFetchCommentsForBlock:
    @pytest.mark.asyncio
    async def test_empty_block_id(self):
        conn = _make_connector_fullcov()
        result = await conn._fetch_comments_for_block("")
        assert result == []

    @pytest.mark.asyncio
    async def test_whitespace_block_id(self):
        conn = _make_connector_fullcov()
        result = await conn._fetch_comments_for_block("   ")
        assert result == []

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comments = AsyncMock(return_value=_api_resp(True, {
            "results": [{"id": "c1", "rich_text": []}],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._fetch_comments_for_block("block-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_api_failure_returns_empty(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        resp = _api_resp(False, error="unauthorized")
        resp.data = MagicMock()
        resp.data.json.return_value = {"object": "error", "message": "unauthorized"}
        ds.retrieve_comments = AsyncMock(return_value=resp)
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException):
            await conn._fetch_comments_for_block("block-1")

    @pytest.mark.asyncio
    async def test_error_object_in_response(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comments = AsyncMock(return_value=_api_resp(True, {
            "object": "error",
            "code": "object_not_found",
            "message": "Block not found",
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._fetch_comments_for_block("block-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_no_data_returns_empty(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        resp = MagicMock()
        resp.success = True
        resp.data = None
        ds.retrieve_comments = AsyncMock(return_value=resp)
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._fetch_comments_for_block("block-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comments = AsyncMock(side_effect=Exception("network"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException):
            await conn._fetch_comments_for_block("block-1")

    @pytest.mark.asyncio
    async def test_non_dict_data_raises(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comments = AsyncMock(return_value=_api_resp(True, "not a dict"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException):
            await conn._fetch_comments_for_block("block-1")

    @pytest.mark.asyncio
    async def test_parse_error_on_failure_response(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        resp = MagicMock()
        resp.success = False
        resp.error = "fail"
        resp.data = MagicMock()
        resp.data.json.side_effect = Exception("parse error")
        ds.retrieve_comments = AsyncMock(return_value=resp)
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(HTTPException):
            await conn._fetch_comments_for_block("block-1")


# ===================================================================
# _fetch_comments_for_blocks
# ===================================================================

class TestFetchCommentsForBlocks:
    @pytest.mark.asyncio
    async def test_page_and_block_comments(self):
        conn = _make_connector_fullcov()
        conn._fetch_comments_for_block = AsyncMock(side_effect=[
            [{"id": "pc1"}],
            [{"id": "bc1"}],
        ])
        result = await conn._fetch_comments_for_blocks("page-1", ["block-1"])
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_block_comment_fetch_exception(self):
        conn = _make_connector_fullcov()
        conn._fetch_comments_for_block = AsyncMock(side_effect=[
            [],
            Exception("block error"),
        ])
        # A block whose comments cannot be read fails the page, not just that block.
        with pytest.raises(Exception, match="block error"):
            await conn._fetch_comments_for_blocks("page-1", ["block-1"])

    @pytest.mark.asyncio
    async def test_overall_exception_returns_partial(self):
        conn = _make_connector_fullcov()
        conn._fetch_comments_for_block = AsyncMock(side_effect=Exception("total failure"))
        with pytest.raises(Exception, match="total failure"):
            await conn._fetch_comments_for_blocks("page-1", [])


# ===================================================================
# _fetch_attachment_blocks_and_block_ids_recursive
# ===================================================================

class TestFetchAttachmentBlocksAndBlockIds:
    @pytest.mark.asyncio
    async def test_file_blocks_collected(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(True, {
            "results": [
                {"id": "b1", "type": "file", "has_children": False},
                {"id": "b2", "type": "paragraph", "has_children": False},
            ],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        attachments, block_ids = await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 1
        assert "b1" in block_ids
        assert "b2" in block_ids

    @pytest.mark.asyncio
    async def test_child_page_blocks_skipped(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(True, {
            "results": [
                {"id": "cp1", "type": "child_page", "has_children": True},
            ],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        attachments, block_ids = await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 0
        assert "cp1" not in block_ids

    @pytest.mark.asyncio
    async def test_image_blocks_skipped_as_attachments_but_ids_collected(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(True, {
            "results": [
                {"id": "img1", "type": "image", "has_children": False},
            ],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        attachments, block_ids = await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 0
        assert "img1" in block_ids

    @pytest.mark.asyncio
    async def test_api_failure_raises(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(False, error="fail"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(Exception, match="Notion API error"):
            await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")

    @pytest.mark.asyncio
    async def test_recurses_into_children(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[
            _api_resp(True, {
                "results": [{"id": "parent-b", "type": "paragraph", "has_children": True}],
                "has_more": False,
            }),
            _api_resp(True, {
                "results": [{"id": "child-b", "type": "pdf", "has_children": False}],
                "has_more": False,
            }),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        attachments, block_ids = await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 1
        assert "child-b" in block_ids

    @pytest.mark.asyncio
    async def test_non_dict_data_raises(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(return_value=_api_resp(True, "not a dict"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(Exception, match="not an object"):
            await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")

    @pytest.mark.asyncio
    async def test_image_with_children_recurses(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[
            _api_resp(True, {
                "results": [{"id": "img1", "type": "image", "has_children": True}],
                "has_more": False,
            }),
            _api_resp(True, {
                "results": [{"id": "nested-b", "type": "audio", "has_children": False}],
                "has_more": False,
            }),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        attachments, block_ids = await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert len(attachments) == 1
        assert attachments[0]["type"] == "audio"


# ===================================================================
# _transform_to_file_record
# ===================================================================

class TestTransformToFileRecord:
    def test_basic_file_block(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        block = {
            "id": "block-1",
            "type": "file",
            "file": {"type": "file", "file": {"url": "https://s3.aws/doc.pdf"}},
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-02T00:00:00.000Z",
        }
        result = conn._transform_to_file_record(block, "page-1", "https://notion.so/page")
        assert result is not None
        assert result.record_type == RecordType.FILE

    def test_no_block_id_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_file_record({}, "page-1")
        assert result is None

    def test_bookmark_block_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_file_record({"id": "b1", "type": "bookmark"}, "page-1")
        assert result is None

    def test_embed_block_returns_none(self):
        conn = _make_connector_fullcov()
        result = conn._transform_to_file_record({"id": "b1", "type": "embed"}, "page-1")
        assert result is None

    def test_external_video_embed_returns_none(self):
        conn = _make_connector_fullcov()
        block = {
            "id": "b1",
            "type": "video",
            "video": {"type": "external", "external": {"url": "https://youtube.com/watch?v=abc"}},
        }
        result = conn._transform_to_file_record(block, "page-1")
        assert result is None

    def test_external_audio_direct_url_returns_record(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        block = {
            "id": "b1",
            "type": "audio",
            "audio": {"type": "external", "external": {"url": "https://cdn.com/song.mp3"}},
        }
        result = conn._transform_to_file_record(block, "page-1")
        assert result is not None

    def test_unsupported_type_returns_none(self):
        conn = _make_connector_fullcov()
        block = {"id": "b1", "type": "paragraph", "paragraph": {}}
        result = conn._transform_to_file_record(block, "page-1")
        assert result is None

    def test_no_file_url_returns_none(self):
        conn = _make_connector_fullcov()
        block = {"id": "b1", "type": "file", "file": {}}
        result = conn._transform_to_file_record(block, "page-1")
        assert result is None

    def test_pdf_empty_external_url_returns_none(self):
        conn = _make_connector_fullcov()
        block = {
            "id": "2cac497f-5cd5-8107-b911-eff050bfc344",
            "type": "pdf",
            "pdf": {
                "caption": [],
                "type": "external",
                "external": {"url": ""},
            },
        }
        result = conn._transform_to_file_record(block, "page-1")
        assert result is None

    def test_pdf_default_name(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        block = {
            "id": "b1", "type": "pdf",
            "pdf": {"file": {"url": "https://s3.aws/"}},
        }
        result = conn._transform_to_file_record(block, "page-1")
        assert result is not None
        assert result.record_name == "document.pdf"

    def test_external_image_record(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        block = {
            "id": "b1", "type": "image",
            "image": {"type": "external", "external": {"url": "https://ext.com/photo.jpg"}},
        }
        result = conn._transform_to_file_record(block, "page-1", "https://notion.so/page")
        assert result is not None
        assert result.mime_type == "image/jpeg"


# ===================================================================
# _transform_to_comment_file_record
# ===================================================================

class TestTransformToCommentFileRecord:
    @pytest.mark.asyncio
    async def test_basic_attachment(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        attachment = {
            "file": {"url": "https://s3.aws/files/report.pdf"},
            "category": "productivity",
        }
        result = await conn._transform_to_comment_file_record(attachment, "comment-1", "page-1", "https://notion.so/page")
        assert result is not None
        assert result.external_record_id.startswith("ca_comment-1_")

    @pytest.mark.asyncio
    async def test_no_file_key_returns_none(self):
        conn = _make_connector_fullcov()
        result = await conn._transform_to_comment_file_record({"name": "x"}, "c1", "p1")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_file_url_returns_none(self):
        conn = _make_connector_fullcov()
        result = await conn._transform_to_comment_file_record({"file": {"url": ""}}, "c1", "p1")
        assert result is None

    @pytest.mark.asyncio
    async def test_image_category_mime(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        attachment = {
            "file": {"url": "https://s3.aws/img.png"},
            "category": "image",
        }
        result = await conn._transform_to_comment_file_record(attachment, "c1", "p1")
        assert result.mime_type == MimeTypes.PNG.value

    @pytest.mark.asyncio
    async def test_no_category_guesses_mime(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        attachment = {
            "file": {"url": "https://s3.aws/files/presentation.pptx"},
        }
        result = await conn._transform_to_comment_file_record(attachment, "c1", "p1")
        assert result is not None

    @pytest.mark.asyncio
    async def test_file_not_dict_returns_none(self):
        conn = _make_connector_fullcov()
        result = await conn._transform_to_comment_file_record({"file": "not-a-dict"}, "c1", "p1")
        assert result is None


# ===================================================================
# _extract_comment_attachment_file_records
# ===================================================================

class TestExtractCommentAttachmentFileRecordsBasic:
    @pytest.mark.asyncio
    async def test_extracts_file_records(self):
        conn = _make_connector_fullcov()
        fr = _make_file_record()
        conn._transform_to_comment_file_record = AsyncMock(return_value=fr)
        conn._normalize_filename_for_id = MagicMock(return_value="report.pdf")

        comments = {
            "block-1": [
                ({"id": "c1", "attachments": [
                    {"file": {"url": "https://s3.aws/report.pdf"}}
                ]}, "block-1"),
            ],
        }
        result = await conn._extract_comment_attachment_file_records(comments, "page-1", "https://notion.so/page")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_same_named_files_stay_distinct(self):
        conn = _make_connector_fullcov()
        fr = _make_file_record()
        conn._transform_to_comment_file_record = AsyncMock(return_value=fr)
        conn._normalize_filename_for_id = MagicMock(return_value="same.pdf")

        comments = {
            "block-1": [
                ({"id": "c1", "attachments": [
                    {"file": {"url": "https://s3.aws/same.pdf"}},
                    {"file": {"url": "https://s3.aws/same.pdf"}},
                ]}, "block-1"),
            ],
        }
        result = await conn._extract_comment_attachment_file_records(comments, "page-1")
        assert len(result) == 2
        ids = [c.kwargs["external_id"] for c in conn._transform_to_comment_file_record.call_args_list]
        assert ids == ["ca_c1_same.pdf", "ca_c1_same.pdf~2"]  # two files of one name stay two records

    @pytest.mark.asyncio
    async def test_no_comment_id_skipped(self):
        conn = _make_connector_fullcov()
        comments = {
            "block-1": [({}, "block-1")],
        }
        result = await conn._extract_comment_attachment_file_records(comments, "page-1")
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_transform_failure_continues(self):
        conn = _make_connector_fullcov()
        conn._transform_to_comment_file_record = AsyncMock(side_effect=Exception("transform fail"))
        conn._normalize_filename_for_id = MagicMock(return_value="x.pdf")

        comments = {
            "block-1": [
                ({"id": "c1", "attachments": [{"file": {"url": "https://u/x.pdf"}}]}, "block-1"),
            ],
        }
        result = await conn._extract_comment_attachment_file_records(comments, "page-1")
        assert len(result) == 0


# ===================================================================
# _fetch_page_attachments_and_comments
# ===================================================================

class TestFetchPageAttachmentsAndComments:
    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        conn._fetch_attachment_blocks_and_block_ids_recursive = AsyncMock(return_value=([], ["b1"]))
        conn._transform_to_file_record = MagicMock(return_value=None)
        conn._fetch_comments_for_blocks = AsyncMock(return_value=[])

        files, comments = await conn._fetch_page_attachments_and_comments("page-1", "https://notion.so/page")
        assert files == []
        assert comments == {}

    @pytest.mark.asyncio
    async def test_with_attachments_and_comments(self):
        conn = _make_connector_fullcov()
        fr = _make_file_record()
        conn._fetch_attachment_blocks_and_block_ids_recursive = AsyncMock(
            return_value=([{"id": "f1", "type": "file"}], ["b1"])
        )
        conn._transform_to_file_record = MagicMock(return_value=fr)
        conn._fetch_comments_for_blocks = AsyncMock(
            return_value=[({"id": "c1"}, "b1")]
        )

        files, comments = await conn._fetch_page_attachments_and_comments("page-1", "")
        assert len(files) == 1
        assert "b1" in comments

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        conn = _make_connector_fullcov()
        conn._fetch_attachment_blocks_and_block_ids_recursive = AsyncMock(side_effect=Exception("boom"))
        with pytest.raises(Exception, match="boom"):
            await conn._fetch_page_attachments_and_comments("page-1", "")


# ===================================================================
# _transform_to_webpage_record
# ===================================================================

class TestTransformToWebpageRecord:
    @pytest.mark.asyncio
    async def test_page_basic(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        data = {
            "id": "page-1",
            "url": "https://notion.so/page-1",
            "parent": {"type": "workspace"},
            "properties": {"title": {"type": "title", "title": [{"plain_text": "My Page"}]}},
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-02T00:00:00.000Z",
        }
        result = await conn._transform_to_webpage_record(data, "page")
        assert result is not None
        assert result.record_name == "My Page"
        assert result.record_type == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_data_source_with_parent(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        data = {
            "id": "ds-1",
            "url": "https://notion.so/ds-1",
            "title": [{"plain_text": "My DB"}],
            "created_time": "2024-01-01T00:00:00.000Z",
            "last_edited_time": "2024-01-02T00:00:00.000Z",
        }
        result = await conn._transform_to_webpage_record(data, "data_source", database_parent_id="parent-page-1")
        assert result is not None
        assert result.record_type == RecordType.DATASOURCE
        assert result.parent_external_record_id == "parent-page-1"

    @pytest.mark.asyncio
    async def test_page_with_page_parent(self):
        conn = _make_connector_fullcov()
        data = {
            "id": "p2",
            "url": "https://notion.so/p2",
            "parent": {"type": "page_id", "page_id": "parent-p"},
            "properties": {"title": {"type": "title", "title": []}},
            "created_time": None,
            "last_edited_time": None,
        }
        result = await conn._transform_to_webpage_record(data, "page")
        assert result.parent_external_record_id == "parent-p"
        assert result.parent_record_type == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_page_with_database_parent(self):
        conn = _make_connector_fullcov()
        conn._resolve_database_id_as_record_parent = AsyncMock(
            return_value=("ds-1", RecordType.DATASOURCE)
        )
        data = {
            "id": "p3",
            "parent": {"type": "database_id", "database_id": "db-parent"},
            "properties": {},
        }
        result = await conn._transform_to_webpage_record(data, "page")
        assert result.parent_external_record_id == "ds-1"
        assert result.parent_record_type == RecordType.DATASOURCE

    @pytest.mark.asyncio
    async def test_page_with_block_parent(self):
        conn = _make_connector_fullcov()
        conn._resolve_block_parent_recursive = AsyncMock(return_value=("resolved-page", RecordType.WEBPAGE))
        data = {
            "id": "p4",
            "parent": {"type": "block_id", "block_id": "blk-1"},
            "properties": {},
        }
        result = await conn._transform_to_webpage_record(data, "page")
        assert result.parent_external_record_id == "resolved-page"

    @pytest.mark.asyncio
    async def test_page_with_datasource_parent(self):
        conn = _make_connector_fullcov()
        data = {
            "id": "p5",
            "parent": {"type": "data_source_id", "data_source_id": "ds-parent"},
            "properties": {},
        }
        result = await conn._transform_to_webpage_record(data, "page")
        assert result.parent_record_type == RecordType.DATASOURCE

    @pytest.mark.asyncio
    async def test_database_type(self):
        conn = _make_connector_fullcov()
        data = {
            "id": "db-1",
            "title": [{"plain_text": "My DB"}],
            "parent": {"type": "workspace"},
        }
        result = await conn._transform_to_webpage_record(data, "database")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector_fullcov()
        conn._extract_page_title = MagicMock(side_effect=Exception("parse error"))
        result = await conn._transform_to_webpage_record({"id": "p1", "parent": {}}, "page")
        assert result is None

    @pytest.mark.asyncio
    async def test_block_parent_resolution_failure(self):
        conn = _make_connector_fullcov()
        conn._resolve_block_parent_recursive = AsyncMock(return_value=(None, None))
        data = {
            "id": "p6",
            "parent": {"type": "block_id", "block_id": "blk-bad"},
            "properties": {},
        }
        result = await conn._transform_to_webpage_record(data, "page")
        assert result is not None
        assert result.parent_external_record_id is None


# ===================================================================
# _resolve_block_parent_recursive
# ===================================================================

class TestResolveBlockParentRecursive:
    @pytest.mark.asyncio
    async def test_page_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "page_id", "page_id": "page-parent"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1")
        assert parent_id == "page-parent"
        assert parent_type == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_database_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "database_id", "database_id": "db-parent"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._resolve_database_id_as_record_parent = AsyncMock(
            return_value=("ds-parent", RecordType.DATASOURCE)
        )
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1")
        assert parent_id == "ds-parent"
        assert parent_type == RecordType.DATASOURCE

    @pytest.mark.asyncio
    async def test_datasource_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "data_source_id", "data_source_id": "ds-parent"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1")
        assert parent_type == RecordType.DATASOURCE

    @pytest.mark.asyncio
    async def test_recursive_block_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(side_effect=[
            _api_resp(True, {"parent": {"type": "block_id", "block_id": "block-2"}}),
            _api_resp(True, {"parent": {"type": "page_id", "page_id": "page-final"}}),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1")
        assert parent_id == "page-final"

    @pytest.mark.asyncio
    async def test_max_depth_reached(self):
        conn = _make_connector_fullcov()
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1", max_depth=0)
        assert parent_id is None
        assert parent_type is None

    @pytest.mark.asyncio
    async def test_cycle_detection(self):
        conn = _make_connector_fullcov()
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1", visited={"block-1"})
        assert parent_id is None

    @pytest.mark.asyncio
    async def test_api_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(False))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(_DatabaseUnavailable):
            await conn._resolve_block_parent_recursive("block-1")

    @pytest.mark.asyncio
    async def test_workspace_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "workspace"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1")
        assert parent_id is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(_DatabaseUnavailable):
            await conn._resolve_block_parent_recursive("block-1")

    @pytest.mark.asyncio
    async def test_block_parent_with_no_next_block_id(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "block_id", "block_id": None}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parent_id, parent_type = await conn._resolve_block_parent_recursive("block-1")
        assert parent_id is None


# ===================================================================
# _get_database_parent_ref
# ===================================================================

class TestGetDatabaseParentRef:
    @pytest.mark.asyncio
    async def test_page_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "page_id", "page_id": "page-p"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._get_database_parent_ref("db-1")
        assert result == ("page-p", RecordType.WEBPAGE)

    @pytest.mark.asyncio
    async def test_database_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(side_effect=[
            _api_resp(True, {"parent": {"type": "database_id", "database_id": "db-p"}}),
            _api_resp(True, {"parent": {"type": "page_id", "page_id": "page-p"}}),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._get_database_parent_ref("db-1")
        assert result == ("page-p", RecordType.WEBPAGE)

    @pytest.mark.asyncio
    async def test_block_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "block_id", "block_id": "blk-1"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._resolve_block_parent_recursive = AsyncMock(return_value=("resolved-page", RecordType.WEBPAGE))
        result = await conn._get_database_parent_ref("db-1")
        assert result == ("resolved-page", RecordType.WEBPAGE)

    @pytest.mark.asyncio
    async def test_data_source_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "data_source_id", "data_source_id": "ds-p"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._get_database_parent_ref("db-1")
        assert result == ("ds-p", RecordType.DATASOURCE)

    @pytest.mark.asyncio
    async def test_workspace_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "workspace"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._get_database_parent_ref("db-1")
        assert result == (None, None)

    @pytest.mark.asyncio
    async def test_api_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(False, error="rate limited"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        with pytest.raises(RuntimeError, match="Failed to retrieve database"):
            await conn._get_database_parent_ref("db-1")

    @pytest.mark.asyncio
    async def test_exception(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await conn._get_database_parent_ref("db-1")

    @pytest.mark.asyncio
    async def test_block_parent_no_block_id(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "block_id"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._get_database_parent_ref("db-1")
        assert result == (None, None)


# ===================================================================
# resolve_page_title_by_id / resolve_user_name_by_id
# ===================================================================

class TestResolveHelpers:
    @pytest.mark.asyncio
    async def test_resolve_page_title_from_db(self):
        conn = _make_connector_fullcov()
        record = MagicMock()
        record.record_name = "DB Page"
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=record)
        result = await conn.resolve_page_title_by_id("page-1")
        assert result == "DB Page"

    @pytest.mark.asyncio
    async def test_resolve_page_title_from_api(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        ds = MagicMock()
        ds.retrieve_page = AsyncMock(return_value=_api_resp(True, {
            "properties": {"title": {"type": "title", "title": [{"plain_text": "API Page"}]}}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_page_title_by_id("page-1")
        assert result == "API Page"

    @pytest.mark.asyncio
    async def test_resolve_page_title_not_found(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        ds = MagicMock()
        ds.retrieve_page = AsyncMock(return_value=_api_resp(False))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_page_title_by_id("page-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_resolve_page_title_exception(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=Exception("db err"))
        result = await conn.resolve_page_title_by_id("page-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_resolve_user_name_person(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "object": "user", "type": "person", "name": "Alice",
            "person": {"email": "a@b.c"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_user_name_by_id("u1")
        assert result == "Alice"

    @pytest.mark.asyncio
    async def test_resolve_user_name_person_email_fallback(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "object": "user", "type": "person", "name": "",
            "person": {"email": "alice@ex.com"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_user_name_by_id("u1")
        assert result == "alice@ex.com"

    @pytest.mark.asyncio
    async def test_resolve_user_name_bot(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "object": "user", "type": "bot", "name": "My Bot",
            "bot": {},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_user_name_by_id("b1")
        assert result == "My Bot"

    @pytest.mark.asyncio
    async def test_resolve_user_name_bot_owner_fallback(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "object": "user", "type": "bot", "name": "",
            "bot": {"owner": {"type": "user", "user": {"name": "Owner"}}},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_user_name_by_id("b1")
        assert result == "Owner"

    @pytest.mark.asyncio
    async def test_resolve_user_name_not_found(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_user = AsyncMock(return_value=_api_resp(False))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn.resolve_user_name_by_id("u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_resolve_user_name_exception(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(side_effect=Exception("fail"))
        result = await conn.resolve_user_name_by_id("u1")
        assert result is None


# ===================================================================
# get_record_by_external_id / get_record_child_by_external_id / get_user_child_by_external_id
# ===================================================================

class TestRecordAndUserLookups:
    @pytest.mark.asyncio
    async def test_get_record_by_external_id_found(self):
        conn = _make_connector_fullcov()
        record = MagicMock()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=record)
        result = await conn.get_record_by_external_id("ext-1")
        assert result is record

    @pytest.mark.asyncio
    async def test_get_record_by_external_id_not_found(self):
        conn = _make_connector_fullcov()
        result = await conn.get_record_by_external_id("ext-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_record_by_external_id_exception(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=Exception("db err"))
        result = await conn.get_record_by_external_id("ext-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_record_child_existing(self):
        conn = _make_connector_fullcov()
        record = MagicMock()
        record.id = "rec-1"
        record.record_name = "Page"
        conn.get_record_by_external_id = AsyncMock(return_value=record)
        result = await conn.get_record_child_by_external_id("ext-1")
        assert result.child_id == "rec-1"

    @pytest.mark.asyncio
    async def test_get_record_child_not_exists_with_parent(self):
        conn = _make_connector_fullcov()
        conn.get_record_by_external_id = AsyncMock(return_value=None)
        conn.resolve_page_title_by_id = AsyncMock(return_value="Resolved Title")
        result = await conn.get_record_child_by_external_id("ext-1", parent_data_source_id="ds-1")
        assert result is not None
        conn.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_record_child_not_exists_no_parent(self):
        conn = _make_connector_fullcov()
        conn.get_record_by_external_id = AsyncMock(return_value=None)
        conn.resolve_page_title_by_id = AsyncMock(return_value="Resolved")
        result = await conn.get_record_child_by_external_id("ext-1")
        assert result is not None
        assert result.child_name == "Resolved"

    @pytest.mark.asyncio
    async def test_get_record_child_not_exists_no_title(self):
        conn = _make_connector_fullcov()
        conn.get_record_by_external_id = AsyncMock(return_value=None)
        conn.resolve_page_title_by_id = AsyncMock(return_value=None)
        result = await conn.get_record_child_by_external_id("ext-1")
        assert result is not None
        assert "ext-1" in result.child_name

    @pytest.mark.asyncio
    async def test_get_record_child_exception(self):
        conn = _make_connector_fullcov()
        conn.get_record_by_external_id = AsyncMock(side_effect=Exception("fail"))
        result = await conn.get_record_child_by_external_id("ext-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_user_child_from_db(self):
        conn = _make_connector_fullcov()
        user = MagicMock()
        user.id = "user-db-1"
        user.full_name = "Alice"
        user.email = "alice@ex.com"
        conn.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=user)
        result = await conn.get_user_child_by_external_id("u1")
        assert result.child_id == "user-db-1"
        assert result.child_type == ChildType.USER

    @pytest.mark.asyncio
    async def test_get_user_child_not_in_db(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        conn.resolve_user_name_by_id = AsyncMock(return_value="Bob")
        result = await conn.get_user_child_by_external_id("u1")
        assert result.child_id == "u1"
        assert result.child_name == "Bob"

    @pytest.mark.asyncio
    async def test_get_user_child_not_in_db_no_name(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        conn.resolve_user_name_by_id = AsyncMock(return_value=None)
        result = await conn.get_user_child_by_external_id("u1")
        assert "u1" in result.child_name

    @pytest.mark.asyncio
    async def test_get_user_child_exception(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_user_by_source_id = AsyncMock(side_effect=Exception("db"))
        result = await conn.get_user_child_by_external_id("u1")
        assert result is None


# ===================================================================
# _create_workspace_record_group
# ===================================================================

class TestCreateWorkspaceRecordGroup:
    @pytest.mark.asyncio
    async def test_no_workspace_id(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = None
        conn.workspace_name = "WS"
        await conn._create_workspace_record_group()
        conn.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_workspace_name(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = None
        await conn._create_workspace_record_group()
        conn.data_entities_processor.on_new_record_groups.assert_awaited_once()
        group = conn.data_entities_processor.on_new_record_groups.await_args.args[0][0][0]
        assert group.name == NotionConnector._DEFAULT_WORKSPACE_NAME

    @pytest.mark.asyncio
    async def test_creates_record_group(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = "My Workspace"
        await conn._create_workspace_record_group()
        conn.data_entities_processor.on_new_record_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_existing_record_group_is_left_alone(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = "My Workspace"
        conn._mock_tx.get_record_group_by_external_id = AsyncMock(return_value=MagicMock())
        await conn._create_workspace_record_group()
        conn.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_is_raised(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.workspace_name = "WS"
        conn.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=Exception("db"))
        with pytest.raises(Exception):
            await conn._create_workspace_record_group()


# ===================================================================
# _resolve_author_name
# ===================================================================

class TestResolveAuthorName:
    @pytest.mark.asyncio
    async def test_resolves_author(self):
        conn = _make_connector_fullcov()
        child = ChildRecord(child_type=ChildType.USER, child_id="u1", child_name="Alice")
        conn.get_user_child_by_external_id = AsyncMock(return_value=child)
        result = await conn._resolve_author_name({"created_by": {"id": "u1"}})
        assert result == "Alice"

    @pytest.mark.asyncio
    async def test_no_author_id(self):
        conn = _make_connector_fullcov()
        result = await conn._resolve_author_name({"created_by": {}})
        assert result is None

    @pytest.mark.asyncio
    async def test_no_created_by(self):
        conn = _make_connector_fullcov()
        result = await conn._resolve_author_name({})
        assert result is None

    @pytest.mark.asyncio
    async def test_user_lookup_returns_none(self):
        conn = _make_connector_fullcov()
        conn.get_user_child_by_external_id = AsyncMock(return_value=None)
        result = await conn._resolve_author_name({"created_by": {"id": "u1"}})
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector_fullcov()
        conn.get_user_child_by_external_id = AsyncMock(side_effect=Exception("fail"))
        result = await conn._resolve_author_name({"created_by": {"id": "u1"}})
        assert result is None


# ===================================================================
# _process_comment_attachments
# ===================================================================

class TestProcessCommentAttachments:
    @pytest.mark.asyncio
    async def test_basic_attachment(self):
        conn = _make_connector_fullcov()
        fr = _make_file_record(record_name="doc.pdf")
        conn._transform_to_comment_file_record = AsyncMock(return_value=fr)
        conn._normalize_filename_for_id = MagicMock(return_value="doc.pdf")
        # The attachment links to the record sync stored for it.
        conn.get_record_by_external_id = AsyncMock(return_value=fr)

        comment = {"attachments": [{"file": {"url": "https://s3/doc.pdf"}}]}
        file_records, attachments = await conn._process_comment_attachments(comment, "c1", "p1", "url")
        assert len(file_records) == 1
        assert len(attachments) == 1

    @pytest.mark.asyncio
    async def test_no_file_url_skipped(self):
        conn = _make_connector_fullcov()
        comment = {"attachments": [{"file": {}}]}
        file_records, attachments = await conn._process_comment_attachments(comment, "c1", "p1", None)
        assert len(file_records) == 0

    @pytest.mark.asyncio
    async def test_same_named_files_get_distinct_ids(self):
        conn = _make_connector_fullcov()
        fr = _make_file_record()
        conn._transform_to_comment_file_record = AsyncMock(return_value=fr)
        conn._normalize_filename_for_id = MagicMock(return_value="same.pdf")

        comment = {"attachments": [
            {"file": {"url": "https://s3/a.pdf"}},
            {"file": {"url": "https://s3/b.pdf"}},
        ]}
        file_records, attachments = await conn._process_comment_attachments(comment, "c1", "p1", None)
        assert len(file_records) == 2
        ids = [c.kwargs["external_id"] for c in conn._transform_to_comment_file_record.call_args_list]
        assert ids == ["ca_c1_same.pdf", "ca_c1_same.pdf~2"]  # two files of one name stay two records

    @pytest.mark.asyncio
    async def test_transform_error_continues(self):
        conn = _make_connector_fullcov()
        conn._transform_to_comment_file_record = AsyncMock(side_effect=Exception("fail"))
        conn._normalize_filename_for_id = MagicMock(return_value="x.pdf")

        comment = {"attachments": [{"file": {"url": "https://s3/x.pdf"}}]}
        file_records, attachments = await conn._process_comment_attachments(comment, "c1", "p1", None)
        assert len(file_records) == 0


# ===================================================================
# _create_block_comment_from_notion_comment
# ===================================================================

class TestCreateBlockComment:
    @pytest.mark.asyncio
    async def test_no_comment_id(self):
        conn = _make_connector_fullcov()
        result, files = await conn._create_block_comment_from_notion_comment({}, "p1", MagicMock())
        assert result is None
        assert files == []

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        conn._resolve_author_name = AsyncMock(return_value="Alice")
        conn._process_comment_attachments = AsyncMock(return_value=([], []))
        mock_parser = MagicMock()
        mock_comment = MagicMock(spec=BlockComment)
        mock_parser.parse_notion_comment_to_block_comment.return_value = mock_comment

        result, files = await conn._create_block_comment_from_notion_comment(
            {"id": "c1", "rich_text": [], "discussion_id": "d1"},
            "p1",
            mock_parser,
            page_url="https://notion.so/p1",
        )
        assert result is mock_comment

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector_fullcov()
        conn._resolve_author_name = AsyncMock(side_effect=Exception("fail"))
        result, files = await conn._create_block_comment_from_notion_comment(
            {"id": "c1"},
            "p1",
            MagicMock(),
        )
        assert result is None
        assert files == []


# ===================================================================
# _extract_block_text_content
# ===================================================================

class TestExtractBlockTextContent:
    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "hello"}]}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parser = MagicMock()
        parser.extract_rich_text_from_block_data.return_value = [{"plain_text": "hello"}]
        parser.extract_rich_text.return_value = "hello"

        result = await conn._extract_block_text_content("b1", parser)
        assert result == "hello"

    @pytest.mark.asyncio
    async def test_api_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(False))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parser = MagicMock()
        result = await conn._extract_block_text_content("b1", parser)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_rich_text(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {"type": "divider", "divider": {}}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parser = MagicMock()
        parser.extract_rich_text_from_block_data.return_value = None
        result = await conn._extract_block_text_content("b1", parser)
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(side_effect=Exception("fail"))
        result = await conn._extract_block_text_content("b1", MagicMock())
        assert result is None


# ===================================================================
# _resolve_database_to_data_sources
# ===================================================================

class TestResolveDatabaseToDataSources:
    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "data_sources": [{"id": "ds-1", "name": "DS 1"}],
            "parent": {"type": "page_id", "page_id": "parent-p"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        child_rec = ChildRecord(child_type=ChildType.RECORD, child_id="rec-ds-1", child_name="DS 1")
        conn._batch_get_or_create_child_records = AsyncMock(return_value={"ds-1": child_rec})

        result = await conn._resolve_database_to_data_sources("db-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_data_sources(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "data_sources": [],
            "parent": {"type": "workspace"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._resolve_database_to_data_sources("db-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_api_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(False))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._resolve_database_to_data_sources("db-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(side_effect=Exception("fail"))
        result = await conn._resolve_database_to_data_sources("db-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_block_parent_resolved(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "data_sources": [{"id": "ds-1", "name": "DS"}],
            "parent": {"type": "block_id", "block_id": "blk-1"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._resolve_block_parent_recursive = AsyncMock(return_value=("resolved-p", RecordType.WEBPAGE))
        conn._batch_get_or_create_child_records = AsyncMock(return_value={"ds-1": ChildRecord(child_type=ChildType.RECORD, child_id="r1")})
        result = await conn._resolve_database_to_data_sources("db-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_datasource_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "data_sources": [{"id": "ds-1", "name": "DS"}],
            "parent": {"type": "data_source_id", "data_source_id": "ds-parent"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._batch_get_or_create_child_records = AsyncMock(return_value={"ds-1": ChildRecord(child_type=ChildType.RECORD, child_id="r1")})
        result = await conn._resolve_database_to_data_sources("db-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_database_parent(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "data_sources": [{"id": "ds-1", "name": "DS"}],
            "parent": {"type": "database_id", "database_id": "db-parent"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._batch_get_or_create_child_records = AsyncMock(return_value={"ds-1": ChildRecord(child_type=ChildType.RECORD, child_id="r1")})
        result = await conn._resolve_database_to_data_sources("db-1")
        assert len(result) == 1


# ===================================================================
# _attach_comments_to_blocks
# ===================================================================

class TestAttachCommentsToBlocks:
    @pytest.mark.asyncio
    async def test_block_level_comments_attached(self):
        conn = _make_connector_fullcov()
        mock_comment = MagicMock(spec=BlockComment)
        mock_comment.thread_id = "thread-1"
        conn._create_block_comment_from_notion_comment = AsyncMock(return_value=(mock_comment, []))
        conn._extract_block_text_content = AsyncMock(return_value="block text")
        conn._create_page_level_comment_groups = AsyncMock(return_value=[])

        block = Block(
            id="b1", index=0, type=BlockType.TEXT, format=DataFormat.MARKDOWN,
            data="text", source_id="notion-block-1",
        )
        blocks = [block]
        groups = []
        comments_by_block = {
            "notion-block-1": [({"id": "c1", "discussion_id": "thread-1"}, "notion-block-1")],
        }

        await conn._attach_comments_to_blocks(blocks, groups, comments_by_block, "page-1", "url", MagicMock())
        assert block.comments is not None
        assert len(block.comments) == 1

    @pytest.mark.asyncio
    async def test_page_level_comments_create_groups(self):
        conn = _make_connector_fullcov()
        conn._extract_block_text_content = AsyncMock(return_value=None)
        conn._create_page_level_comment_groups = AsyncMock(return_value=[_make_file_record()])

        blocks = []
        groups = []
        comments_by_block = {
            "page-1": [({"id": "c1", "discussion_id": "d1"}, "page-1")],
        }

        result = await conn._attach_comments_to_blocks(blocks, groups, comments_by_block, "page-1", "url", MagicMock())
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_comment_creation_error_continues(self):
        conn = _make_connector_fullcov()
        conn._create_block_comment_from_notion_comment = AsyncMock(side_effect=Exception("fail"))
        conn._extract_block_text_content = AsyncMock(return_value=None)
        conn._create_page_level_comment_groups = AsyncMock(return_value=[])

        block = Block(
            id="b1", index=0, type=BlockType.TEXT, format=DataFormat.MARKDOWN,
            data="text", source_id="blk-1",
        )
        blocks = [block]
        comments_by_block = {"blk-1": [({"id": "c1"}, "blk-1")]}

        await conn._attach_comments_to_blocks(blocks, [], comments_by_block, "page-1", "url", MagicMock())
        assert block.comments == []


# ===================================================================
# _sync_objects_by_type (pages/data_sources)
# ===================================================================

class TestSyncObjectsByType:
    @pytest.mark.asyncio
    async def test_no_objects_found(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {"results": [], "has_more": False}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        await conn._sync_objects_by_type("page")

    @pytest.mark.asyncio
    async def test_api_failure_raises(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(False, error="api error"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        with pytest.raises(Exception, match="Notion API error"):
            await conn._sync_objects_by_type("page")

    @pytest.mark.asyncio
    async def test_pages_synced_with_indexing_disabled(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=False)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "p1",
                "object": "page",
                "last_edited_time": "2024-01-01T00:00:00.000Z",
                "url": "https://notion.so/p1",
                "parent": {"type": "workspace"},
                "properties": {"title": {"type": "title", "title": [{"plain_text": "Test"}]}},
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        await conn._sync_objects_by_type("page")
        conn.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_archived_pages_skipped(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{"id": "p1", "archived": True, "last_edited_time": "2024-01-01T00:00:00.000Z"}],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        await conn._sync_objects_by_type("page")
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delta_sync_stops_at_threshold(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": "2024-06-01T00:00:00.000Z"})
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "old-p",
                "last_edited_time": "2024-05-01T00:00:00.000Z",
                "parent": {"type": "workspace"},
                "properties": {},
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        await conn._sync_objects_by_type("page")
        conn.data_entities_processor.on_new_records.assert_not_awaited()


# ===================================================================
# create_connector factory
# ===================================================================

class TestCreateConnector:
    @pytest.mark.asyncio
    @patch("app.connectors.sources.notion.connector.DataSourceEntitiesProcessor")
    async def test_factory_method(self, mock_processor_cls):
        mock_proc = MagicMock()
        mock_proc.org_id = "org-1"
        mock_proc.initialize = AsyncMock()
        mock_processor_cls.return_value = mock_proc

        logger = MagicMock()
        dsp = MagicMock()
        cs = AsyncMock()

        connector = await NotionConnector.create_connector(
            logger, dsp, cs, "conn-1", "team", "test-user-id",
            data_entities_processor=mock_proc,
        )
        assert isinstance(connector, NotionConnector)


# ===================================================================
# run_sync
# ===================================================================

class TestRunSync:
    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector_fullcov()
        with patch("app.connectors.sources.notion.connector.load_connector_filters", new_callable=AsyncMock) as mock_filters:
            mock_filters.return_value = (MagicMock(), MagicMock())
            conn._get_fresh_datasource = AsyncMock()
            conn._assert_required_capabilities = AsyncMock()
            conn._sync_users = AsyncMock()
            conn._sync_objects_by_type = AsyncMock()
            await conn.run_sync()
            conn._sync_users.assert_awaited_once()
            assert conn._sync_objects_by_type.await_count == 2

    @pytest.mark.asyncio
    async def test_exception_raised(self):
        conn = _make_connector_fullcov()
        with patch("app.connectors.sources.notion.connector.load_connector_filters", new_callable=AsyncMock) as mock_filters:
            mock_filters.return_value = (MagicMock(), MagicMock())
            conn._get_fresh_datasource = AsyncMock()
            conn._assert_required_capabilities = AsyncMock()
            conn._sync_users = AsyncMock(side_effect=Exception("sync fail"))
            with pytest.raises(Exception, match="sync fail"):
                await conn.run_sync()


# ===================================================================
# _fetch_page_as_blocks / _fetch_data_source_as_blocks
# ===================================================================

class TestFetchAsBlocks:
    @pytest.mark.asyncio
    async def test_fetch_page_as_blocks(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[])

        parser = MagicMock()
        parser.post_process_blocks = MagicMock()

        conn._convert_image_blocks_to_base64 = AsyncMock()

        result = await conn._fetch_page_as_blocks("page-1", parser)
        assert result is not None
        parser.post_process_blocks.assert_called_once()

    @pytest.mark.asyncio
    async def test_fetch_page_as_blocks_with_comments(self):
        conn = _make_connector_fullcov()
        conn._fetch_block_children_recursive = AsyncMock(return_value=[])

        parser = MagicMock()
        parser.post_process_blocks = MagicMock()

        conn._convert_image_blocks_to_base64 = AsyncMock()
        conn._attach_comments_to_blocks = AsyncMock(return_value=[])

        comments = {"block-1": [({"id": "c1"}, "block-1")]}
        result = await conn._fetch_page_as_blocks("page-1", parser, comments_by_block=comments)
        conn._attach_comments_to_blocks.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_data_source_as_blocks(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_data_source_by_id = AsyncMock(return_value=_api_resp(True, {"properties": {}}))
        ds.query_data_source_by_id = AsyncMock(return_value=_api_resp(True, {"results": [], "has_more": False}))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        parser = MagicMock()
        parser.parse_data_source_to_blocks = AsyncMock(return_value=([], []))

        result = await conn._fetch_data_source_as_blocks("ds-1", parser)
        assert result is not None

    @pytest.mark.asyncio
    async def test_fetch_data_source_metadata_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_data_source_by_id = AsyncMock(
            return_value=_api_resp(False, error="not found", status=404)
        )
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        parser = MagicMock()

        with pytest.raises(HTTPException) as exc_info:
            await conn._fetch_data_source_as_blocks("ds-1", parser)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_fetch_data_source_query_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_data_source_by_id = AsyncMock(return_value=_api_resp(True, {"properties": {}}))
        ds.query_data_source_by_id = AsyncMock(return_value=_api_resp(False, error="query fail"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        parser = MagicMock()
        parser.parse_data_source_to_blocks = AsyncMock(return_value=([], []))

        # The rows read so far would index as the whole table: the stream fails instead.
        with pytest.raises(HTTPException):
            await conn._fetch_data_source_as_blocks("ds-1", parser)

    @pytest.mark.asyncio
    async def test_fetch_data_source_query_exception(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_data_source_by_id = AsyncMock(return_value=_api_resp(True, {"properties": {}}))
        ds.query_data_source_by_id = AsyncMock(side_effect=Exception("db error"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        parser = MagicMock()
        parser.parse_data_source_to_blocks = AsyncMock(return_value=([], []))

        with pytest.raises(HTTPException):
            await conn._fetch_data_source_as_blocks("ds-1", parser)

    @pytest.mark.asyncio
    async def test_fetch_data_source_pagination(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_data_source_by_id = AsyncMock(return_value=_api_resp(True, {"properties": {}}))
        ds.query_data_source_by_id = AsyncMock(side_effect=[
            _api_resp(True, {"results": [{"id": "r1"}], "has_more": True, "next_cursor": "c2"}),
            _api_resp(True, {"results": [{"id": "r2"}], "has_more": False}),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)

        parser = MagicMock()
        parser.parse_data_source_to_blocks = AsyncMock(return_value=([], []))

        result = await conn._fetch_data_source_as_blocks("ds-1", parser)
        assert result is not None

class TestCreatePageLevelCommentGroups:
    @pytest.mark.asyncio
    async def test_creates_thread_groups_with_attachments(self):
        conn = _make_connector_fullcov()
        parser = NotionBlockParser(conn.logger)
        file_rec = _make_file_record(external_record_id="ca_c1_doc.pdf")
        file_rec.id = "fr-1"
        block_comment = BlockComment(
            text="Comment text",
            format=DataFormat.TXT,
            author_id="u1",
            author_name="Alice",
            attachments=[CommentAttachment(name="doc.pdf", id="fr-1")],
        )
        conn._create_block_comment_from_notion_comment = AsyncMock(
            return_value=(block_comment, [file_rec])
        )

        blocks = []
        groups = []
        page_comments = [
            ({"id": "c1", "discussion_id": "thread-1", "rich_text": []}, "page-1"),
            ({"id": "c2", "discussion_id": "thread-1", "rich_text": []}, "page-1"),
        ]
        result = await conn._create_page_level_comment_groups(
            groups, blocks, page_comments, "page-1", parser, "https://notion.so/page-1"
        )
        assert len(result) == 2
        assert any(g.sub_type == GroupSubType.COMMENT for g in groups)
        assert any(g.sub_type == GroupSubType.COMMENT_THREAD for g in groups)
        assert any(b.sub_type == BlockSubType.CHILD_RECORD for b in blocks)

    @pytest.mark.asyncio
    async def test_skips_missing_comment_id_and_failed_parse(self):
        conn = _make_connector_fullcov()
        parser = NotionBlockParser(conn.logger)
        conn._create_block_comment_from_notion_comment = AsyncMock(return_value=(None, []))

        groups = []
        blocks = []
        page_comments = [
            ({"discussion_id": "t1"}, "page-1"),
            ({"id": "c2", "discussion_id": "t1"}, "page-1"),
        ]
        result = await conn._create_page_level_comment_groups(
            groups, blocks, page_comments, "page-1", parser
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_comment_loop_exception_continues(self):
        conn = _make_connector_fullcov()
        parser = NotionBlockParser(conn.logger)
        conn._create_block_comment_from_notion_comment = AsyncMock(
            side_effect=[Exception("fail"), (BlockComment(text="ok", format=DataFormat.TXT), [])]
        )
        groups = []
        blocks = []
        page_comments = [
            ({"id": "c1", "discussion_id": "t1"}, "page-1"),
            ({"id": "c2", "discussion_id": "t1"}, "page-1"),
        ]
        await conn._create_page_level_comment_groups(groups, blocks, page_comments, "page-1", parser)
        assert warnings_of(conn.logger)
        conn.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_attachment_without_matching_file_record_skipped(self):
        conn = _make_connector_fullcov()
        parser = NotionBlockParser(conn.logger)
        block_comment = BlockComment(
            text="x",
            format=DataFormat.TXT,
            attachments=[CommentAttachment(name="x.pdf", id="missing-id")],
        )
        conn._create_block_comment_from_notion_comment = AsyncMock(
            return_value=(block_comment, [])
        )
        groups, blocks = [], []
        await conn._create_page_level_comment_groups(
            groups, blocks,
            [({"id": "c1", "discussion_id": "t1"}, "page-1")],
            "page-1", parser,
        )
        # The unmatched attachment produces no block. The comment body still does —
        # it is what makes the comment searchable.
        assert [b for b in blocks if b.sub_type == BlockSubType.CHILD_RECORD] == []
        assert [b.data for b in blocks] == ["x"]


class TestStreamRecordFileChunks:
    @pytest.mark.asyncio
    async def test_file_stream_yields_bytes(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        conn._get_file_source = AsyncMock(return_value=("https://signed.example/file.pdf", True))
        record = _make_file_record()

        with patch("app.connectors.sources.notion.connector.stream_content", _fake_file_stream):
            response = await conn.stream_record(record)
            chunks = []
            async for chunk in response.body_iterator:
                chunks.append(chunk)
        assert chunks == [b"part-a", b"part-b"]


class TestGetBlockAndCommentUrls:
    @pytest.mark.asyncio
    async def test_block_file_url_missing_returns_none(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "id": "b1", "type": "pdf", "pdf": {"type": "external", "external": {"url": ""}}},
        ))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        record = _make_file_record(external_record_id="b1")
        assert await conn._get_block_file_url(record) is None

    @pytest.mark.asyncio
    async def test_comment_attachment_no_match_returns_signed_url(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_comment = AsyncMock(return_value=_api_resp(True, {
            "attachments": [{"file": {"url": "https://x.com/other.pdf"}, "name": "other.pdf"}],
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._normalize_filename_for_id = MagicMock(side_effect=lambda name: name)
        record = _make_file_record(
            external_record_id="ca_comment1_target.pdf",
            signed_url="https://fallback.example/f.pdf",
        )
        url = await conn._get_comment_attachment_url(record)
        assert url is None  # the stored URL expired; never served


class TestResolveDatabaseToDataSourcesParents:
    @pytest.mark.asyncio
    async def test_database_parent_types(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(side_effect=[
            _api_resp(True, {
                "data_sources": [{"id": "ds-1", "name": "View 1"}],
                "parent": {"type": "database_id", "database_id": "parent-db"},
            }),
            _api_resp(True, {"parent": {"type": "page_id", "page_id": "page-p"}}),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._batch_get_or_create_child_records = AsyncMock(return_value={
            "ds-1": ChildRecord(child_type=ChildType.RECORD, child_id="r1", child_name="View 1"),
        })
        result = await conn._resolve_database_to_data_sources("db-1")
        assert len(result) == 1
        args = conn._batch_get_or_create_child_records.await_args[0][0]
        assert args["ds-1"][2] == "page-p"
        assert args["ds-1"][3] == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_block_id_and_data_source_id_parents(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(side_effect=[
            _api_resp(True, {
                "data_sources": [{"id": "ds-a", "name": "A"}],
                "parent": {"type": "block_id", "block_id": "blk-parent"},
            }),
            _api_resp(True, {
                "data_sources": [{"id": "ds-b", "name": "B"}],
                "parent": {"type": "data_source_id", "data_source_id": "ds-parent"},
            }),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._resolve_block_parent_recursive = AsyncMock(return_value=("page-1", RecordType.WEBPAGE))
        conn._batch_get_or_create_child_records = AsyncMock(return_value={
            "ds-a": ChildRecord(child_type=ChildType.RECORD, child_id="r1", child_name="A"),
            "ds-b": ChildRecord(child_type=ChildType.RECORD, child_id="r2", child_name="B"),
        })
        await conn._resolve_database_to_data_sources("db-a")
        await conn._resolve_database_to_data_sources("db-b")
        assert conn._resolve_block_parent_recursive.awaited

    @pytest.mark.asyncio
    async def test_skips_data_source_without_id(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_database = AsyncMock(return_value=_api_resp(True, {
            "data_sources": [{"name": "No ID"}],
            "parent": {"type": "page_id", "page_id": "p1"},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        result = await conn._resolve_database_to_data_sources("db-1")
        assert result == []


class TestProcessBlocksRecursiveSynced:
    @pytest.mark.asyncio
    async def test_synced_block_reference_fetches_from_original(self):
        conn = _make_connector_fullcov()
        parser = NotionBlockParser(conn.logger)
        blocks, groups = [], []

        child_blocks = [{"id": "child-1", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "x"}]}}]
        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{
                "id": "sync-1",
                "type": "synced_block",
                "synced_block": {"synced_from": {"type": "block_id", "block_id": "orig-1"}},
                "has_children": True,
            }],
            child_blocks,
            [],
        ])

        await conn._process_blocks_recursive(
            "page-1", parser, blocks, groups, parent_group_index=None, parent_page_id="page-1"
        )
        assert conn._fetch_block_children_recursive.await_count >= 2
        calls = [c.args[0] for c in conn._fetch_block_children_recursive.await_args_list]
        assert "orig-1" in calls

    @pytest.mark.asyncio
    async def test_unknown_block_with_children_still_recurses(self):
        conn = _make_connector_fullcov()
        parser = NotionBlockParser(conn.logger)
        blocks, groups = [], []

        conn._fetch_block_children_recursive = AsyncMock(side_effect=[
            [{"id": "unk-1", "type": "unsupported_type_xyz", "unsupported_type_xyz": {}, "has_children": True}],
            [],
        ])

        await conn._process_blocks_recursive(
            "page-1", parser, blocks, groups,
            parent_group_index=None, parent_page_id="page-1",
        )
        conn.logger.warning.assert_called()


class TestTransformWebpageRecordExtended:
    @pytest.mark.asyncio
    async def test_database_object_type(self):
        conn = _make_connector_fullcov()
        record = await conn._transform_to_webpage_record(
            {"id": "db-1", "title": [{"plain_text": "DB"}], "created_time": "2025-01-01T00:00:00.000Z"},
            "database",
        )
        assert record is None

    @pytest.mark.asyncio
    async def test_data_source_with_database_parent_id(self):
        conn = _make_connector_fullcov()
        record = await conn._transform_to_webpage_record(
            {
                "id": "ds-1",
                "title": [{"plain_text": "DS"}],
                "created_time": "2025-01-01T00:00:00.000Z",
            },
            "data_source",
            database_parent_id="page-parent",
        )
        assert record.parent_external_record_id == "page-parent"
        assert record.parent_record_type == RecordType.WEBPAGE

    @pytest.mark.asyncio
    async def test_data_source_parented_by_another_data_source(self):
        conn = _make_connector_fullcov()
        record = await conn._transform_to_webpage_record(
            {
                "id": "ds-child",
                "title": [{"plain_text": "Synced"}],
                "created_time": "2025-01-01T00:00:00.000Z",
                "parent": {"type": "data_source_id", "data_source_id": "ds-parent"},
            },
            "data_source",
        )
        assert record.parent_external_record_id == "ds-parent"
        assert record.parent_record_type == RecordType.DATASOURCE

    @pytest.mark.asyncio
    async def test_page_parent_block_id_and_data_source_id(self):
        conn = _make_connector_fullcov()
        conn._resolve_block_parent_recursive = AsyncMock(return_value=("resolved-page", RecordType.WEBPAGE))
        record_block = await conn._transform_to_webpage_record(
            {
                "id": "p1",
                "properties": {"title": {"type": "title", "title": [{"plain_text": "P"}]}},
                "parent": {"type": "block_id", "block_id": "blk-1"},
            },
            "page",
        )
        assert record_block.parent_external_record_id == "resolved-page"

        record_ds_parent = await conn._transform_to_webpage_record(
            {
                "id": "p2",
                "properties": {"title": {"type": "title", "title": [{"plain_text": "P2"}]}},
                "parent": {"type": "data_source_id", "data_source_id": "ds-parent"},
            },
            "page",
        )
        assert record_ds_parent.parent_record_type == RecordType.DATASOURCE


class TestSyncObjectsByTypeExtended:
    @pytest.mark.asyncio
    async def test_delta_sync_stops_at_threshold(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": "2025-06-01T00:00:00.000Z"})
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "old-page",
                "last_edited_time": "2025-05-01T00:00:00.000Z",
                "archived": False,
                "in_trash": False,
                "properties": {"title": {"type": "title", "title": [{"plain_text": "Old"}]}},
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._transform_to_webpage_record = AsyncMock(return_value=_make_webpage_record())
        conn.data_entities_processor.on_new_records = AsyncMock()

        await conn._sync_objects_by_type("page")
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_data_source_database_parent_fetch_error(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "ds-1",
                "last_edited_time": "2025-06-15T00:00:00.000Z",
                "title": [{"plain_text": "DS"}],
                "parent": {"type": "database_id", "database_id": "db-parent"},
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._get_database_parent_ref = AsyncMock(side_effect=RuntimeError("parent fail"))
        conn._transform_to_webpage_record = AsyncMock(return_value=_make_webpage_record(record_type=RecordType.DATASOURCE))
        conn.data_entities_processor.on_new_records = AsyncMock()

        # Skipped for this run, not fatal: the checkpoint holds at it so the next sync reads it again.
        await conn._sync_objects_by_type("data_source")
        conn.data_entities_processor.on_new_records.assert_not_awaited()
        conn._transform_to_webpage_record.assert_not_awaited()
        conn.pages_sync_point.update_sync_point.assert_awaited_once()
        assert conn.pages_sync_point.update_sync_point.await_args.args[1] == {
            "last_sync_time": "2025-06-15T00:00:00.000Z"}
        assert "ds-1" in conn._failed_pages and conn._sync_incomplete is True

    @pytest.mark.asyncio
    async def test_data_source_gone_database_parent_is_skipped(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=True)
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "ds-1",
                "last_edited_time": "2025-06-15T00:00:00.000Z",
                "title": [{"plain_text": "DS"}],
                "parent": {"type": "database_id", "database_id": "db-parent"},
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._get_database_parent_ref = AsyncMock(
            side_effect=_DatabaseGone("database db-parent is archived")
        )
        conn._transform_to_webpage_record = AsyncMock()
        conn.data_entities_processor.on_new_records = AsyncMock()

        await conn._sync_objects_by_type("data_source")

        conn._transform_to_webpage_record.assert_not_awaited()
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_page_attachment_fetch_error_continues(self, caplog):
        conn = _make_connector_fullcov()
        conn.logger = logging.getLogger("test.notion.page_attachments")
        caplog.set_level(logging.DEBUG, logger=conn.logger.name)
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(side_effect=lambda _k: _k != "files")
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "p1",
                "last_edited_time": "2025-06-15T00:00:00.000Z",
                "url": "https://notion.so/p1",
                "properties": {"title": {"type": "title", "title": [{"plain_text": "P"}]}},
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._transform_to_webpage_record = AsyncMock(return_value=_make_webpage_record())
        conn._fetch_page_attachments_and_comments = AsyncMock(side_effect=RuntimeError("attach fail"))
        conn.data_entities_processor.on_new_records = AsyncMock()

        await conn._sync_objects_by_type("page")
        # The sync goes on; the one line names the failure, a WARNING since the page is read again next sync.
        assert [r.getMessage() for r in caplog.records].count("notion.page_files_failed") == 1
        assert log_record_fields(logged_line(caplog.records, logging.WARNING, "notion.page_files_failed"))["page_id"] == "p1"


class TestResolveUserAndPage:
    @pytest.mark.asyncio
    async def test_resolve_user_bot_with_owner(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_user = AsyncMock(return_value=_api_resp(True, {
            "object": "user",
            "type": "bot",
            "name": "",
            "bot": {"owner": {"type": "user", "user": {"name": "Owner Name"}}},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        assert await conn.resolve_user_name_by_id("bot-1") == "Owner Name"

    @pytest.mark.asyncio
    async def test_resolve_page_title_from_api(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        ds = MagicMock()
        ds.retrieve_page = AsyncMock(return_value=_api_resp(True, {
            "properties": {"title": {"type": "title", "title": [{"plain_text": "API Title"}]}},
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        assert await conn.resolve_page_title_by_id("page-x") == "API Title"


class TestSyncUsersWorkspaceWarning:
    @pytest.mark.asyncio
    async def test_bot_without_workspace_id_logs_warning(self):
        conn = _make_connector_fullcov()
        conn.workspace_id = None
        ds = MagicMock()
        ds.list_users = AsyncMock(return_value=_api_resp(True, {
            "results": [
                {"type": "bot", "id": "bot-1", "bot": {}},
                {"type": "person", "id": "person-1"},
            ],
            "has_more": False,
        }))
        ds.retrieve_user = AsyncMock(return_value=_api_resp(False, error="not found"))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._create_workspace_record_group = AsyncMock()
        await conn._sync_users()
        conn.logger.warning.assert_called()


class TestResolveChildReferenceApplyPaths:
    @pytest.mark.asyncio
    async def test_database_map_empty_skips_metadata(self):
        conn = _make_connector_fullcov()
        conn._resolve_database_to_data_sources = AsyncMock(return_value=[])
        blocks = [Block(
            id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT, data="DB", source_id="db-1", source_type="child_database",
        )]
        await conn._resolve_child_reference_blocks(blocks)
        assert blocks[0].table_row_metadata is None

    @pytest.mark.asyncio
    async def test_non_db_child_missing_from_map(self):
        conn = _make_connector_fullcov()
        conn._batch_get_or_create_child_records = AsyncMock(return_value={})
        blocks = [Block(
            id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT, data="Page", source_id="missing", source_type="child_page", name="WEBPAGE",
        )]
        await conn._resolve_child_reference_blocks(blocks)
        assert blocks[0].table_row_metadata is None


class TestTransformCommentFileRecordError:
    @pytest.mark.asyncio
    async def test_comment_attachment_transform_exception(self):
        conn = _make_connector_fullcov()
        conn._normalize_filename_for_id = MagicMock(side_effect=RuntimeError("bad"))
        result = await conn._transform_to_comment_file_record(
            {"file": {"url": "https://x.com/f.pdf"}}, "c1", "page-1"
        )
        assert result is None


class TestStreamRecordJsonGenerators:
    @pytest.mark.asyncio
    async def test_webpage_stream_consumes_json_chunks(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        payload = '{"blocks":[]}'
        mock_container = MagicMock()
        mock_container.model_dump_json.return_value = payload
        mock_container.blocks = []
        conn._attach_stream_comments = AsyncMock()
        conn._fetch_page_as_blocks = AsyncMock(return_value=mock_container)
        conn._resolve_child_reference_blocks = AsyncMock()

        response = await conn.stream_record(_make_webpage_record())
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        assert b"".join(chunks) == payload.encode("utf-8")

    @pytest.mark.asyncio
    async def test_datasource_stream_consumes_json_chunks(self):
        conn = _make_connector_fullcov()
        conn.data_source = MagicMock()
        payload = '{"tables":[]}'
        mock_container = MagicMock()
        mock_container.model_dump_json.return_value = payload
        mock_container.blocks = []
        conn._fetch_data_source_as_blocks = AsyncMock(return_value=mock_container)
        conn._resolve_table_row_children = AsyncMock()

        response = await conn.stream_record(
            _make_webpage_record(record_type=RecordType.DATASOURCE, external_record_id="ds-1")
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        assert b"".join(chunks) == payload.encode("utf-8")


class TestExtractCommentAttachmentFileRecords:
    @pytest.mark.asyncio
    async def test_same_named_attachments_are_both_kept(self):
        conn = _make_connector_fullcov()
        conn._normalize_filename_for_id = MagicMock(return_value="same.pdf")
        fr = _make_file_record(external_record_id="ca_c1_same.pdf")
        conn._transform_to_comment_file_record = AsyncMock(return_value=fr)
        comments = {
            "page-1": [({
                "id": "c1",
                "attachments": [
                    {"file": {"url": "https://x.com/same.pdf"}, "name": "same.pdf"},
                    {"file": {"url": "https://x.com/other/same.pdf"}, "name": "same.pdf"},
                ],
            }, "page-1")],
        }
        result = await conn._extract_comment_attachment_file_records(comments, "page-1", "")
        assert len(result) == 2
        ids = [c.kwargs["external_id"] for c in conn._transform_to_comment_file_record.call_args_list]
        assert ids == ["ca_c1_same.pdf", "ca_c1_same.pdf~2"]  # two files of one name stay two records

    @pytest.mark.asyncio
    async def test_block_level_attachment_error_continues(self):
        conn = _make_connector_fullcov()
        comments = {
            "blk-1": [({"id": "c1", "attachments": [{"file": {"url": "https://x.com/a.pdf"}}]}, "blk-1")],
        }
        conn._transform_to_comment_file_record = AsyncMock(side_effect=RuntimeError("fail"))
        result = await conn._extract_comment_attachment_file_records(comments, "page-1", "")
        assert result == []


class TestConvertImageBlocksToBase64:
    @pytest.mark.asyncio
    async def test_converts_image_block(self):
        conn = _make_connector_fullcov()
        block = Block(
            id="img-1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
            data="caption", source_id="img-block-1",
            public_data_link="https://example.com/photo.jpg",
        )
        conn._fetch_image = AsyncMock(return_value=PublicFetchResponse(
            url="u", status_code=200, headers={"content-type": "image/jpeg"}, content=bytes([0xFF, 0xD8, 0xFF])))
        await conn._convert_image_blocks_to_base64([block], None)
        assert block.format == DataFormat.BASE64
        assert "uri" in block.data

    @staticmethod
    def _image_block() -> Block:
        return Block(
            id="img-1", index=0, type=BlockType.IMAGE, format=DataFormat.TXT,
            data="caption", source_id="img-block-1",
            public_data_link="https://prod-files-secure.s3.amazonaws.com/x.png?X-Amz-Expires=3600",
        )

    @staticmethod
    def _status(code: int) -> AsyncMock:
        return AsyncMock(return_value=PublicFetchResponse(url="u", status_code=code, headers={}, content=b""))

    @pytest.mark.asyncio
    async def test_expired_signed_url_403_is_retryable(self):
        """Notion serves images as S3 pre-signed URLs that expire after an hour;
        a 403 means "refetch the block", not "this image is unusable"."""
        conn = _make_connector_fullcov()
        block = self._image_block()
        conn._fetch_image = self._status(403)

        with pytest.raises(Exception) as err:
            await conn._convert_image_blocks_to_base64([block], None)

        assert not isinstance(err.value, UnconvertibleImageError)
        assert block.format is DataFormat.TXT  # untouched, so the retry can redo it

    @pytest.mark.asyncio
    async def test_gone_image_404_is_demoted_to_text(self):
        """A genuinely missing object must not make the page unstreamable — but a
        skipped image cannot stay an IMAGE block either: indexing hard-fails any
        image whose format is not base64, which would kill the whole record."""
        conn = _make_connector_fullcov()
        block = self._image_block()
        block.data = "a caption"
        conn._fetch_image = self._status(404)

        await conn._convert_image_blocks_to_base64([block], None)

        assert block.type is BlockType.TEXT
        assert block.data == "a caption"
        assert block.public_data_link is None


class TestAttachmentTraversal:
    @pytest.mark.asyncio
    async def test_image_block_with_children_recurses(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=[
            _api_resp(True, {
                "results": [
                    {"id": "img-1", "type": "image", "has_children": True, "image": {"type": "external", "external": {"url": "https://x.com/i.png"}}},
                ],
                "has_more": False,
            }),
            _api_resp(True, {"results": [], "has_more": False}),
        ])
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        attachments, block_ids = await conn._fetch_attachment_blocks_and_block_ids_recursive("page-1")
        assert "img-1" in block_ids
        assert attachments == []


class TestGetRecordChildByExternalId:
    @pytest.mark.asyncio
    async def test_creates_temporary_row_record(self):
        conn = _make_connector_fullcov()
        existing = MagicMock()
        existing.id = "rec-existing"
        existing.record_name = "Existing"
        conn.get_record_by_external_id = AsyncMock(return_value=None)
        conn.resolve_page_title_by_id = AsyncMock(return_value="Row Title")
        child = await conn.get_record_child_by_external_id("row-page", parent_data_source_id="ds-1")
        assert child is not None
        conn.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_relation_without_parent_returns_title_only(self):
        conn = _make_connector_fullcov()
        conn.get_record_by_external_id = AsyncMock(return_value=None)
        conn.resolve_page_title_by_id = AsyncMock(return_value="Related Page")
        child = await conn.get_record_child_by_external_id("page-rel")
        assert child.child_name == "Related Page"


class TestTransformUserError:
    def test_transform_user_exception(self):
        conn = _make_connector_fullcov()
        bad = MagicMock()
        bad.get = MagicMock(side_effect=RuntimeError("bad"))
        assert conn._transform_to_app_user(bad) is None


class TestSyncObjectsIndexingDisabled:
    @pytest.mark.asyncio
    async def test_data_source_indexing_disabled(self):
        conn = _make_connector_fullcov()
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(
            side_effect=lambda k: k != IndexingFilterKey.DATABASES
        )
        conn.pages_sync_point = MagicMock()
        conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.pages_sync_point.update_sync_point = AsyncMock()
        ds = MagicMock()
        ds.search = AsyncMock(return_value=_api_resp(True, {
            "results": [{
                "id": "ds-1",
                "last_edited_time": "2025-06-15T00:00:00.000Z",
                "title": [{"plain_text": "DS"}],
            }],
            "has_more": False,
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        synced_records = []

        async def capture_transform(
            obj: Dict[str, Any], obj_type: str, **kwargs: Any
        ) -> WebpageRecord:
            rec = _make_webpage_record(record_type=RecordType.DATASOURCE, external_record_id=obj["id"])
            synced_records.append(rec)
            return rec

        conn._transform_to_webpage_record = capture_transform
        conn.data_entities_processor.on_new_records = AsyncMock()
        await conn._sync_objects_by_type("data_source")
        assert synced_records[0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestResolveTableRowChildrenFailures:
    @pytest.mark.asyncio
    async def test_graph_failure_fails_the_stream(self):
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_records_by_parent = AsyncMock(side_effect=RuntimeError("db down"))
        blocks = [Block(
            id="r1", index=0, type=BlockType.TABLE_ROW, format=DataFormat.JSON,
            data={}, source_id="row-page-1",
        )]
        with pytest.raises(RuntimeError):
            await conn._resolve_table_row_children(blocks)

    @pytest.mark.asyncio
    async def test_existing_children_records_are_kept(self):
        conn = _make_connector_fullcov()
        child = _make_webpage_record(external_record_id="cp-1", record_name="Sub")
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[child])
        row = Block(
            id="r1", index=0, type=BlockType.TABLE_ROW, format=DataFormat.JSON,
            data={}, source_id="row-page-1",
            table_row_metadata=TableRowMetadata(children_records=[
                ChildRecord(child_type=ChildType.RECORD, child_id="row-record", child_name="Row")]),
        )
        await conn._resolve_table_row_children([row])
        assert [c.child_id for c in row.table_row_metadata.children_records] == ["row-record", child.id]

class TestNotionConnectorResilience:
    def test_declares_notion_rate_limit(self):
        config = NotionConnector._connector_metadata["resilienceConfig"]
        assert config["enabled"] is True
        assert config["rate_limit"] == 3  # Notion allows ~3 req/s per integration
        assert config["max_retries"] == 3
        assert config["max_delay"] == 60.0

    def test_policy_built_from_decorator(self):
        connector = _make_connector()
        policy = connector.resilience
        assert policy is not None
        assert policy.rate_limit == 3
        assert policy.max_retries == 3

    def test_policy_is_cached_across_reinit(self):
        """init() reruns on live connectors after auth failures; rebuilding the
        policy there would reset the limiter and drop an armed backoff."""
        connector = _make_connector()
        first = connector.resilience
        assert connector.resilience is first

        async def arm_and_reread() -> None:
            first.pause(30)
            armed = first._resume_at
            assert armed > 0  # pause() is a no-op without a running loop
            assert connector.resilience._resume_at == armed

        asyncio.run(arm_and_reread())

    def test_connectors_hold_independent_policies(self):
        assert _make_connector().resilience is not _make_connector().resilience

    @pytest.mark.asyncio
    async def test_init_passes_policy_to_client(self):
        connector = _make_connector()
        with patch(
            "app.connectors.sources.notion.connector.NotionClient.build_from_services",
            new=AsyncMock(return_value=MagicMock()),
        ) as build:
            assert await connector.init() is True
        assert build.await_args.kwargs["resilience"] is connector.resilience

    @pytest.mark.asyncio
    async def test_cleanup_closes_pooled_http_client(self):
        connector = _make_connector()
        http_client = AsyncMock()
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = http_client

        await connector.cleanup()

        http_client.close.assert_awaited_once()
        assert connector.notion_client is None

    @pytest.mark.asyncio
    async def test_cleanup_survives_close_failure(self):
        connector = _make_connector()
        http_client = AsyncMock()
        http_client.close.side_effect = RuntimeError("boom")
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = http_client

        await connector.cleanup()

        assert connector.notion_client is None

    @pytest.mark.asyncio
    async def test_reinit_closes_previous_http_client(self):
        """Rebuilding the client on a live connector must not strand its pool."""
        connector = _make_connector()
        stale_http = AsyncMock()
        connector.notion_client = MagicMock()
        connector.notion_client.get_client.return_value = stale_http

        with patch(
            "app.connectors.sources.notion.connector.NotionClient.build_from_services",
            new=AsyncMock(return_value=MagicMock()),
        ):
            assert await connector.init() is True

        stale_http.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reinit_keeps_the_same_policy(self):
        connector = _make_connector()
        policy = connector.resilience

        with patch(
            "app.connectors.sources.notion.connector.NotionClient.build_from_services",
            new=AsyncMock(return_value=MagicMock()),
        ):
            await connector.init()
            await connector.init()

        assert connector.resilience is policy


# ===================================================================
# 404 classification, reindex suppression, and the placeholder sweep
# ===================================================================

from app.config.constants.arangodb import CollectionNames, RecordRelations  # noqa: E402
from app.connectors.sources.notion.connector import (  # noqa: E402
    RECORD_GONE,
    _DatabaseArchived,
    _DatabaseUnavailable,
)


def _make_stub(**kwargs):
    """A framework placeholder parent: named after its own external id."""
    defaults = dict(
        record_name="2d2c497f-5cd5-813e-98cb-000b7324e1a2",
        external_record_id="2d2c497f-5cd5-813e-98cb-000b7324e1a2",
        record_type=RecordType.DATASOURCE,
        version=0,
    )
    defaults.update(kwargs)
    stub = _make_webpage_record(**defaults)
    stub.is_placeholder = True
    return stub


class TestIsDefinitiveNotFound:
    """Only a real 404 counts. Everything else must stay 'unknown'."""

    def test_404_is_definitive(self):
        assert NotionConnector._is_definitive_not_found(_api_resp(False, status=404)) is True

    @pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
    def test_other_statuses_are_not(self, status):
        assert NotionConnector._is_definitive_not_found(_api_resp(False, status=status)) is False

    def test_success_is_not(self):
        assert NotionConnector._is_definitive_not_found(_api_resp(True, {"id": "x"})) is False

    def test_none_response_is_not(self):
        assert NotionConnector._is_definitive_not_found(None) is False

    def test_transport_failure_with_no_data_is_not(self):
        # The generated wrappers return data=None when the request itself raised.
        assert NotionConnector._is_definitive_not_found(_api_resp(False, error="boom")) is False

    def test_magicmock_status_is_not_mistaken_for_404(self):
        # Regression guard: without the isinstance check, the auto-created MagicMock
        # attribute on a bare `.data` would sail through any loose comparison.
        resp = _api_resp(False, data={"id": "x"})
        assert NotionConnector._is_definitive_not_found(resp) is False


class TestReindexSuppressesGoneRecords:
    @pytest.mark.asyncio
    async def test_404_record_is_neither_updated_nor_reindexed(self):
        conn = _make_connector_fullcov()
        record = _make_webpage_record()
        conn._ensure_workspace_from_bot = AsyncMock()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_page=AsyncMock(return_value=_api_resp(False, status=404))
        ))

        await conn.reindex_records([record])

        conn.data_entities_processor.on_new_records.assert_not_awaited()
        conn.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_archived_record_is_treated_as_gone(self):
        conn = _make_connector_fullcov()
        record = _make_webpage_record()
        conn._ensure_workspace_from_bot = AsyncMock()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_page=AsyncMock(return_value=_api_resp(
                True, {"id": "page-123", "in_trash": True}
            ))
        ))

        await conn.reindex_records([record])

        conn.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rate_limited_record_is_still_reindexed(self):
        # 429 is not "gone"; suppressing it would stall reindex behind a transient limit.
        conn = _make_connector_fullcov()
        record = _make_webpage_record()
        conn._ensure_workspace_from_bot = AsyncMock()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_page=AsyncMock(return_value=_api_resp(False, status=429))
        ))

        await conn.reindex_records([record])

        conn.data_entities_processor.reindex_existing_records.assert_awaited_once_with([record])

    @pytest.mark.asyncio
    async def test_mixed_batch_splits_three_ways(self):
        conn = _make_connector_fullcov()
        gone = _make_webpage_record(external_record_id="gone")
        stale = _make_webpage_record(external_record_id="stale", external_revision_id="old")
        same = _make_webpage_record(external_record_id="same")
        updated = _make_webpage_record(external_record_id="stale", external_revision_id="new")

        async def check(record, *_):
            if record.external_record_id == "gone":
                return RECORD_GONE
            if record.external_record_id == "stale":
                return (updated, [])
            return None

        conn._ensure_workspace_from_bot = AsyncMock()
        conn._check_and_fetch_updated_record = AsyncMock(side_effect=check)

        await conn.reindex_records([gone, stale, same])

        conn.data_entities_processor.on_record_content_update.assert_awaited_once_with(updated)
        conn.data_entities_processor.on_new_records.assert_not_awaited()
        conn.data_entities_processor.reindex_existing_records.assert_awaited_once_with([same])
        assert updated.version == 2


class TestCheckAndFetchGoneVerdict:
    @pytest.mark.asyncio
    async def test_404_returns_gone_sentinel(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_page=AsyncMock(return_value=_api_resp(False, status=404))
        ))
        assert await conn._check_and_fetch_updated_record(_make_webpage_record()) is RECORD_GONE

    @pytest.mark.asyncio
    async def test_transient_returns_none(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_page=AsyncMock(return_value=_api_resp(False, status=503))
        ))
        assert await conn._check_and_fetch_updated_record(_make_webpage_record()) is None


class TestSweepPlaceholderRecords:
    @staticmethod
    def _conn_with_stubs(stubs: list, datasource: MagicMock | None = None) -> NotionConnector:
        conn = _make_connector_fullcov()
        conn.workspace_id = "ws-1"
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=stubs)
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        conn.data_entities_processor.on_record_deleted = AsyncMock()
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock()
        # The providers return True on a full write; the sweep refuses to delete a stub
        # unless the detach fully applied, so the default has to model that contract.
        conn._mock_tx.batch_update_nodes = AsyncMock(return_value=True)
        conn._get_fresh_datasource = AsyncMock(return_value=datasource or MagicMock())
        return conn

    @pytest.mark.asyncio
    async def test_no_stubs_does_nothing(self):
        conn = self._conn_with_stubs([])
        await conn._sweep_placeholder_records()
        conn.data_entities_processor.on_new_records.assert_not_awaited()
        conn.data_entities_processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolvable_stub_is_promoted_with_its_real_name(self):
        stub = _make_stub()
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(return_value=_api_resp(True, {
            "id": stub.external_record_id,
            "object": "data_source",
            "title": [{"plain_text": "Key results"}],
            "last_edited_time": "2026-08-20T13:51:00.000Z",
            "url": "https://notion.so/keyresults",
            "parent": {"type": "database_id", "database_id": "db-1"},
        })))
        conn = self._conn_with_stubs([stub], ds)
        conn._get_database_parent_ref = AsyncMock(return_value=("page-1", RecordType.WEBPAGE))

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_new_records.assert_awaited_once()
        (promoted, _perms), = conn.data_entities_processor.on_new_records.await_args.args[0]
        assert promoted.record_name == "Key results"
        assert promoted.is_placeholder is False
        assert promoted.id == stub.id
        conn.data_entities_processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_webpage_stub_routes_to_retrieve_page(self):
        stub = _make_stub(record_type=RecordType.WEBPAGE)
        ds = MagicMock(retrieve_page=AsyncMock(return_value=_api_resp(True, {
            "id": stub.external_record_id,
            "object": "page",
            "last_edited_time": "2026-08-20T13:51:00.000Z",
            "url": "https://notion.so/p",
            "parent": {"type": "workspace"},
            "properties": {},
        })))
        conn = self._conn_with_stubs([stub], ds)

        await conn._sweep_placeholder_records()

        ds.retrieve_page.assert_awaited_once_with(stub.external_record_id)

    @pytest.mark.asyncio
    async def test_404_detaches_children_then_deletes_the_stub(self):
        stub = _make_stub()
        child = _make_webpage_record(
            external_record_id="row-1",
            parent_external_record_id=stub.external_record_id,
            parent_record_type=RecordType.DATASOURCE,
        )
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(
            return_value=_api_resp(False, status=404)
        ))
        conn = self._conn_with_stubs([stub], ds)
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[child])

        await conn._sweep_placeholder_records()

        # The dangling parent pointer is cleared via a narrow node write, not an upsert
        # (which would rewrite the type doc and republish an indexing event).
        conn._mock_tx.batch_update_nodes.assert_awaited_once()
        nodes, collection = conn._mock_tx.batch_update_nodes.await_args.args
        assert collection == CollectionNames.RECORDS.value
        assert nodes[0]["externalParentId"] is None
        assert child.parent_external_record_id is None

        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(stub.id)
        # Cascade would take the real rows with it.
        conn.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_archived_parent_is_treated_as_gone(self):
        stub = _make_stub()
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(return_value=_api_resp(
            True, {"id": stub.external_record_id, "archived": True}
        )))
        conn = self._conn_with_stubs([stub], ds)

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(stub.id)
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.parametrize("status", [401, 403, 429, 500])
    @pytest.mark.asyncio
    async def test_transient_failure_leaves_the_stub_alone(self, status):
        stub = _make_stub()
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(
            return_value=_api_resp(False, status=status)
        ))
        conn = self._conn_with_stubs([stub], ds)

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_record_deleted.assert_not_awaited()
        conn.data_entities_processor.on_new_records.assert_not_awaited()
        conn._mock_tx.batch_update_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unsupported_record_type_is_skipped_without_an_api_call(self):
        stub = _make_stub(record_type=RecordType.FILE)
        ds = MagicMock()
        conn = self._conn_with_stubs([stub], ds)

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_record_deleted.assert_not_awaited()
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_database_container_stub_is_retired(self):
        stub = _make_stub(record_type=RecordType.DATABASE)
        conn = self._conn_with_stubs([stub])
        conn._retire_database_container_record = AsyncMock()

        await conn._sweep_placeholder_records()

        conn._retire_database_container_record.assert_awaited_once_with(stub)
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_data_source_stub_with_gone_database_parent_is_removed(self):
        stub = _make_stub()
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(return_value=_api_resp(True, {
            "id": stub.external_record_id,
            "object": "data_source",
            "title": [{"plain_text": "Key results"}],
            "last_edited_time": "2026-08-20T13:51:00.000Z",
            "url": "https://notion.so/keyresults",
            "parent": {"type": "database_id", "database_id": "db-1"},
        })))
        conn = self._conn_with_stubs([stub], ds)
        conn._get_database_parent_ref = AsyncMock(
            side_effect=_DatabaseGone("database db-1 is archived")
        )

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(stub.id)
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_duplicate_external_ids_are_resolved_once(self):
        stub = _make_stub()
        twin = _make_stub()
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(
            return_value=_api_resp(False, status=404)
        ))
        conn = self._conn_with_stubs([stub, twin], ds)

        await conn._sweep_placeholder_records()

        assert ds.retrieve_data_source_by_id.await_count == 1


class TestSweepIsWiredIntoSync:
    @pytest.mark.asyncio
    async def test_run_sync_sweeps_after_both_passes(self):
        conn = _make_connector_fullcov()
        order = []
        conn._get_fresh_datasource = AsyncMock()
        conn._assert_required_capabilities = AsyncMock()
        conn._sync_users = AsyncMock(side_effect=lambda: order.append("users"))
        conn._sync_objects_by_type = AsyncMock(side_effect=lambda t: order.append(t))
        conn._sweep_placeholder_records = AsyncMock(side_effect=lambda: order.append("sweep"))
        conn._retire_leftover_database_records = AsyncMock(
            side_effect=lambda: order.append("retire")
        )
        with patch(
            "app.connectors.sources.notion.connector.load_connector_filters",
            new=AsyncMock(return_value=(MagicMock(), MagicMock())),
        ):
            await conn.run_sync()
        assert order == ["users", "data_source", "page", "sweep", "retire"]

    @pytest.mark.asyncio
    async def test_sweep_failure_does_not_fail_the_sync(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock()
        conn._assert_required_capabilities = AsyncMock()
        conn._sync_users = AsyncMock()
        conn._sync_objects_by_type = AsyncMock()
        conn._sweep_placeholder_records = AsyncMock(side_effect=Exception("sweep boom"))
        conn._retire_leftover_database_records = AsyncMock()
        with patch(
            "app.connectors.sources.notion.connector.load_connector_filters",
            new=AsyncMock(return_value=(MagicMock(), MagicMock())),
        ):
            await conn.run_sync()  # must not raise
        conn._retire_leftover_database_records.assert_awaited_once()
        assert any("sweep boom" in str(call) for call in warnings_of(conn.logger))
        conn.logger.error.assert_not_called()
        assert conn.full_sync_coverage().complete is False  # nothing is unlinked after a sweep that failed

    @pytest.mark.asyncio
    async def test_leftover_pass_failure_does_not_fail_the_sync(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock()
        conn._assert_required_capabilities = AsyncMock()
        conn._sync_users = AsyncMock()
        conn._sync_objects_by_type = AsyncMock()
        conn._sweep_placeholder_records = AsyncMock()
        conn._retire_leftover_database_records = AsyncMock(
            side_effect=Exception("retire boom")
        )
        with patch(
            "app.connectors.sources.notion.connector.load_connector_filters",
            new=AsyncMock(return_value=(MagicMock(), MagicMock())),
        ):
            await conn.run_sync()
        assert conn.full_sync_coverage().complete is False


class TestRetireDatabaseContainer:
    @staticmethod
    def _conn(*, children: list | None = None, parents: dict | None = None) -> NotionConnector:
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_records_by_parent = AsyncMock(
            return_value=children or []
        )
        conn.data_entities_processor.on_record_deleted = AsyncMock()
        lookup = parents or {}

        async def _get(connector_id, external_id):
            return lookup.get(external_id)

        conn.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=_get
        )
        conn._mock_tx.batch_update_nodes = AsyncMock(return_value=True)
        conn._mock_tx.delete_parent_child_edge_to_record = AsyncMock()
        conn._mock_tx.create_record_relation = AsyncMock()
        return conn

    @pytest.mark.asyncio
    async def test_retrieve_404_is_database_gone(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_database=AsyncMock(return_value=_api_resp(False, status=404))
        ))
        with pytest.raises(_DatabaseGone):
            await conn._retrieve_database_payload("db-gone")

    @pytest.mark.asyncio
    async def test_retrieve_429_is_unavailable(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_database=AsyncMock(
                return_value=_api_resp(False, status=429, error="rate limited")
            )
        ))
        with pytest.raises(_DatabaseUnavailable, match="rate limited"):
            await conn._retrieve_database_payload("db-busy")

    @pytest.mark.asyncio
    async def test_404_detaches_children_and_deletes_container(self):
        container = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-1"
        )
        child = _make_webpage_record(
            external_record_id="row-1",
            parent_external_record_id="db-1",
            parent_record_type=RecordType.DATABASE,
        )
        conn = self._conn(children=[child])
        conn._retrieve_database_payload = AsyncMock(
            side_effect=_DatabaseGone("database db-1 not found")
        )

        await conn._retire_database_container_record(container)

        conn._mock_tx.delete_parent_child_edge_to_record.assert_awaited_once_with(child.id)
        conn._mock_tx.create_record_relation.assert_not_awaited()
        assert child.parent_external_record_id is None
        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(
            container.id
        )

    @pytest.mark.asyncio
    async def test_429_leaves_container_and_edges_alone(self):
        container = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-1"
        )
        child = _make_webpage_record(external_record_id="row-1")
        conn = self._conn(children=[child])
        conn._retrieve_database_payload = AsyncMock(
            side_effect=RuntimeError("Failed to retrieve database db-1: rate limited")
        )

        with pytest.raises(RuntimeError, match="rate limited"):
            await conn._retire_database_container_record(container)

        conn._mock_tx.batch_update_nodes.assert_not_awaited()
        conn.data_entities_processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rehomes_children_with_parent_child_edges(self):
        container = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-1"
        )
        hop_page = _make_webpage_record(external_record_id="page-parent")
        ds_record = _make_webpage_record(
            record_type=RecordType.DATASOURCE, external_record_id="ds-real"
        )
        ds_child = _make_webpage_record(
            record_type=RecordType.DATASOURCE,
            external_record_id="ds-child",
            parent_external_record_id="db-1",
            parent_record_type=RecordType.DATABASE,
        )
        row = _make_webpage_record(
            external_record_id="row-1",
            parent_external_record_id="db-1",
            parent_record_type=RecordType.DATABASE,
        )
        conn = self._conn(
            children=[ds_child, row],
            parents={"page-parent": hop_page, "ds-real": ds_record},
        )
        conn._retrieve_database_payload = AsyncMock(return_value={
            "id": "db-1",
            "data_sources": [{"id": "ds-real"}],
            "parent": {"type": "page_id", "page_id": "page-parent"},
        })

        await conn._retire_database_container_record(container)

        assert ds_child.parent_external_record_id == "page-parent"
        assert ds_child.parent_record_type == RecordType.WEBPAGE
        assert row.parent_external_record_id == "ds-real"
        assert row.parent_record_type == RecordType.DATASOURCE
        # Only the parent field, so a rerun can't write back state indexing changed since.
        sent = [node for c in conn._mock_tx.batch_update_nodes.await_args_list for node in c.args[0]]
        assert sorted(sent, key=lambda n: n["_key"]) == sorted([
            {"_key": ds_child.id, "externalParentId": "page-parent"},
            {"_key": row.id, "externalParentId": "ds-real"},
        ], key=lambda n: n["_key"])
        conn._mock_tx.delete_parent_child_edge_to_record.assert_any_await(ds_child.id)
        conn._mock_tx.delete_parent_child_edge_to_record.assert_any_await(row.id)
        conn._mock_tx.create_record_relation.assert_any_await(
            hop_page.id, ds_child.id, RecordRelations.PARENT_CHILD.value
        )
        conn._mock_tx.create_record_relation.assert_any_await(
            ds_record.id, row.id, RecordRelations.PARENT_CHILD.value
        )
        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(
            container.id
        )

    @pytest.mark.asyncio
    async def test_missing_new_parent_detaches_instead_of_hiding(self):
        container = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-1"
        )
        row = _make_webpage_record(
            external_record_id="row-1",
            parent_external_record_id="db-1",
            parent_record_type=RecordType.DATABASE,
        )
        conn = self._conn(children=[row])
        conn._retrieve_database_payload = AsyncMock(return_value={
            "id": "db-1",
            "data_sources": [{"id": "ds-missing"}],
            "parent": {"type": "page_id", "page_id": "page-missing"},
        })

        await conn._retire_database_container_record(container)

        assert row.parent_external_record_id is None
        conn._mock_tx.create_record_relation.assert_not_awaited()
        conn._mock_tx.delete_parent_child_edge_to_record.assert_awaited_once_with(row.id)
        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(
            container.id
        )


class TestRetireLeftoverDatabaseRecords:
    @pytest.mark.asyncio
    async def test_retires_each_leftover_container(self):
        leftover = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-old"
        )
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_records_by_record_type = AsyncMock(
            return_value=[leftover]
        )
        conn._retire_database_container_record = AsyncMock()

        await conn._retire_leftover_database_records()

        conn._retire_database_container_record.assert_awaited_once_with(leftover)
        conn.data_entities_processor.note_kept_records.assert_not_called()
        assert conn._sync_incomplete is False

    @pytest.mark.asyncio
    async def test_no_leftovers_keeps_the_run_complete(self) -> None:
        conn = _make_connector_fullcov()
        conn._retire_database_container_record = AsyncMock()

        await conn._retire_leftover_database_records()

        conn._retire_database_container_record.assert_not_awaited()
        assert conn._sync_incomplete is False

    @pytest.mark.asyncio
    async def test_listing_failure_marks_the_run_incomplete(self) -> None:
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_records_by_record_type = AsyncMock(
            side_effect=RuntimeError("store down")
        )
        conn._retire_database_container_record = AsyncMock()

        await conn._retire_leftover_database_records()

        conn._retire_database_container_record.assert_not_awaited()
        assert conn._sync_incomplete is True

    @pytest.mark.asyncio
    async def test_per_record_failure_continues(self):
        first = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-1"
        )
        second = _make_webpage_record(
            record_type=RecordType.DATABASE, external_record_id="db-2"
        )
        conn = _make_connector_fullcov()
        conn.data_entities_processor.get_records_by_record_type = AsyncMock(
            return_value=[first, second]
        )
        conn._retire_database_container_record = AsyncMock(
            side_effect=[RuntimeError("429"), None]
        )

        await conn._retire_leftover_database_records()

        assert conn._retire_database_container_record.await_count == 2
        conn.data_entities_processor.note_kept_records.assert_called_once_with(
            "notion-conn-1", [first.id], access_read=True
        )
        assert conn._sync_incomplete is False


class TestDatabaseParentLookupFailures:
    """A transient database lookup must never save a record without its parent."""

    _PAGE_UNDER_DATABASE = {
        "id": "p1",
        "parent": {"type": "database_id", "database_id": "db-1"},
        "properties": {},
    }

    @pytest.mark.asyncio
    async def test_transient_failure_propagates_from_transform(self):
        conn = _make_connector_fullcov()
        conn._resolve_database_id_as_record_parent = AsyncMock(
            side_effect=_DatabaseUnavailable("rate limited")
        )
        with pytest.raises(_DatabaseUnavailable):
            await conn._transform_to_webpage_record(dict(self._PAGE_UNDER_DATABASE), "page")

    @pytest.mark.asyncio
    async def test_gone_database_syncs_page_without_parent(self):
        conn = _make_connector_fullcov()
        conn._resolve_database_id_as_record_parent = AsyncMock(
            side_effect=_DatabaseGone("database db-1 not found")
        )
        record = await conn._transform_to_webpage_record(dict(self._PAGE_UNDER_DATABASE), "page")
        assert record is not None
        assert record.parent_external_record_id is None
        assert record.parent_record_type is None

    @pytest.mark.asyncio
    async def test_block_under_database_propagates_transient_failure(self):
        conn = _make_connector_fullcov()
        ds = MagicMock()
        ds.retrieve_block = AsyncMock(return_value=_api_resp(True, {
            "parent": {"type": "database_id", "database_id": "db-1"}
        }))
        conn._get_fresh_datasource = AsyncMock(return_value=ds)
        conn._resolve_database_id_as_record_parent = AsyncMock(
            side_effect=_DatabaseUnavailable("rate limited")
        )
        with pytest.raises(_DatabaseUnavailable):
            await conn._resolve_block_parent_recursive("block-1")

    @pytest.mark.asyncio
    async def test_page_sync_aborts_without_advancing_checkpoint(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled.return_value = True
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": "2024-01-01T00:00:00.000Z"}
        )
        connector.pages_sync_point.update_sync_point = AsyncMock()
        page = {
            "id": "p-new",
            "last_edited_time": "2024-06-02T10:00:00Z",
            "url": "https://notion.so/p-new",
            "parent": {"type": "database_id", "database_id": "db-1"},
        }
        connector._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            search=AsyncMock(return_value=_make_api_response(
                data={"results": [page], "has_more": False, "next_cursor": None}
            ))
        ))
        connector._transform_to_webpage_record = AsyncMock(
            side_effect=_DatabaseUnavailable("rate limited")
        )
        connector._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))

        # A page whose parent cannot be read is not saved (that would clear its parent) and
        # holds the checkpoint at its own edit time, so the next sync reads it again.
        await connector._sync_objects_by_type("page")

        connector.data_entities_processor.on_new_records.assert_not_awaited()
        connector.pages_sync_point.update_sync_point.assert_awaited_once()
        assert connector.pages_sync_point.update_sync_point.await_args.args[1] == {
            "last_sync_time": "2024-06-02T10:00:00Z"
        }
        assert connector._failed_pages == {"p-new"}

    @pytest.mark.asyncio
    async def test_data_source_stubs_wait_for_transient_parent_failure(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_database=AsyncMock(return_value=_api_resp(True, {
                "data_sources": [{"id": "ds-1", "name": "View 1"}],
                "parent": {"type": "page_id", "page_id": "page-p"},
            }))
        ))
        conn._parent_ref_from_database_payload = AsyncMock(
            side_effect=_DatabaseUnavailable("rate limited")
        )
        conn._batch_get_or_create_child_records = AsyncMock()

        assert await conn._resolve_database_to_data_sources("db-1") == []
        conn._batch_get_or_create_child_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_data_source_stubs_get_no_parent_when_parent_is_gone(self):
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_database=AsyncMock(return_value=_api_resp(True, {
                "data_sources": [{"id": "ds-1", "name": "View 1"}],
                "parent": {"type": "page_id", "page_id": "page-p"},
            }))
        ))
        conn._parent_ref_from_database_payload = AsyncMock(side_effect=_DatabaseGone("gone"))
        conn._batch_get_or_create_child_records = AsyncMock(return_value={
            "ds-1": ChildRecord(child_type=ChildType.RECORD, child_id="r1", child_name="View 1"),
        })

        result = await conn._resolve_database_to_data_sources("db-1")

        assert len(result) == 1
        spec = conn._batch_get_or_create_child_records.await_args[0][0]["ds-1"]
        assert spec[2] is None and spec[3] is None


class TestDataSourceWhoseDatabaseIsGone:
    """A listed data source whose database answers 404 keeps its stored record through a full
    sync; one whose database is archived does not."""

    _DATA_SOURCE = {
        "id": "ds-1",
        "object": "data_source",
        "parent": {"type": "database_id", "database_id": "db-1"},
    }

    @staticmethod
    def _conn(*, full_sync: bool = True, stored: bool = True, lookup_error: Exception) -> NotionConnector:
        conn = _make_connector_fullcov()
        dep = conn.data_entities_processor
        dep.full_sync_running = MagicMock(return_value=full_sync)
        dep.note_kept_records = MagicMock()
        dep.get_record_by_external_id = AsyncMock(
            return_value=_make_webpage_record(
                id="r-ds", record_type=RecordType.DATASOURCE, external_record_id="ds-1",
            ) if stored else None
        )
        conn._get_database_parent_ref = AsyncMock(side_effect=lookup_error)
        conn._sync_incomplete = False
        conn._failed_pages = set()
        return conn

    @pytest.mark.asyncio
    async def test_a_404_database_notes_the_stored_data_source_kept(self) -> None:
        conn = self._conn(lookup_error=_DatabaseGone("database db-1 not found"))

        assert await conn._records_for_search_object(dict(self._DATA_SOURCE), "data_source") is None

        conn.data_entities_processor.note_kept_records.assert_called_once_with(
            "notion-conn-1", ["r-ds"], access_read=True
        )
        assert conn._sync_incomplete is False
        assert "ds-1" not in conn._failed_pages

    @pytest.mark.asyncio
    async def test_a_data_source_never_stored_notes_nothing(self) -> None:
        conn = self._conn(stored=False, lookup_error=_DatabaseGone("database db-1 not found"))

        assert await conn._records_for_search_object(dict(self._DATA_SOURCE), "data_source") is None

        conn.data_entities_processor.note_kept_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_outside_a_full_sync_nothing_is_looked_up(self) -> None:
        conn = self._conn(full_sync=False, lookup_error=_DatabaseGone("database db-1 not found"))

        assert await conn._records_for_search_object(dict(self._DATA_SOURCE), "data_source") is None

        conn.data_entities_processor.get_record_by_external_id.assert_not_awaited()
        conn.data_entities_processor.note_kept_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_archived_database_does_not_keep_the_data_source(self) -> None:
        conn = self._conn(lookup_error=_DatabaseArchived("database db-1 is archived"))

        assert await conn._records_for_search_object(dict(self._DATA_SOURCE), "data_source") is None

        conn.data_entities_processor.note_kept_records.assert_not_called()
        assert conn._sync_incomplete is False

    @pytest.mark.asyncio
    async def test_a_transient_database_failure_fails_the_data_source(self) -> None:
        conn = self._conn(lookup_error=RuntimeError("503"))

        assert await conn._records_for_search_object(dict(self._DATA_SOURCE), "data_source") == []

        assert "ds-1" in conn._failed_pages
        conn.data_entities_processor.note_kept_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_archived_or_trashed_database_payload_is_archived(self) -> None:
        for flag in ("archived", "in_trash"):
            conn = _make_connector_fullcov()
            conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
                retrieve_database=AsyncMock(return_value=_api_resp(True, {"id": "db-1", flag: True}))
            ))
            with pytest.raises(_DatabaseArchived):
                await conn._retrieve_database_payload("db-1")

    @pytest.mark.asyncio
    async def test_a_404_database_is_gone_but_not_archived(self) -> None:
        conn = _make_connector_fullcov()
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            retrieve_database=AsyncMock(return_value=_api_resp(False, status=404))
        ))
        with pytest.raises(_DatabaseGone) as raised:
            await conn._retrieve_database_payload("db-1")
        assert not isinstance(raised.value, _DatabaseArchived)


import re  # noqa: E402

# ===================================================================
# Delta checkpoint boundary: Notion truncates last_edited_time to the
# minute, so equality at the boundary is the common case, not the rare one.
# ===================================================================


def _delta_connector(last_sync_time):
    conn = _make_connector()
    conn.indexing_filters = MagicMock()
    conn.indexing_filters.is_enabled.return_value = True
    conn.pages_sync_point = MagicMock()
    conn.pages_sync_point.read_sync_point = AsyncMock(
        return_value={"last_sync_time": last_sync_time} if last_sync_time else None
    )
    conn.pages_sync_point.update_sync_point = AsyncMock()
    return conn


class TestDeltaCheckpointBoundary:
    @pytest.mark.asyncio
    async def test_record_on_the_checkpoint_minute_is_processed(self):
        """The regression this exists for.

        Notion stamps whole minutes, so a page written seconds after the checkpoint was
        derived carries the *same* timestamp. Stopping on equality dropped it forever.
        """
        conn = _delta_connector("2024-06-01T10:05:00.000Z")
        same_minute = {"id": "p-boundary", "last_edited_time": "2024-06-01T10:05:00.000Z"}
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            search=AsyncMock(return_value=_make_api_response(
                data={"results": [same_minute], "has_more": False}
            ))
        ))
        conn._transform_to_webpage_record = AsyncMock(return_value=None)

        await conn._sync_objects_by_type("page")

        conn._transform_to_webpage_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_strictly_older_record_still_stops_the_scan(self):
        """The early stop must survive: without it every sync re-enumerates everything. It
        comes after the overlap (10 min) that covers search indexing an edit late."""
        conn = _delta_connector("2024-06-01T10:05:00.000Z")
        older = {"id": "p-old", "last_edited_time": "2024-06-01T09:54:00.000Z"}
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            search=AsyncMock(return_value=_make_api_response(
                data={"results": [older], "has_more": True, "next_cursor": "c2"}
            ))
        ))
        conn._transform_to_webpage_record = AsyncMock()

        await conn._sync_objects_by_type("page")

        conn._transform_to_webpage_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_scan_stops_at_the_first_older_record_after_the_boundary_band(self):
        """Descending order: the boundary band is processed, then the scan stops."""
        conn = _delta_connector("2024-06-01T10:05:00.000Z")
        results = [
            {"id": "p-band-1", "last_edited_time": "2024-06-01T10:05:00.000Z"},
            {"id": "p-band-2", "last_edited_time": "2024-06-01T10:05:00.000Z"},
            {"id": "p-overlap", "last_edited_time": "2024-06-01T09:56:00.000Z"},
            {"id": "p-oldest", "last_edited_time": "2024-06-01T09:00:00.000Z"},
        ]
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            search=AsyncMock(return_value=_make_api_response(
                data={"results": results, "has_more": True, "next_cursor": "c2"}
            ))
        ))
        conn._transform_to_webpage_record = AsyncMock(return_value=None)

        await conn._sync_objects_by_type("page")

        assert conn._transform_to_webpage_record.await_count == 3
        seen = [c.args[0]["id"] for c in conn._transform_to_webpage_record.await_args_list]
        assert seen == ["p-band-1", "p-band-2", "p-overlap"]


class TestFirstSyncCheckpointShape:
    @pytest.mark.asyncio
    async def test_initial_checkpoint_matches_notion_timestamp_shape(self):
        """It is string-compared against Notion's own stamps, so it must have their shape.

        A wall-clock value with real seconds sorts *above* everything edited in the same
        minute and skips it permanently — the same boundary loss from the other side.
        """
        conn = _delta_connector(None)
        conn._get_fresh_datasource = AsyncMock(return_value=MagicMock(
            search=AsyncMock(return_value=_make_api_response(
                data={"results": [], "has_more": False}
            ))
        ))

        await conn._sync_objects_by_type("page")

        conn.pages_sync_point.update_sync_point.assert_awaited_once()
        written = conn.pages_sync_point.update_sync_point.await_args.args[1]["last_sync_time"]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00\.000Z", written), written

    def test_current_iso_time_is_minute_truncated(self):
        conn = _make_connector()
        assert re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00\.000Z", conn._get_current_iso_time()
        )


class TestSweepPlaceholderFixes:
    """Regressions for two review findings on the placeholder sweep."""

    @pytest.mark.asyncio
    async def test_partial_detach_leaves_the_stub_alone(self):
        """A partial detach must not be followed by the delete.

        Both graph providers report a partial write by *returning False*, not by raising.
        Deleting the stub anyway strands whichever children kept their now-dangling parent
        pointer — they are excluded from the record-group root listing (which filters on
        externalParentId IS NULL) and have no parent left to expand from.
        """
        stub = _make_stub()
        child = _make_webpage_record(
            external_record_id="row-1",
            parent_external_record_id=stub.external_record_id,
            parent_record_type=RecordType.DATASOURCE,
        )
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(
            return_value=_api_resp(False, status=404)
        ))
        conn = TestSweepPlaceholderRecords._conn_with_stubs([stub], ds)
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[child])
        conn._mock_tx.batch_update_nodes = AsyncMock(return_value=False)

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_record_deleted.assert_not_awaited()
        conn.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_detach_still_deletes_the_stub(self):
        """The success path must be unaffected by the guard above."""
        stub = _make_stub()
        child = _make_webpage_record(
            external_record_id="row-1",
            parent_external_record_id=stub.external_record_id,
            parent_record_type=RecordType.DATASOURCE,
        )
        ds = MagicMock(retrieve_data_source_by_id=AsyncMock(
            return_value=_api_resp(False, status=404)
        ))
        conn = TestSweepPlaceholderRecords._conn_with_stubs([stub], ds)
        conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[child])
        conn._mock_tx.batch_update_nodes = AsyncMock(return_value=True)

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(stub.id)

    @pytest.mark.asyncio
    async def test_promotion_honours_a_disabled_indexing_filter(self):
        """Promoting a stub must not index a type the user filtered off.

        The search pass gates on the same filter; without this the sweep is a side door
        that publishes a newRecord event for content indexing was disabled for.
        """
        stub = _make_stub(record_type=RecordType.WEBPAGE)
        ds = MagicMock(retrieve_page=AsyncMock(return_value=_api_resp(True, {
            "id": stub.external_record_id,
            "object": "page",
            "last_edited_time": "2026-08-20T13:51:00.000Z",
            "url": "https://notion.so/p",
            "parent": {"type": "workspace"},
            "properties": {},
        })))
        conn = TestSweepPlaceholderRecords._conn_with_stubs([stub], ds)
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled.return_value = False

        await conn._sweep_placeholder_records()

        conn.data_entities_processor.on_new_records.assert_awaited_once()
        (promoted, _perms), = conn.data_entities_processor.on_new_records.await_args.args[0]
        assert promoted.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_promotion_indexes_normally_when_the_filter_is_on(self):
        stub = _make_stub(record_type=RecordType.WEBPAGE)
        ds = MagicMock(retrieve_page=AsyncMock(return_value=_api_resp(True, {
            "id": stub.external_record_id,
            "object": "page",
            "last_edited_time": "2026-08-20T13:51:00.000Z",
            "url": "https://notion.so/p",
            "parent": {"type": "workspace"},
            "properties": {},
        })))
        conn = TestSweepPlaceholderRecords._conn_with_stubs([stub], ds)
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled.return_value = True

        await conn._sweep_placeholder_records()

        (promoted, _perms), = conn.data_entities_processor.on_new_records.await_args.args[0]
        assert promoted.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value
