"""
Notion Block Parser

Converts Notion API block objects into Pipeshub Block and BlockGroup objects.
This parser is designed to be extensible - new block types can be easily added.
"""

import json
import logging
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
from uuid import uuid4

from app.connectors.core.base.error.stream_errors import raise_for_stream_fetch
from app.models.blocks import (
    Block,
    BlockComment,
    BlockContainerIndex,
    BlockGroup,
    BlockGroupChildren,
    BlockSubType,
    BlockType,
    ChildRecord,
    ChildType,
    CodeMetadata,
    CommentAttachment,
    DataFormat,
    GroupSubType,
    GroupType,
    LinkMetadata,
    ListMetadata,
    TableMetadata,
    TableRowMetadata,
)

# Type alias for relations and people tuple
RelationsAndPeople = Tuple[List[str], List[str]]


if TYPE_CHECKING:
    from app.sources.external.notion.notion import NotionDataSource

# Page objects show at most this many items of a list property; the property-item endpoint has the rest (D).
_INLINE_CAP = 25
_CAPPED_LIST_TYPES = ("title", "rich_text", "people", "relation")


# Asking again gets the same answer: a value Notion will not give must not keep the rest of its row out of search.
_PROPERTY_REFUSED = frozenset((400, 403, 404, 422))


def property_items_fetcher(
    datasource: "NotionDataSource", logger: Optional[logging.Logger] = None, *, raise_unavailable: bool = False,
) -> Callable[[str, str], Awaitable[Optional[dict[str, Any]]]]:
    """A ``property_items_fetcher`` for ``parse_data_source_to_blocks``: every page of
    GET /pages/{page_id}/properties/{property_id}, merged into one list response (None on any failure, so the
    caller keeps the value it already has). With ``raise_unavailable`` only a lasting refusal of the property
    (``_PROPERTY_REFUSED``) is None; any other failure raises, for a caller whose content would not be read again."""

    async def fetch(page_id: str, property_id: str) -> Optional[dict[str, Any]]:
        merged: Optional[dict[str, Any]] = None
        cursor: Optional[str] = None
        for _ in range(100):  # 10,000 items at most, as a query returns
            response = await datasource.retrieve_page_property_item(
                page_id, property_id, start_cursor=cursor, page_size=100
            )
            if not response.success or response.data is None:
                if logger:
                    logger.warning(f"Could not read property {property_id} of page {page_id}: {response.error}")
                if raise_unavailable and response.status_code not in _PROPERTY_REFUSED:
                    raise_for_stream_fetch(
                        success=response.success, has_payload=response.data is not None, connector="Notion",
                        status=response.status_code, message="Could not read a property of a Notion page",
                    )
                return None
            data = response.data.json()
            if data.get("object") != "list":
                return {"results": [data], "property_item": data}
            if merged is None:
                merged = data
            else:
                merged["results"].extend(data.get("results", []))
                merged["property_item"] = data.get("property_item", merged.get("property_item"))
            if not data.get("has_more"):
                return merged
            cursor = data.get("next_cursor")
        return merged

    return fetch


class NotionBlockParser:
    """
    Parser for converting Notion blocks to Pipeshub Block/BlockGroup objects.

    This class provides a way to handle different Notion block types.
    To add support for a new block type, add a method following the pattern:
    `_parse_{block_type}(self, notion_block: Dict[str, Any], ...) -> Optional[Block|BlockGroup]`
    """

    # Constants
    PARSE_RESULT_TUPLE_LENGTH = 3  # Expected length for parse result tuples
    MAX_DATA_SOURCE_ROWS_DISPLAY = 100  # Maximum rows to display before truncating

    def __init__(self, logger, config=None) -> None:
        """Initialize the parser with a logger and optional config for LLM calls."""
        self.logger = logger
        self.config = config

    @staticmethod
    def _normalize_url(url: Optional[str]) -> Optional[str]:
        """
        Normalize URL for Pydantic HttpUrl validation.

        Pydantic HttpUrl doesn't accept empty strings, convert empty strings to None.

        Args:
            url: URL string (can be empty string or None)

        Returns:
            URL string if valid, None if empty or None
        """
        if not url or url.strip() == "":
            return None
        return url

    @staticmethod
    def _extract_media_file_url(type_data: Dict[str, Any]) -> Optional[str]:
        """Extract file URL from Notion media block type_data (file or external)."""
        if type_data.get("type") == "external" and "external" in type_data:
            external_obj = type_data["external"]
            if isinstance(external_obj, dict):
                return external_obj.get("url") or None
        if "file" in type_data:
            file_obj = type_data["file"]
            if isinstance(file_obj, dict):
                return file_obj.get("url") or None
        return None

    def _construct_block_url(
        self,
        parent_page_url: Optional[str],
        block_id: Optional[str]
    ) -> Optional[str]:
        """
        Construct block URL by appending block ID anchor to parent page URL.

        Notion block URLs use format: {page_url}#{block_id_without_hyphens}

        Args:
            parent_page_url: URL of the parent page
            block_id: Notion block ID (with hyphens)

        Returns:
            Full block URL with anchor, or None if inputs are missing
        """
        if not parent_page_url or not block_id:
            return None

        # Remove hyphens from block ID for URL fragment
        block_id_clean = block_id.replace("-", "")

        # Append as anchor
        return f"{parent_page_url}#{block_id_clean}"

    def extract_plain_text(self, rich_text_array: List[Dict[str, Any]]) -> str:
        """
        Extract plain text from Notion rich text array (no formatting).
        Use this for code blocks where markdown formatting would corrupt the content.

        Args:
            rich_text_array: List of rich text objects from Notion API

        Returns:
            Plain text string
        """
        if not rich_text_array:
            return ""

        text_parts = []
        for item in rich_text_array:
            # Get plain text content
            text_content = item.get("plain_text", "")
            if not text_content and "text" in item and isinstance(item["text"], dict):
                text_content = item["text"].get("content", "")
            if text_content:
                text_parts.append(text_content)

        return "".join(text_parts)

    @staticmethod
    def extract_rich_text_from_block_data(block_data: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """
        Extract rich_text array from a Notion block data object.

        Args:
            block_data: Notion block data from API

        Returns:
            List of rich text objects, or None if not found
        """
        if not isinstance(block_data, dict):
            return None

        block_type = block_data.get("type", "")
        if not block_type:
            return None

        # Get the type-specific data
        type_data = block_data.get(block_type, {})
        if not isinstance(type_data, dict):
            return None

        # Try to get rich_text
        rich_text = type_data.get("rich_text")
        if rich_text and isinstance(rich_text, list):
            return rich_text

        # Fallback: some blocks might have text directly
        if "text" in type_data:
            text_obj = type_data["text"]
            if isinstance(text_obj, list):
                return text_obj
            elif isinstance(text_obj, dict) and "rich_text" in text_obj:
                return text_obj["rich_text"]

        return None

    def extract_rich_text(self, rich_text_array: List[Dict[str, Any]], plain_text: bool = False) -> str:
        """
        Extract text from Notion rich text array.

        Args:
            rich_text_array: List of rich text objects from Notion API
            plain_text: If True, extract plain text without formatting. If False (default), extract markdown-formatted text.

        Returns:
            Formatted string (markdown or plain text based on plain_text flag)
        """
        if plain_text:
            return self._extract_plain_text(rich_text_array)
        return self._extract_markdown_text(rich_text_array)

    def _extract_plain_text(self, rich_text_array: List[Dict[str, Any]]) -> str:
        """
        Extract plain text from Notion rich text array without formatting.

        Args:
            rich_text_array: List of rich text objects from Notion API

        Returns:
            Plain text string
        """
        if not rich_text_array:
            return ""

        text_parts = []
        for item in rich_text_array:
            # Simply use plain_text field which Notion provides
            plain_text = item.get("plain_text", "")
            if plain_text:
                text_parts.append(plain_text)

        return "".join(text_parts)

    def _extract_markdown_text(self, rich_text_array: List[Dict[str, Any]]) -> str:
        """
        Extract markdown-formatted text from Notion rich text array.
        Preserves links, bold, italic, code, and strikethrough formatting.

        Handles whitespace properly to avoid breaking markdown syntax when
        formatted text has leading/trailing spaces.

        Args:
            rich_text_array: List of rich text objects from Notion API

        Returns:
            Markdown-formatted string
        """
        if not rich_text_array:
            return ""

        text_parts = []
        for item in rich_text_array:
            item_type = item.get("type", "text")

            # Handle non-text rich text types
            if item_type == "equation":
                # Equation: extract expression and format as LaTeX
                equation = item.get("equation", {})
                expression = equation.get("expression", "")
                if expression:
                    text_parts.append(f"$${expression}$$")
                continue
            elif item_type == "mention":
                # Mention: extract plain text representation
                mention = item.get("mention", {})
                mention_type = mention.get("type", "")
                plain_text = item.get("plain_text", "")

                # Handle link_mention type - format as markdown link
                if mention_type == "link_mention":
                    link_mention = mention.get("link_mention", {})
                    href = link_mention.get("href") or item.get("href")
                    # Use title if available, otherwise use plain_text as link text
                    link_text = link_mention.get("title") or plain_text

                    if href and link_text:
                        # Format as markdown link: [text](url)
                        text_parts.append(f"[{link_text}]({href})")
                    elif plain_text:
                        text_parts.append(plain_text)
                elif plain_text:
                    # Other mention types (user, page, database, etc.) - just use plain text
                    text_parts.append(plain_text)
                continue
            elif item_type != "text":
                # Unknown rich text type - fallback to plain_text
                plain_text = item.get("plain_text", "")
                if plain_text:
                    text_parts.append(plain_text)
                continue

            # Handle text type
            # Get base text content
            text_content = item.get("plain_text", "")
            if not text_content and "text" in item and isinstance(item["text"], dict):
                text_content = item["text"].get("content", "")
            if not text_content:
                continue

            # Handle inline links - check both href and text.link.url
            href = item.get("href")
            if not href and "text" in item and isinstance(item["text"], dict):
                link_obj = item["text"].get("link")
                if link_obj and isinstance(link_obj, dict):
                    href = link_obj.get("url")

            if href:
                # Format as markdown link: [text](url)
                text_content = f"[{text_content}]({href})"

            # Handle annotations (formatting) with space awareness
            # Extract leading/trailing whitespace to prevent markdown syntax errors
            # e.g., "** bold**" should be " **bold**" (space outside markers)
            annotations = item.get("annotations", {})

            if any(annotations.get(key) for key in ["code", "bold", "italic", "strikethrough", "underline"]):
                # Preserve whitespace outside formatting markers
                original_text = text_content
                l_stripped = text_content.lstrip()
                r_stripped = l_stripped.rstrip()

                leading_space = original_text[:len(original_text) - len(l_stripped)]
                trailing_space = l_stripped[len(r_stripped):]
                core_text = r_stripped

                # Handle inline code - escape backticks if present
                if annotations.get("code"):
                    # Escape backticks by using longer fence if content contains backticks
                    if "`" in core_text:
                        # Count maximum consecutive backticks to find safe fence length
                        # Split by backtick and measure empty strings (which indicate consecutive backticks)
                        segments = core_text.split("`")
                        max_consecutive = 0
                        current_consecutive = 0

                        for i, seg in enumerate(segments):
                            if seg == "":
                                current_consecutive += 1
                            else:
                                # Found a non-empty segment, check if we had consecutive backticks
                                if current_consecutive > 0:
                                    max_consecutive = max(max_consecutive, current_consecutive)
                                    current_consecutive = 0

                        # Check final sequence if string ends with backticks
                        if current_consecutive > 0:
                            max_consecutive = max(max_consecutive, current_consecutive)

                        # Calculate fence length:
                        # - N consecutive backticks produce N-1 empty segments (gaps between them)
                        # - We counted max_consecutive empty segments
                        # - So we have max_consecutive+1 consecutive backticks in content
                        # - We need max_consecutive+2 backticks for the fence to exceed content
                        # Special case: if max_consecutive==0, we have only single backticks → use double backtick fence
                        if max_consecutive == 0:
                            fence = "``"  # Single backticks in content → use double backtick fence
                        else:
                            fence = "`" * (max_consecutive + 2)  # Ensure fence exceeds max consecutive backticks

                        core_text = f"{fence}{core_text}{fence}"
                    else:
                        core_text = f"`{core_text}`"

                if annotations.get("bold"):
                    core_text = f"**{core_text}**"

                if annotations.get("italic"):
                    core_text = f"*{core_text}*"

                if annotations.get("strikethrough"):
                    core_text = f"~~{core_text}~~"

                # Underline - markdown doesn't have native underline, use HTML
                if annotations.get("underline"):
                    core_text = f"<u>{core_text}</u>"

                # Color - store in semantic_metadata or as HTML span
                # Note: Notion colors are like "default", "gray", "brown", etc.
                color = annotations.get("color", "default")
                if color != "default":
                    core_text = f'<span style="color: {color}">{core_text}</span>'

                # Reconstruct with whitespace outside formatting markers
                text_content = f"{leading_space}{core_text}{trailing_space}"

            text_parts.append(text_content)

        return "".join(text_parts)

    async def parse_block(
        self,
        notion_block: Dict[str, Any],
        parent_group_index: Optional[int] = None,
        block_index: int = 0,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Tuple[Optional[Block], Optional[BlockGroup], List[Block]]:
        """
        Parse a Notion block into Block/BlockGroup.

        This is the main entry point for parsing. It dispatches to type-specific parsers.

        Note: The third element (List[Block]) is currently always empty. Hierarchy building
        is handled separately by the connector's recursive traversal logic, which:
        1. Detects has_children=True on notion_block
        2. Fetches children via API
        3. Processes them recursively
        4. Attaches them to BlockGroup.children via BlockContainerIndex

        Args:
            notion_block: Raw Notion block object from API
            parent_group_index: Index of parent BlockGroup (if nested)
            block_index: Current block index
            parent_page_url: URL of parent page for constructing block URLs
            parent_page_id: ID of parent page for constructing file external IDs

        Returns:
            Tuple of (Block, BlockGroup, List[Block])
            - Block: If the block is a content block (paragraph, heading, etc.)
            - BlockGroup: If the block is a container (table, column_list, toggle, etc.)
            - List[Block]: Currently always empty - hierarchy built separately by connector
            Only one of Block or BlockGroup will be non-None
        """
        block_type = notion_block.get("type", "")
        block_id = notion_block.get("id", "")

        # Skip archived/trashed blocks
        if notion_block.get("archived", False) or notion_block.get("in_trash", False):
            return None, None, []

        # Skip unsupported block types (and their children will be skipped in connector)
        if block_type == "unsupported":
            self.logger.debug(f"Skipping unsupported block type (id: {block_id})")
            return None, None, []

        # Get the type-specific data
        type_data = notion_block.get(block_type, {})

        # Dispatch to type-specific parser
        parser_method = getattr(
            self,
            f"_parse_{block_type}",
            self._parse_unknown  # Fallback for unknown types
        )

        try:
            result = await parser_method(
                notion_block,
                type_data,
                parent_group_index,
                block_index,
                parent_page_url,
                parent_page_id
            )

            # Handle different return types
            if isinstance(result, tuple) and len(result) == self.PARSE_RESULT_TUPLE_LENGTH:
                return result
            elif isinstance(result, Block):
                # Skip blocks with empty string data
                if result.data == "":
                    self.logger.debug(f"Skipping block {block_id} of type {block_type} with empty data")
                    return None, None, []
                return result, None, []
            elif isinstance(result, BlockGroup):
                # Skip BlockGroups with empty string data (but allow None, dict, list, etc.)
                if result.data == "":
                    self.logger.debug(f"Skipping BlockGroup {block_id} of type {block_type} with empty data")
                    return None, None, []
                return None, result, []
            else:
                return None, None, []
            # TODO: remove list of blocks

        except Exception as e:
            self.logger.warning(
                f"Error parsing block {block_id} of type {block_type}: {e}",
                exc_info=True
            )
            return None, None, []

    # ============================================================================
    # Text Block Parsers
    # ============================================================================

    async def _parse_paragraph(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse paragraph block."""
        rich_text = type_data.get("rich_text", [])

        # Check if paragraph contains only a link_mention - convert to LINK block
        if len(rich_text) == 1:
            item = rich_text[0]
            if item.get("type") == "mention":
                mention = item.get("mention", {})
                if mention.get("type") == "link_mention":
                    link_mention = mention.get("link_mention", {})
                    href = link_mention.get("href") or item.get("href")
                    title = link_mention.get("title") or item.get("plain_text", "")

                    normalized_url = self._normalize_url(href)

                    # Convert to LINK block with metadata
                    return Block(
                        id=str(uuid4()),
                        index=block_index,
                        parent_index=parent_group_index,
                        type=BlockType.TEXT,
                        sub_type=BlockSubType.LINK,
                        format=DataFormat.TXT,
                        data=title or href or "",
                        link_metadata=LinkMetadata(
                            link_text=title or href or "",
                            link_url=normalized_url,
                            link_type="external",
                            link_target=href or None,
                        ) if normalized_url else None,
                        source_id=notion_block.get("id"),
                        weburl=self._normalize_url(
                            self._construct_block_url(parent_page_url, notion_block.get("id"))
                        ) or normalized_url,
                        source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
                        source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
                    )

        # Regular paragraph with rich text
        text = self.extract_rich_text(rich_text)

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.PARAGRAPH,
            format=DataFormat.MARKDOWN,
            data=text,
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_heading_1(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse heading_1 block."""
        return await self._parse_heading(notion_block, type_data, parent_group_index, block_index, parent_page_url, level=1)

    async def _parse_heading_2(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse heading_2 block."""
        return await self._parse_heading(notion_block, type_data, parent_group_index, block_index, parent_page_url, level=2)

    async def _parse_heading_3(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse heading_3 block."""
        return await self._parse_heading(notion_block, type_data, parent_group_index, block_index, parent_page_url, level=3)

    async def _parse_heading_4(
        self,
        notion_block: dict[str, Any],
        type_data: dict[str, Any],
        parent_group_index: int | None,
        block_index: int,
        parent_page_url: str | None = None,
        parent_page_id: str | None = None,
    ) -> Block:
        """Parse heading_4 block."""
        return await self._parse_heading(notion_block, type_data, parent_group_index, block_index, parent_page_url, level=4)

    async def _parse_meeting_notes(
        self,
        notion_block: dict[str, Any],
        type_data: dict[str, Any],
        parent_group_index: int | None,
        block_index: int,
        parent_page_url: str | None = None,
        parent_page_id: str | None = None,
    ) -> Block:
        """A meeting notes block: its title, as a heading over the notes (its children)."""
        return await self._parse_heading(
            notion_block, {"rich_text": type_data.get("title") or []}, parent_group_index, block_index,
            parent_page_url, level=3,
        )

    _parse_transcription = _parse_meeting_notes  # its name before Notion-Version 2026-03-11

    async def _parse_tab(
        self,
        notion_block: dict[str, Any],
        type_data: dict[str, Any],
        parent_group_index: int | None,
        block_index: int,
        parent_page_url: str | None = None,
        parent_page_id: str | None = None,
    ) -> None:
        """A tab has no content of its own; its children (the tab's pages) are kept by the connector."""

    async def _parse_heading(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
        level: int = 1,
    ) -> Block:
        """
        Parse heading block (internal helper).

        Note: If heading is toggleable (has_children=True), the connector will
        handle it as a container. This parser only handles the heading text itself.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.HEADING,
            format=DataFormat.MARKDOWN,
            data=text,
            name=f"H{level}",
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_quote(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse quote block."""
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)

        # Format as markdown quote
        formatted_text = f"> {text}" if text else ""

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.QUOTE,
            format=DataFormat.MARKDOWN,
            data=formatted_text,
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_callout(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse callout block.

        If callout has children (has_children=True), the connector will handle it
        as a container. This parser handles the callout text and icon.
        For callouts with children, they should be represented as BlockGroup,
        but that logic is handled in the connector based on has_children flag.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)
        icon = type_data.get("icon", {})

        # Handle icon (emoji, external URL, or file)
        icon_text = ""
        icon_url = None

        if icon and isinstance(icon, dict):
            icon_type = icon.get("type", "")
            if icon_type == "emoji":
                icon_text = icon.get("emoji", "")
            elif icon_type == "external":
                icon_url = icon.get("external", {}).get("url", "")
                icon_text = "📌"  # Placeholder emoji for external icons
            elif icon_type == "file":
                icon_url = icon.get("file", {}).get("url", "")
                icon_text = "📎"  # Placeholder emoji for file icons

        # Format as callout with icon
        formatted_text = f"{icon_text} {text}".strip() if icon_text else text

        # Store icon URL in link_metadata if available
        # Normalize URL (empty string -> None for Pydantic HttpUrl validation)
        normalized_icon_url = self._normalize_url(icon_url)
        link_metadata = None
        if normalized_icon_url:
            link_metadata = LinkMetadata(
                link_url=normalized_icon_url,
                link_type="external"
            )

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.PARAGRAPH,
            format=DataFormat.MARKDOWN,
            data=formatted_text,
            link_metadata=link_metadata,
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    # ============================================================================
    # List Block Parsers
    # ============================================================================

    async def _parse_bulleted_list_item(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse bulleted list item.

        Note: indent_level is currently set to 0. Actual nesting structure is preserved
        via parent_index relationships in the Block hierarchy. To compute visual indent_level,
        the connector's recursive traversal would need to track depth and pass it as a parameter.
        This is a future enhancement that requires changes to both parser and connector.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)

        # Format as markdown bullet list item
        formatted_text = f"- {text}" if text else "-"

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.LIST_ITEM,
            format=DataFormat.MARKDOWN,
            data=formatted_text,
            list_metadata=ListMetadata(
                list_style="bullet",
                indent_level=0,  # TODO: Calculate from traversal depth when connector supports it
            ),
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_numbered_list_item(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse numbered list item.

        Note: indent_level is currently set to 0. Actual nesting structure is preserved
        via parent_index relationships in the Block hierarchy. To compute visual indent_level,
        the connector's recursive traversal would need to track depth and pass it as a parameter.
        This is a future enhancement that requires changes to both parser and connector.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)

        # Format as markdown numbered list item (use 1. as placeholder, actual numbering handled by markdown renderer)
        formatted_text = f"1. {text}" if text else "1."

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.LIST_ITEM,
            format=DataFormat.MARKDOWN,
            data=formatted_text,
            list_metadata=ListMetadata(
                list_style="numbered",
                indent_level=0,  # TODO: Calculate from traversal depth when connector supports it
            ),
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_to_do(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse to-do block.

        Note: indent_level is currently set to 0. Actual nesting structure is preserved
        via parent_index relationships in the Block hierarchy. To compute visual indent_level,
        the connector's recursive traversal would need to track depth and pass it as a parameter.
        This is a future enhancement that requires changes to both parser and connector.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)
        checked = type_data.get("checked", False)

        # Format as markdown checkbox
        checkbox_text = f"- [{'x' if checked else ' '}] {text}" if text else f"- [{'x' if checked else ' '}]"

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            format=DataFormat.MARKDOWN,
            data=checkbox_text,
            list_metadata=ListMetadata(
                list_style="checkbox",
                indent_level=0,  # TODO: Calculate from traversal depth when connector supports it
            ),
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    # ============================================================================
    # Code Block Parser
    # ============================================================================

    async def _parse_code(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse code block.

        Uses extract_plain_text() instead of extract_rich_text() to avoid
        applying markdown formatting to code content, which would corrupt it.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_plain_text(rich_text)
        language = type_data.get("language", "plain text")
        caption = self.extract_plain_text(type_data.get("caption") or [])

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.CODE,
            format=DataFormat.TXT,
            data=text,
            name=(f"{language} code" if language else "Code") + (f": {caption}" if caption else ""),
            code_metadata=CodeMetadata(
                language=language,
                is_executable=False,
            ),
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    # ============================================================================
    # Divider Block Parser
    # ============================================================================

    async def _parse_divider(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse divider block."""
        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.DIVIDER,
            format=DataFormat.TXT,
            data="---",
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    # ============================================================================
    # Link Block Parsers
    # ============================================================================

    async def _parse_child_page(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse child_page block (create a child record reference block)."""
        title = type_data.get("title", "Untitled Page")
        page_id = notion_block.get("id", "")

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT,
            data=title,
            source_name=title,
            source_id=page_id,
            source_type="child_page",
            name="WEBPAGE",
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
            # Table row metadata will be populated by _resolve_child_reference_blocks
            table_row_metadata=None,
        )

    async def _parse_child_database(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse child_database block as a database container reference.

        The database itself is not indexed; stream_record resolves this to data_source
        ChildRecords via retrieve_database.
        """
        title = type_data.get("title", "Untitled Database")
        database_id = notion_block.get("id", "")

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT,
            data=title,
            source_name=title,
            source_id=database_id,
            source_type="child_database",
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
            # Table row metadata will be populated by _resolve_child_reference_blocks
            table_row_metadata=None,
        )

    async def _parse_bookmark(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse bookmark block."""
        url = type_data.get("url", "")
        caption = type_data.get("caption", [])
        caption_text = self.extract_rich_text(caption) if caption else ""

        # Normalize URL (empty string -> None for Pydantic HttpUrl validation)
        normalized_url = self._normalize_url(url)

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.LINK,
            format=DataFormat.TXT,
            data=caption_text or url,
            link_metadata=LinkMetadata(
                link_text=caption_text or url,
                link_url=normalized_url,
                link_type="external",
            ) if normalized_url else None,
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ) or normalized_url,
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_link_preview(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse link_preview block."""
        url = type_data.get("url", "")

        # Normalize URL (empty string -> None for Pydantic HttpUrl validation)
        normalized_url = self._normalize_url(url)

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.LINK,
            format=DataFormat.TXT,
            data=url,
            link_metadata=LinkMetadata(
                link_text=url,
                link_url=normalized_url,
                link_type="external",
            ) if normalized_url else None,
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ) or normalized_url,
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_embed(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse embed block."""
        url = type_data.get("url", "")
        caption = type_data.get("caption", [])
        caption_text = self.extract_rich_text(caption) if caption else ""

        # Normalize URL (empty string -> None for Pydantic HttpUrl validation)
        normalized_url = self._normalize_url(url)

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.LINK,
            format=DataFormat.TXT,
            data=caption_text or url,
            link_metadata=LinkMetadata(
                link_text=caption_text or url,
                link_url=normalized_url,
                link_type="external",
            ) if normalized_url else None,
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ) or normalized_url,
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    # ============================================================================
    # Media Block Parsers (Images, Videos, Audio, Files)
    # ============================================================================

    async def _parse_image(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse image block."""
        return await self._parse_media_block(
            notion_block, type_data, parent_group_index, block_index,
            parent_page_url, parent_page_id, media_type="image"
        )

    async def _parse_video(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse video block."""
        return await self._parse_media_block(
            notion_block, type_data, parent_group_index, block_index,
            parent_page_url, parent_page_id, media_type="video"
        )

    async def _parse_audio(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse audio block."""
        return await self._parse_media_block(
            notion_block, type_data, parent_group_index, block_index,
            parent_page_url, parent_page_id, media_type="audio"
        )

    async def _parse_file(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse file block."""
        return await self._parse_media_block(
            notion_block, type_data, parent_group_index, block_index,
            parent_page_url, parent_page_id, media_type="file"
        )

    async def _parse_pdf(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse PDF block."""
        return await self._parse_media_block(
            notion_block, type_data, parent_group_index, block_index,
            parent_page_url, parent_page_id, media_type="pdf"
        )

    async def _parse_media_block(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str],
        parent_page_id: Optional[str],
        media_type: str,
    ) -> Optional[Block]:
        """
        Generic parser for media blocks (image, video, audio, file, pdf).

        Strategy:
        - Downloadable/streamable content → CHILD_RECORD (FileRecord created)
          * Images (always downloadable, even external)
          * Files/PDFs (always downloadable)
          * Notion-hosted video/audio (downloadable)
        - Non-downloadable embeds → LINK block
          * YouTube/Vimeo/external video embeds
          * External audio embeds
        - Blocks without a valid file URL are skipped (no block/record created)

        Args:
            notion_block: Raw Notion block object
            type_data: Block type-specific data
            parent_group_index: Parent group index if nested
            block_index: Current block index
            parent_page_url: Parent page URL for constructing block URLs
            parent_page_id: Parent page ID for constructing file external IDs
            media_type: Type of media (image, video, audio, file, pdf)

        Returns:
            Block - either CHILD_RECORD (for downloadable files) or LINK (for embeds), or None
        """
        # Check if this is an external URL or Notion-hosted file
        is_external = type_data.get("type") == "external"

        file_url = self._extract_media_file_url(type_data)
        normalized_url = self._normalize_url(file_url)
        if not normalized_url:
            self.logger.debug(
                "Skipping %s block %s - no valid file URL",
                media_type,
                notion_block.get("id"),
            )
            return None

        # Extract caption
        caption = type_data.get("caption", [])
        caption_text = self.extract_rich_text(caption) if caption else ""

        # Extract filename for display
        file_name = type_data.get("name", "")
        if not file_name:
            # The file's own name (the URL's last path segment) before the caption or the type.
            url_name = "" if is_external else unquote(urlparse(file_url).path.rsplit("/", 1)[-1])
            file_name = url_name or caption_text or f"{media_type.capitalize()}"

        # Determine block type based on media type and whether it's a direct file or embed
        # - Images: Always IMAGE block (for base64 conversion support)
        # - Video/Audio: Check if direct file URL or embed platform
        #   * Direct file (*.mp4, *.mp3, etc.): CHILD_RECORD + FileRecord (streamable)
        #   * Embed platform (YouTube, Vimeo, etc.): LINK block (not downloadable)
        # - Other files: CHILD_RECORD reference (files, PDFs)

        if media_type == "image":
            # Images are IMAGE blocks (will be converted to base64)
            # FileRecord also created separately for management
            return Block(
                id=str(uuid4()),
                index=block_index,
                parent_index=parent_group_index,
                type=BlockType.IMAGE,
                format=DataFormat.TXT,
                data=caption_text or file_name,
                name=file_name,
                source_id=notion_block.get("id"),
                weburl=self._normalize_url(
                    self._construct_block_url(parent_page_url, notion_block.get("id"))
                ),
                public_data_link=normalized_url,  # Image URL for base64 conversion
                source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
                source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
            )

        elif is_external and media_type in ("video", "audio"):
            # Check if this is a direct file URL or embed platform
            is_embed_platform = self._is_embed_platform_url(file_url)

            if is_embed_platform:
                # Embed platform (YouTube, Vimeo, etc.) - create LINK block
                return Block(
                    id=str(uuid4()),
                    index=block_index,
                    parent_index=parent_group_index,
                    type=BlockType.TEXT,
                    sub_type=BlockSubType.LINK,
                    format=DataFormat.TXT,
                    data=caption_text or file_url or file_name,
                    name=file_name,
                    link_metadata=LinkMetadata(
                        link_text=caption_text or file_name,
                        link_url=normalized_url,
                        link_type="external",
                    ),
                    source_id=notion_block.get("id"),
                    weburl=self._normalize_url(
                        self._construct_block_url(parent_page_url, notion_block.get("id"))
                    ),
                    source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
                    source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
                )
            # Else: treat as direct file URL (falls through to CHILD_RECORD logic below)

        # Downloadable/streamable files - create child record reference
        # This includes: files, PDFs, Notion-hosted video/audio, direct video/audio URLs
        # Generate child external ID using same format as FileRecord
        # Format: {block_id}
        block_id = notion_block.get("id", "")

        # Create child record reference block
        # This will be resolved later by _resolve_child_reference_blocks
        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT,
            data=file_name,
            source_name=file_name,
            source_id=block_id,
            source_type=media_type,  # video, audio, file, pdf
            name="FILE",
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
            # Table row metadata will be populated by _resolve_child_reference_blocks
            table_row_metadata=None,
        )

    def _is_embed_platform_url(self, url: Optional[str]) -> bool:
        """
        Check if a URL is from an embed platform (YouTube, Vimeo, etc.) vs. a direct file URL.

        Embed platforms require special player/iframe and can't be directly downloaded/streamed.
        Direct file URLs (*.mp4, *.mp3, etc.) can be downloaded and streamed.

        Args:
            url: The URL to check

        Returns:
            True if it's an embed platform URL, False if it's a direct file URL
        """
        if not url:
            return False

        url_lower = url.lower()

        # Common embed platforms
        embed_domains = [
            'youtube.com', 'youtu.be',
            'vimeo.com',
            'soundcloud.com',
            'spotify.com',
            'dailymotion.com',
            'twitch.tv',
            'tiktok.com',
            'facebook.com/watch',
            'instagram.com',
        ]

        # Check if URL contains any embed platform domain
        for domain in embed_domains:
            if domain in url_lower:
                return True

        # Check if URL has a direct file extension (not an embed)
        video_extensions = ['.mp4', '.webm', '.ogg', '.mov', '.avi', '.mkv', '.flv', '.wmv', '.m4v']
        audio_extensions = ['.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac', '.wma', '.opus']

        for ext in video_extensions + audio_extensions:
            if url_lower.endswith(ext) or f'{ext}?' in url_lower:
                return False  # Direct file URL

        # If we can't determine, assume it's an embed (safer default)
        # This prevents trying to download platform pages
        return True

    # ============================================================================
    # Structural Block Parsers (BlockGroups)
    # ============================================================================

    async def _parse_column_list(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> BlockGroup:
        """Parse column_list block (creates a BlockGroup, children handled separately)."""
        return BlockGroup(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=GroupType.COLUMN_LIST,
            source_group_id=notion_block.get("id"),
            description="Column Layout Container",
            children=[],
        )

    async def _parse_column(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> BlockGroup:
        """Parse column block (creates a BlockGroup, children handled separately)."""
        width_ratio = type_data.get("width_ratio")

        return BlockGroup(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=GroupType.COLUMN,
            source_group_id=notion_block.get("id"),
            description=f"Column (width: {width_ratio:.1%})" if width_ratio else "Column",
            data={"width_ratio": width_ratio, "has_children": notion_block.get("has_children", False)} if width_ratio else None,
            children=[],
        )

    async def _parse_toggle(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> BlockGroup:
        """
        Parse toggle block as BlockGroup.

        Toggles in Notion are containers with children. The toggle text is stored in the group's data.

        Note: Toggle children are automatically fetched and processed by the connector's
        recursive traversal logic when it detects has_children=True on the notion_block.
        The children will be attached to this BlockGroup via the children list.
        """
        rich_text = type_data.get("rich_text", [])
        text = self.extract_rich_text(rich_text)

        return BlockGroup(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.TOGGLE,
            source_group_id=notion_block.get("id"),
            data=text,  # Store toggle text in data field
            name=text[:50] if text else "Toggle",
            description="Toggle Block",  # Indicate this is a toggle
            format=DataFormat.MARKDOWN,
            children=[],
        )

    async def _parse_synced_block(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> BlockGroup:
        """
        Parse synced_block as BlockGroup.

        Synced blocks in Notion allow content to be synced across multiple locations.
        - If synced_from is null: This is the original/master synced block
        - If synced_from has a block_id: This is a reference to the original block

        The children of a synced_block reference should be fetched from the original block,
        not the reference block itself. This is handled in the connector's _process_blocks_recursive.

        Note: Synced block children are automatically fetched and processed by the connector's
        recursive traversal logic when it detects has_children=True on the notion_block.
        The children will be attached to this BlockGroup via the children list.
        """
        block_id = notion_block.get("id", "")
        synced_from = type_data.get("synced_from")

        # Determine if this is a reference or original
        is_reference = synced_from is not None
        original_block_id = None
        if is_reference and isinstance(synced_from, dict):
            # Extract the original block_id from synced_from
            if synced_from.get("type") == "block_id":
                original_block_id = synced_from.get("block_id")

        # Store metadata about the synced block
        synced_metadata = {
            "is_reference": is_reference,
            "original_block_id": original_block_id,
            "current_block_id": block_id
        }

        return BlockGroup(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.SYNCED_BLOCK,
            source_group_id=block_id,
            data=synced_metadata,  # Store synced block metadata
            name="Synced Block" + (" (Reference)" if is_reference else " (Original)"),
            description=f"Synced block {'reference' if is_reference else 'original'}",
            format=DataFormat.JSON,
            children=[],
        )

    # ============================================================================
    # Table Block Parsers
    # ============================================================================

    async def _parse_table(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> BlockGroup:
        """
        Parse table block (creates BlockGroup, rows handled as children).

        Note: LLM-based table summary generation is not possible here because
        Notion returns table and table_row blocks separately. The connector would
        need to collect all rows first, then call a post-processing method to
        generate the summary. For now, basic structure is created.
        """
        table_width = type_data.get("table_width", 0)
        has_column_header = type_data.get("has_column_header", False)
        has_row_header = type_data.get("has_row_header", False)

        table_metadata = TableMetadata(
            num_of_cols=table_width,
            has_header=has_column_header,
        )

        # Store row header info in description
        description = None
        if has_row_header:
            description = "Table with row headers"

        return BlockGroup(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=GroupType.TABLE,
            source_group_id=notion_block.get("id"),
            table_metadata=table_metadata,
            description=description,
            data={"has_row_header": has_row_header} if has_row_header else None,
            format=DataFormat.JSON,
            children=[],
        )

    async def _parse_table_row(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse table_row block.

        Stores both structured cell data and a natural language representation.
        Matches Docling converter format with additional Notion-specific metadata.
        """
        cells = type_data.get("cells", [])
        cell_texts = []

        # Extract rich text from each cell
        for cell in cells:
            cell_text = self.extract_rich_text(cell) if isinstance(cell, list) else str(cell)
            cell_texts.append(cell_text)

        # Use zero-width space as delimiter to avoid collision with user content
        delimiter = "\u200B|\u200B"  # Zero-width space around pipe
        row_natural_language_text = delimiter.join(cell_texts)

        # Create row data matching Docling format while keeping Notion extras
        row_data = {
            "row_natural_language_text": row_natural_language_text,  # Docling format
            "row_number": block_index,  # Docling format - will be updated during hierarchy building
            "row": json.dumps({"cells": cell_texts}),  # Docling format - JSON string of row structure
            # Extra Notion-specific fields (good practice to keep):
            "cells": cell_texts,  # Keep for easier access without JSON parsing
        }

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TABLE_ROW,
            format=DataFormat.JSON,
            data=row_data,
            table_row_metadata=TableRowMetadata(
                row_number=block_index,  # Will be updated during hierarchy building
                is_header=False,  # Will be updated if parent table has header
            ),
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    # ============================================================================
    # Data Source Parsers (for Notion databases/tables)
    # ============================================================================

    async def parse_data_source_to_blocks(
        self,
        data_source_metadata: Dict[str, Any],
        data_source_rows: List[Dict[str, Any]],
        data_source_id: str,
        get_record_child_callback: Optional[
            Callable[[str], Awaitable[Optional[ChildRecord]]]
        ] = None,
        get_user_child_callback: Optional[
            Callable[[str], Awaitable[Optional[ChildRecord]]]
        ] = None,
        property_items_fetcher: Optional[
            Callable[[str, str], Awaitable[Optional[dict[str, Any]]]]
        ] = None,
        note: str | None = None,
    ) -> Tuple[List[Block], List[BlockGroup]]:
        """
        Parse Notion data source metadata and rows into TABLE blocks.

        This method converts a data source (database view with rows) into a
        BlocksContainer-compatible structure with a TABLE BlockGroup and
        TABLE_ROW blocks. Generates table markdown for later LLM enhancement
        during indexing phase.

        Args:
            data_source_metadata: Response from retrieve_data_source_by_id API
            data_source_rows: Combined results from query_data_source_by_id API (all pages)
            data_source_id: The data source ID for reference
            get_record_child_callback: Optional async callback to get ChildRecord for a record.
                                     Takes external_id (str) and returns Optional[ChildRecord]
            get_user_child_callback: Optional async callback to get ChildRecord for a user.
                                   Takes user_id (str) and returns Optional[ChildRecord]
            property_items_fetcher: Optional async callback (page_id, property_id) -> every item of that
                                   property (see ``property_items_fetcher``); used for values Notion cut at 25
            note: a plain line placed before the table

        Returns:
            Tuple of (List[Block], List[BlockGroup])
        """
        blocks: List[Block] = []
        block_groups: List[BlockGroup] = []
        if property_items_fetcher is not None:
            await self.expand_truncated_properties(data_source_rows, property_items_fetcher)

        # Extract column definitions and description
        properties = data_source_metadata.get("properties", {})
        column_names = list(properties.keys())

        description_raw = data_source_metadata.get("description") or []
        description = self.extract_rich_text(description_raw)
        self.logger.debug(f"Parsing data source {data_source_id} with {len(column_names)} columns")

        # Create TABLE BlockGroup (without LLM summary - will be enhanced during indexing)
        table_group = BlockGroup(
            id=str(uuid4()),
            index=0,
            type=GroupType.TABLE,
            source_group_id=data_source_id,
            description=description,  # Use raw description, will be LLM-enhanced in indexing
            table_metadata=TableMetadata(
                num_of_cols=len(column_names),
                num_of_rows=len(data_source_rows) + 1,  # +1 for header
                num_of_cells=(len(data_source_rows) + 1) * len(column_names) if column_names else 0,
                has_header=True,
                column_names=column_names,  # Raw column names, will be LLM-enhanced in indexing
            ),
            format=DataFormat.JSON,
            data={
                "table_summary": "",  # Will be filled during indexing with LLM
                "column_headers": column_names,  # Will be LLM-enhanced during indexing
                "table_markdown": "",  # Set once the cells are resolved (used by LLM for enhancement)
            },
            children=BlockGroupChildren(),
        )
        block_groups.append(table_group)

        if note:
            blocks.append(Block(
                id=str(uuid4()), index=0, type=BlockType.TEXT, sub_type=BlockSubType.PARAGRAPH,
                format=DataFormat.TXT, data=note,
            ))

        # Create header row block
        delimiter = "\u200B|\u200B"
        header_block = Block(
            id=str(uuid4()),
            index=len(blocks),
            parent_index=0,
            type=BlockType.TABLE_ROW,
            data={
                "row_natural_language_text": delimiter.join(column_names),
                "row_number": 1,
                "row": json.dumps({"cells": column_names}),
                "cells": column_names,
            },
            format=DataFormat.JSON,
            table_row_metadata=TableRowMetadata(row_number=1, is_header=True),
        )
        blocks.append(header_block)
        table_group.children.add_block_index(header_block.index)

        # Extract cell values (LLM row descriptions will be generated during indexing)
        row_cell_values, row_dicts, relations_and_people_list = await self._extract_row_cell_values(
            data_source_rows, column_names, column_names,  # Use raw column_names
            get_record_child_callback, get_user_child_callback
        )
        # The LLM's view of the table shows names, as the rows do, not the ids in the raw properties.
        table_group.data["table_markdown"] = self._generate_data_source_markdown(
            column_names, data_source_rows, row_cell_values
        )
        if note:
            table_group.data["table_markdown"] += f"\n\n{note}"
        # Simple delimiter-joined descriptions (will be LLM-enhanced during indexing)
        row_descriptions = [delimiter.join(str(v) for v in row_dict.values()) for row_dict in row_dicts]

        # Create data row blocks
        await self._create_data_row_blocks(
            blocks, table_group, data_source_rows, row_cell_values,
            row_descriptions, delimiter, get_record_child_callback, get_user_child_callback,
            relations_and_people_list
        )

        self.logger.info(f"Parsed data source {data_source_id}: {len(column_names)} columns, {len(blocks)} rows")

        return blocks, block_groups

    async def expand_truncated_properties(
        self,
        rows: list[dict[str, Any]],
        fetch: Callable[[str, str], Awaitable[Optional[dict[str, Any]]]],
    ) -> set[tuple[str, str]]:
        """Replaces values Notion cut short in page objects with their full lists, in place.

        A page object carries at most 25 items of a relation (then ``has_more``), and of a title, rich text or
        people property (with no flag), and a rollup over many relations may be ``incomplete``. The
        property-item endpoint pages through all of them. Returns (page id, property id) of each value
        that could not be read in full and is left cut.
        """
        left_cut: set[tuple[str, str]] = set()
        for row in rows:
            page_id = row.get("id")
            for prop in (row.get("properties") or {}).values():
                if not isinstance(prop, dict) or not page_id or not prop.get("id"):
                    continue
                kind = prop.get("type", "")
                value = prop.get(kind)
                cut = (
                    (kind == "relation" and prop.get("has_more"))
                    or (kind in _CAPPED_LIST_TYPES and isinstance(value, list) and len(value) >= _INLINE_CAP)
                    or (kind == "rollup" and isinstance(value, dict) and value.get("type") == "incomplete")
                )
                if not cut:
                    continue
                full = await fetch(page_id, prop["id"])
                if not full:
                    left_cut.add((page_id, prop["id"]))
                    continue  # keep what the page object had
                if kind == "rollup":
                    rollup = (full.get("property_item") or {}).get("rollup")
                    if rollup:
                        prop["rollup"] = rollup
                    continue
                items = [r.get(kind) for r in full.get("results", []) if isinstance(r, dict) and r.get(kind)]
                if items:
                    prop[kind] = items
                    prop["has_more"] = False
                else:
                    left_cut.add((page_id, prop["id"]))
        return left_cut

    def _extract_relations_and_people(
        self,
        properties: Dict[str, Any],
    ) -> Tuple[List[str], List[str]]:
        """
        Extract relation page IDs and people user IDs from properties.

        Args:
            properties: Dictionary of property name -> property object

        Returns:
            Tuple of (relation_page_ids, people_user_ids)
        """
        relation_page_ids = []
        people_user_ids = []

        for prop in properties.values():
            if not isinstance(prop, dict):
                continue

            prop_type = prop.get("type", "")

            if prop_type == "relation":
                relations = prop.get("relation", [])
                for rel in relations:
                    page_id = rel.get("id")
                    if page_id:
                        relation_page_ids.append(page_id)

            elif prop_type == "people":
                people = prop.get("people", [])
                for person in people:
                    user_id = person.get("id")
                    if user_id:
                        people_user_ids.append(user_id)

            elif prop_type == "created_by":
                user = prop.get("created_by", {})
                user_id = user.get("id") if isinstance(user, dict) else None
                if user_id:
                    people_user_ids.append(user_id)

            elif prop_type == "last_edited_by":
                user = prop.get("last_edited_by", {})
                user_id = user.get("id") if isinstance(user, dict) else None
                if user_id:
                    people_user_ids.append(user_id)

            elif prop_type == "rollup":
                rollup = prop.get("rollup", {})
                rollup_type = rollup.get("type", "")
                if rollup_type == "array":
                    arr = rollup.get("array", [])
                    for item in arr:
                        if isinstance(item, dict):
                            item_type = item.get("type", "")
                            if item_type == "people":
                                people_list = item.get("people", [])
                                for person in people_list:
                                    user_id = person.get("id")
                                    if user_id:
                                        people_user_ids.append(user_id)
                            elif item_type == "relation":
                                # Rollup can contain relations too
                                rel_id = item.get("id")
                                if rel_id:
                                    relation_page_ids.append(rel_id)

        return relation_page_ids, people_user_ids

    async def _extract_row_cell_values(
        self,
        data_source_rows: List[Dict[str, Any]],
        column_names: List[str],
        column_headers: List[str],
        get_record_child_callback: Optional[
            Callable[[str], Awaitable[Optional[ChildRecord]]]
        ] = None,
        get_user_child_callback: Optional[
            Callable[[str], Awaitable[Optional[ChildRecord]]]
        ] = None,
    ) -> Tuple[List[List[str]], List[Dict[str, str]], List[RelationsAndPeople]]:
        """
        Extract cell values from all rows and prepare data for LLM processing.
        Also extracts relation and people IDs for later resolution.

        Returns:
            Tuple of (cell_values_list, row_dicts_for_llm, relations_and_people_list)
            relations_and_people_list contains (relation_page_ids, people_user_ids) for each row
        """
        cell_values_list = []
        row_dicts = []
        relations_and_people_list = []

        for page in data_source_rows:
            page_properties = page.get("properties", {})

            # Extract relations and people IDs
            relation_page_ids, people_user_ids = self._extract_relations_and_people(page_properties)
            relations_and_people_list.append((relation_page_ids, people_user_ids))

            # Extract cell values for this row (with resolved names if callbacks provided)
            cell_values = []
            for col_name in column_names:
                prop = page_properties.get(col_name, {})
                cell_value = await self._extract_property_value_with_resolution(
                    prop, get_record_child_callback, get_user_child_callback
                )
                cell_values.append(cell_value)
            cell_values_list.append(cell_values)

            # Create dictionary with column headers as keys for LLM
            row_dict = {
                column_headers[i] if i < len(column_headers) else f"Column_{i+1}": cell_values[i]
                for i in range(len(cell_values))
            }
            row_dicts.append(row_dict)

        return cell_values_list, row_dicts, relations_and_people_list


    async def _create_data_row_blocks(
        self,
        blocks: List[Block],
        table_group: BlockGroup,
        data_source_rows: List[Dict[str, Any]],
        row_cell_values: List[List[str]],
        row_descriptions: List[str],
        delimiter: str,
        get_record_child_callback: Optional[Callable[[str], Awaitable[Optional[ChildRecord]]]] = None,
        get_user_child_callback: Optional[Callable[[str], Awaitable[Optional[ChildRecord]]]] = None,
        relations_and_people_list: Optional[List[Tuple[List[str], List[str]]]] = None,
    ) -> None:
        """
        Create TABLE_ROW blocks for all data rows and add them to blocks list.
        Mutates blocks and table_group.children in place.

        Args:
            blocks: List to append blocks to
            table_group: Table BlockGroup to add children to
            data_source_rows: Raw Notion page data for each row
            row_cell_values: Extracted cell values for each row
            row_descriptions: LLM-generated descriptions for each row
            delimiter: Delimiter for joining cell values
            get_record_child_callback: Optional callback to get ChildRecord for a record
            get_user_child_callback: Optional callback to get ChildRecord for a user
            relations_and_people_list: List of (relation_page_ids, people_user_ids) tuples for each row
        """
        for row_num, (page, cell_values) in enumerate(
            zip(data_source_rows, row_cell_values), start=2
        ):
            page_properties = page.get("properties", {})

            # Extract title property as source_name
            source_name = None
            for prop in page_properties.values():
                if prop.get("type") == "title":
                    title_arr = prop.get("title", [])
                    source_name = "".join([t.get("plain_text", "") for t in title_arr])
                    break

            # Use LLM description if available, otherwise delimiter-joined cells
            if row_descriptions and (row_num - 2) < len(row_descriptions):
                row_natural_language_text = row_descriptions[row_num - 2]
            else:
                row_natural_language_text = delimiter.join(cell_values)

            # Create row block
            row_block = Block(
                id=str(uuid4()),
                index=len(blocks),
                parent_index=0,
                type=BlockType.TABLE_ROW,
                data={
                    "row_natural_language_text": row_natural_language_text,
                    "row_number": row_num,
                    "row": json.dumps({
                        "cells": cell_values,
                        "source_name": source_name,
                        "page_id": page.get("id"),
                    }),
                    "cells": cell_values,
                },
                format=DataFormat.JSON,
                source_id=page.get("id"),
                source_creation_date=self._parse_timestamp(page.get("created_time")),
                source_update_date=self._parse_timestamp(page.get("last_edited_time")),
                source_name=source_name,
                weburl=page.get("url"),
                table_row_metadata=TableRowMetadata(
                    row_number=row_num,
                    is_header=False,
                ),
            )

            # Collect all child records (row page + relations + people)
            all_children_records = []

            # 1. Fetch the row page's own record
            if get_record_child_callback and page.get("id"):
                try:
                    row_page_record = await get_record_child_callback(page.get("id"))
                    if row_page_record:
                        all_children_records.append(row_page_record)
                except Exception as e:
                    self.logger.warning(f"Failed to fetch record info for row {page.get('id')}: {e}")

            # 2. Resolve relation pages (users are resolved in cells only, not stored in child_records)
            if relations_and_people_list and (row_num - 2) < len(relations_and_people_list):
                relation_page_ids, people_user_ids = relations_and_people_list[row_num - 2]

                # Resolve relation pages
                if relation_page_ids and get_record_child_callback:
                    for page_id in relation_page_ids:
                        try:
                            child_record = await get_record_child_callback(page_id)
                            if child_record:
                                all_children_records.append(child_record)
                        except Exception as e:
                            self.logger.warning(f"Failed to resolve relation page {page_id}: {e}")

                # Note: Users are resolved in cells (ID -> name) but not stored in child_records
                # The people_user_ids are used during cell value extraction to replace IDs with names

            # Populate children_records if we have any
            if all_children_records:
                if not row_block.table_row_metadata:
                    row_block.table_row_metadata = TableRowMetadata()
                row_block.table_row_metadata.children_records = all_children_records
                self.logger.debug(
                    f"📎 Row {row_num} has {len(all_children_records)} child record(s): "
                    f"{len([c for c in all_children_records if c.child_type == ChildType.RECORD])} records"
                )

            blocks.append(row_block)
            table_group.children.add_block_index(row_block.index)

    async def _extract_property_value_with_resolution(
        self,
        prop: Dict[str, Any],
        get_record_child_callback: Optional[
            Callable[[str], Awaitable[Optional[ChildRecord]]]
        ] = None,
        get_user_child_callback: Optional[
            Callable[[str], Awaitable[Optional[ChildRecord]]]
        ] = None,
    ) -> str:
        """
        Extract property value with resolution of relation pages and people to names.

        Args:
            prop: Notion property object
            get_record_child_callback: Optional callback to get ChildRecord for a record
            get_user_child_callback: Optional callback to get ChildRecord for a user

        Returns:
            String representation with resolved names
        """
        prop_type = prop.get("type", "")

        if prop_type == "relation":
            relations = prop.get("relation", [])
            if not relations:
                return ""

            if get_record_child_callback:
                # Resolve page titles from ChildRecord
                titles = []
                for rel in relations:
                    page_id = rel.get("id")
                    if page_id:
                        child_record = await get_record_child_callback(page_id)
                        title = child_record.child_name if child_record else page_id
                        titles.append(title)
                return ", ".join(titles)
            else:
                # Fallback to IDs
                return ", ".join([r.get("id", "") for r in relations if r.get("id")])

        elif prop_type == "people":
            people = prop.get("people", [])
            if not people:
                return ""

            if get_user_child_callback:
                # Resolve user names from ChildRecord
                names = []
                for person in people:
                    user_id = person.get("id")
                    if user_id:
                        child_record = await get_user_child_callback(user_id)
                        name = child_record.child_name if child_record else user_id
                        names.append(name)
                return ", ".join(names)
            else:
                # Fallback to IDs
                return ", ".join([p.get("id", "") for p in people if p.get("id")])

        elif prop_type == "created_by":
            user = prop.get("created_by", {})
            if not user:
                return ""

            user_id = user.get("id") if isinstance(user, dict) else None
            if not user_id:
                return ""

            if get_user_child_callback:
                # Resolve user name from ChildRecord
                child_record = await get_user_child_callback(user_id)
                return child_record.child_name if child_record else user_id
            else:
                # Fallback to ID or name from user object
                return user.get("name") or user_id

        elif prop_type == "last_edited_by":
            user = prop.get("last_edited_by", {})
            if not user:
                return ""

            user_id = user.get("id") if isinstance(user, dict) else None
            if not user_id:
                return ""

            if get_user_child_callback:
                # Resolve user name from ChildRecord
                child_record = await get_user_child_callback(user_id)
                return child_record.child_name if child_record else user_id
            else:
                # Fallback to ID or name from user object
                return user.get("name") or user_id

        elif prop_type == "rollup":
            rollup = prop.get("rollup", {})
            rollup_type = rollup.get("type", "")
            if rollup_type == "array":
                arr = rollup.get("array", [])
                values = []
                for item in arr:
                    if isinstance(item, dict):
                        item_type = item.get("type", "")
                        if item_type == "people" and get_user_child_callback:
                            # Handle people in rollup
                            people_list = item.get("people", [])
                            people_names = []
                            for person in people_list:
                                user_id = person.get("id")
                                if user_id:
                                    child_record = await get_user_child_callback(user_id)
                                    name = child_record.child_name if child_record else user_id
                                    people_names.append(name)
                            if people_names:
                                values.append(", ".join(people_names))
                        elif item_type == "relation" and get_record_child_callback:
                            # Handle relations in rollup
                            rel_id = item.get("id")
                            if rel_id:
                                child_record = await get_record_child_callback(rel_id)
                                title = child_record.child_name if child_record else rel_id
                                values.append(title)
                        else:
                            # Fallback to recursive extraction
                            value = self._extract_property_value(item)
                            if value:
                                values.append(value)
                return ", ".join(filter(None, values))
            else:
                # For non-array rollups, use regular extraction
                return self._extract_property_value(prop)
        else:
            # For all other types, use regular extraction
            return self._extract_property_value(prop)

    def _extract_property_value(self, prop: Dict[str, Any]) -> str:
        """
        Extract a displayable value from a Notion property.

        Handles all standard Notion property types and converts them to
        markdown-friendly text strings.

        Args:
            prop: Notion property object with type and value

        Returns:
            String representation of the property value
        """
        prop_type = prop.get("type", "")

        try:
            if prop_type == "title":
                title_arr = prop.get("title", [])
                return "".join([t.get("plain_text", "") for t in title_arr])

            elif prop_type == "rich_text":
                rich_text_arr = prop.get("rich_text", [])
                return "".join([t.get("plain_text", "") for t in rich_text_arr])

            elif prop_type == "number":
                num = prop.get("number")
                return str(num) if num is not None else ""

            elif prop_type == "select":
                select = prop.get("select")
                return select.get("name", "") if select else ""

            elif prop_type == "multi_select":
                options = prop.get("multi_select", [])
                return ", ".join([opt.get("name", "") for opt in options])

            elif prop_type == "status":
                status = prop.get("status")
                return status.get("name", "") if status else ""

            elif prop_type == "date":
                date_obj = prop.get("date")
                if date_obj:
                    start = date_obj.get("start", "")
                    end = date_obj.get("end", "")
                    return f"{start} - {end}" if end else start
                return ""

            elif prop_type == "people":
                people = prop.get("people", [])
                # Return user IDs since we may not have names
                return ", ".join([p.get("id", "") for p in people])

            elif prop_type == "relation":
                relations = prop.get("relation", [])
                return ", ".join([r.get("id", "") for r in relations])

            elif prop_type == "checkbox":
                return "✓" if prop.get("checkbox") else "✗"

            elif prop_type == "url":
                return prop.get("url", "") or ""

            elif prop_type == "email":
                return prop.get("email", "") or ""

            elif prop_type == "phone_number":
                return prop.get("phone_number", "") or ""

            elif prop_type == "formula":
                formula = prop.get("formula", {})
                formula_type = formula.get("type", "")
                if formula_type == "string":
                    return formula.get("string", "") or ""
                elif formula_type == "number":
                    num = formula.get("number")
                    return str(num) if num is not None else ""
                elif formula_type == "boolean":
                    return "✓" if formula.get("boolean") else "✗"
                elif formula_type == "date":
                    date_obj = formula.get("date")
                    return date_obj.get("start", "") if date_obj else ""
                return ""

            elif prop_type == "rollup":
                rollup = prop.get("rollup", {})
                rollup_type = rollup.get("type", "")
                if rollup_type == "number":
                    num = rollup.get("number")
                    return str(num) if num is not None else ""
                elif rollup_type == "date":
                    date_obj = rollup.get("date")
                    if date_obj:
                        start, end = date_obj.get("start", ""), date_obj.get("end")
                        return f"{start} - {end}" if end else start
                    return ""
                elif rollup_type == "array":
                    # For arrays, recursively extract values
                    arr = rollup.get("array", [])
                    values = [self._extract_property_value(item) for item in arr]
                    return ", ".join(filter(None, values))
                # "incomplete" / "unsupported": Notion could not compute it, so there is no value to show
                return ""

            elif prop_type == "created_time":
                return prop.get("created_time", "") or ""

            elif prop_type == "created_by":
                user = prop.get("created_by", {})
                return user.get("id", "")

            elif prop_type == "last_edited_time":
                return prop.get("last_edited_time", "") or ""

            elif prop_type == "last_edited_by":
                user = prop.get("last_edited_by", {})
                return user.get("id", "")

            elif prop_type == "files":
                files = prop.get("files", [])
                file_names = []
                for f in files:
                    file_names.append(f.get("name", "") or f.get("external", {}).get("url", ""))
                return ", ".join(filter(None, file_names))

            elif prop_type == "unique_id":
                uid = prop.get("unique_id") or {}
                number = uid.get("number")
                if number is None:
                    return ""
                return f"{uid['prefix']}-{number}" if uid.get("prefix") else str(number)

            elif prop_type == "verification":
                verification = prop.get("verification") or {}
                return verification.get("state", "") or ""

            elif prop_type == "button":
                return ""  # an action, not data

            else:
                # Unknown type: only a plain scalar is shown; a structure would come out as a Python repr
                value = prop.get(prop_type)
                return str(value) if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""

        except Exception as e:
            self.logger.debug(f"Error extracting property value for type {prop_type}: {e}")
            return ""

    def _generate_data_source_markdown(
        self,
        column_names: List[str],
        data_source_rows: List[Dict[str, Any]],
        cell_values: list[list[str]] | None = None,
    ) -> str:
        """
        Generate markdown table from data source rows.

        Args:
            column_names: List of column names
            data_source_rows: List of row data from Notion API
            cell_values: the rows' cells with people and relations resolved to names, as the table rows
                show them; without them the cells are read from the raw properties (ids)

        Returns:
            Markdown table string
        """
        if not column_names:
            return ""

        lines = []

        # Header row
        escaped_headers = [col.replace("|", "\\|") for col in column_names]
        lines.append("| " + " | ".join(escaped_headers) + " |")
        lines.append("|" + "|".join([" --- " for _ in column_names]) + "|")

        # Data rows (limit to first 100 for performance)
        for n, page in enumerate(data_source_rows[:100]):
            page_properties = page.get("properties", {})
            row = []
            for i, col_name in enumerate(column_names):
                if cell_values is not None and n < len(cell_values) and i < len(cell_values[n]):
                    cell_value = str(cell_values[n][i])
                else:
                    cell_value = self._extract_property_value(page_properties.get(col_name, {}))
                # Escape pipes and limit cell length
                row.append(cell_value.replace("|", "\\|")[:200])
            lines.append("| " + " | ".join(row) + " |")

        if len(data_source_rows) > self.MAX_DATA_SOURCE_ROWS_DISPLAY:
            lines.append(f"| ... ({len(data_source_rows) - self.MAX_DATA_SOURCE_ROWS_DISPLAY} more rows) |")

        return "\n".join(lines)

    # ============================================================================
    # Special Block Parsers
    # ============================================================================

    async def _parse_equation(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """Parse equation block."""
        expression = type_data.get("expression", "")

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.EQUATION,
            format=DataFormat.TXT,
            data=f"$${expression}$$",
            code_metadata=CodeMetadata(
                language="latex",
                is_executable=False,
            ),
            source_id=notion_block.get("id"),
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
        )

    async def _parse_breadcrumb(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Optional[Block]:
        """
        Parse breadcrumb block (skip - navigation only).

        Breadcrumbs are navigation elements and don't contain meaningful content
        for indexing purposes.
        """
        return None

    async def _parse_table_of_contents(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Optional[Block]:
        """
        Parse table_of_contents block (skip - generated content).

        Table of contents is auto-generated and doesn't need to be indexed
        as it would be redundant with the actual headings.
        """
        return None

    async def _parse_link_to_page(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Block:
        """
        Parse link_to_page block.

        Notion's link_to_page can reference either a page or a database.
        Creates a CHILD_RECORD block that will be resolved to the actual page/database record.
        """
        link_type = type_data.get("type", "page_id")
        target_id = ""
        record_type = "WEBPAGE"
        reference_type = "link_to_page"

        if link_type == "page_id":
            target_id = type_data.get("page_id", "")
            record_type = "WEBPAGE"
            reference_type = "link_to_page"
        elif link_type == "database_id":
            target_id = type_data.get("database_id", "")
            record_type = "DATASOURCE"
            reference_type = "link_to_database"
        else:
            # Fallback: try both
            target_id = type_data.get("page_id") or type_data.get("database_id", "")
            if type_data.get("page_id"):
                record_type = "WEBPAGE"
                reference_type = "link_to_page"
            elif type_data.get("database_id"):
                record_type = "DATASOURCE"
                reference_type = "link_to_database"

        # Use a placeholder title - will be resolved when child record is fetched
        placeholder_title = f"{'Page' if record_type == 'WEBPAGE' else 'Database'} {target_id[:8] if target_id else 'Unknown'}"

        return Block(
            id=str(uuid4()),
            index=block_index,
            parent_index=parent_group_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT,
            data=placeholder_title,
            source_name=placeholder_title,
            source_id=target_id,  # Important: source_id should be the target (page_id or database_id), not the block id
            source_type=reference_type,
            name=record_type,
            weburl=self._normalize_url(
                self._construct_block_url(parent_page_url, notion_block.get("id"))
            ),
            source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
            source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
            # Table row metadata will be populated by _resolve_child_reference_blocks
            table_row_metadata=None,
        )

    # ============================================================================
    # Fallback Parser
    # ============================================================================

    async def _parse_unknown(
        self,
        notion_block: Dict[str, Any],
        type_data: Dict[str, Any],
        parent_group_index: Optional[int],
        block_index: int,
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
    ) -> Optional[Block]:
        """
        Fallback parser for unknown block types.
        Attempts to extract any text content gracefully.

        Logs the full type_data for debugging when new block types are encountered.
        """
        block_type = notion_block.get("type", "unknown")
        block_id = notion_block.get("id", "")

        # Log with full type_data for debugging future block types
        type_data_json = json.dumps(type_data, default=str, ensure_ascii=False)
        self.logger.warning(
            f"Unknown Notion block type: {block_type} (id: {block_id}), "
            f"attempting graceful parsing. Type data: {type_data_json}"
        )

        # Try to find any rich_text fields
        if isinstance(type_data, dict):
            for key in ["rich_text", "text", "content"]:
                if key in type_data:
                    rich_text = type_data[key]
                    if isinstance(rich_text, list):
                        text = self.extract_rich_text(rich_text)
                        if text:
                            return Block(
                                id=str(uuid4()),
                                index=block_index,
                                parent_index=parent_group_index,
                                type=BlockType.TEXT,
                                format=DataFormat.MARKDOWN,
                                data=text,
                                source_id=block_id,
                                weburl=self._normalize_url(
                                    self._construct_block_url(parent_page_url, block_id)
                                ),
                                source_creation_date=self._parse_timestamp(notion_block.get("created_time")),
                                source_update_date=self._parse_timestamp(notion_block.get("last_edited_time")),
                            )

        # If no text found, return None (skip block)
        self.logger.debug(f"Skipping unknown block {block_id} - no extractable text content")
        return None

    # ============================================================================
    # Helper Methods
    # ============================================================================

    def _parse_timestamp(self, timestamp_str: Optional[str]) -> Optional[datetime]:
        """Parse Notion timestamp string to datetime object."""
        if not timestamp_str:
            return None

        try:
            # Notion timestamps are ISO 8601 format: "2025-12-15T09:52:00.000Z"
            return datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
        except Exception:
            return None

    # ============================================================================
    # Post-Processing Methods
    # ============================================================================

    def post_process_blocks(self, blocks: List[Block], block_groups: List[BlockGroup]) -> None:
        """
        Post-process blocks container: finalize indices, calculate indent levels, fix numbering, and group list items.

        This method handles all synchronous post-processing tasks that don't require async operations:
        - Finalize block and group indices
        - Update table row metadata (row numbers and header flags)
        - Calculate actual indent levels from block hierarchy
        - Fix numbered list item numbering (replace placeholder "1." with correct numbers)
        - Group consecutive list items into BlockGroups

        Args:
            blocks: List of blocks (modified in-place)
            block_groups: List of block groups (modified in-place)
        """
        # Finalize indices and table row metadata
        self._finalize_indices_and_metadata(blocks, block_groups)

        # Calculate actual indent levels from block hierarchy
        self._calculate_list_indent_levels(blocks, block_groups)

        # Fix numbered list item numbering
        self._fix_numbered_list_numbering(blocks, block_groups)

        # Group consecutive list items into BlockGroups
        self._group_list_items(blocks, block_groups)

    def _finalize_indices_and_metadata(
        self,
        blocks: List[Block],
        block_groups: List[BlockGroup]
    ) -> None:
        """
        Helper to clean up indices and table rows after recursion finishes.

        Updates final indices and sets table row header flags based on table metadata.

        Args:
            blocks: List of all blocks
            block_groups: List of all block groups
        """
        # Update final indices (defensive, though append order usually suffices)
        for i, block in enumerate(blocks):
            block.index = i

        for i, group in enumerate(block_groups):
            group.index = i

        # Update table row metadata with correct row numbers and header flags
        # Group table rows by their parent table
        table_row_counts: Dict[int, int] = {}
        table_header_flags: Dict[int, bool] = {}  # Track which tables have headers

        # First pass: Identify tables with headers
        for group in block_groups:
            if group.type == GroupType.TABLE and group.table_metadata:
                if group.table_metadata.has_header:
                    table_header_flags[group.index] = True

        # Second pass: Update row numbers, header flags, and table cell counts
        for block in blocks:
            if block.type == BlockType.TABLE_ROW and block.parent_index is not None:
                table_index = block.parent_index

                # Initialize counter for this table if needed
                if table_index not in table_row_counts:
                    table_row_counts[table_index] = 0

                # Update row number (1-based) on metadata and data payload
                if block.table_row_metadata:
                    table_row_counts[table_index] += 1
                    row_number = table_row_counts[table_index]
                    block.table_row_metadata.row_number = row_number
                    if isinstance(block.data, dict):
                        block.data["row_number"] = row_number

                    # Set header flag if this is the first row and table has headers
                    if row_number == 1 and table_header_flags.get(table_index, False):
                        block.table_row_metadata.is_header = True

        # Fill num_of_rows / num_of_cells now that row counts are known
        for group in block_groups:
            if group.type != GroupType.TABLE or not group.table_metadata:
                continue
            row_count = table_row_counts.get(group.index, 0)
            group.table_metadata.num_of_rows = row_count
            cols = group.table_metadata.num_of_cols
            if cols is not None and row_count:
                group.table_metadata.num_of_cells = row_count * cols
            elif cols is not None and not row_count:
                group.table_metadata.num_of_cells = 0

    @staticmethod
    def _owns(group: BlockGroup, block: Block) -> bool:
        """A wrapper group made for a block with children (the block is its first child)."""
        return (group.type == GroupType.TEXT_SECTION and block.source_id is not None
                and group.source_group_id == block.source_id)

    def _container(self, block: Block, block_groups: list[BlockGroup]) -> int | None:
        """The group a block sits in among its siblings: a block with children sits in the group of its
        wrapper, not in the wrapper (which also holds its children)."""
        parent = block.parent_index
        if parent is not None and parent < len(block_groups) and self._owns(block_groups[parent], block):
            return block_groups[parent].parent_index
        return parent

    @staticmethod
    def _lists_ended_by(
        container: int | None, block_groups: list[BlockGroup], list_items: set[str]
    ) -> list[int | None]:
        """The containers whose list a block in `container` ends: a block inside a table, column list or
        other group ends the list that group sits in, though the group puts no block of its own there.
        A list item's wrapper (a nested list) and a list group do not end it."""
        ended: list[int | None] = []
        group_idx, seen = container, set()
        while group_idx is not None and group_idx < len(block_groups) and group_idx not in seen:
            seen.add(group_idx)
            group = block_groups[group_idx]
            in_list = group.type in (GroupType.LIST, GroupType.ORDERED_LIST) or (
                group.type == GroupType.TEXT_SECTION and group.source_group_id in list_items
            )
            if not in_list:
                ended.append(group.parent_index)
            group_idx = group.parent_index
        return ended

    def _calculate_list_indent_levels(self, blocks: list[Block], block_groups: list[BlockGroup]) -> None:
        """
        Indent level of each list item: the number of list items it is nested under.

        A list item with children is the first child of a wrapper group that also holds its children, so a
        child item's nesting is the list-item wrappers above it, not counting its own.
        """
        list_items = {b.source_id for b in blocks if b.list_metadata and b.source_id}
        for block in blocks:
            if not block.list_metadata:
                continue
            indent, seen = 0, set()
            group_idx = block.parent_index
            while group_idx is not None and group_idx < len(block_groups) and group_idx not in seen:
                seen.add(group_idx)
                group = block_groups[group_idx]
                if (group.type == GroupType.TEXT_SECTION and group.source_group_id in list_items
                        and group.source_group_id != block.source_id):
                    indent += 1
                group_idx = group.parent_index
            block.list_metadata.indent_level = indent

    def _fix_numbered_list_numbering(self, blocks: list[Block], block_groups: list[BlockGroup] | None = None) -> None:
        """
        Number numbered list items 1, 2, 3, ... among their siblings: per container, so a nested list
        starts again at 1 and its parent list continues after it. Any other block in the same container
        ends the list, as does a group there (a table, a column list) through the blocks inside it.
        """
        groups = block_groups or []
        list_items = {b.source_id for b in blocks if b.list_metadata and b.source_id}
        counters: dict[int | None, int] = {}
        for block in blocks:
            container = self._container(block, groups)
            for ended in self._lists_ended_by(container, groups, list_items):
                counters.pop(ended, None)
            if not (block.list_metadata and block.list_metadata.list_style == "numbered"):
                counters.pop(container, None)
                continue
            counters[container] = counters.get(container, 0) + 1
            if isinstance(block.data, str):
                # "1. text", "1.", "1.  text": the parser numbers every item 1.
                block.data = re.sub(r'^1\.\s*', f'{counters[container]}. ', block.data, count=1)

    def _group_list_items(self, blocks: list[Block], block_groups: list[BlockGroup]) -> None:
        """
        Group each run of list items of one style that are siblings in one container into a list BlockGroup.
        A run ends at any other block in that container, or at a group in it (a table, a column list); blocks
        in a nested list or another column do not end it, and never join it.
        """
        list_items = {b.source_id for b in blocks if b.list_metadata and b.source_id}
        runs: dict[int | None, tuple[str, list[int]]] = {}
        for i, block in enumerate(blocks):
            container = self._container(block, block_groups)
            for ended in self._lists_ended_by(container, block_groups, list_items):
                if ended in runs:
                    style, members = runs.pop(ended)
                    self._create_list_group(blocks, block_groups, members, style, ended)
            style = block.list_metadata.list_style if block.list_metadata else None
            run = runs.get(container)
            if run is not None and (style is None or run[0] != style):
                self._create_list_group(blocks, block_groups, run[1], run[0], container)
                del runs[container]
                run = None
            if style is not None:
                if run is None:
                    runs[container] = (style, [i])
                else:
                    run[1].append(i)
        for container, (style, members) in runs.items():
            self._create_list_group(blocks, block_groups, members, style, container)

    def _create_list_group(
        self,
        blocks: list[Block],
        block_groups: list[BlockGroup],
        group_block_indices: list[int],
        list_style: str,
        container: int | None = None,
    ) -> None:
        """A list BlockGroup in `container` for a run of sibling items. An item with children enters the list
        with its wrapper; the container then holds the list instead of the items, so nothing has two parents."""
        if not group_block_indices:
            return
        group_index = len(block_groups)
        group_children = BlockGroupChildren()
        moved_blocks: set[int] = set()
        moved_groups: set[int] = set()
        for idx in group_block_indices:
            block = blocks[idx]
            parent = block.parent_index
            if parent is not None and parent < len(block_groups) and self._owns(block_groups[parent], block):
                group_children.add_block_group_index(parent)
                block_groups[parent].parent_index = group_index
                moved_groups.add(parent)
            else:
                group_children.add_block_index(idx)
                block.parent_index = group_index
                moved_blocks.add(idx)
        block_groups.append(BlockGroup(
            index=group_index,
            parent_index=container,
            type=GroupType.ORDERED_LIST if list_style == "numbered" else GroupType.LIST,
            children=group_children,
            list_metadata=blocks[group_block_indices[0]].list_metadata,
        ))
        if container is not None and container < len(block_groups) and block_groups[container].children:
            old = block_groups[container].children
            rebuilt = BlockGroupChildren()
            for r in old.block_ranges:
                for i in range(r.start, r.end + 1):
                    if i not in moved_blocks:
                        rebuilt.add_block_index(i)
            for r in old.block_group_ranges:
                for i in range(r.start, r.end + 1):
                    if i not in moved_groups:
                        rebuilt.add_block_group_index(i)
            rebuilt.add_block_group_index(group_index)
            block_groups[container].children = rebuilt

    def _convert_indices_to_block_group_children(
        self,
        indices: Optional[List[BlockContainerIndex]]
    ) -> Optional[BlockGroupChildren]:
        """
        Convert List[BlockContainerIndex] to BlockGroupChildren.

        Args:
            indices: List of BlockContainerIndex objects or None

        Returns:
            BlockGroupChildren object or None if indices is empty/None
        """
        if not indices:
            return None

        children = BlockGroupChildren()
        for idx in indices:
            if idx.block_index is not None:
                children.add_block_index(idx.block_index)
            if idx.block_group_index is not None:
                children.add_block_group_index(idx.block_group_index)

        # Return None if empty (for cleaner JSON)
        if not children.block_ranges and not children.block_group_ranges:
            return None

        return children

    # ============================================================================
    # Comment Parsing Methods
    # ============================================================================

    @staticmethod
    def parse_notion_timestamp(timestamp_str: Optional[str]) -> Optional[datetime]:
        """
        Parse Notion ISO timestamp string to datetime.

        Args:
            timestamp_str: ISO 8601 timestamp string from Notion API

        Returns:
            datetime object or None if parsing fails
        """
        if not timestamp_str:
            return None
        try:
            return datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
        except Exception:
            return None

    def parse_notion_comment_to_block_comment(
        self,
        notion_comment: Dict[str, Any],
        author_name: Optional[str] = None,
        quoted_text: Optional[str] = None,
        comment_attachments: Optional[List[CommentAttachment]] = None,
        page_url: Optional[str] = None,
    ) -> Optional[BlockComment]:
        """
        Parse Notion comment data into BlockComment object.

        This is a synchronous parsing method. Async operations (user lookups, FileRecord creation)
        should be handled by the connector before calling this method.

        Args:
            notion_comment: Raw comment data from Notion API
            author_name: Author's display name (resolved by connector via async user lookup)
            quoted_text: The text that was commented on (for block-level comments)
            comment_attachments: List of CommentAttachment objects (created from FileRecords by connector)
            page_url: The page's URL; the comment then links to its discussion there

        Returns:
            BlockComment object or None if parsing fails
        """
        try:
            comment_id = notion_comment.get("id")
            if not comment_id:
                return None

            # Extract comment text
            rich_text = notion_comment.get("rich_text", [])
            comment_text = self.extract_rich_text(rich_text, plain_text=True)

            # Extract author ID
            created_by = notion_comment.get("created_by", {})
            author_id = created_by.get("id", "") if isinstance(created_by, dict) else ""

            # Parse timestamps
            created_at = self.parse_notion_timestamp(notion_comment.get("created_time"))
            updated_at = self.parse_notion_timestamp(notion_comment.get("last_edited_time"))

            # Extract discussion_id for threading
            discussion_id = notion_comment.get("discussion_id")

            # Create BlockComment
            return BlockComment(
                text=comment_text or "",
                format=DataFormat.TXT,
                author_id=author_id,
                author_name=author_name,
                thread_id=discussion_id,
                resolution_status=None,  # Notion doesn't provide resolution status
                weburl=self.discussion_url(page_url, discussion_id),
                created_at=created_at,
                updated_at=updated_at,
                attachments=comment_attachments,
                quoted_text=quoted_text
            )

        except Exception as e:
            self.logger.warning(f"Failed to parse Notion comment: {e}")
            return None

    @staticmethod
    def discussion_url(page_url: Optional[str], discussion_id: Optional[str]) -> Optional[str]:
        """A link that opens the page at the discussion: Notion's "Copy link to discussion" form,
        ``<page url>?d=<discussion id without dashes>`` (not verified in a browser). None without a page URL."""
        if not page_url or not discussion_id:
            return None
        base = page_url.split("#", 1)[0]
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}d={discussion_id.replace('-', '')}"

    def create_comment_group(
        self,
        block_comment: BlockComment,
        group_index: int,
        parent_group_index: Optional[int],
        source_id: str,
        attachment_block_indices: Optional[List[BlockContainerIndex]] = None
    ) -> BlockGroup:
        """
        Create a COMMENT BlockGroup from a BlockComment object.

        Uses GroupType.TEXT_SECTION with GroupSubType.COMMENT.
        Stores comment data in the group's data field.
        Can contain CHILD_RECORD blocks for attachments as children.

        Args:
            block_comment: BlockComment object with comment data
            group_index: Index for the new BlockGroup
            parent_group_index: Index of parent BlockGroup (COMMENT_THREAD)
            source_id: Notion comment ID
            attachment_block_indices: Optional list of BlockContainerIndex for attachment blocks

        Returns:
            BlockGroup object with type TEXT_SECTION and sub_type COMMENT
        """
        # Store full BlockComment data in the data field
        comment_data = {
            "text": block_comment.text,
            "format": block_comment.format.value if block_comment.format else DataFormat.TXT.value,
            "author_id": block_comment.author_id,
            "author_name": block_comment.author_name,
            "thread_id": block_comment.thread_id,
            "resolution_status": block_comment.resolution_status,
            "attachments": [
                {"name": att.name, "id": att.id}
                for att in (block_comment.attachments or [])
            ] if block_comment.attachments else None,
            "quoted_text": block_comment.quoted_text,
        }

        return BlockGroup(
            id=str(uuid4()),
            index=group_index,
            parent_index=parent_group_index,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.COMMENT,
            source_group_id=source_id,
            name=block_comment.author_name or "Comment",  # Store author name in name field
            data=comment_data,
            format=DataFormat.JSON,  # Data is JSON-structured
            description=f"Comment by {block_comment.author_name or 'Unknown'}",
            children=self._convert_indices_to_block_group_children(attachment_block_indices) if attachment_block_indices else None,
            weburl=block_comment.weburl,
        )

    def create_comment_thread_group(
        self,
        discussion_id: str,
        group_index: int,
        comment_group_indices: List[BlockContainerIndex]
    ) -> BlockGroup:
        """
        Create a COMMENT_THREAD BlockGroup for page-level comments.

        Uses GroupType.TEXT_SECTION with GroupSubType.COMMENT_THREAD.

        Args:
            discussion_id: Notion discussion_id (thread identifier)
            group_index: Index for the new BlockGroup
            comment_group_indices: List of BlockContainerIndex for comment BlockGroups in this thread

        Returns:
            BlockGroup object with type TEXT_SECTION and sub_type COMMENT_THREAD
        """
        return BlockGroup(
            id=str(uuid4()),
            index=group_index,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.COMMENT_THREAD,
            source_group_id=discussion_id,
            description=f"Comment thread ({len(comment_group_indices)} comments)",
            children=self._convert_indices_to_block_group_children(comment_group_indices)
        )

