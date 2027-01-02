import asyncio
import base64
import bisect
import functools
import html
import logging
import math
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from itertools import groupby
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from jinja2 import Template

from app.agents.actions.knowledge_graph.location import LOCATION_GROUP_IDS_KEY
from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames, RecordRelations
from app.config.constants.service import config_node_constants
from app.connectors.core.base.source_metadata import (
    prepare_shown_fields,
    shown_edition_fields,
    source_metadata,
)
from app.connectors.core.base.version_time import note_version_time_demand
from app.connectors.sources.atlassian.jira.enrichment.record_identifiers import (
    is_jira_ticket_record,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.blocks import (
    BlockType,
    GroupType,
    SemanticMetadata,
    group_caption,
    summary_with_captions,
)
from app.models.citation_source import is_live_record_id, live_citation_metadata
from app.models.entities import (
    EDITION_FIELDS_KEY,
    CodeFileRecord,
    Connectors,
    DealRecord,
    FileRecord,
    LinkPublicStatus,
    LinkRecord,
    MailRecord,
    MeetingRecord,
    MessageRecord,
    OriginTypes,
    ProjectRecord,
    PullRequestRecord,
    Record,
    RecordType,
    TicketRecord,
    clean_edition_fields,
    edition_fields_of,
    held_name,
    hides_web_url,
    learn_app_types,
    link_source_of,
    parsed_connector,
    shown_web_url,
)
from app.models.source_dates import (
    SOURCE_TIMESTAMP_ORIGIN_FIELD,
    SOURCE_VERSION_PENDING_FIELD,
    SOURCE_VERSION_REVISION_FIELD,
    SOURCE_VERSION_TIME_FIELD,
    STATED_DOCUMENT_TIMESTAMP_FIELD,
    epoch_ms,
    stated_day_ms,
)
from app.modules.agents.privacy.ledger import note_named, note_shown
from app.modules.artifacts.reader import RecordArtifactReader, record_artifact_reader
from app.modules.qna.prompt_templates import (
    agent_block_group_prompt,
    block_group_prompt,
    qna_prompt_context,
    qna_prompt_simple,
    table_prompt,
)
from app.modules.reconciliation.service import ReconciliationMetadata
from app.modules.transformers.blob_storage import BlobStorage
from app.modules.transformers.code_units import RESIDUE_UNIT_KIND
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.vector_db.collection_registry import CollectionRegistry  # noqa: TC001
from app.services.vector_db.filters import org_for_filter
from app.services.vector_db.strategy import QueryContext
from app.utils.block_headings import hit_sub_type
from app.utils.citation_fields import (
    CHAT_SOURCE_KIND,
    CONTENT_REVISION,
    citation_fields,
    is_chat_record,
    mark_fetched,
    rfc3339,
)
from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY, gather_with_concurrency
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.image_utils import get_extension_from_mimetype
from app.utils.jinja_templates import compiled_template, one_line
from app.utils.logger import create_logger
from app.utils.text_fragments import (  # noqa: F401  (re-exported for existing importers)
    FRAGMENT_DIRECTIVE_DELIMITER,
    TEXT_FRAGMENT_DIRECTIVE_PREFIX,
    SourceFormat,
    build_text_fragment_url,
)
from app.utils.user_lookup import get_caller_user

valid_group_labels = [
        GroupType.LIST.value,
        GroupType.ORDERED_LIST.value,
        GroupType.FORM_AREA.value,
        GroupType.INLINE.value,
        GroupType.KEY_VALUE_AREA.value,
        GroupType.TEXT_SECTION.value,
        GroupType.CODE.value,
        GroupType.CONVERSATION.value
    ]

from app.modules.retrieval import degraded_notice  # noqa: E402
from app.modules.transformers.blob_storage import StorageDocumentNotFoundError  # noqa: E402
from app.utils.error_class import error_text, log_failure  # noqa: E402
from app.utils.record_block_selection import (  # noqa: E402
    API_READ_HINTS,
    BLOCK_RENDER_OVERHEAD,
    FETCH_RECORD_HINTS,
    RECORD_CLOSE,
    ReadHints,
    block_positions,
    continuation_hint,
    describe_gaps,
    estimate_block_chars,
    grouped_row_indexes,
    no_fit_hint,
    record_trailer_reserve,
    selection_hint,
)
from app.utils.render_budget import RenderBudget  # noqa: E402
from app.utils.slack_replies import corrected_has_replies, replies_note  # noqa: E402
from app.utils.text_fragments.cache import TtlCache  # noqa: E402

# Larger than any record: what a caller that passes no budget gets, so its
# rendering is bounded only by `max_blocks` exactly as it was before budgets
# existed.
_UNBOUNDED_RENDER_CHARS = 1 << 40


def _renderable_block_indices(record: dict[str, Any]) -> list[int]:
    """Top-level block indices in document order — fragments belong to their
    container and are rendered through it."""
    containers = record.get("block_containers") or {}
    blocks = containers.get("blocks", []) if isinstance(containers, dict) else []
    return sorted(
        b.get("index", 0)
        for b in blocks
        if isinstance(b, dict) and b.get("parent_block_index") is None
    )


# Re-exported from `image_admission`, which owns the image-selection rules;
# this module is where the codebase has always imported them from.
from app.utils.image_admission import (  # noqa: E402
    MAX_IMAGES_IN_CONVERSATION,
    DegradeReason,
    ImageAdmission,
    ImageBudget,
    ImageCandidate,
    ImageOrigin,
)


def image_dict_to_part(image: dict[str, Any]) -> Any | None:  # noqa: ANN401
    """Convert a `collected_images` entry (`{"image_url": {"url": ...}, ...}`)
    into an `ImagePart` for a multipart `ToolOutput`/`UserMessage`. Shared by
    every tool (`retrieval.py`, `citations.py`) and hook
    (`attachment_resolver.py`'s `shape_image_injection`) that needs to hand collected images to
    the agent loop, so the dict-to-Part conversion lives in exactly one
    place. Local import avoids a module-level dependency from this
    low-level formatting module onto `agent_loop_lib`.
    """
    from app.agent_loop_lib.core.messages import ImagePart, ImageSource

    image_url = image.get("image_url") or {}
    url = image_url.get("url", "") if isinstance(image_url, dict) else str(image_url)
    if not url:
        return None
    # A `data:` URI must become a real base64 source, not a `type="url"` one
    # carrying the whole URI: Anthropic's image block takes `source.url` only
    # for a fetchable http(s) URL and rejects a data URI there, so collapsing
    # both cases into "url" made every collected image a 400 on that provider.
    # The OpenAI-family formatters rebuild the same data URI via
    # `image_data_url()`, so they are unaffected by the split.
    if url.startswith("data:"):
        header, _, payload = url[len("data:"):].partition(",")
        if payload and ";base64" in header.lower():
            from app.utils.image_utils import read_image_dimensions

            media_type = header.split(";", 1)[0] or None
            # Measured once, here, so `count_tokens` can size the image on
            # every later shaper pass without decoding anything.
            dimensions = read_image_dimensions(url) or (None, None)
            return ImagePart(
                source=ImageSource(type="base64", media_type=media_type, data=payload),
                width=dimensions[0],
                height=dimensions[1],
            )
    return ImagePart(source=ImageSource(type="url", data=url))



def group_child_results(doc: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Children of a *group* flattened-result, or None when it is not a group.

    `block_type` alone cannot tell the two apart: GroupType.CODE and
    BlockType.CODE are both the string "code", so a code block and a code group
    carry the same label. Only a group's content is a ``(summary, children)``
    pair, so the shape is the reliable test -- keying off the label alone
    unpacks a leaf's source string character by character.

    None and [] are distinct on purpose: None means "treat this as a leaf",
    while [] means "a group that contributed nothing", which must stay skipped.
    """
    content = doc.get("content")
    if isinstance(content, tuple) and len(content) == 2:
        children = content[1]
        return children if isinstance(children, list) else []
    return None

def _safe_stringify_content(value: Any) -> str:  # noqa: ANN401
    """Convert citation content to string without raising.

    A code block's ``data`` is a dict; stringifying it whole would put the
    BM25 ``subtokens`` padding in front of the model as a Python repr, so the
    source text is unwrapped first.
    """
    if isinstance(value, dict) and "text" in value:
        value = value.get("text") or ""
    try:
        return str(value)
    except Exception as exc:
        logger.warning("Failed to cast citation content to string: %s", error_text(exc))
        return ""


def block_qualified_name(block: dict[str, Any]) -> str:
    """Qualified name of a code block, or "" for anything else."""
    meta = block.get("code_metadata")
    if not isinstance(meta, dict):
        return ""
    return meta.get("qualified_name") or ""


def format_code_locator(file_path: str, qualified_name: str) -> str:
    """`path#qualified_name` — human-readable locator for a code block."""
    if file_path and qualified_name:
        return f"{file_path}#{qualified_name}"
    return file_path or qualified_name or ""

def build_block_web_url(frontend_url: str, record_id: str, block_index: int) -> str:
    """Construct a block-level preview URL: {frontend_url}/record/{record_id}/preview#blockIndex={block_index}"""
    base = frontend_url.rstrip("/") if frontend_url else ""
    return f"{base}/record/{record_id}/preview#blockIndex={block_index}"


def build_record_page_web_url(frontend_url: str, record_id: str) -> str:
    """Construct the record landing URL for metadata/header fields (Summary, Topics, etc.)."""
    base = frontend_url.rstrip("/") if frontend_url else ""
    if not base or not record_id:
        return ""
    return f"{base}/record/{record_id}"


def table_summary_text(group_data: object, captions: list[str] | None = None) -> str:
    """A table's summary as the model reads it: led by its DDL for a SQL table,
    and by any of *captions* the summary lacks."""
    if not isinstance(group_data, dict):
        return summary_with_captions("", captions)
    summary = summary_with_captions(group_data.get("table_summary", "") or "", captions)
    ddl = group_data.get("ddl", "") or ""
    return f"DDL:\n{ddl}\n\n{summary}" if ddl else summary


def table_group_summary_text(group: dict[str, Any]) -> str:
    """``table_summary_text`` for a stored table group, with its captions.

    The captions are read from ``table_metadata``, not the summary, so a table
    indexed before enrichment kept them still shows which table a row is from.
    """
    metadata = group.get("table_metadata") or {}
    captions = metadata.get("captions") if isinstance(metadata, dict) else None
    return table_summary_text(group.get("data"), captions)


def flattened_result_sort_key(result: dict[str, Any]) -> tuple[str, int]:
    """Sort flattened search results; None block_index (e.g. record summaries) sorts before block 0."""
    block_index = result.get("block_index")
    return (
        result.get("virtual_record_id") or "",
        -1 if block_index is None else block_index,
    )




# Verdicts by (length, str hash): the same multi-megabyte image strings are
# checked from several render paths on every turn, and each check strips and
# regex-scans the whole string. A str caches its own hash, so a repeat costs
# nothing, and the key holds no reference to the image.
_base64_image_verdicts: dict[tuple[int, int], bool] = {}


def is_base64_image(s: str) -> bool:
    if not isinstance(s, str):
        return False
    key = (len(s), hash(s))
    verdict = _base64_image_verdicts.get(key)
    if verdict is None:
        verdict = _is_base64_image_uncached(s)
        if len(_base64_image_verdicts) >= 20000:
            _base64_image_verdicts.clear()
        _base64_image_verdicts[key] = verdict
    return verdict


def _is_base64_image_uncached(s: str) -> bool:
    """
    Check if a string is a valid base64-encoded image.

    Accepts both:
    - Data URLs: "data:image/png;base64,iVBORw0KGgo..."
    - Raw base64 strings: "iVBORw0KGgo..."
    """
    if not isinstance(s, str) or not s.strip():
        return False

    # Handle data URL format
    data_url_pattern = r'^data:image/(png|jpeg|jpg|gif|webp|bmp|svg\+xml|tiff);base64,(.+)$'
    match = re.match(data_url_pattern, s.strip(), re.IGNORECASE)

    if match:  # noqa: SIM108
        b64_data = match.group(2)
    else:
        b64_data = s.strip()

    # Validate base64 characters
    if not re.match(r'^[A-Za-z0-9+/]*={0,2}$', b64_data):
        return False

    # Check padding
    if len(b64_data) % 4 != 0:
        return False

    # 272 chars -> 204 bytes: more than the longest magic number (8) and the
    # SVG sniff's decoded[:200], and a multiple of 4 so the decoder accepts it.
    try:
        decoded = base64.b64decode(b64_data[:272])
    except Exception:
        return False

    # Check for known image magic bytes
    image_signatures = {
        b'\x89PNG\r\n\x1a\n': 'PNG',
        b'\xff\xd8\xff': 'JPEG',
        b'GIF87a': 'GIF',
        b'GIF89a': 'GIF',
        b'RIFF': 'WEBP',  # WEBP starts with RIFF
        b'BM': 'BMP',
        b'II*\x00': 'TIFF',
        b'MM\x00*': 'TIFF',
    }

    for signature, fmt in image_signatures.items():  # noqa: B007, PERF102
        if decoded.startswith(signature):
            return True

    # SVG is XML text — check for <svg tag after decoding
    try:
        text = decoded[:200].decode('utf-8', errors='ignore').lower().strip()
        if '<svg' in text or '<?xml' in text:
            return True
    except Exception:
        pass

    return False


# What an image block with no text of its own is cited as.
IMAGE_PLACEHOLDER_TEXT = "image"


def image_block_text(block: dict[str, Any]) -> str:
    """The text an image block carries, if any.

    Three producers put text on an image block, and reading a block only for
    its pixels loses all of them: `image_metadata.description` — prose a vision
    model wrote at indexing time (`ImageDescriber`), the richest of the three
    and the only one present for most PDFs; `data["description"]` — what a
    vector point carries in place of the base64 URI, which is how a
    search-sourced image block arrives; and the parser-captured
    `image_metadata.captions/footnotes/annotations`. Whenever the pixels can't
    be sent (non-multimodal LLM, image budget exhausted, a block whose URI
    never came back), this text must still reach the model.
    """
    parts: list[str] = []
    image_metadata = block.get("image_metadata")
    if isinstance(image_metadata, dict):
        # Written at indexing time by `ImageDescriber` — the richest text an
        # image block carries, and the only one that exists for most PDFs.
        described = image_metadata.get("description")
        if isinstance(described, str) and described.strip():
            parts.append(described.strip())

    data = block.get("data")
    if isinstance(data, dict):
        description = data.get("description")
        if isinstance(description, str) and description.strip():
            parts.append(description.strip())
    elif isinstance(data, str) and data.strip() and not is_base64_image(data):
        parts.append(data.strip())

    if isinstance(image_metadata, dict):
        for field in ("captions", "footnotes", "annotations"):
            values = image_metadata.get(field)
            if isinstance(values, list):
                parts.extend(v.strip() for v in values if isinstance(v, str) and v.strip())

    media_metadata = block.get("media_metadata")
    if isinstance(media_metadata, dict):
        alt_text = media_metadata.get("alt_text")
        if isinstance(alt_text, str) and alt_text.strip():
            parts.append(alt_text.strip())

    seen: set[str] = set()
    unique = [p for p in parts if not (p in seen or seen.add(p))]
    return " ".join(unique)


def image_marker_text(
    marker: str,
    text: str = "",
    *,
    reason: "DegradeReason | None" = None,
) -> str:
    """The text an image block contributes, whether or not its pixels went.

    Every image emits one of these, so a citation ref stays resolvable and the
    model always knows a figure exists at that point in the record. `marker` is
    the caller's citation label (`[ref3]` for a record render, `[7|ref3]` for a
    search result), keeping this the single place the wording lives.

    When the pixels were withheld the marker says so: a model told only
    "(image)" for a picture it cannot see is being invited to describe it
    anyway.
    """
    from app.utils.image_admission import DegradeReason as _Reason

    withheld = reason is not None and reason in (
        _Reason.TEXT_ONLY_MODEL, _Reason.OVER_REQUEST_CAP, _Reason.OVER_CONVERSATION_CAP,
        _Reason.UNSUPPORTED_FORMAT,
    )
    # A duplicate's pixels are in the request already, attached to the first
    # copy. Saying "not shown" would send the model looking for an image it
    # can see; saying plain "(image)" would point it at pixels that are not
    # at this block.
    duplicate = reason is _Reason.DUPLICATE
    if text:
        if withheld:
            label = "(image, not shown)"
        elif duplicate:
            label = "(image, shown above)"
        else:
            label = "(image)"
        return f"{marker} {label} {text}\n\n"
    if reason is _Reason.OVER_CONVERSATION_CAP:
        return (
            f"{marker} (image block - visual content not shown due to "
            "conversation image limit)\n\n"
        )
    if reason is _Reason.UNSUPPORTED_FORMAT:
        return (
            f"{marker} (image block - visual content not shown; its format "
            "could not be converted for this model)\n\n"
        )
    if withheld:
        return (
            f"{marker} (image block - visual content not shown; this model's "
            "image limit for one request was reached)\n\n"
        )
    if duplicate:
        return f"{marker} (image block - the same image is shown above)\n\n"
    return f"{marker} (image)\n\n"


def image_candidate_from_block(
    block: dict[str, Any],
    *,
    ref: str,
    origin: "ImageOrigin",
    relevance: float = 0.0,
    virtual_record_id: str | None = None,
    data_uri: str | None = None,
) -> "ImageCandidate | None":
    """Build the selection input for one image block, or None when the block
    carries no usable image.

    Dimensions come from `image_metadata.image_size` when the parser recorded
    it (only pdfplumber does) and are otherwise read from the image header --
    see `read_image_dimensions`.
    """
    from app.utils.image_utils import read_image_dimensions

    data = block.get("data")
    uri = data_uri if data_uri is not None else (
        data.get("uri", "") if isinstance(data, dict) else ""
    )
    if not uri or not is_base64_image(uri):
        return None

    width = height = None
    size = (block.get("image_metadata") or {}).get("image_size")
    if isinstance(size, dict):
        width, height = size.get("width"), size.get("height")
    if not (width and height):
        measured = read_image_dimensions(uri)
        if measured:
            width, height = measured

    return ImageCandidate(
        ref=ref,
        data_uri=uri,
        origin=origin,
        text=image_block_text(block),
        relevance=relevance,
        block_index=int(block.get("index") or 0),
        width=width,
        height=height,
        virtual_record_id=virtual_record_id,
    )


def admission_for(
    image_admission: "ImageAdmission | None", image_budget: "ImageBudget | None",
) -> "ImageAdmission":
    """The arbiter for this render.

    Callers that have not been given the request's `ImageAdmission` yet (older
    entry points, tests) get one bounded only by the conversation budget they
    already pass, so their behaviour is unchanged.
    """
    from app.utils.image_policy import permissive_policy

    if image_admission is not None:
        return image_admission
    budget = image_budget if image_budget is not None else ImageBudget()
    # Bounded by the conversation ceiling, not by this budget's own maximum:
    # the budget enforces itself through `can_add()`, and folding it into the
    # policy would report an exhausted budget as a model capability.
    return ImageAdmission(permissive_policy(MAX_IMAGES_IN_CONVERSATION), budget=budget)


def _admit_search_result_images(
    flattened_results: list[dict[str, Any]],
    admission: "ImageAdmission",
    *,
    is_multimodal_llm: bool,
) -> dict[int, "DegradeReason | None"]:
    """Decide the whole search result set's images, keyed by `id(result)`.

    Search hits already carry a relevance score, which is exactly the signal
    ranking wants -- a chart the query matched should outrank a screenshot
    that merely sits in the same record.
    """
    candidates: list[ImageCandidate] = []
    by_id: dict[str, list[int]] = {}
    for result in flattened_results:
        if result.get("block_type") != BlockType.IMAGE.value:
            continue
        uri = result.get("content")
        if not isinstance(uri, str) or not is_base64_image(uri):
            continue
        candidate = image_candidate_from_block(
            {"data": {"uri": uri}, "index": result.get("block_index") or 0},
            ref="",
            origin=ImageOrigin.SEARCH_HIT,
            relevance=float(result.get("score") or 0.0),
            virtual_record_id=result.get("virtual_record_id"),
            data_uri=uri,
        )
        if candidate is None:
            continue
        candidates.append(candidate)
        by_id.setdefault(candidate.hash, []).append(id(result))

    if not is_multimodal_llm:
        return {
            result_id: DegradeReason.TEXT_ONLY_MODEL
            for ids in by_id.values() for result_id in ids
        }

    outcome = admission.admit(candidates)
    decisions: dict[int, DegradeReason | None] = {}
    for candidate in outcome.admitted:
        for result_id in by_id.get(candidate.hash, []):
            decisions[result_id] = None
    for degraded in outcome.degraded:
        for result_id in by_id.get(degraded.candidate.hash, []):
            decisions.setdefault(result_id, degraded.reason)
    return decisions


def record_image_uris(record: dict[str, Any]) -> list[str]:
    """Every image URI in `record`, fragments included.

    Used to warm image normalization off the event loop before the
    synchronous render reaches it (`ImageAdmission.warm`). Deliberately wider
    than `admit_record_images`'s candidate filter: a figure inside a table is
    rendered too, and costs the same Pillow decode.
    """
    containers = record.get("block_containers") or {}
    blocks = containers.get("blocks", []) if isinstance(containers, dict) else []
    uris: list[str] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != BlockType.IMAGE.value:
            continue
        data = block.get("data")
        uri = data.get("uri", "") if isinstance(data, dict) else (data if isinstance(data, str) else "")
        if uri and is_base64_image(uri):
            uris.append(uri)
    return uris


def admit_record_images(
    admission: "ImageAdmission", candidates: list["ImageCandidate"],
) -> dict[int, "DegradeReason | None"]:
    """Run selection over one record's images up front and index the outcome
    by block index.

    The renderers below emit blocks in document order as they walk them, but
    ranking needs the whole set in hand -- deciding inline is what made the
    old counter spend its allowance on whichever image happened to come first.
    A value of None means "admitted".
    """
    result = admission.admit(candidates)
    decisions: dict[int, "DegradeReason | None"] = {
        c.block_index: None for c in result.admitted
    }
    for degraded in result.degraded:
        decisions[degraded.candidate.block_index] = degraded.reason
    return decisions


_multimodal_logger = logging.getLogger(__name__)


# Bounded page size for vector scrolls: providers cap a single request
# (OpenSearch 10k, RediSearch MAXSEARCHRESULTS), so callers must page.
SCROLL_PAGE_SIZE = 1000

# Ceiling on points reconstructed for one virtual record. The walk below runs on
# a request path and every point expands into a block and a payload, so one
# oversized record would otherwise be an OOM; a record this large cannot be
# rendered as citations anyway.
MAX_SCROLL_POINTS = 50_000

async def build_multimodal_user_content(
    text_content: str,
    attachments: list[dict],
    blob_store: "BlobStorage",
    org_id: str,
) -> list[dict] | str:
    """Build multimodal content for a HumanMessage from a previous user query.

    Filters attachments to image types, fetches their base64 data from blob
    storage, and returns an OpenAI-style content list mixing text and image_url
    blocks.  Falls back to the plain *text_content* string when no images are
    resolved (avoids unnecessary list wrapping for non-multimodal turns).
    """
    if not attachments or not blob_store or not org_id:
        return text_content

    image_attachments = [
        att for att in attachments
        if isinstance(att, dict)
        and (att.get("mimeType") or "").lower().startswith("image/")
    ]
    if not image_attachments:
        return text_content

    image_urls: list[str] = []
    fetch_tasks = []

    for att in image_attachments:
        vrid = att.get("virtualRecordId") or ""
        if vrid:
            fetch_tasks.append((vrid, att))

    for vrid, att in fetch_tasks:  # noqa: B007
        try:
            record = await record_artifact_reader(blob_store).read_record(vrid, org_id)
            if not record:
                continue
            block_containers = record.get("block_containers", {})
            blocks = block_containers.get("blocks", []) if isinstance(block_containers, dict) else []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type", "")
                if block_type != "image":
                    continue
                data = block.get("data")
                if isinstance(data, dict):
                    uri = data.get("uri", "")
                elif isinstance(data, str):
                    uri = data
                else:
                    continue
                if uri and is_base64_image(uri):
                    image_urls.append(uri)
        except Exception as exc:
            _multimodal_logger.warning(
                "Failed to fetch image attachment vrid=%s for conversation history: %s",
                vrid, error_text(exc),
            )

    if not image_urls:
        return text_content

    content_parts: list[dict] = [{"type": "text", "text": text_content}]
    for url in image_urls:
        content_parts.append({"type": "image_url", "image_url": {"url": url}})  # noqa: PERF401
    return content_parts


class CitationRefMapper:
    """Builds a bidirectional mapping between tiny citation refs (ref1, ref2, ...) and full block web URLs.

    get_or_create_ref() is idempotent — same URL always returns the same ref.
    The mapper is designed to be shared as a single mutable instance across
    retrieval tool calls, respond nodes, and tool execution hops.
    """

    def __init__(self):  # noqa: ANN204
        self._counter: int = 0
        self._url_to_ref: dict[str, str] = {}
        self._ref_to_url: dict[str, str] = {}

    def get_or_create_ref(self, full_url: str) -> str:
        """Return existing ref if URL already mapped, else create a new one."""
        if full_url in self._url_to_ref:
            return self._url_to_ref[full_url]
        self._counter += 1
        ref = f"ref{self._counter}"
        self._url_to_ref[full_url] = ref
        self._ref_to_url[ref] = full_url
        return ref

    def peek_ref(self, full_url: str) -> str:
        """The ref `get_or_create_ref` would return, without minting it."""
        return self._url_to_ref.get(full_url) or f"ref{self._counter + 1}"

    def copy(self) -> "CitationRefMapper":
        """An independent mapper that continues numbering from this one."""
        clone = CitationRefMapper()
        clone._counter = self._counter
        clone._url_to_ref = dict(self._url_to_ref)
        clone._ref_to_url = dict(self._ref_to_url)
        return clone

    @property
    def ref_to_url(self) -> dict[str, str]:
        """Snapshot of ref→URL mapping (safe to pass downstream without exposing mutability)."""
        return dict(self._ref_to_url)

    def restore(self, pairs: list[tuple[str, str]]) -> None:
        """Re-adds ``(url, ref)`` mappings recorded by an earlier process, keeping
        their numbers, so refs a model already saw resolve the same way."""
        for url, ref in pairs:
            number = ref.removeprefix("ref")
            if number.isdigit():  # also of an address already here: the model was shown its number too
                self._counter = max(self._counter, int(number))
            if url in self._url_to_ref:
                continue
            self._url_to_ref[url] = ref
            self._ref_to_url[ref] = url

    @property
    def url_to_ref(self) -> dict[str, str]:
        """Snapshot of URL→ref mapping."""
        return dict(self._url_to_ref)


_RECORD_ID_LABEL_RE = re.compile(r"((?:Linked )?Record ID): ([^\s,;)\]]+)")
_RECORD_ID_ASSIGN_RE = re.compile(r"(record_id)=(\S+)")
_NODE_ID_ASSIGN_RE = re.compile(r"(node_id)=([\"']?)([^\s\"',)]+)\2")


class RecordIdShortener:
    """TEMPORARY token-savings experiment: shorten full record IDs to a
    short sequential label (`R1`, `R2`, ...) wherever a record id appears in
    LLM-facing text, and resolve that label back to the full ID when the
    model passes it to a knowledge-graph tool. One instance is kept per
    request on `AgentContext.tool_state["record_id_shortener"]` (see
    `_seed_tool_state()` in `agents/agent_loop/context.py`) so the same
    record always gets the same short id within a conversation turn,
    regardless of which tool (retrieval, search, navigate, lookup_record,
    list_files, fetch_record) surfaces it first.

    get_or_create_short_id() is idempotent — same full id always returns the
    same short id, assigned in first-seen order (`R1`, `R2`, `R3`, ...).
    Sequential labels can never collide with each other or with a full id,
    so unlike a UUID-prefix scheme no collision handling is needed.
    """

    def __init__(self) -> None:
        self._full_to_short: dict[str, str] = {}
        self._short_to_full: dict[str, str] = {}
        self._counter: int = 0

    def get_or_create_short_id(self, full_id: str) -> str:
        if full_id in self._full_to_short:
            return self._full_to_short[full_id]
        self._counter += 1
        short = f"R{self._counter}"
        self._full_to_short[full_id] = short
        self._short_to_full[short] = full_id
        return short

    def entries(self) -> list[tuple[str, str]]:
        """``(full, short)`` in the order the short ids were assigned."""
        return list(self._full_to_short.items())

    def restore(self, pairs: list[tuple[str, str]]) -> None:
        """Re-adds ``(full, short)`` ids recorded by an earlier process, keeping
        their labels, so a label the model already saw resolves the same way."""
        for full, short in pairs:
            if full in self._full_to_short:
                continue
            self._full_to_short[full] = short
            self._short_to_full[short] = full
            number = short.removeprefix("R")
            if number.isdigit():
                self._counter = max(self._counter, int(number))

    def copy(self) -> "RecordIdShortener":
        """An independent shortener that continues numbering from this one."""
        clone = RecordIdShortener()
        clone._counter = self._counter
        clone._full_to_short = dict(self._full_to_short)
        clone._short_to_full = dict(self._short_to_full)
        return clone

    def shorten_if_known(self, full_id: str) -> str:
        """Return the short label if already mapped, otherwise the full ID unchanged."""
        return self._full_to_short.get(full_id, full_id)

    def resolve(self, short_or_full_id: str) -> str:
        """Full id for a known short id; unrecognized input (a full id the
        model copied verbatim from a path that predates shortening) passes
        through unchanged."""
        return self._short_to_full.get(short_or_full_id, short_or_full_id)

    def shorten_record_ids_in_text(self, text: str) -> str:
        """Replace every `Record ID: <id>` / `Linked Record ID: <id>`
        occurrence in `text` with a short id, creating new mappings as
        needed. Only ever touches header/metadata lines carrying that exact
        label — never block content."""
        if not text:
            return text

        def _sub(match: "re.Match[str]") -> str:
            label, full_id = match.group(1), match.group(2)
            return f"{label}: {self.get_or_create_short_id(full_id)}"

        return _RECORD_ID_LABEL_RE.sub(_sub, text)

    def shorten_record_id_assigns_in_text(self, text: str) -> str:
        """Replace every `record_id=<id>` occurrence (list_files/navigate
        row format) with `record_id=<short id>`."""
        if not text:
            return text

        def _sub(match: "re.Match[str]") -> str:
            label, full_id = match.group(1), match.group(2)
            return f"{label}={self.get_or_create_short_id(full_id)}"

        return _RECORD_ID_ASSIGN_RE.sub(_sub, text)

    def shorten_node_id_assigns_in_text(self, text: str) -> str:
        """Replace every `node_id=<id>` / `node_id="<id>"` occurrence
        (navigate breadcrumbs and `navigate(node_id=...)` hints) with the
        short id, preserving any surrounding quotes."""
        if not text:
            return text

        def _sub(match: "re.Match[str]") -> str:
            label, quote, full_id = match.group(1), match.group(2), match.group(3)
            return f"{label}={quote}{self.get_or_create_short_id(full_id)}{quote}"

        return _NODE_ID_ASSIGN_RE.sub(_sub, text)

    def shorten_all_record_ids(self, text: str) -> str:
        """Apply every known shortening pattern (`Record ID:`, `record_id=`,
        `node_id=`) to `text` in one pass. Use this at tool-output
        boundaries that mix formats (navigate/lookup_record renderers)."""
        text = self.shorten_record_ids_in_text(text)
        text = self.shorten_record_id_assigns_in_text(text)
        text = self.shorten_node_id_assigns_in_text(text)
        return text  # noqa: RET504


def get_record_id_shortener_if_enabled(state: dict[str, Any]) -> "RecordIdShortener | None":
    """Single point of truth for every knowledge-tool lazy-creation site:
    reuse the per-request `RecordIdShortener` already on `state`, or mint
    one — but only when the request opted in via
    `state["enable_record_id_shortening"]` (`ChatQuery.enableRecordIdShortening`,
    default False — see `AgentContext.enable_record_id_shortening`).

    Returns `None` when the flag is off (the default) so call sites can
    gate every shortening/resolution call with a plain `if shortener:`
    instead of re-checking the flag themselves.
    """
    shortener = state.get("record_id_shortener")
    if isinstance(shortener, RecordIdShortener):
        return shortener
    if not state.get("enable_record_id_shortening"):
        return None
    shortener = RecordIdShortener()
    state["record_id_shortener"] = shortener
    return shortener


# Create a logger for this module
logger = create_logger("chat_helpers")
def generate_text_fragment_url(
    base_url: str, text_snippet: str, source_format: SourceFormat | None = None
) -> str:
    """Citation link to `base_url` that highlights `text_snippet` in a browser."""
    return build_text_fragment_url(base_url, text_snippet, source_format)


# Neither has page text to highlight: a summary describes the record, and an
# image block's text is only a placeholder.
_NO_TEXT_FRAGMENT_BLOCK_TYPES = frozenset({BlockType.RECORD_SUMMARY.value, BlockType.IMAGE.value})


def _fragment_source_format(block: dict[str, Any] | None, block_type: str | None) -> SourceFormat | None:
    """How a block's text is written, which decides how it is split into rendered blocks.

    Code and table-row text is never markdown, so it must not be parsed as such;
    other blocks follow the format the parser recorded, if any.
    """
    if block_type in (BlockType.CODE.value, BlockType.TABLE_ROW.value):
        return SourceFormat.PLAIN
    return SourceFormat.from_data_format(block.get("format")) if block else None


GRAPH_CONTEXT_ENRICHMENT_CONNECTORS: frozenset[Connectors] = frozenset({
    Connectors.JIRA,
    Connectors.JIRA_PERSONAL,
    Connectors.JIRA_CLOUD_PERSONAL,
    Connectors.JIRA_DATA_CENTER,
    Connectors.JIRA_DATA_CENTER_PERSONAL,
    Connectors.LINEAR,
    Connectors.CONFLUENCE,
})

NODE_RELATION_ENRICHMENT_TYPES: frozenset[RecordRelations] = frozenset({
    RecordRelations.ATTACHMENT,
    RecordRelations.PARENT_CHILD,
})

# Related records listed (id + name) per hit, after the permission check.
MAX_RELATED_RECORDS_PER_HIT = 50
# Edges read per hit and direction, before the permission check: a hit with
# thousands of attachments costs a bounded read. 3x oversamples so that
# unreadable neighbours do not starve the kept 50.
RELATION_FETCH_LIMIT_PER_DIRECTION = 3 * MAX_RELATED_RECORDS_PER_HIT
# Of those, how many also get full graph metadata + summary (one blob fetch each).
MAX_FULL_METADATA_RELATED_PER_HIT = 15

_GRAPH_TO_RECORD_FIELDS: dict[str, str] = {
    "recordName": "record_name",
    "recordType": "record_type",
    "connectorName": "connector_name",
    "connectorId": "connector_id",
    "connectorInstanceName": "connector_instance_name",
    "mimeType": "mime_type",
    "externalRecordId": "external_record_id",
    "webUrl": "weburl",
    "origin": "origin",
    "sourceCreatedAtTimestamp": "source_created_at",
    "sourceLastModifiedTimestamp": "source_updated_at",
    # The org a record's source metadata is shown for (``SourceMetadataReader.shown_fields``) is the record's own.
    "orgId": "org_id",
}


def record_graph_map(record: object, record_id: str) -> dict[str, Any]:
    """A record read from the graph (a parsed ``Record``, or a snake_case dict) as the graph document ``get_record``
    reads. ``connectorName`` is the name the stored document held: a parser reads a missing or unknown one as the
    knowledge base, which keeps its stored link, so the parsed ``connector_name`` must never stand in for it."""
    if isinstance(record, dict):
        get = record.get
        source = held_name(record.get("connector_name"))
    else:
        def get(key: str, default: object = None) -> object:
            return getattr(record, key, default)
        source = link_source_of(record)

    def plain(value: object) -> object:
        return getattr(value, "value", value)

    return {
        "id": record_id,
        "_key": record_id,
        "recordName": get("record_name"),
        "recordType": plain(get("record_type")),
        "version": get("version"),
        "origin": plain(get("origin")),
        "connectorName": plain(source),
        "connectorId": get("connector_id"),
        "webUrl": get("weburl"),
        "previewRenderable": get("preview_renderable", True),
        "hideWeburl": get("hide_weburl", False),
        "mimeType": plain(get("mime_type")),
        "sourceCreatedAtTimestamp": get("source_created_at"),
        "sourceLastModifiedTimestamp": get("source_updated_at"),
    }


# The graph holds a record's dates and what set them; a blob keeps the dates
# the record had when it was indexed.
_GRAPH_DATE_FIELDS: dict[str, str] = {
    "createdAtTimestamp": "created_at",
    "sourceCreatedAtTimestamp": "source_created_at",
    "sourceLastModifiedTimestamp": "source_updated_at",
    SOURCE_TIMESTAMP_ORIGIN_FIELD: "source_timestamp_origin",
    # The version time is valid only for the revision it was read for, so the revisions come with it.
    "externalRevisionId": "external_revision_id",
    SOURCE_VERSION_TIME_FIELD: "source_version_at",
    SOURCE_VERSION_REVISION_FIELD: "source_version_revision",
    SOURCE_VERSION_PENDING_FIELD: "source_version_pending_at",
    STATED_DOCUMENT_TIMESTAMP_FIELD: "stated_document_at",
}


_GRAPH_OWNED_FIELDS = ("source_version_at", "source_version_revision", "source_version_pending_at", "stated_document_at")


def graph_record_dates(base_doc: dict[str, Any]) -> dict[str, Any]:
    """The record-dict date fields a graph record document sets."""
    return {
        name: base_doc[graph_key]
        for graph_key, name in _GRAPH_DATE_FIELDS.items()
        if base_doc.get(graph_key) is not None
    }


def _put_graph_dates(record: dict[str, Any], base_doc: dict[str, Any], *, copy_of_another: bool) -> None:
    """Sets ``record``'s dates, and when its content was indexed, from its graph document. A stored
    copy that belongs to another record keeps none of its own, even where the graph has none: nor
    the revision it was stored at, which a citation of this record must not carry."""
    # The graph's revision, put in its place below, may be newer than the stored text: a citation names the text's own.
    record.setdefault(CONTENT_REVISION, "" if copy_of_another else record.get("external_revision_id") or "")
    if copy_of_another:
        for name in _GRAPH_DATE_FIELDS.values():
            record.pop(name, None)
    else:
        # Written by the graph after the blob was stored (a read lands, a marker goes, a stated day changes): the graph's
        # value or nothing, never the blob's.
        for name in _GRAPH_OWNED_FIELDS:
            record.pop(name, None)
    record.update(graph_record_dates(base_doc))
    indexed_at = rfc3339(base_doc.get("lastIndexTimestamp"))
    if indexed_at:
        record["indexed_at"] = indexed_at


def _record_date_args(record_dict: dict[str, Any]) -> dict[str, Any]:
    args: dict[str, Any] = {
        "source_created_at": record_dict.get("source_created_at") or None,
        "source_updated_at": record_dict.get("source_updated_at") or None,
        "source_timestamp_origin": record_dict.get("source_timestamp_origin") or None,
        "source_version_at": epoch_ms(record_dict.get("source_version_at")),
        "source_version_revision": record_dict.get("source_version_revision") or None,
        "source_version_pending_at": epoch_ms(record_dict.get("source_version_pending_at")),
        "stated_document_at": stated_day_ms(record_dict.get("stated_document_at")),
    }
    if isinstance(record_dict.get("external_revision_id"), str):
        args["external_revision_id"] = record_dict["external_revision_id"]
    # Left unset when unknown: the model's default is the time it is built.
    created_at = epoch_ms(record_dict.get("created_at"))
    if created_at is not None:
        args["created_at"] = created_at
    return args

# Matches BlobStorage.VIRTUAL_RECORD_LOOKUP_CHUNK_SIZE: the graph accepts an IN
# list, but an unbounded one turns one slow query into a timeout.
GRAPH_BATCH_CHUNK_SIZE = 500
# Record types whose own fields live on the projects node.
_PROJECT_STORED_TYPES = frozenset({RecordType.PROJECT.value, RecordType.RELEASE.value, RecordType.ITERATION.value})

collection_map = {
                    RecordType.TICKET.value: "tickets",
                    RecordType.PROJECT.value: "projects",
                    RecordType.RELEASE.value: "projects",
                    RecordType.ITERATION.value: "projects",
                    RecordType.FILE.value: "files",
                    RecordType.MAIL.value: "mails",
                    RecordType.LINK.value: "links",
                    RecordType.MEETING.value: "meetings",
                    RecordType.DEAL.value: "deals",
                    RecordType.MESSAGE.value: "messages",
                    # filePath lives only on the codeFiles node -- the blob record
                    # is built from a plain Record, which has no such field. Without
                    # this entry every code file renders with no path at all.
                    RecordType.CODE_FILE.value: "codeFiles",
                    # Merge state, author and reviewers live only on the prs
                    # node. Without this entry chat shows a PR with no status.
                    RecordType.PULL_REQUEST.value: CollectionNames.PULLREQUESTS.value,
                }

def create_record_instance_from_dict(record_dict: dict[str, Any], graph_doc: dict[str, Any] | None = None) -> Record | None:
    """
    Creates a Record subclass instance from a dictionary.

    Args:
        record_dict: Dictionary with record data from blob storage
        graph_doc: Optional dictionary with type-specific data from graph DB

    Returns:
        Record subclass instance or None
    """
    if not record_dict:
        return None

    # get_record copies these straight from the graph, where connectorId may be
    # null and version may be missing; the Record model rejects None for both.
    version = record_dict.get("version")
    version = 1 if version is None else version
    connector_id = record_dict.get("connector_id") or ""

    if not graph_doc:
        try:
            return Record(
                id=record_dict.get("id", ""),
                org_id=record_dict.get("org_id") or "",
                record_name=record_dict.get("record_name", ""),
                record_type=RecordType(record_dict.get("record_type")),
                connector_name=parsed_connector(record_dict.get("connector_name")),
                stored_connector_name=held_name(record_dict.get("connector_name")),
                mime_type=record_dict.get("mime_type", ""),
                external_record_id=record_dict.get("external_record_id", ""),
                weburl=record_dict.get("weburl", ""),
                hide_weburl=bool(record_dict.get("hide_weburl")),
                location=record_dict.get("location"),
                version=version,
                origin=OriginTypes(record_dict.get("origin")) if record_dict.get("origin") else OriginTypes.UPLOAD,
                connector_id=connector_id,
                **_record_date_args(record_dict),
                semantic_metadata=SemanticMetadata(**(record_dict.get("semantic_metadata") or {})),
                edition_fields=clean_edition_fields(record_dict.get("edition_fields")) or None,
                parent_external_record_id=record_dict.get("parent_external_record_id"),
            )
        except Exception as e:
            # One malformed record must not fail the whole search; it just loses its header.
            logger.error(f"Error creating record instance: {error_text(e)}")
            return None

    record_type = record_dict.get("record_type")

    try:
        base_args = {
            "id": record_dict.get("id", ""),
            "org_id": record_dict.get("org_id", ""),
            "record_name": record_dict.get("record_name", ""),
            "external_record_id": record_dict.get("external_record_id", ""),
            "version": version,
            "origin": OriginTypes(record_dict.get("origin")) if record_dict.get("origin") else OriginTypes.UPLOAD,
            "connector_name": parsed_connector(record_dict.get("connector_name")),
            "stored_connector_name": held_name(record_dict.get("connector_name")),
            "connector_id": connector_id,
            "mime_type": record_dict.get("mime_type", ""),
            **_record_date_args(record_dict),
            "location": record_dict.get("location"),
            "weburl": record_dict.get("weburl", ""),
            "hide_weburl": bool(record_dict.get("hide_weburl")),
            "semantic_metadata": SemanticMetadata(**(record_dict.get("semantic_metadata") or {})),
            "edition_fields": clean_edition_fields(record_dict.get("edition_fields")) or None,
            "parent_external_record_id": record_dict.get("parent_external_record_id"),
        }

        if record_type == RecordType.TICKET.value and graph_doc:
            specific_args = {"record_type": RecordType.TICKET, **TicketRecord.fields_from_arango(graph_doc)}
            return TicketRecord(**base_args, **specific_args)

        elif record_type in _PROJECT_STORED_TYPES and graph_doc:
            specific_args = {"record_type": RecordType(record_type), **ProjectRecord.fields_from_arango(graph_doc)}
            return ProjectRecord(**base_args, **specific_args)

        elif record_type == RecordType.FILE.value and graph_doc:
            specific_args = {
                "record_type": RecordType.FILE,
                "is_file": graph_doc.get("isFile", True),
                "extension": graph_doc.get("extension"),
            }
            return FileRecord(**base_args, **specific_args)

        elif record_type == RecordType.CODE_FILE.value and graph_doc:
            specific_args = {
                "record_type": RecordType.CODE_FILE,
                "file_path": graph_doc.get("filePath"),
                "file_hash": graph_doc.get("fileHash"),
                "extension": graph_doc.get("extension"),
                "language": graph_doc.get("language"),
                "file_role": graph_doc.get("fileRole"),
            }
            return CodeFileRecord(**base_args, **specific_args)

        elif record_type == RecordType.MAIL.value and graph_doc:
            specific_args = {
                "record_type": RecordType.MAIL,
                "subject": graph_doc.get("subject"),
                "from_email": graph_doc.get("from"),
                "to_emails": graph_doc.get("to"),
                "cc_emails": graph_doc.get("cc"),
                "bcc_emails": graph_doc.get("bcc"),
            }
            return MailRecord(**base_args, **specific_args)

        elif record_type == RecordType.LINK.value and graph_doc:
            specific_args = {
                "record_type": RecordType.LINK,
                "url": graph_doc.get("url", ""),
                "title": graph_doc.get("title"),
                "is_public": LinkPublicStatus(graph_doc.get("isPublic", "unknown")),
                "linked_record_id": graph_doc.get("linkedRecordId"),
            }
            return LinkRecord(**base_args, **specific_args)

        elif record_type == RecordType.MEETING.value and graph_doc:
            specific_args = {
                "record_type": RecordType.MEETING,
                "host_email": graph_doc.get("hostEmail"),
                "host_id": graph_doc.get("hostId"),
                "meeting_type": graph_doc.get("meetingType"),
                "duration_minutes": graph_doc.get("durationMinutes"),
                "start_time": graph_doc.get("startTime"),
                "end_time": graph_doc.get("endTime"),
                "timezone": graph_doc.get("timezone"),
                "recording_url": graph_doc.get("recordingUrl"),
            }
            return MeetingRecord(**base_args, **specific_args)

        elif record_type == RecordType.DEAL.value and graph_doc:
            specific_args = {
                "record_type": RecordType.DEAL,
                "name": graph_doc.get("name"),
                "amount": float(graph_doc.get("amount")) if graph_doc.get("amount") is not None else None,
                "expected_revenue": graph_doc.get("expectedRevenue"),
                "expected_close_date": graph_doc.get("expectedCloseDate"),
                "conversion_probability": graph_doc.get("conversionProbability"),
                "type": graph_doc.get("type"),
                "owner_id": graph_doc.get("ownerId"),
                "is_won": graph_doc.get("isWon"),
                "is_closed": graph_doc.get("isClosed"),
                "created_date": graph_doc.get("createdDate"),
                "close_date": graph_doc.get("closeDate"),
            }
            return DealRecord(**base_args, **specific_args)

        elif record_type == RecordType.MESSAGE.value and graph_doc:
            specific_args = {
                "record_type": RecordType.MESSAGE,
                "thread_id": graph_doc.get("threadId"),
                "has_replies": graph_doc.get("hasReplies"),
                "is_reply": graph_doc.get("isReply", False),
                "author_id": graph_doc.get("authorId"),
                "record_group_type": graph_doc.get("recordGroupType"),
            }
            return MessageRecord(**base_args, **specific_args)

        elif record_type == RecordType.PULL_REQUEST.value and graph_doc:
            specific_args = {
                "record_type": RecordType.PULL_REQUEST,
                "status": graph_doc.get("status"),
                "creator_name": graph_doc.get("creatorName"),
                "creator_email": graph_doc.get("creatorEmail"),
                "merged_by": graph_doc.get("mergedBy"),
                "mergeable": graph_doc.get("mergeable"),
                "assignee": graph_doc.get("assignee"),
                "assignee_email": graph_doc.get("assigneeEmail"),
                "review_name": graph_doc.get("reviewName"),
                "review_email": graph_doc.get("reviewEmail"),
                "labels": graph_doc.get("labels"),
                "milestone": graph_doc.get("milestone"),
                "last_commit_sha": graph_doc.get("lastCommitSha"),
                "merged_at": graph_doc.get("mergedAtTimestamp"),
                "closed_at": graph_doc.get("closedAtTimestamp"),
                "state_category": graph_doc.get("stateCategory"),
            }
            return PullRequestRecord(**base_args, **specific_args)
        else:
            return None
    except Exception as e:
        logger.error(f"Error creating record instance: {error_text(e)}")
        return None


# Connector rollout gates

def _supports_graph_context_enrichment(connector_name: str | None) -> bool:
    """Rollout gate for dependent parent + record relation enrichment."""
    if not connector_name:
        return False
    try:
        return Connectors(connector_name) in GRAPH_CONTEXT_ENRICHMENT_CONNECTORS
    except ValueError:
        return False

# doc_index: record_id -> graph doc

def _build_record_id_to_graph_doc_index(
    virtual_to_record_map: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Index graph base docs by record id/_key for O(1) parent lookups."""
    index: dict[str, dict[str, Any]] = {}
    if not virtual_to_record_map:
        return index
    for doc in virtual_to_record_map.values():
        if not isinstance(doc, dict):
            continue
        doc_id = doc.get("id")
        doc_key = doc.get("_key")
        if doc_id:
            index.setdefault(doc_id, doc)
        if doc_key:
            index.setdefault(doc_key, doc)
    return index

def _extend_record_id_index_from_hit_records(
    index: dict[str, dict[str, Any]],
    virtual_record_id_to_result: dict[str, dict[str, Any]],
) -> None:
    for record in virtual_record_id_to_result.values():
        if not record or not isinstance(record, dict):
            continue
        record_id = record.get("id")
        if not record_id:
            continue
        if record_id not in index:
            index[record_id] = {
                "id": record_id,
                "_key": record_id,
                "recordName": record.get("record_name"),
                "externalRecordId": record.get("external_record_id"),
            }

def _resolve_dependent_graph_fields(
    vrid: str,
    virtual_to_record_map: dict[str, dict[str, Any]] | None,
) -> tuple[bool, str | None]:
    """Read isDependentNode and parentNodeId from retrieval's virtual_to_record_map."""
    graph_doc = (virtual_to_record_map or {}).get(vrid)
    if not graph_doc or not isinstance(graph_doc, dict):
        return False, None
    return bool(graph_doc.get("isDependentNode", False)), graph_doc.get("parentNodeId") or None

def _record_name_from_graph_doc(doc: dict[str, Any]) -> str:
    name = doc.get("recordName") or doc.get("record_name")
    if name:
        return str(name)
    external_id = doc.get("externalRecordId") or doc.get("external_record_id")
    if external_id:
        return str(external_id)
    return "Unknown"

# Linked record context (shared by dependent parent + record relations)

def _merge_graph_into_blob_record(
    blob_record: dict[str, Any],
    base_doc: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge graph base doc fields into a blob record; the graph wins where it has a value.

    Deduplicated content is stored once for every record that shares it, so the
    stored copy's name, link and ids can belong to another record (even one in a
    connector this user cannot see). The record being described is the graph's.
    """
    if not base_doc or not isinstance(base_doc, dict):
        return blob_record
    merged = dict(blob_record)
    record_key = base_doc.get("id") or base_doc.get("_key")
    # A copy stored by another record says nothing about this one, not even
    # where the graph has no value.
    copy_of_another = bool(record_key) and blob_record.get("id") not in (None, record_key)
    if record_key:
        merged["id"] = record_key
    for graph_key, record_key_name in _GRAPH_TO_RECORD_FIELDS.items():
        val = base_doc.get(graph_key)
        if val:
            merged[record_key_name] = val
        elif copy_of_another:
            merged.pop(record_key_name, None)
    _put_graph_dates(merged, base_doc, copy_of_another=copy_of_another)
    # A link the graph hides stays hidden, whatever the blob copy says; another
    # record's copy does not hide this one's.
    stored_hides = not copy_of_another and merged.get("hide_weburl")
    # The record's own flag only: a link its source may not keep is replaced where it is shown (``shown_web_url``),
    # which gives the record's page; read as hidden, the header would give no link at all.
    merged["hide_weburl"] = bool(stored_hides or base_doc.get("hideWeburl"))
    # The source's fields are this record's own in the graph; a stored copy's are never used.
    merged["edition_fields"] = edition_fields_of(base_doc)
    return merged

def as_blob_record(record: dict[str, Any]) -> dict[str, Any]:
    """``record`` in the blob's snake_case shape. A graph record not yet read from
    the blob (a grep hit in the citation map) is converted on a copy; the map
    entry stays as it is, because fetch_record reads ``record_name`` on it to tell
    a loaded record from one it still has to fetch."""
    if "record_name" in record:
        return record
    converted = _build_record_dict_from_graph_base(record)
    converted["virtual_record_id"] = record.get("virtualRecordId", "")
    # What the record already holds in the blob's shape wins over the conversion.
    return {**converted, **{key: value for key, value in record.items() if value is not None}}

def merge_into_records_map(live: dict[str, Any], records: dict[str, Any]) -> None:
    """Add a search's ``records`` to the request's records map, in place.

    A graph record (a grep hit, not read from the blob) never replaces a record
    already loaded from the blob for the same content: citations and
    fetch_record read that one's blocks, and the graph record has none.
    """
    for vrid, record in records.items():
        current = live.get(vrid)
        if (
            isinstance(current, dict) and "record_name" in current
            and isinstance(record, dict) and "record_name" not in record
        ):
            continue
        live[vrid] = record

def _build_record_dict_from_graph_base(base_doc: dict[str, Any]) -> dict[str, Any]:
    """Convert a graph base doc (camelCase) to a blob-like record_dict (snake_case)."""
    record_dict: dict[str, Any] = {
        "id": base_doc.get("id") or base_doc.get("_key", ""),
        "version": base_doc.get("version", 1),
    }
    for graph_key, record_key_name in _GRAPH_TO_RECORD_FIELDS.items():
        record_dict[record_key_name] = base_doc.get(graph_key) or ""
    record_dict["source_created_at"] = base_doc.get("sourceCreatedAtTimestamp")
    record_dict["source_updated_at"] = base_doc.get("sourceLastModifiedTimestamp")
    record_dict.update(graph_record_dates(base_doc))
    record_dict[CONTENT_REVISION] = ""  # no stored text was read
    record_dict["hide_weburl"] = bool(base_doc.get("hideWeburl"))
    record_dict["location"] = base_doc.get("location") or ""
    record_dict["parent_external_record_id"] = base_doc.get("externalParentId")
    record_dict["edition_fields"] = edition_fields_of(base_doc)
    sem: dict[str, Any] = {}
    if base_doc.get("summary"):
        sem["summary"] = base_doc["summary"]
    if base_doc.get("topics"):
        sem["topics"] = base_doc["topics"]
    if base_doc.get("categories"):
        sem["categories"] = base_doc["categories"]
    for level in (1, 2, 3):
        val = base_doc.get(f"subCategoryLevel{level}") or base_doc.get(f"sub_category_level_{level}")
        if val:
            sem[f"sub_category_level_{level}"] = val
    record_dict["semantic_metadata"] = sem
    return record_dict

async def _fetch_type_specific_doc(
    graph_provider: IGraphDBProvider,
    record_id: str,
    record_type: str | None,
) -> dict[str, Any] | None:
    """Fetch the type-specific graph doc (tickets, mails, etc.) for a record."""
    if not record_type or not record_id:
        return None
    collection = collection_map.get(record_type)
    if not collection:
        return None
    try:
        doc = await graph_provider.get_document(record_id, collection)
        return doc if doc else None
    except Exception:
        return None


async def _fetch_type_specific_docs_batched(
    graph_provider: IGraphDBProvider,
    record_ids: Iterable[str],
    doc_index: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Resolve type-specific docs for many records, one query per collection.

    Each record otherwise costs its own `get_document`, and a turn enriches every
    linked record it found. Records whose type has no entry in `collection_map`
    are skipped rather than queried, matching `_fetch_type_specific_doc`.

    A collection whose query fails is simply absent from the result; the caller
    falls back to the per-record path for those ids.
    """
    by_collection: dict[str, list[str]] = {}
    for rid in record_ids:
        collection = collection_map.get((doc_index.get(rid) or {}).get("recordType"))
        if collection:
            by_collection.setdefault(collection, []).append(rid)
    if not by_collection:
        return {}

    async def _one(collection: str, ids: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for start in range(0, len(ids), GRAPH_BATCH_CHUNK_SIZE):
            out.extend(
                await graph_provider.get_nodes_by_field_in(
                    collection, "id", ids[start:start + GRAPH_BATCH_CHUNK_SIZE]
                )
                or []
            )
        return out

    collections = list(by_collection)
    results = await asyncio.gather(
        *[_one(c, by_collection[c]) for c in collections], return_exceptions=True
    )
    resolved: dict[str, dict[str, Any]] = {}
    for collection, result in zip(collections, results):
        if isinstance(result, Exception):
            logger.debug(
                "Linked record context: type-doc batch failed for %s: %s", collection, result
            )
            continue
        for node in result:
            key = (node or {}).get("id") or (node or {}).get("_key")
            if key:
                resolved[key] = node
    return resolved

def _base_record_context_metadata_from_graph(
    base_graph_doc: dict[str, Any],
    frontend_url: str | None = None,
) -> str:
    """Format metadata from the graph base record doc only (records collection)."""
    record_id = base_graph_doc.get("id") or base_graph_doc.get("_key") or "N/A"
    record_name = base_graph_doc.get("recordName") or "N/A"
    connector_name = base_graph_doc.get("connectorName") or "N/A"
    record_type = base_graph_doc.get("recordType") or "N/A"
    external_id = base_graph_doc.get("externalRecordId") or "N/A"
    connector_id = base_graph_doc.get("connectorId") or "N/A"
    mime_type = base_graph_doc.get("mimeType")
    web_url = shown_web_url(
        base_graph_doc.get("webUrl"), base_graph_doc.get("hideWeburl"), base_graph_doc.get("connectorName"),
        base_graph_doc.get("id") or base_graph_doc.get("_key"), frontend_url, connector_id=base_graph_doc.get("connectorId"),
    )

    lines = [
        f"Record ID: {record_id}",
        f"Name: {record_name}",
        f"Connector: {connector_name}",
        f"Type: {record_type}",
        f"External ID: {external_id}",
        f"Connector ID: {connector_id or 'N/A'}",
    ]
    if mime_type:
        lines.append(f"MIME Type: {mime_type}")
    if web_url:
        lines.append(f"Web URL: {web_url}")
    return "\n".join(lines)

async def _build_linked_record_context_metadata(
    record_id: str,
    graph_provider: IGraphDBProvider,
    doc_index: dict[str, dict[str, Any]],
    frontend_url: str | None,
    *,
    vrid: str | None = None,
    blob_store: Any = None,  # noqa: ANN401
    org_id: str = "",
    lookup_result: dict[str, Any] | None = None,
    type_doc: dict[str, Any] | None = None,
    record_reader: RecordArtifactReader | None = None,
) -> str | None:
    """Build linked-record context (metadata + type fields + summary, no blocks).

    The base doc is guaranteed present in doc_index by the caller. When the record
    is indexed (has a vrid), the blob supplies the summary; otherwise metadata only.

    `lookup_result` and `type_doc` are pre-resolved by the caller in one batched
    query each. Both fall back to the per-record path when absent, so a batch
    miss costs a query rather than losing the field. `record_reader` is the
    batch's reader (``for_batch``).
    """
    base_doc = doc_index.get(record_id)
    if not base_doc or not isinstance(base_doc, dict):
        return None
    await prepare_shown_fields([base_doc])
    try:
        blob_record = None
        if vrid and blob_store and org_id:
            try:
                # Only metadata and the summary are used: the blocks need not be decoded.
                blob_record = await (record_reader or record_artifact_reader(blob_store)).read_record(
                    vrid, org_id, lookup=lookup_result, head_only=True
                )
            except Exception as e:
                logger.debug(
                    "Linked record context: blob fetch failed for %s (vrid=%s): %s",
                    record_id, vrid, error_text(e),
                )

        if blob_record and isinstance(blob_record, dict):
            record_dict = _merge_graph_into_blob_record(blob_record, base_doc)
        else:
            record_dict = _build_record_dict_from_graph_base(base_doc)

        type_graph_doc = type_doc
        if type_graph_doc is None:
            type_graph_doc = await _fetch_type_specific_doc(
                graph_provider, record_id, record_dict.get("record_type")
            )
        record_instance = create_record_instance_from_dict(record_dict, type_graph_doc)
        if record_instance:
            return record_instance.to_llm_linked_context(frontend_url)

        return _base_record_context_metadata_from_graph(base_doc, frontend_url=frontend_url)
    except Exception as e:
        logger.warning(
            "Linked record context: failed for %s: %s", record_id, error_text(e),
        )
        return None

# Graph context enrichment (dependent parents + record relations)

def _relation_display_label(relation: RecordRelations, outgoing: bool) -> str:  # noqa: FBT001
    if relation == RecordRelations.ATTACHMENT:
        return "ATTACHMENT" if outgoing else "PARENT"
    if relation == RecordRelations.PARENT_CHILD:
        return "CHILD" if outgoing else "PARENT"
    return relation.value


async def _relations_per_record(
    graph_provider: IGraphDBProvider,
    record_ids: list[str],
    relation_types: list[str],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Per-record equivalent of `get_node_relations_batch`, used when the
    batch fails. Concurrent, and a failing pair costs only itself."""
    async def one(record_id: str, relation_type: str, *, outgoing: bool) -> list[dict[str, Any]]:
        fetch = (
            graph_provider.get_parent_record_ids_by_relation_type
            if outgoing
            else graph_provider.get_child_record_ids_by_relation_type
        )
        return await fetch(record_id, relation_type, limit=RELATION_FETCH_LIMIT_PER_DIRECTION)

    jobs = [
        (record_id, relation_type, outgoing)
        for record_id in record_ids
        for relation_type in relation_types
        for outgoing in (True, False)
    ]
    results = await gather_with_concurrency(
        GRAPH_FANOUT_CONCURRENCY,
        *[one(rid, rel, outgoing=out) for rid, rel, out in jobs],
        return_exceptions=True,
    )

    out: dict[str, dict[str, list[dict[str, Any]]]] = {
        record_id: {"parents": [], "children": []} for record_id in record_ids
    }
    for (record_id, relation_type, outgoing), result in zip(jobs, results):
        if isinstance(result, BaseException):
            logger.warning(
                "Graph context enrichment: %s edges failed for %s: %s",
                relation_type, record_id, result,
            )
            continue
        bucket = "parents" if outgoing else "children"
        for edge in result or []:
            if len(out[record_id][bucket]) >= RELATION_FETCH_LIMIT_PER_DIRECTION:
                break
            out[record_id][bucket].append({**edge, "relationType": relation_type})
    return out


async def _fetch_edges_for_records(
    graph_provider: IGraphDBProvider,
    record_ids: list[str],
) -> dict[str, list[tuple[str, str]]]:
    """Return {record_id: [(related_record_id, display_label), ...]} from graph edges.

    Graph API naming is edge-direction based, not familial role:
      parents  → records this hit points to (_from == hit)
      children → records pointing to this hit (_to == hit)

    Batched across records and relation types: the per-record form cost one
    query per relation type per direction, so a turn enriching every hit spent
    4x its hit count on round trips.
    """
    if not record_ids:
        return {}
    by_value = {rel.value: rel for rel in NODE_RELATION_ENRICHMENT_TYPES}
    try:
        relations = await graph_provider.get_node_relations_batch(
            record_ids, list(by_value), limit_per_direction=RELATION_FETCH_LIMIT_PER_DIRECTION,
        )
    except Exception as e:
        # Returning {} here drops linked-record context for every hit in the
        # turn. The per-record form this replaced used return_exceptions=True
        # and lost only the failing pair, so fall back to it rather than
        # degrading the whole turn on one bad batch.
        logger.warning(
            "Graph context enrichment: batch edge query failed, per-record fallback: %s", error_text(e)
        )
        relations = await _relations_per_record(graph_provider, record_ids, list(by_value))

    out: dict[str, list[tuple[str, str]]] = {}
    for record_id in record_ids:
        buckets = relations.get(record_id) or {}
        edges: list[tuple[str, str]] = []
        for bucket, outgoing in (("children", False), ("parents", True)):
            for edge in buckets.get(bucket) or []:
                if not isinstance(edge, dict):
                    continue
                related_id = edge.get("record_id")
                relation = by_value.get(edge.get("relationType"))
                if related_id and relation:
                    edges.append((related_id, _relation_display_label(relation, outgoing)))
        out[record_id] = edges
    return out


async def resolve_frontend_url(
    config_service: ConfigurationService | None,
) -> str | None:
    """Resolve frontend public URL from config service."""
    if not config_service:
        return None
    try:
        endpoints_config = await config_service.get_config(
            config_node_constants.ENDPOINTS.value, default={}, use_cache=True,
        )
        if isinstance(endpoints_config, dict):
            return endpoints_config.get("frontend", {}).get("publicEndpoint")
    except SecretUnavailable:
        raise
    except Exception:
        pass
    return None


def _classify_hits(
    virtual_record_id_to_result: dict[str, dict[str, Any]],
    virtual_to_record_map: dict[str, dict[str, Any]] | None,
) -> tuple[dict[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Classify hits into dependent parents and relation-eligible records.

    Returns:
        (dependent_vrid_to_parent_id, relation_eligible list of (vrid, record_id, record))
    """
    dependent_vrid_to_parent_id: dict[str, str] = {}
    relation_eligible: list[tuple[str, str, dict[str, Any]]] = []

    for vrid, record in virtual_record_id_to_result.items():
        if not record or not isinstance(record, dict):
            continue
        connector_name = record.get("connector_name")
        if not connector_name and virtual_to_record_map:
            connector_name = (virtual_to_record_map.get(vrid) or {}).get("connectorName")
        if not _supports_graph_context_enrichment(connector_name):
            continue

        is_dependent, parent_id = _resolve_dependent_graph_fields(vrid, virtual_to_record_map)
        if is_dependent and parent_id:
            dependent_vrid_to_parent_id[vrid] = parent_id
        elif not is_dependent:
            hit_record_id = record.get("id")
            if hit_record_id:
                relation_eligible.append((vrid, hit_record_id, record))

    return dependent_vrid_to_parent_id, relation_eligible


def _build_relation_buckets(
    relation_eligible: list[tuple[str, str, dict[str, Any]]],
    edge_results: list,
) -> tuple[list[tuple[str, dict[str, Any], dict[str, dict[str, Any]]]], set[str]]:
    """Build per-record relation buckets from edge results.

    Excludes self-references. Returns (buckets, all_related_ids).
    """
    buckets: list[tuple[str, dict[str, Any], dict[str, dict[str, Any]]]] = []
    all_related_ids: set[str] = set()

    for (vrid, hit_record_id, record), edges in zip(relation_eligible, edge_results):
        if isinstance(edges, Exception):
            continue
        exclude_ids = {hit_record_id}
        bucket: dict[str, dict[str, Any]] = {}
        for related_id, label in edges:
            if related_id not in exclude_ids:
                if related_id not in bucket:
                    bucket[related_id] = {"record_id": related_id, "labels": set()}
                bucket[related_id]["labels"].add(label)
        if bucket:
            all_related_ids.update(bucket)
            buckets.append((vrid, record, bucket))

    return buckets, all_related_ids


async def _resolve_target_metadata(
    all_target_ids: set[str],
    doc_index: dict[str, dict[str, Any]],
    graph_provider: IGraphDBProvider,
    in_context_ids: set[str],
    frontend_url: str | None,
    blob_store: Any,  # noqa: ANN401
    org_id: str,
    *,
    full_metadata_ids: set[str] | None = None,
) -> dict[str, str]:
    """Batch-resolve graph docs and context metadata for all target IDs.

    Returns context_map: out-of-context record id -> rendered metadata.
    ``full_metadata_ids`` narrows which records get rendered metadata (one blob
    fetch each); None renders every out-of-context target.
    """
    ids_needing_docs = [rid for rid in all_target_ids if rid not in doc_index]
    context_ids = (
        all_target_ids if full_metadata_ids is None else all_target_ids & full_metadata_ids
    )

    async def _fetch_docs() -> dict[str, dict[str, Any]]:
        """One query per chunk instead of one per record.

        Ids the batch does not return are absent from the result, which is what
        the caller already did with a `get_document` that returned None. If the
        batch itself fails, fall back to the per-id path rather than dropping
        every linked record's metadata.
        """
        if not ids_needing_docs:
            return {}
        collection = CollectionNames.RECORDS.value
        try:
            nodes: list[dict[str, Any]] = []
            for start in range(0, len(ids_needing_docs), GRAPH_BATCH_CHUNK_SIZE):
                nodes.extend(
                    await graph_provider.get_nodes_by_field_in(
                        collection, "id", ids_needing_docs[start:start + GRAPH_BATCH_CHUNK_SIZE]
                    )
                    or []
                )
        except Exception as e:
            logger.warning("Linked record context: batch doc fetch failed, per-id fallback: %s", error_text(e))
            nodes = []

        resolved: dict[str, dict[str, Any]] = {}
        for node in nodes:
            key = (node or {}).get("id") or (node or {}).get("_key")
            if key:
                resolved[key] = node

        # Recover on id coverage, not on an exception: get_nodes_by_field_in
        # catches its own errors and returns [], so a dead database is
        # indistinguishable from "no rows" and the except above never fires.
        # Anything the batch did not account for is retried individually.
        missing = [rid for rid in ids_needing_docs if rid not in resolved]
        if missing:
            per_id = await gather_with_concurrency(
                GRAPH_FANOUT_CONCURRENCY,
                *[graph_provider.get_document(rid, collection) for rid in missing],
                return_exceptions=True,
            )
            resolved.update({
                rid: doc
                for rid, doc in zip(missing, per_id)
                if isinstance(doc, dict) and doc
            })
        return resolved

    try:
        doc_results = await _fetch_docs()
    except Exception as e:
        doc_results = e

    # Populate doc_index from fetched docs
    if ids_needing_docs and not isinstance(doc_results, Exception):
        for rid, doc in doc_results.items():
            if doc and isinstance(doc, dict):
                doc_index[rid] = doc  # noqa: PERF403

    # Build context for out-of-context, non-deleted IDs
    out_of_context_ids = [
        rid for rid in context_ids
        if rid not in in_context_ids
        and doc_index.get(rid) and not doc_index.get(rid, {}).get("isDeleted")
    ]

    context_map: dict[str, str] = {}
    if out_of_context_ids:
        # Each of these has its graph record doc in hand, and that doc carries
        # the virtual record id the lookup query would return; only docs
        # without one (e.g. a projection that left it out) are asked for.
        id_to_vrid: dict[str, str] = {
            rid: vrid for rid in out_of_context_ids
            if (vrid := doc_index[rid].get("virtualRecordId"))
        }
        unresolved = [rid for rid in out_of_context_ids if rid not in id_to_vrid]
        if unresolved:
            try:
                vrid_result = await graph_provider.get_virtual_record_ids_for_record_ids(unresolved)
                if isinstance(vrid_result, dict):
                    id_to_vrid.update(vrid_result)
            except Exception as e:
                logger.warning("Linked record context: virtual record id lookup failed: %s", error_text(e))

        # Resolve both per-record lookups once for the whole batch. Each linked
        # record otherwise pays its own virtual-record mapping query inside
        # read_record, plus its own type-specific get_document.
        blob_lookups: dict[str, dict[str, Any]] = {}
        record_reader = None
        vrids_to_resolve = [
            id_to_vrid[rid] for rid in out_of_context_ids if rid in id_to_vrid
        ]
        if blob_store and org_id and vrids_to_resolve:
            record_reader = await record_artifact_reader(blob_store).for_batch()
            try:
                resolved_lookups = await record_reader.lookup_many(vrids_to_resolve)
                # Anything but a mapping means the pre-resolve did not happen;
                # passing it through would hand the fetch a bogus lookup instead
                # of letting it resolve the id itself.
                if isinstance(resolved_lookups, dict):
                    blob_lookups = resolved_lookups
            except Exception as e:
                logger.warning(
                    "Linked record context: batch virtual-record lookup failed, "
                    "resolving per record: %s", error_text(e),
                )
        type_docs = await _fetch_type_specific_docs_batched(
            graph_provider, out_of_context_ids, doc_index
        )
        # Only the hit records' apps were learned: a related record's link would read its app as unknown.
        await learn_app_types(graph_provider, [doc_index[rid].get("connectorId") for rid in out_of_context_ids])

        ctx_results = await gather_with_concurrency(
            GRAPH_FANOUT_CONCURRENCY,
            *[
                _build_linked_record_context_metadata(
                    rid, graph_provider, doc_index, frontend_url,
                    vrid=id_to_vrid.get(rid),
                    blob_store=blob_store if rid in id_to_vrid else None,
                    org_id=org_id,
                    lookup_result=blob_lookups.get(id_to_vrid.get(rid) or ""),
                    type_doc=type_docs.get(rid),
                    record_reader=record_reader,
                )
                for rid in out_of_context_ids
            ],
            return_exceptions=True,
        )
        for rid, ctx in zip(out_of_context_ids, ctx_results):
            if not isinstance(ctx, Exception) and ctx:
                context_map[rid] = ctx  # noqa: PERF403

    return context_map


def _annotate_dependent_parents(
    dependent_vrid_to_parent_id: dict[str, str],
    flattened_results: list[dict[str, Any]],
    in_context_ids: set[str],
    doc_index: dict[str, dict[str, Any]],
    context_map: dict[str, str],
) -> None:
    """Attach parent_node_relation to flattened_results for dependent records."""
    unique_parent_ids = set(dependent_vrid_to_parent_id.values())
    parent_id_to_metadata: dict[str, dict[str, Any]] = {}

    for parent_id in unique_parent_ids:
        if parent_id in in_context_ids:
            doc = doc_index.get(parent_id)
            record_name = _record_name_from_graph_doc(doc) if doc else "Unknown"
            parent_id_to_metadata[parent_id] = {
                "record_id": parent_id,
                "record_name": record_name,
            }
        elif parent_id in context_map:
            parent_id_to_metadata[parent_id] = {
                "record_id": parent_id,
                "context_metadata": context_map[parent_id],
            }

    annotated = 0
    for result in flattened_results:
        vrid = result.get("virtual_record_id")
        if not vrid or vrid not in dependent_vrid_to_parent_id:
            continue
        parent_id = dependent_vrid_to_parent_id[vrid]
        if parent_id in parent_id_to_metadata:
            result["parent_node_relation"] = parent_id_to_metadata[parent_id]
            annotated += 1

    logger.info(
        "Dependent parent enrichment: %d dependents, %d rows annotated",
        len(dependent_vrid_to_parent_id), annotated,
    )


def _annotate_node_relations(
    relation_buckets: list[tuple[str, dict[str, Any], dict[str, dict[str, Any]]]],
    doc_index: dict[str, dict[str, Any]],
    in_context_ids: set[str],
    context_map: dict[str, str],
    full_metadata_by_hit: dict[str, set[str]] | None = None,
    truncated_record_ids: set[str] | None = None,
) -> None:
    """Attach node_relations to hit records from relation buckets.

    ``full_metadata_by_hit`` caps which relations of each hit carry
    context_metadata; None lets every resolved one through.
    """
    enriched_count = 0
    for vrid, record, bucket in relation_buckets:
        allowed_full = None if full_metadata_by_hit is None else full_metadata_by_hit.get(vrid, set())
        relations: list[dict[str, Any]] = []
        for rid, entry in bucket.items():
            doc = doc_index.get(rid)
            if not doc or doc.get("isDeleted"):
                continue
            rel: dict[str, Any] = {
                "record_id": rid,
                "record_name": _record_name_from_graph_doc(doc),
                "labels": sorted(entry["labels"]),
            }
            if (
                rid not in in_context_ids
                and rid in context_map
                and (allowed_full is None or rid in allowed_full)
            ):
                rel["context_metadata"] = context_map[rid]
            relations.append(rel)
        if relations:
            record["node_relations"] = relations
            if truncated_record_ids and record.get("id") in truncated_record_ids:
                record["node_relations_truncated"] = True
            enriched_count += 1

    logger.info("Record relation enrichment: %d records enriched", enriched_count)


async def accessible_node_names(
    graph_provider: IGraphDBProvider,
    node_ids: set[str],
    user_id: str,
    org_id: str,
    *,
    with_placeholders: bool = False,
    opening: bool = False,
    timeout: float | None = None,
) -> dict[str, str]:
    """The nodes among ``node_ids`` (records, record groups, apps) the user may
    access, each with its current name, from one ``check_access``. No identity
    means nothing is accessible; a user lookup that fails raises
    PermissionVerificationUnavailableError, as the check itself does.

    A placeholder record is left out: it is shown in listings, but it is not a
    record to read, so a caller that serves a record's content or metadata gets
    the same answer as for one the user cannot read. ``with_placeholders`` keeps
    placeholders in, for a caller that only names related records. ``opening``
    is for a caller about to open what it asks about: a record the check could
    not decide raises, where a list goes on without it. ``timeout`` is the
    check's limit per statement (``check_access``)."""
    if not node_ids or not user_id or not org_id:
        return {}
    from app.edition_config import user_lookup_scope

    try:
        user = await get_caller_user(graph_provider, user_id, raise_on_error=True, **user_lookup_scope(org_id))
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    user_key = (user or {}).get("id") or (user or {}).get("_key")
    if not user_key:
        return {}
    found = await graph_provider.check_access(
        user_key, org_id, node_ids=node_ids, **({"timeout": timeout} if timeout is not None else {}),
    )
    if opening and found.undecided:
        raise PermissionVerificationUnavailableError()
    ids = found.node_ids if with_placeholders else found.node_ids - found.placeholder_ids
    return {node_id: found.names.get(node_id, "") for node_id in ids}


async def accessible_node_ids(
    graph_provider: IGraphDBProvider,
    node_ids: set[str],
    user_id: str,
    org_id: str,
    *,
    with_placeholders: bool = False,
    opening: bool = False,
) -> set[str]:
    """The subset of ``node_ids`` the user may access (``accessible_node_names``)."""
    return set(await accessible_node_names(
        graph_provider, node_ids, user_id, org_id, with_placeholders=with_placeholders, opening=opening,
    ))


async def accessible_node_ids_for_enrichment(
    graph_provider: IGraphDBProvider,
    node_ids: set[str],
    user_id: str,
    org_id: str,
) -> set[str]:
    """``accessible_node_ids`` for context enrichment, which is optional: when the
    check cannot answer, no neighbour is named and the turn goes on. A placeholder
    is not named: nobody can open it, so no reader could be given what it says."""
    try:
        return await accessible_node_ids(graph_provider, node_ids, user_id, org_id)
    except PermissionVerificationUnavailableError as exc:
        logger.warning("Enrichment access check unavailable; naming no neighbours: %s", error_text(exc))
        return set()


AdmitIds = Callable[[set[str]], Awaitable[set[str] | None]]
"""Of the ids, those the turn's people scope admits; None when the turn has no scope (all of them)."""


async def _not_admitted(admit_ids: AdmitIds, ids: set[str]) -> set[str]:
    """The ``ids`` the scope leaves out. Raises when the scope cannot answer."""
    if not ids:
        return set()
    kept = await admit_ids(set(ids))
    return set() if kept is None else ids - set(kept)


async def enrich_records_with_graph_context(
    virtual_record_id_to_result: dict[str, dict[str, Any]],
    graph_provider: IGraphDBProvider | None = None,
    flattened_results: list[dict[str, Any]] | None = None,
    virtual_to_record_map: dict[str, dict[str, Any]] | None = None,
    doc_index: dict[str, dict[str, Any]] | None = None,
    blob_store: Any = None,  # noqa: ANN401
    org_id: str = "",
    config_service: "ConfigurationService | None" = None,
    *,
    user_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    admit_ids: AdmitIds | None = None,
) -> None:
    """
    Unified graph context enrichment for search results. Performs both:
      1. Dependent parent annotation (isDependentNode -> parent metadata on flattened_results)
      2. Record relation enrichment (graph edges -> node_relations on hit records)

    Only records ``user_id`` may read are shown: hits were adjudicated by the
    search, and everything reached from them is adjudicated here. If that check
    cannot run nothing is added; the hits themselves are left untouched.
    ``connection_sources`` is a connected app's limit: a record reached from a
    hit that lies outside it (a parent, child, attachment or link) is not
    named, so the app learns nothing about what its limit leaves out.
    ``admit_ids`` is the turn's people scope: a record reached from a hit that it
    does not admit is not named either; folders stay. If it cannot answer, nothing is added.
    All graph/blob calls are batched and deduplicated across both paths.
    """
    if not graph_provider or flattened_results is None:
        return
    if not user_id:
        logger.warning("Graph context enrichment skipped: no user_id to check access for")
        return

    if doc_index is None:
        doc_index = _build_record_id_to_graph_doc_index(virtual_to_record_map)
        _extend_record_id_index_from_hit_records(doc_index, virtual_record_id_to_result)

    in_context_ids: set[str] = {
        rec["id"] for rec in virtual_record_id_to_result.values()
        if isinstance(rec, dict) and rec.get("id")
    }

    # Step 1: Classify hits into dependent vs relation-eligible
    dependent_vrid_to_parent_id, relation_eligible = _classify_hits(
        virtual_record_id_to_result, virtual_to_record_map,
    )
    if not dependent_vrid_to_parent_id and not relation_eligible:
        return

    # Step 2: Fetch edges for relation-eligible hits, alongside the frontend URL
    eligible_ids = [rid for _, rid, _ in relation_eligible]

    async def _no_edges() -> dict[str, list[tuple[str, str]]]:
        return {}

    frontend_url, edges_by_record = await asyncio.gather(
        resolve_frontend_url(config_service),
        _fetch_edges_for_records(graph_provider, eligible_ids) if eligible_ids else _no_edges(),
    )
    edge_results = [edges_by_record.get(rid, []) for rid in eligible_ids]

    # Step 3: Build relation buckets from edges
    relation_buckets, all_related_ids = _build_relation_buckets(
        relation_eligible, edge_results,
    )

    # Step 4: One access check for everything reached from the hits. The hits
    # themselves were adjudicated by the search.
    to_check = (all_related_ids | set(dependent_vrid_to_parent_id.values())) - in_context_ids
    readable_ids = set(in_context_ids)
    if to_check:
        try:
            readable_ids |= await graph_provider.filter_accessible_record_ids(list(to_check), user_id, org_id)
        except Exception as exc:
            # Fail closed: without a verdict a related record may be one the user cannot open.
            logger.warning("Graph context enrichment skipped: access check unavailable: %s", error_text(exc))
            return
    if connection_sources is not None:
        from app.modules.retrieval.selection_scope import outside_connection

        # Hits are inside the limit already; every record reached from them,
        # parent, child, attachment or link, is checked against it.
        try:
            readable_ids -= await outside_connection(
                graph_provider, user_id, org_id, readable_ids - in_context_ids, connection_sources,
            )
        except Exception as exc:
            logger.warning("Graph context enrichment skipped: limit check unavailable: %s", error_text(exc))
            return
    if admit_ids is not None:
        try:
            readable_ids -= await _not_admitted(admit_ids, readable_ids - in_context_ids)
        except Exception as exc:
            logger.warning("Graph context enrichment skipped: people check unavailable: %s", error_text(exc))
            return

    # Keep each hit's first MAX_RELATED_RECORDS_PER_HIT readable relations (parents
    # come first), and full metadata for the first MAX_FULL_METADATA_RELATED_PER_HIT.
    dependent_vrid_to_parent_id = {
        vrid: pid for vrid, pid in dependent_vrid_to_parent_id.items() if pid in readable_ids
    }
    full_metadata_ids = set(dependent_vrid_to_parent_id.values()) - in_context_ids
    full_metadata_by_hit: dict[str, set[str]] = {}
    truncated_record_ids: set[str] = set()
    readable_buckets = []
    for vrid, record, bucket in relation_buckets:
        kept = [rid for rid in bucket if rid in readable_ids]
        if len(kept) > MAX_RELATED_RECORDS_PER_HIT:
            truncated_record_ids.add(record.get("id"))
            kept = kept[:MAX_RELATED_RECORDS_PER_HIT]
        if kept:
            readable_buckets.append((vrid, record, {rid: bucket[rid] for rid in kept}))
            full = [rid for rid in kept if rid not in in_context_ids][:MAX_FULL_METADATA_RELATED_PER_HIT]
            full_metadata_by_hit[vrid] = set(full)
            full_metadata_ids.update(full)
    relation_buckets = readable_buckets

    all_target_ids = {rid for _, _, bucket in relation_buckets for rid in bucket}
    all_target_ids |= set(dependent_vrid_to_parent_id.values())
    if not all_target_ids:
        return

    # Step 5: Batch resolve docs and build context metadata
    context_map = await _resolve_target_metadata(
        all_target_ids, doc_index, graph_provider,
        in_context_ids, frontend_url, blob_store, org_id,
        full_metadata_ids=full_metadata_ids,
    )
    if connection_sources is not None or admit_ids is not None:
        # Each related record's own header names its parent and links too.
        shown = [
            {"id": rid, "context_metadata": text, "connector_id": (doc_index.get(rid) or {}).get("connectorId")}
            for rid, text in context_map.items()
        ]
        await keep_record_text_inside_connection(
            shown, graph_provider, user_id, org_id, connection_sources, admit_ids=admit_ids,
        )
        context_map = {rec["id"]: rec["context_metadata"] for rec in shown}

    # Step 6: Distribute results
    if dependent_vrid_to_parent_id:
        _annotate_dependent_parents(
            dependent_vrid_to_parent_id, flattened_results,
            in_context_ids, doc_index, context_map,
        )
    if relation_buckets:
        _annotate_node_relations(
            relation_buckets, doc_index, in_context_ids, context_map,
            full_metadata_by_hit, truncated_record_ids,
        )


def build_parent_info(result: dict[str, Any]) -> str:
    """Build parent record metadata string from a result's parent_node_relation."""
    parent_rel = result.get("parent_node_relation")
    if not parent_rel:
        return ""

    lines = ["\n* This record depends on:"]
    context_metadata = parent_rel.get("context_metadata")
    if context_metadata:
        lines.append(context_metadata)
    else:
        record_id = parent_rel.get("record_id", "")
        record_name = parent_rel.get("record_name", "Unknown")
        lines.append(f"  Record ID: {record_id} | Name: {record_name}")

    parent_info = "\n".join(lines) + "\n"
    return parent_info  # noqa: RET504

# Records shown per direction under a hit's "Mentioned in" / "Links to".
MAX_ADDRESS_LINKS_PER_HIT = 10
# A linked record's name is one line of data in the header: no line breaks.
_MAX_LINKED_NAME_CHARS = 200
_ADDRESS_LINK_SECTIONS = (("mentioned_in", "Mentioned in"), ("links_to", "Links to"))

# The record types that carry a state of their own: open or done, merged or
# closed, and when. Every other type (a page, a message, a file) has none, so
# its type-specific document is never read for a status.
_STATUS_RECORD_TYPES = frozenset({
    RecordType.TICKET.value,
    RecordType.PULL_REQUEST.value,
    RecordType.PROJECT.value,
    RecordType.RELEASE.value,
    RecordType.ITERATION.value,
})
# A status phrase is one line of data, like a linked record's name.
_MAX_STATUS_CHARS = 160


def status_summary_from_graph(
    base_doc: dict[str, Any], type_doc: dict[str, Any] | None,
) -> str | None:
    """``Record.status_summary`` of a record read from the graph: its base
    document (``records``) and its type-specific one (``tickets``, ``prs``)."""
    if not type_doc or base_doc.get("recordType") not in _STATUS_RECORD_TYPES:
        return None
    record = create_record_instance_from_dict(_build_record_dict_from_graph_base(base_doc), type_doc)
    summary = record.status_summary() if record else None
    if not summary:
        return None
    return " ".join(summary.split())[:_MAX_STATUS_CHARS]


async def status_summaries_by_id(
    graph_provider: IGraphDBProvider,
    base_docs: dict[str, dict[str, Any]],
) -> dict[str, str]:
    """Each record's status phrase, by id, for those that have one.

    One query per type collection, for the records whose type has a state.
    A status is never what decides whether a record is shown, so a read that
    fails leaves those records without one rather than failing the caller.
    """
    wanted = [
        rid for rid, doc in base_docs.items()
        if isinstance(doc, dict) and doc.get("recordType") in _STATUS_RECORD_TYPES
    ]
    if not wanted:
        return {}
    try:
        type_docs = await _fetch_type_specific_docs_batched(graph_provider, wanted, base_docs)
    except Exception as e:
        logger.warning("Record status read skipped: %s", error_text(e))
        return {}
    summaries: dict[str, str] = {}
    for rid in wanted:
        summary = status_summary_from_graph(base_docs[rid], type_docs.get(rid))
        if summary:
            summaries[rid] = summary
    return summaries


async def enrich_records_with_address_links(
    virtual_record_id_to_result: dict[str, dict[str, Any]],
    graph_provider: IGraphDBProvider | None,
    org_id: str,
    *,
    user_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    admit_ids: AdmitIds | None = None,
) -> None:
    """Attach to each hit the records that name it, and that it names, by web
    address or issue key: a Slack thread that pasted a pull request's link, the
    Jira issue a pull request's title names.

    For every connector: these joins cross connectors, so the per-connector
    rollout gate of ``enrich_records_with_graph_context`` does not apply. Only
    records ``user_id`` may read are shown; if that check cannot run, nothing
    is added. ``connection_sources`` is a connected app's limit: a record
    outside it is not shown either, nor one the turn's people scope (``admit_ids``) does not admit. Sets ``record["address_links"]`` to
    ``{"mentioned_in": [...], "links_to": [...]}``, each item
    ``{"record_id", "record_name", "connector_name", "record_type"}`` and,
    for a ticket, pull request or project, ``"status"``: "the pull request
    this thread links was merged on X" needs no second search.
    """
    if not graph_provider or not user_id or not org_id:
        return
    hits = {
        rec["id"]: rec for rec in virtual_record_id_to_result.values()
        if isinstance(rec, dict) and rec.get("id")
    }
    # Whatever an earlier call attached was checked for another request; this
    # one decides afresh, including when it adds nothing.
    for rec in hits.values():
        rec.pop("address_links", None)
    if not hits:
        return
    try:
        # Every joined record: access is checked before the cap, so a record the
        # user cannot open never takes the place of one they can.
        links = await graph_provider.get_address_links_batch(list(hits), org_id)
    except Exception as e:
        logger.warning("Address link enrichment skipped: %s", error_text(e))
        return
    if not isinstance(links, dict):
        return
    # Only well-formed rows: {record_id: {"mentioned_in": [ids], "links_to": [ids]}}.
    links = {
        record_id: {
            direction: [rid for rid in found.get(direction) or [] if isinstance(rid, str)]
            for direction, _title in _ADDRESS_LINK_SECTIONS
        }
        for record_id, found in links.items()
        if isinstance(found, dict)
    }
    wanted: list[str] = list(dict.fromkeys(
        rid
        for found in links.values()
        for direction, _title in _ADDRESS_LINK_SECTIONS
        for rid in found[direction]
    ))
    if not wanted:
        return
    try:
        readable: set[str] = set()
        for start in range(0, len(wanted), GRAPH_BATCH_CHUNK_SIZE):
            readable |= await graph_provider.filter_accessible_record_ids(
                wanted[start:start + GRAPH_BATCH_CHUNK_SIZE], user_id, org_id,
            )
        if connection_sources is not None:
            from app.modules.retrieval.selection_scope import outside_connection

            readable -= await outside_connection(graph_provider, user_id, org_id, readable, connection_sources)
        if admit_ids is not None:
            readable -= await _not_admitted(admit_ids, readable)
        # Names only for what can be shown: at most the cap per direction per hit.
        shown: list[str] = list(dict.fromkeys(
            rid
            for record_id in hits
            for direction, _title in _ADDRESS_LINK_SECTIONS
            for rid in [
                r for r in ((links or {}).get(record_id) or {}).get(direction) or []
                if r in readable and r != record_id
            ][:MAX_ADDRESS_LINKS_PER_HIT]
        ))
        docs: list[dict[str, Any]] = []
        for start in range(0, len(shown), GRAPH_BATCH_CHUNK_SIZE):
            docs.extend(await graph_provider.get_records_by_record_ids(
                shown[start:start + GRAPH_BATCH_CHUNK_SIZE], org_id,
            ) or [])
    except Exception as e:
        # Fail closed: without a verdict a linked record may be one the user cannot open.
        logger.warning("Address link enrichment skipped: access check unavailable: %s", error_text(e))
        return
    by_id = {
        (doc.get("id") or doc.get("_key")): doc for doc in docs or [] if isinstance(doc, dict)
    }
    statuses = await status_summaries_by_id(graph_provider, by_id)

    def _row(rid: str) -> dict[str, Any]:
        row = {
            "record_id": rid,
            "record_name": " ".join(_record_name_from_graph_doc(by_id[rid]).split())[
                :_MAX_LINKED_NAME_CHARS
            ],
            "connector_name": by_id[rid].get("connectorName") or "",
            "record_type": by_id[rid].get("recordType") or "",
        }
        if rid in statuses:
            row["status"] = statuses[rid]
        return row

    for record_id, record in hits.items():
        found = (links or {}).get(record_id) or {}
        attached: dict[str, list[dict[str, Any]]] = {}
        for direction, _title in _ADDRESS_LINK_SECTIONS:
            rows = [
                _row(rid)
                for rid in found.get(direction) or []
                if rid in by_id and rid != record_id
            ][:MAX_ADDRESS_LINKS_PER_HIT]
            if rows:
                attached[direction] = rows
        if attached:
            record["address_links"] = attached


async def enrich_read_records_with_address_links(
    records: list[dict[str, Any]],
    graph_provider: IGraphDBProvider | None,
    org_id: str | None,
    *,
    user_id: str | None,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    admit_ids: AdmitIds | None = None,
) -> None:
    """``enrich_records_with_address_links`` for records read by id (a fetch,
    the record-content API), which do not pass through the search pipeline:
    the pull request a thread links, with whether and when it merged."""
    if not records:
        return
    await enrich_records_with_address_links(
        {str(i): record for i, record in enumerate(records) if isinstance(record, dict)},
        graph_provider,
        org_id or "",
        user_id=user_id or "",
        connection_sources=connection_sources,
        admit_ids=admit_ids,
    )


# How a linked record's direction is named in the search API's JSON.
_SEARCH_LINK_RELATIONS = {"mentioned_in": "mentionedIn", "links_to": "linksTo"}


async def describe_search_records(
    records: list[dict[str, Any]],
    graph_provider: IGraphDBProvider | None,
    org_id: str,
    *,
    user_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    admit_ids: AdmitIds | None = None,
) -> None:
    """Add to each record document the search API returns where it stands
    and what it links to, so an API caller sees what the assistant sees.

    Sets ``statusSummary`` on a ticket, pull request or project ("Merged
    2026-09-25 by alice"), ``linkedRecords`` on a record that names, or
    is named by, records the user may read: each ``{relation, recordId,
    recordName, recordType, connector, status?}``, and ``headerDetails`` on
    one whose source metadata gives header lines (``Record.to_llm_context``),
    each from the record's own fields. Every key is left out when there is
    nothing to say.
    """
    docs: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        record.pop("statusSummary", None)
        record.pop("linkedRecords", None)
        record.pop("headerDetails", None)
        rid = record.get("_key") or record.get("id")
        if rid:
            docs[rid] = record
    from app.core.org_context import org_of

    await prepare_shown_fields(docs.values())
    for doc in docs.values():
        fields = edition_fields_of(doc)
        if not fields:
            continue
        shown = shown_edition_fields(fields, org_of(doc))
        if shown != fields:
            doc[EDITION_FIELDS_KEY] = shown
        lines = source_metadata().context_lines(shown)
        # As the header shows them: a value cannot start a line of its own.
        details = [one_line(line).replace("\x85", "\\x85") for line in lines]
        if details:
            doc["headerDetails"] = details
    if not docs or not graph_provider:
        return
    for rid, summary in (await status_summaries_by_id(graph_provider, docs)).items():
        docs[rid]["statusSummary"] = summary
    holders = {rid: {"id": rid} for rid in docs}
    await enrich_records_with_address_links(
        holders, graph_provider, org_id, user_id=user_id, connection_sources=connection_sources,
        admit_ids=admit_ids,
    )
    for rid, holder in holders.items():
        links = holder.get("address_links") or {}
        linked = [
            {
                "relation": relation,
                "recordId": row["record_id"],
                "recordName": row["record_name"],
                "recordType": row.get("record_type") or "",
                "connector": row.get("connector_name") or "",
                **({"status": row["status"]} if row.get("status") else {}),
            }
            for direction, relation in _SEARCH_LINK_RELATIONS.items()
            for row in links.get(direction) or []
        ]
        if linked:
            docs[rid]["linkedRecords"] = linked


def build_address_links_info(record: dict[str, Any]) -> str:
    """The records that name this one ("Mentioned in") and that it names
    ("Links to"), as ``enrich_records_with_address_links`` attached them."""
    links = record.get("address_links")
    if not links:
        return ""
    # Names come from other systems: each field is escaped data inside its own
    # tag, so a name cannot read as an instruction or close the record header.
    lines: list[str] = []
    for direction, title in _ADDRESS_LINK_SECTIONS:
        rows = links.get(direction) or []
        if not rows:
            continue
        lines.append(f"\n* {title}:")
        for row in rows:
            record_id = html.escape(str(row.get("record_id", "")), quote=True)
            source = html.escape(str(row.get("connector_name") or ""), quote=True)
            name = html.escape(str(row.get("record_name") or "Unknown"), quote=False)
            # Type and status only when known, so a row from an older
            # enrichment renders exactly as it did.
            extra = ""
            if row.get("record_type"):
                extra += f' type="{html.escape(str(row["record_type"]), quote=True)}"'
            if row.get("status"):
                extra += f' status="{html.escape(str(row["status"]), quote=True)}"'
            lines.append(
                f'  <linked_record record_id="{record_id}" source="{source}"{extra}>'
                f"<record_name>{name}</record_name></linked_record>"
            )
    return "\n".join(lines) + "\n" if lines else ""


def record_header_metadata(record: dict[str, Any], hints: ReadHints = FETCH_RECORD_HINTS) -> str:
    """A read record's metadata as its header shows it: its own fields, then
    the records that name it and that it names, when those were attached.

    A Slack record whose messages have replies also says how many and how to
    read them (`hints.thread`): the replies are records of their own. So are
    the other mails of a mail's thread, and a mail says how to reach them
    (`hints.mail_thread`), whether or not it has any.
    """
    metadata = record.get("context_metadata")
    if not isinstance(metadata, str):
        metadata = ""
    note = replies_note(record, hints.thread)
    if hints.mail_thread and record.get("record_type") in (RecordType.MAIL.value, RecordType.GROUP_MAIL.value):
        note = f"* Email thread: {hints.mail_thread} to see the mails before and after this one"
    if note:
        metadata = f"{metadata}\n{note}" if metadata else note
    links = build_address_links_info(record)
    return f"{metadata}{links.rstrip()}" if links else metadata


def build_node_relations_info(record: dict[str, Any]) -> str:
    """Build related records grouped by relation label (ATTACHMENT/CHILD/PARENT).

    Each label is rendered once as a heading with all its records listed
    underneath, so a label never repeats per row. A record reached via more than
    one relation type appears under each of its labels.
    """
    relations = record.get("node_relations")
    if not relations:
        return ""

    label_to_rels: dict[str, list[dict[str, Any]]] = {}
    for rel in relations:
        if not isinstance(rel, dict):
            continue
        for label in (rel.get("labels") or ["RELATED"]):
            label_to_rels.setdefault(label, []).append(rel)

    if not label_to_rels:
        return ""

    lines = ["\n* Related records:"]
    for label in sorted(label_to_rels):
        lines.append(f"  {label}:")
        for rel in label_to_rels[label]:
            context_metadata = rel.get("context_metadata")
            if context_metadata:
                # Indent the remaining fields one tab deeper than the "Record ID"
                # line so full-metadata records stand apart from id+name-only rows.
                lines.append("    - " + context_metadata.replace("\n", "\n          "))
            else:
                record_id = rel.get("record_id", "")
                record_name = rel.get("record_name", "Unknown")
                lines.append(f"    - Record ID: {record_id} | Name: {record_name}")
    if record.get("node_relations_truncated"):
        # No count: it would reveal how many linked records the user cannot see.
        lines.append("  (more related records exist; not shown)")
    return "\n".join(lines) + "\n"

# FK table enrichment (runs before doc_index in chatbot; extends virtual_record_id_to_result)

async def live_record_ids(
    graph_provider: IGraphDBProvider, record_ids: Iterable[str | None], org_id: str | None
) -> set[str]:
    """The ids among ``record_ids`` that are live records of ``org_id``.

    The FK edge reads return tables in the trash too, so without this a dropped
    table's DDL and rows reach the answer through a table that references it.
    A failed lookup, or no org to scope it to, counts as nothing live.
    """
    ids = list(dict.fromkeys(rid for rid in record_ids if rid))
    if not ids or not org_id:
        return set()
    try:
        docs = await graph_provider.get_records_by_record_ids(
            ids, org_id, visibility=RecordVisibility.LIVE
        )
    except Exception as e:
        logger.warning("FK enrichment: live-record check failed, leaving related tables out: %s", error_text(e))
        return set()
    return {
        key for doc in docs or [] if isinstance(doc, dict) and (key := doc.get("_key") or doc.get("id"))
    }


_EXTERNAL_PARENT_LINE = "External Parent ID: "
_LINKED_RECORD_LINE = "* Linked Record ID: "
_SOURCE_PATH_LINE = "Path: "
# A deal's org and product lines name each one as ``from records/<id>``.
_RECORD_REF_TEXT = f"from {CollectionNames.RECORDS.value}/"
_RECORD_REF = re.compile(rf"\b{_RECORD_REF_TEXT}([\w-]+)")


def _named_record_ids(text: str) -> set[str]:
    ids: set[str] = set()
    # Nearly no text names a record: look for the words before going through the lines.
    if _LINKED_RECORD_LINE in text:
        ids.update(
            line[len(_LINKED_RECORD_LINE):].strip()
            for line in text.split("\n") if line.startswith(_LINKED_RECORD_LINE)
        )
    if _RECORD_REF_TEXT in text:
        ids.update(_RECORD_REF.findall(text))
    return ids - {""}


_FOLDERS_LINE = "Location: "
_LOCATED_IN = re.compile(r"\((?:Record Group|Record) ID: ([^()\s]+)\)")


def folders_named(text: object) -> set[str]:
    """The folders and parents the ``Location`` line of a record's text names (``knowledge_graph.location``). Not the app
    it is in, which is no news to anyone who can open the record."""
    if not isinstance(text, str):
        return set()
    return {i for line in text.split("\n") if line.startswith(_FOLDERS_LINE) for i in _LOCATED_IN.findall(line)}


def _says_external_parent(text: object) -> bool:
    return isinstance(text, str) and any(
        line.startswith(_EXTERNAL_PARENT_LINE) and line != f"{_EXTERNAL_PARENT_LINE}N/A"
        for line in text.split("\n")
    )


def _text_inside(text: str, inside: set[str], *, keep_parent: bool) -> str:
    lines: list[str] = []
    for line in text.split("\n"):
        if line.startswith(_EXTERNAL_PARENT_LINE) and not keep_parent:
            lines.append(f"{_EXTERNAL_PARENT_LINE}N/A")
        elif line.startswith(_SOURCE_PATH_LINE):
            continue
        elif line.startswith(_LINKED_RECORD_LINE) and line[len(_LINKED_RECORD_LINE):].strip() not in inside:
            continue
        elif any(ref not in inside for ref in _RECORD_REF.findall(line)):
            continue
        else:
            lines.append(line)
    return "\n".join(lines)


async def _keep_named_records_admitted(
    records: Iterable[dict[str, Any] | None], admit_ids: AdmitIds,
) -> None:
    """Drop the lines that name a record the people scope does not admit. When
    the scope cannot answer, every such line goes."""
    held = [rec for rec in records if isinstance(rec, dict) and isinstance(rec.get("context_metadata"), str)]
    named = {i for rec in held for i in _named_record_ids(rec["context_metadata"])}
    try:
        inside = named - await _not_admitted(admit_ids, named)
    except Exception as exc:
        logger.warning("Record text people check skipped: %s", error_text(exc))
        inside = set()
    for rec in held:
        if _named_record_ids(rec["context_metadata"]) <= inside:
            continue
        rec["context_metadata"] = "\n".join(
            line for line in rec["context_metadata"].split("\n")
            if _named_record_ids(line) <= inside
        )


async def keep_record_text_inside_connection(
    records: Iterable[dict[str, Any] | None],
    graph_provider: IGraphDBProvider | None,
    user_id: str,
    org_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None,
    *,
    admit_ids: AdmitIds | None = None,
) -> None:
    """Leave out of each record's rendered text (``context_metadata``) what a
    connected app's limit does not cover: the source system's parent id (its
    ``External Parent ID`` line), the file's source path (``Path:`` and
    ``file_path``), and every record it names that lies outside the limit (a
    link's ``Linked Record ID``, a deal's orgs and products).

    A record whose whole app the limit covers is left as it is. Otherwise its
    parent is judged by its own node, and left out when there is none to judge;
    when the check cannot run, every name goes. Nothing is asked of the graph
    without a limit.

    Under a people scope (``admit_ids``) a record's text also leaves out each
    record it names that the scope does not admit, with or without a limit."""
    if connection_sources is None:
        if admit_ids is not None:
            await _keep_named_records_admitted(records, admit_ids)
        return
    whole_apps = set(connection_sources.get("apps") or ())
    recs = [rec for rec in records if isinstance(rec, dict)]

    def app_of(rec: dict[str, Any]) -> str | None:
        return rec.get("connector_id") or rec.get("connectorId")

    def judged_by_parent(rec: dict[str, Any]) -> bool:
        return bool(rec.get("parent_external_record_id") or _says_external_parent(rec.get("context_metadata")))

    parent_of: dict[str, str] = {}
    app_from_graph: dict[str, str] = {}
    inside: set[str] = set()
    try:
        if graph_provider is not None:
            # A record read without its app (a navigate or lookup block) is
            # looked up, so a whole-app limit leaves it as it is too.
            asked = [
                str(rec["id"]) for rec in recs
                if rec.get("id") and (
                    (app_of(rec) is None and whole_apps)
                    or (app_of(rec) not in whole_apps and judged_by_parent(rec))
                )
            ]
            docs = (await graph_provider.get_records_by_record_ids(list(dict.fromkeys(asked)), org_id) or []) if asked else []
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                key = str(doc.get("id") or doc.get("_key"))
                if doc.get("connectorId"):
                    app_from_graph[key] = doc["connectorId"]
                if doc.get("parentNodeId"):
                    parent_of[key] = doc["parentNodeId"]
        named = [rec for rec in recs if (app_of(rec) or app_from_graph.get(str(rec.get("id")))) not in whole_apps]
        mentioned = {
            i for rec in named if isinstance(rec.get("context_metadata"), str)
            for i in _named_record_ids(rec["context_metadata"])
        }
        ids = {parent_of[str(rec.get("id"))] for rec in named if str(rec.get("id")) in parent_of} | mentioned
        if ids and graph_provider is not None:
            from app.modules.retrieval.selection_scope import outside_connection

            inside = ids - await outside_connection(graph_provider, user_id, org_id, ids, connection_sources)
            if admit_ids is not None:
                inside -= await _not_admitted(admit_ids, inside)
    except Exception as exc:
        # Lose the names, never show them unchecked.
        logger.warning("Record text limit check skipped: %s", error_text(exc))
        named = [rec for rec in recs if app_of(rec) not in whole_apps]
        inside = set()
    for rec in named:
        keep_parent = parent_of.get(str(rec.get("id"))) in inside
        if not keep_parent:
            rec["parent_external_record_id"] = None
        if rec.get("file_path"):
            rec["file_path"] = None
        text = rec.get("context_metadata")
        if isinstance(text, str):
            rec["context_metadata"] = _text_inside(text, inside, keep_parent=keep_parent)
    if admit_ids is not None:
        # The limit leaves a whole-app record as it is; the people scope still applies to it.
        judged = {id(rec) for rec in named}
        await _keep_named_records_admitted([rec for rec in recs if id(rec) not in judged], admit_ids)


_SUMMARY_JOIN = ", "


async def keep_row_summaries_inside_connection(
    rows: Iterable[Any],
    graph_provider: IGraphDBProvider | None,
    user_id: str,
    org_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None,
    *,
    admit_ids: AdmitIds | None = None,
) -> None:
    """``keep_record_text_inside_connection`` for navigation rows: each row's
    ``context_summary`` is its record's ``* `` lines joined by ``", "``, and
    names what those lines name (a link's ``Linked Record ID``, a deal's
    orgs and products)."""
    if connection_sources is None and admit_ids is None:
        return
    held = [row for row in rows if getattr(row, "context_summary", None)]
    records = [
        {"id": row.id, "context_metadata": "\n".join(f"* {part}" for part in row.context_summary.split(_SUMMARY_JOIN))}
        for row in held
    ]
    await keep_record_text_inside_connection(
        records, graph_provider, user_id, org_id, connection_sources, admit_ids=admit_ids,
    )
    for row, record in zip(held, records, strict=True):
        parts = [line[2:] for line in record["context_metadata"].split("\n") if line.startswith("* ")]
        row.context_summary = _SUMMARY_JOIN.join(parts) or None


async def keep_graph_docs_inside_connection(
    docs: Iterable[dict[str, Any] | None],
    graph_provider: IGraphDBProvider | None,
    user_id: str,
    org_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None,
) -> None:
    """``keep_record_text_inside_connection`` for graph documents rendered as
    they are (a grep-only search hit): each one's source parent and source
    path, unless the limit covers its whole app. Nothing is asked of the graph
    without a limit."""
    if connection_sources is None:
        return
    whole_apps = set(connection_sources.get("apps") or ())
    named = [doc for doc in docs if isinstance(doc, dict) and doc.get("connectorId") not in whole_apps]
    parents = {doc["parentNodeId"] for doc in named if doc.get("parentNodeId") and doc.get("externalParentId")}
    inside: set[str] = set()
    if parents and graph_provider is not None:
        from app.modules.retrieval.selection_scope import outside_connection

        try:
            inside = parents - await outside_connection(graph_provider, user_id, org_id, parents, connection_sources)
        except Exception as exc:
            logger.warning("Graph doc limit check skipped: %s", error_text(exc))
    for doc in named:
        if doc.get("parentNodeId") not in inside:
            doc["externalParentId"] = None
        for key in ("path", "filePath", "localFsRelativePath"):
            if doc.get(key):
                doc[key] = None


# Connector names only label citations; a slow graph must not hold up the turn.
CONNECTOR_NAME_LOOKUP_TIMEOUT_SECONDS = 2.0

# Connector instance display names for citations. Each search looked up the App
# of every connector in its results, one query each; a rename shows within a minute.
_connector_name_cache = TtlCache(maxsize=10_000, ttl_seconds=60.0)
# A missing app or a failed lookup, so a stalled graph costs one timeout per
# connector, not one per record a thread or FK read names.
_connector_name_misses = TtlCache(maxsize=10_000, ttl_seconds=30.0)


async def attach_connector_instance_names(
    graph_provider: IGraphDBProvider | None,
    records: Iterable[dict[str, Any] | None],
    connection_sources: Mapping[str, Iterable[str]] | None,
) -> None:
    """Set ``connectorInstanceName`` on graph record documents: the name the
    admin gave the record's connector.

    ``connectorName`` is only the type code (WEB), shared by every instance
    of that type. A missing or unreadable instance leaves the field unset,
    and the UI falls back to the type. Under a connected app's limit
    (``connection_sources``) the app's own name is its source's or
    collection's name: set only when the limit covers that app whole, as the
    Location trail and record details show it; any other record loses it.
    """
    records = [r for r in records if isinstance(r, dict)]
    if connection_sources is not None:
        whole_apps = set(connection_sources.get("apps") or ())
        for r in records:
            if r.get("connectorId") not in whole_apps:
                r.pop("connectorInstanceName", None)
        records = [r for r in records if r.get("connectorId") in whole_apps]
    if graph_provider is None:
        return
    connector_ids = sorted({r["connectorId"] for r in records if r.get("connectorId")})
    if not connector_ids:
        return
    names: dict[str, str | None] = {}
    for cid in connector_ids:
        hit, name = _connector_name_cache.get(cid)
        if not hit:
            hit, name = _connector_name_misses.get(cid)
        if hit:
            names[cid] = name
    # shortcut: concurrent first lookups of one connector each query the graph; coalesce if that shows up in load.
    to_fetch = [cid for cid in connector_ids if cid not in names]
    if to_fetch:
        try:
            # Each lookup has its own timeout: one slow app must not cost the others their names.
            apps = await asyncio.gather(
                *(
                    asyncio.wait_for(
                        graph_provider.get_document(cid, CollectionNames.APPS.value),
                        timeout=CONNECTOR_NAME_LOOKUP_TIMEOUT_SECONDS,
                    )
                    for cid in to_fetch
                ),
                return_exceptions=True,
            )
        except Exception as e:
            # Labels only: results stay correct, the UI shows the type code.
            logger.warning("Could not resolve connector names for citations: %s", error_text(e))
            apps = []
        found = dict(zip(to_fetch, apps))
        for cid in to_fetch:
            app = found.get(cid)
            if isinstance(app, dict):
                names[cid] = app.get("name")
                _connector_name_cache.set(cid, app.get("name"))
            else:
                _connector_name_misses.set(cid, None)
    for r in records:
        name = names.get(r.get("connectorId"))
        if name:
            r["connectorInstanceName"] = name


async def keep_context_blocks_inside_connection(
    holders: Iterable[tuple[str | None, Any]],
    graph_provider: IGraphDBProvider | None,
    user_id: str,
    org_id: str,
    connection_sources: Mapping[str, Iterable[str]] | None,
    *,
    admit_ids: AdmitIds | None = None,
) -> None:
    """``keep_record_text_inside_connection`` for rendered blocks held on
    objects (a navigation view, a lookup match): each ``(record id, holder)``
    with a ``holder.context_block``. The holder carries no app, so its record's
    parent is always judged by its own node."""
    if connection_sources is None and admit_ids is None:
        return
    pairs = [(node_id, holder) for node_id, holder in holders if node_id and getattr(holder, "context_block", None)]
    records = [{"id": node_id, "context_metadata": holder.context_block} for node_id, holder in pairs]
    await keep_record_text_inside_connection(
        records, graph_provider, user_id, org_id, connection_sources, admit_ids=admit_ids,
    )
    for record, (_, holder) in zip(records, pairs, strict=True):
        holder.context_block = record["context_metadata"]


async def enrich_virtual_record_id_to_result_with_fk_children(
    virtual_record_id_to_result: dict[str, dict[str, Any]],
    blob_store: BlobStorage,
    org_id: str,
    graph_provider: IGraphDBProvider | None = None,
    flattened_results: list[dict[str, Any]] | None = None,
    user_id: str = "",
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    withheld: Collection[str] = (),
    admit_ids: AdmitIds | None = None,
) -> None:
    """
    For each SQL_TABLE record in virtual_record_id_to_result that has child_record_ids
    (FK-related tables) or parent tables (via FK edges), fetch their full blob and add
    to virtual_record_id_to_result. Also adds DDL block_group to flattened_results
    so the agent context includes DDL for FK-related tables.

    Additionally, enriches flattened_results with fk_parent_relations and fk_child_relations
    (each containing record_id, table name, source column, and target column metadata)
    so the agent knows which related tables it can fetch via tools.

    Only tables the user may access are fetched or named, and for a connected
    app with a limit (``connection_sources``), only those inside it. A table whose
    virtual record id is in ``withheld`` (what a review of the search left out) is
    neither fetched nor named.

    Field naming conventions:
    - Graph DB (ArangoDB) returns camelCase: recordName, recordType, webUrl, hideWeburl, etc.
    - Blob storage returns snake_case (Pydantic model_dump): record_name, record_type, weburl, etc.
    - After graph_rec merge, rec dict is normalized to snake_case keys.
    - Metadata dicts sent to the frontend use camelCase (virtualRecordId, recordName, webUrl, etc.).
    """
    if not graph_provider:
        logger.debug("FK enrichment skipped: no graph_provider provided")
        return

    from app.config.constants.arangodb import RecordRelations

    sql_table_record_ids = []
    record_id_to_fk_relations: dict[str, dict[str, list[dict[str, Any]]]] = {}

    async def fk_relations(record_id: str) -> dict[str, list[dict[str, Any]]]:
        relations: dict[str, list[dict[str, Any]]] = {"children": [], "parents": []}
        for key, fetch in (
            ("children", graph_provider.get_child_record_ids_by_relation_type),
            ("parents", graph_provider.get_parent_record_ids_by_relation_type),
        ):
            try:
                relations[key] = list(await fetch(record_id, RecordRelations.FOREIGN_KEY.value))
            except Exception as e:
                logger.warning("Could not fetch FK %s of %s: %s", key, record_id, error_text(e))
        return relations

    def named_ids() -> set[str]:
        return {
            rel["record_id"]
            for relations in record_id_to_fk_relations.values()
            for rel in relations["children"] + relations["parents"]
            if rel.get("record_id")
        }

    flattened_len_before = len(flattened_results) if flattened_results is not None else 0
    logger.debug(
        "FK enrichment: checking %d records; flattened_results=%d items",
        len(virtual_record_id_to_result),
        flattened_len_before,
    )
    if flattened_results is None:
        logger.warning("FK enrichment: flattened_results is None - FK DDL blocks will not be added to context")

    # Build mapping of vrid -> record_id for existing SQL_TABLE records
    # Records come from get_record() which normalizes to snake_case via graphDb_record merge
    vrid_to_record_id: dict[str, str] = {}
    for vrid, record in virtual_record_id_to_result.items():
        if not record or not isinstance(record, dict):
            continue
        if record.get("record_type") != "SQL_TABLE":
            continue
        record_id = record.get("id")
        if record_id:
            sql_table_record_ids.append(record_id)
            vrid_to_record_id[vrid] = record_id
            logger.debug("FK enrichment: found SQL_TABLE record_id=%s, vrid=%s, name=%s",
                        record_id, vrid, record.get("record_name"))

    logger.debug("FK enrichment: found %d SQL_TABLE records to check for FK relations", len(sql_table_record_ids))

    # Query both child and parent tables via FK edges
    for record_id in sql_table_record_ids:
        record_id_to_fk_relations[record_id] = await fk_relations(record_id)
    related_record_ids = named_ids()
    # A related table is shown with its own relations, so those are named too.
    for record_id in related_record_ids - record_id_to_fk_relations.keys():
        record_id_to_fk_relations[record_id] = await fk_relations(record_id)

    # The related tables' DDL and sample rows go into the context, and their
    # names into the relation lists: only live tables the user may access. The
    # trash keeps a dropped table's node and FK edges until the purge.
    allowed = await accessible_node_ids_for_enrichment(graph_provider, related_record_ids | named_ids(), user_id, org_id)
    allowed &= await live_record_ids(graph_provider, allowed, org_id)
    if connection_sources is not None and allowed:
        from app.modules.retrieval.selection_scope import outside_connection

        try:
            allowed -= await outside_connection(graph_provider, user_id, org_id, allowed, connection_sources)
        except Exception as exc:
            # The related tables are extra context: name none, and the turn goes on.
            logger.warning("FK enrichment: limit check unavailable, naming no related table: %s", error_text(exc))
            allowed = set()
    if withheld and allowed:
        try:
            vrid_of = await graph_provider.get_virtual_record_ids_for_record_ids(sorted(allowed))
        except Exception as exc:
            logger.warning(
                "FK enrichment: could not tell the tables a review left out, naming no related table",
                extra={"error_class": type(exc).__name__},
            )
            allowed = set()
        else:
            # Fail closed: a table is named only once its virtual record id is known and not withheld.
            allowed = {rid for rid in allowed if vrid_of.get(rid) is not None and vrid_of[rid] not in withheld}
    if admit_ids is not None and allowed:
        try:
            allowed -= await _not_admitted(admit_ids, allowed)
        except Exception as exc:
            logger.warning("FK enrichment: people check unavailable, naming no related table: %s", error_text(exc))
            allowed = set()
    for relations in record_id_to_fk_relations.values():
        for key in ("children", "parents"):
            relations[key] = [rel for rel in relations[key] if rel.get("record_id") in allowed]
    # Asked again for the content: a check that cannot answer adds no related content.
    try:
        related_record_ids &= await accessible_node_ids(graph_provider, allowed, user_id, org_id)
    except PermissionVerificationUnavailableError:
        logger.warning("FK enrichment: the content access check is unavailable, adding no related table content", exc_info=True)
        related_record_ids = set()

    logger.debug("FK enrichment: total %d related records to fetch", len(related_record_ids))

    # Enrich existing flattened_results with FK relations
    if flattened_results is not None:
        for result in flattened_results:
            vrid = result.get("virtual_record_id")
            if not vrid or vrid not in vrid_to_record_id:
                continue
            record_id = vrid_to_record_id[vrid]
            if record_id not in record_id_to_fk_relations:
                continue
            fk_relations = record_id_to_fk_relations[record_id]
            result["fk_parent_relations"] = fk_relations["parents"]
            result["fk_child_relations"] = fk_relations["children"]

    if not related_record_ids:
        return

    record_id_to_vrid = await graph_provider.get_virtual_record_ids_for_record_ids(list(related_record_ids))
    if withheld:
        # Resolved again for the fetch: a table moved onto a withheld id since it was named adds nothing.
        record_id_to_vrid = {rid: vrid for rid, vrid in record_id_to_vrid.items() if vrid not in withheld}
    logger.debug("FK enrichment: resolved %d record_ids to virtual_record_ids", len(record_id_to_vrid))

    # Build set of vrids already in flattened_results
    vrids_in_flattened = set()
    if flattened_results is not None:
        vrids_in_flattened = {r.get("virtual_record_id") for r in flattened_results if r.get("virtual_record_id")}

    for record_id, vrid in record_id_to_vrid.items():
        already_in_flattened = vrid in vrids_in_flattened

        if vrid in virtual_record_id_to_result:
            rec = virtual_record_id_to_result[vrid]
            if already_in_flattened:
                continue
        else:
            try:
                # Blob returns snake_case keys (Pydantic model_dump)
                rec = await record_artifact_reader(blob_store).read_record(vrid, org_id)
                if not rec:
                    logger.warning("FK enrichment: could not fetch blob for vrid %s", vrid)
                    virtual_record_id_to_result[vrid] = None
                    continue
                mark_fetched(rec)
                # Graph DB returns camelCase — normalize to snake_case on rec
                try:
                    graph_rec = await graph_provider.get_document(
                        record_id, CollectionNames.RECORDS.value
                    )
                    if graph_rec and isinstance(graph_rec, dict):
                        copy_of_another = rec.get("id") not in (None, record_id)
                        rec["id"] = record_id
                        rec["org_id"] = graph_rec.get("orgId")
                        rec["record_name"] = graph_rec.get("recordName")
                        rec["record_type"] = graph_rec.get("recordType")
                        rec["version"] = graph_rec.get("version")
                        rec["origin"] = graph_rec.get("origin")
                        rec["connector_name"] = graph_rec.get("connectorName")
                        rec["connector_id"] = graph_rec.get("connectorId")
                        await attach_connector_instance_names(graph_provider, [graph_rec], connection_sources)
                        await learn_app_types(graph_provider, [graph_rec.get("connectorId")])
                        rec["connector_instance_name"] = graph_rec.get("connectorInstanceName")
                        rec["preview_renderable"] = graph_rec.get("previewRenderable", True)
                        rec["mime_type"] = graph_rec.get("mimeType")
                        rec["weburl"] = graph_rec.get("webUrl")
                        rec["hide_weburl"] = bool(graph_rec.get("hideWeburl"))
                        rec["source_created_at"] = graph_rec.get("sourceCreatedAtTimestamp")
                        rec["source_updated_at"] = graph_rec.get("sourceLastModifiedTimestamp")
                        _put_graph_dates(rec, graph_rec, copy_of_another=copy_of_another)

                except Exception as graph_e:
                    logger.debug("FK enrichment: could not fetch graph metadata for record_id=%s: %s", record_id, error_text(graph_e))
                virtual_record_id_to_result[vrid] = rec
                logger.debug("FK enrichment: fetched blob for %s (record_id=%s)", rec.get("record_name"), record_id)
            except Exception as e:
                logger.debug("Could not fetch blob for FK related vrid %s: %s", vrid, error_text(e))
                virtual_record_id_to_result[vrid] = None
                continue

        if not rec:
            continue

        # Add DDL block_group to flattened_results so it appears in agent context.
        # After graph_rec merge above, all rec keys are snake_case.
        # Blob uses: block_containers -> block_groups, blocks (snake_case).
        if flattened_results is not None:
            block_containers = rec.get("block_containers", {})
            block_groups = block_containers.get("block_groups", [])
            rec_name = rec.get("record_name", "")
            if not block_groups:
                logger.warning("FK enrichment: no block_groups for vrid=%s", vrid)
            added = False
            for bg_index, bg in enumerate(block_groups):
                bg_type = bg.get("type", "")
                if bg_type != BlockType.TABLE.value and bg_type != "table":
                    continue
                data = bg.get("data") or {}
                if isinstance(data, dict):
                    table_summary = data.get("table_summary", "")
                    ddl = data.get("ddl", "")
                    if ddl:
                        table_summary = f"DDL:\n{ddl}\n\n{table_summary}"
                else:
                    table_summary = str(data or "")

                # Extract first 2 sample rows
                blocks = block_containers.get("blocks", [])
                sample_rows = []
                for block in blocks[:2]:
                    if block.get("type") == "table_row":
                        block_data = block.get("data", {})
                        if isinstance(block_data, dict):
                            row_text = block_data.get("row_natural_language_text", "")
                            if row_text:
                                sample_rows.append(row_text)

                if sample_rows:
                    table_summary = f"{table_summary}\n\nSample Rows:\n" + "\n".join(sample_rows)

                fk_relations = record_id_to_fk_relations.get(record_id, {"children": [], "parents": []})
                fk_parent_relations = fk_relations["parents"]
                fk_child_relations = fk_relations["children"]

                # Build flattened result entry
                # rec keys are snake_case; metadata dict uses camelCase for frontend
                enhanced_metadata = get_enhanced_metadata(rec, bg, {})
                enhanced_metadata["virtualRecordId"] = vrid
                enhanced_metadata["source"] = "FK_ENRICHMENT"
                flattened_results.append({
                    "virtual_record_id": vrid,
                    "record_id": record_id,
                    "record_name": rec_name,
                    "block_index": bg_index,
                    "isBlockGroup": True,
                    "block_group_index": bg_index,
                    "block_type": GroupType.TABLE.value,
                    "content": (table_summary, []),
                    "fk_parent_relations": fk_parent_relations,
                    "fk_child_relations": fk_child_relations,
                    "metadata": enhanced_metadata,
                })
                logger.debug(
                    "FK enrichment: added DDL block_group for %s to flattened_results (len now=%d)",
                    rec_name or vrid,
                    len(flattened_results),
                )
                added = True
                break  # Only add the first table block_group (DDL)
            if not added:
                logger.warning(
                    "FK enrichment: no table block_group found for vrid=%s (block_groups=%d)",
                    vrid,
                    len(block_groups),
                )

    if flattened_results is not None:
        fk_count = sum(1 for r in flattened_results if (r.get("metadata") or {}).get("source") == "FK_ENRICHMENT")
        logger.info("FK enrichment:complete for SQL tables")
        logger.debug(
            "FK enrichment: done. flattened_results len before=%d after=%d (FK_ENRICHMENT blocks=%d)",
            flattened_len_before,
            len(flattened_results),
            fk_count,
        )

def _point_position(meta: dict[str, Any]) -> int | None:
    """Where a vector point's block sits, when the point says so itself.

    A group point's index is in ``blockGroupIndex``; ``blockIndex`` always
    means a position in ``blocks``. Points indexed before group points
    carried either field return ``None`` and are located by block id.
    """
    index = meta.get("blockIndex")
    if index is None and meta.get("isBlockGroup"):
        index = meta.get("blockGroupIndex")
    return index


def _id_at(record: dict[str, Any], index: int, group: bool) -> str | None:  # noqa: FBT001
    containers = record.get("block_containers") or {}
    items = containers.get("block_groups" if group else "blocks") or []
    if 0 <= index < len(items) and isinstance(items[index], dict):
        return items[index].get("id")
    return None


def _slot_check(
    record: dict[str, Any] | None, block_id: str | None, index: int, is_block_group: bool | None,  # noqa: FBT001
) -> tuple[bool, bool] | None:
    """Check that ``index`` holds ``block_id``: ``(is_group, confirmed)``, or ``None`` if it holds another id.

    A reconciled update keeps an unchanged block's vector, payload included,
    so a position written at index time goes stale once earlier blocks are
    added or removed. Older points also flagged a table stored as a block as
    a group. A slot with no id, or past the stored blocks (the SQL blob keeps
    only its first rows), is unconfirmed and keeps the point's own flag.
    """
    flagged = bool(is_block_group)
    if not block_id or not isinstance(record, dict):
        return flagged, False
    flagged_id = _id_at(record, index, flagged)
    if flagged_id == block_id:
        return flagged, True
    if _id_at(record, index, not flagged) == block_id:
        logger.debug("Point for %s named the wrong container kind; reading it as %s",
                     block_id, "a group" if not flagged else "a block")
        return not flagged, True
    if flagged_id is None:
        return flagged, False
    return None


def _payload_location(meta: dict[str, Any], record: dict[str, Any] | None) -> tuple[int, bool, bool] | None:
    """The point's own position as ``(index, is_group, confirmed)``; ``None`` when absent or stale."""
    index = _point_position(meta)
    if index is None:
        return None
    check = _slot_check(record, meta.get("blockId"), index, meta.get("isBlockGroup"))
    if check is None:
        return None
    return index, *check


def _note_matched_block(unit: dict[str, Any], block_index: int | None, score: float) -> None:
    """Record a block the search matched, with its hit's score, on an expanded unit.

    ``hit_block_scores`` maps each matched block to its best hit's score. The
    search API keeps the passages of an expanded section that matched, best hit
    first, and those nearest them, so every match is kept, not only the first.
    """
    if block_index is None:
        return
    matched = unit.setdefault("hit_block_scores", {})
    matched[block_index] = max(score, matched.get(block_index, score))


def _raise_group_score(unit: dict[str, Any], score: float, hit_block_index: int | None = None) -> None:
    """Give a list unit, and the children /search unpacks from it, its best hit's score.

    The block that scored is recorded in the unit's ``hit_block_scores`` whatever its score.
    """
    _note_matched_block(unit, hit_block_index, score)
    if score <= float(unit.get("score") or 0.0):
        return
    unit["score"] = score
    content = unit.get("content")
    if isinstance(content, tuple) and len(content) == 2 and isinstance(content[1], list):
        for child in content[1]:
            if isinstance(child, dict):
                child["score"] = score


async def get_flattened_results(result_set: list[dict[str, Any]], blob_store: BlobStorage, org_id: str, is_multimodal_llm: bool, virtual_record_id_to_result: dict[str, dict[str, Any]],virtual_to_record_map: dict[str, dict[str, Any]]=None,from_retrieval_service: bool = False,graph_provider: IGraphDBProvider | None = None,*,user_id: str | None = None) -> list[dict[str, Any]]:  # noqa: FBT001, FBT002
    """Resolve search hits into renderable units: blocks, list and section groups, tables.

    ``user_id`` is who the records are read for (``get_record``).

    Neighbouring context blocks are not added here: they are added after
    ranking, around the units kept (``app/modules/retrieval/context``).
    """
    flattened_results = []
    image_index = 0
    seen_chunks = set()
    # Hits arrive in query order, not score order, on the multi-query /search path.
    emitted_groups: dict[str, dict[str, Any]] = {}
    # A small table hit as a whole is expanded into all its rows; a row point
    # that arrives after it is recorded on that table instead of being dropped.
    emitted_table_rows: dict[str, dict[str, Any]] = {}
    # A split row's container queued for a large table, by chunk id: where its
    # entry sits in rows_to_be_included, so a later fragment can raise its score.
    pending_split_rows: dict[str, tuple[str, int]] = {}
    # Block id to position, per record, for points that group several table rows.
    row_positions: dict[str, dict[str, int]] = {}
    # What a later point on an already-seen chunk updates, so the passage keeps
    # its best hit's score: a block over 100 words is several points with one
    # blockIndex, and the search API runs several queries.
    on_repeat_hit: dict[str, Callable[[float], None]] = {}
    # SQL rows past the stored blob, queued with the point's own text.
    pending_sql_rows: set[str] = set()

    def _raise_pending_row(pending_key: str, score: float) -> None:
        rows_key, position = pending_split_rows[pending_key]
        row_index, row_score, content = rows_to_be_included[rows_key][position]
        rows_to_be_included[rows_key][position] = (row_index, max(row_score, score), content)

    def _queue_rows(first_chunk_id: str, rows_key: str, index: int, meta: dict[str, Any],
                    blocks: list[dict[str, Any]], score: float) -> None:
        """Queue the table rows one point stands for; a row already queued only has its score raised."""
        virtual_record_id = rows_key.rsplit("_", 1)[0]
        if meta.get("rowBlockIds") and virtual_record_id not in row_positions:
            row_positions[virtual_record_id] = block_positions(blocks)
        for row_index in grouped_row_indexes(meta, row_positions.get(virtual_record_id, {}), index):
            row_chunk_id = f"{virtual_record_id}-{row_index}"
            if row_chunk_id in pending_split_rows:
                _raise_pending_row(row_chunk_id, score)
            elif row_chunk_id in emitted_table_rows:
                _note_matched_block(emitted_table_rows[row_chunk_id], row_index, score)
            elif row_chunk_id == first_chunk_id or row_chunk_id not in seen_chunks:
                seen_chunks.add(row_chunk_id)
                pending_split_rows[row_chunk_id] = (rows_key, len(rows_to_be_included[rows_key]))
                rows_to_be_included[rows_key].append((row_index, score, None))
                on_repeat_hit[row_chunk_id] = functools.partial(_raise_pending_row, row_chunk_id)

    def _raise_passage(passage: dict[str, Any], score: float) -> None:
        passage["score"] = max(float(passage.get("score") or 0.0), score)

    def _raise_children(unit: dict[str, Any], score: float) -> None:
        for child in group_child_results(unit) or []:
            if isinstance(child, dict):
                _raise_passage(child, score)
    new_type_results = []
    old_type_results = []
    # Cache for reconciliation metadata per virtual_record_id (block_id -> index mapping)
    virtual_record_id_to_recon_metadata: dict[str, dict[str, Any] | None] = {}
    # Cache for fragment maps per virtual_record_id (container_index → fragment children)
    fragment_maps: dict[str, dict[int, list]] = {}
    if from_retrieval_service:
        new_type_results = result_set
    else:
        for result in result_set:
            meta = result.get("metadata")
            is_block_group = meta.get("isBlockGroup")
            if is_block_group is not None:
                new_type_results.append(result)
            else:
                old_type_results.append(result)

    sorted_new_type_results = sorted(new_type_results, key=lambda x: not x.get("metadata", {}).get("isBlockGroup", False))
    rows_to_be_included = defaultdict[Any, list](list)

    # Insertion-ordered, and in the order of the hits (not the group-first order above, which is only how they are expanded): the records
    # come back in retrieval's order, the same on every run, not in the process's hash order or the group-first one.
    records_to_fetch: dict[str, None] = {}
    for result in new_type_results:
        virtual_record_id = result["metadata"].get("virtualRecordId")

        if virtual_record_id and virtual_record_id not in virtual_record_id_to_result:
            records_to_fetch[virtual_record_id] = None

    # Fetch frontend URL once for all records
    #!!!
    frontend_url = None
    try:
        endpoints_config = await blob_store.config_service.get_config(
            config_node_constants.ENDPOINTS.value,
            default={}
        )
        if isinstance(endpoints_config, dict):
            frontend_url = endpoints_config.get("frontend", {}).get("publicEndpoint")
    except SecretUnavailable:
        raise
    except Exception as e:
        logger.warning(f"Failed to fetch frontend URL from config service: {error_text(e)}")

    # One mapping query for the whole batch instead of one (plus a fallback) per
    # record; each get_record then goes straight to the download.
    batched_lookups: dict[str, Any] = {}
    if records_to_fetch:
        try:
            batched_lookups = await record_artifact_reader(blob_store).lookup_many(
                list(records_to_fetch)
            )
        except Exception as e:
            logger.warning("Batch virtual-record lookup failed, resolving per record: %s", error_text(e))

    # Type-specific metadata (ticket status, mail sender, ...) is one graph query
    # per record inside get_record. The record type is already known here, so
    # resolve the whole batch with one query per collection instead.
    type_docs: dict[str, dict[str, Any]] = {}
    if records_to_fetch and graph_provider:
        # Records reach here carrying `_key` rather than `id` (the graph write
        # path moves `id` into `_key`), so keying on `id` alone matched nothing
        # and the batch silently no-opped back to one query per record.
        by_record_id = {
            key: gdb
            for vrid in records_to_fetch
            if isinstance(gdb := (virtual_to_record_map or {}).get(vrid), dict)
            and (key := gdb.get("id") or gdb.get("_key"))
        }
        if by_record_id:
            type_docs = await _fetch_type_specific_docs_batched(
                graph_provider, list(by_record_id), by_record_id
            )

    async def _fetch_record(virtual_record_id: str) -> None:
        # One unreadable blob (e.g. its storage document was deleted) must not
        # fail the whole search; treat it like a record that fetched empty.
        record_id = ((virtual_to_record_map or {}).get(virtual_record_id) or {}).get("_key")
        try:
            await get_record(virtual_record_id,virtual_record_id_to_result,blob_store,org_id,virtual_to_record_map,graph_provider,frontend_url,batched_lookups.get(virtual_record_id),type_docs,user_id=user_id)
        except StorageDocumentNotFoundError as e:
            # The store says it is gone: an answer, not an outage.
            log_failure(logger, "record_fetch.gone", e, level=logging.WARNING, include_error_text=False,
                        record_id=record_id, virtual_record_id=virtual_record_id)
            virtual_record_id_to_result[virtual_record_id] = None
        except Exception as e:
            # Anything else (storage could not say, a storage 500, a failed signed read) is unknown, not gone: the
            # record is left out and the answer's context is marked partial, as search marks its page.
            log_failure(logger, "record_fetch.unreadable", e, level=logging.ERROR, include_error_text=False,
                        record_id=record_id, virtual_record_id=virtual_record_id)
            degraded_notice.note(degraded_notice.STORAGE_UNAVAILABLE)
            virtual_record_id_to_result[virtual_record_id] = None

    await asyncio.gather(*[_fetch_record(virtual_record_id) for virtual_record_id in records_to_fetch])
    # The fetches finish in any order; keep the records in the order they were requested in, which is the same on every replica.
    for virtual_record_id in records_to_fetch:
        if virtual_record_id in virtual_record_id_to_result:
            virtual_record_id_to_result[virtual_record_id] = virtual_record_id_to_result.pop(virtual_record_id)
    # Prefetch reconciliation metadata in parallel (records were fully fetched above).
    vrids_needing_recon: set = set[Any]()

    for result in sorted_new_type_results:
        vrid = result["metadata"].get("virtualRecordId")
        meta = result.get("metadata")
        located = _payload_location(meta, virtual_record_id_to_result.get(vrid))
        if (
            (located is None or not located[2])
            and not meta.get("isRecordSummary")
            and meta.get("unitKind") != RESIDUE_UNIT_KIND
            and meta.get("blockId")
            and vrid
            and vrid not in virtual_record_id_to_recon_metadata
        ):
            vrids_needing_recon.add(vrid)

    async def _prefetch_recon(vrid: str):  # noqa: ANN202
        try:
            recon = await blob_store.get_reconciliation_metadata(vrid, org_id)
            virtual_record_id_to_recon_metadata[vrid] = recon
        except Exception as e:
            logger.warning("Failed to prefetch reconciliation metadata for %s: %s", vrid, error_text(e))
            virtual_record_id_to_recon_metadata[vrid] = None

    if vrids_needing_recon:
        await asyncio.gather(*[_prefetch_recon(vrid) for vrid in vrids_needing_recon])

    for result in sorted_new_type_results:
        virtual_record_id = result["metadata"].get("virtualRecordId")
        if not virtual_record_id:
            continue
        result["virtual_record_id"] = virtual_record_id

        meta = result.get("metadata")

        if meta.get("unitKind") == RESIDUE_UNIT_KIND:
            # A file's short top-level lines, for the keyword index; no block to cite.
            continue

        if meta.get("isRecordSummary"):
            chunk_id = f"{virtual_record_id}-record_summary"
            if chunk_id in seen_chunks:
                continue
            seen_chunks.add(chunk_id)
            record = virtual_record_id_to_result.get(virtual_record_id)
            if record is None:
                continue
            content_text = result.get("content", "")
            if not content_text:
                continue
            flattened_results.append({
                "content": content_text,
                "block_type": BlockType.RECORD_SUMMARY.value,
                "virtual_record_id": virtual_record_id,
                "block_index": None,
                "metadata": get_enhanced_metadata(record=record,block=None, meta=meta),
                "score": float(result.get("score", 0.0)),
                "citationType": "vectordb|document",
            })
            continue

        index = None
        is_block_group = meta.get("isBlockGroup")
        block_id = meta.get("blockId")
        record_for_check = virtual_record_id_to_result.get(virtual_record_id)
        located = _payload_location(meta, record_for_check)
        if located is not None and (located[2] or not block_id):
            index, is_block_group = located[0], located[1]
        elif block_id:
            recon_metadata = virtual_record_id_to_recon_metadata.get(virtual_record_id)
            index_val = (
                ReconciliationMetadata.from_dict(recon_metadata).block_id_to_index.get(block_id)
                if recon_metadata else None
            )
            if index_val is not None:
                check = _slot_check(record_for_check, block_id, index_val, is_block_group)
                if check is not None:
                    index = index_val
                    meta["blockIndex"] = index
                    is_block_group = check[0]
            elif located is not None:
                # No id map to check against: the point's own position is the best left.
                index, is_block_group = located[0], located[1]

        # Skip if index is still None - cannot access blocks without a valid index
        if index is None:
            logger.warning(
                f"Skipping result with None blockIndex - "
                f"virtual_record_id: {virtual_record_id}, "
                f"is_block_group: {is_block_group}, "
                f"metadata keys: {list(meta.keys()) if meta else 'None'}, "
                f"full metadata: {meta}"
            )
            continue

        if is_block_group:
            chunk_id = f"{virtual_record_id}-{index}-block_group"
        else:
            chunk_id = f"{virtual_record_id}-{index}"

        if chunk_id in seen_chunks:
            repeat_score = float(result.get("score", 0.0))
            if chunk_id in emitted_table_rows:
                _note_matched_block(emitted_table_rows[chunk_id], index, repeat_score)
            elif chunk_id in pending_sql_rows:
                # A SQL row past the rows the blob stores has only the point's own
                # text: a stronger point brings its score and its text.
                rows_key, position = pending_split_rows[chunk_id]
                row_index, row_score, content = rows_to_be_included[rows_key][position]
                if repeat_score > row_score and result.get("content"):
                    rows_to_be_included[rows_key][position] = (row_index, repeat_score, result["content"])
            elif chunk_id in pending_split_rows and meta.get("rowBlockIds"):
                # A later point grouping other rows of the same table.
                blocks_seen = (virtual_record_id_to_result.get(virtual_record_id) or {}).get(
                    "block_containers", {}
                ).get("blocks", [])
                _queue_rows(chunk_id, pending_split_rows[chunk_id][0], index, meta, blocks_seen, repeat_score)
            elif chunk_id in on_repeat_hit:
                on_repeat_hit[chunk_id](repeat_score)
            continue
        seen_chunks.add(chunk_id)

        record = virtual_record_id_to_result[virtual_record_id]
        if record is None:
            continue
        block_container = record.get("block_containers",{})
        blocks = block_container.get("blocks",[])
        block_groups = block_container.get("block_groups",[])

        if is_block_group:
            if index >= len(block_groups):
                logger.warning(
                    "Block group index %d out of bounds (len=%d), vrid=%s",
                    index, len(block_groups), virtual_record_id,
                )
                continue
            block = block_groups[index]
        else:
            if index >= len(blocks):
                qdrant_content = result.get("content", "")
                bg_index = 0
                if record.get("record_type") == RecordType.SQL_TABLE.value and qdrant_content:
                    rows_key = f"{virtual_record_id}_{bg_index}"
                    pending_split_rows[chunk_id] = (rows_key, len(rows_to_be_included[rows_key]))
                    pending_sql_rows.add(chunk_id)
                    rows_to_be_included[rows_key].append(
                        (index, float(result.get("score", 0.0)), qdrant_content)
                    )
                    logger.debug(f"Index Out of Bounds: Added row to rows_to_be_included for {qdrant_content}")
                else:
                    logger.warning(
                        "Block index %d out of bounds (len=%d), vrid=%s",
                        index, len(blocks), virtual_record_id,
                    )
                continue
            block = blocks[index]

        block_type = block.get("type")
        result["block_type"] = block_type
        # What a text block is within its document (heading, paragraph, list item...),
        # when the parser said: /retrieve joins a lone heading to the passage it heads.
        if sub_type := hit_sub_type(block):
            result["block_sub_type"] = sub_type

        # Fragment block: split from a container due to inline images inside a group.
        # Route through the container's parent group rather than treating as standalone.
        # Code blocks reuse the field for definition nesting -- a function inside a
        # function -- and are standalone results, not fragments of their parent.
        parent_block_idx = block.get("parent_block_index")
        if parent_block_idx is not None and block_type != BlockType.CODE.value:
            if parent_block_idx >= len(blocks):
                continue
            container = blocks[parent_block_idx]
            container_parent_index = container.get("parent_index")
            if container_parent_index is None:
                continue
            if container.get("type") == BlockType.TABLE_ROW.value:
                # Fragment of a split table row → add the container to rows_to_be_included.
                container_chunk_id = f"{virtual_record_id}-{parent_block_idx}"
                if container_chunk_id in emitted_table_rows:
                    # The table was already expanded as a whole; its rows are
                    # emitted under the container's index.
                    table_unit = emitted_table_rows[container_chunk_id]
                    _note_matched_block(table_unit, parent_block_idx, float(result.get("score", 0.0)))
                    on_repeat_hit[chunk_id] = functools.partial(
                        _note_matched_block, table_unit, parent_block_idx
                    )
                elif container_chunk_id not in seen_chunks:
                    seen_chunks.add(container_chunk_id)
                    rows_key = f"{virtual_record_id}_{container_parent_index}"
                    pending_split_rows[container_chunk_id] = (rows_key, len(rows_to_be_included[rows_key]))
                    rows_to_be_included[rows_key].append(
                        (parent_block_idx, float(result.get("score", 0.0)), None)
                    )
                    on_repeat_hit[chunk_id] = functools.partial(_raise_pending_row, container_chunk_id)
                elif container_chunk_id in pending_split_rows:
                    # Another fragment of a row already queued: the row keeps its best hit.
                    rows_key, position = pending_split_rows[container_chunk_id]
                    row_index, row_score, content = rows_to_be_included[rows_key][position]
                    rows_to_be_included[rows_key][position] = (
                        row_index, max(row_score, float(result.get("score", 0.0))), content
                    )
                    on_repeat_hit[chunk_id] = functools.partial(_raise_pending_row, container_chunk_id)
            else:
                target_index = container_parent_index
                group_chunk_id = f"{virtual_record_id}-{target_index}-block_group"
                if group_chunk_id in seen_chunks:
                    if group_chunk_id in emitted_groups:
                        _raise_group_score(
                            emitted_groups[group_chunk_id], float(result.get("score", 0.0)), parent_block_idx
                        )
                        on_repeat_hit[chunk_id] = functools.partial(
                            _raise_group_score, emitted_groups[group_chunk_id], hit_block_index=parent_block_idx
                        )
                    continue
                fmap = fragment_maps.setdefault(virtual_record_id, _build_fragment_map(blocks))
                group_text_result = get_group_label_n_first_child(block_groups, target_index)
                group_blocks = (
                    build_group_blocks(
                        block_groups, blocks, target_index, virtual_record_id, record, result,
                        is_multimodal_llm=is_multimodal_llm, fragment_map=fmap,
                    )
                    if group_text_result else None
                )

                if not group_text_result or not group_blocks:
                    continue
                seen_chunks.add(group_chunk_id)
                label, first_child_block_index = group_text_result
                result["content"] = ("", group_blocks)
                result["block_type"] = label
                result["group_caption"] = _caption_of(block_groups[target_index])
                result["virtual_record_id"] = virtual_record_id
                result["block_index"] = first_child_block_index
                result["block_group_index"] = target_index
                # The block the search matched; its fragments are rendered through it.
                result["hit_block_scores"] = {parent_block_idx: float(result.get("score", 0.0))}
                result["metadata"] = get_enhanced_metadata(record, blocks[first_child_block_index], meta)
                emitted_groups[group_chunk_id] = result
                on_repeat_hit[chunk_id] = functools.partial(
                    _raise_group_score, result, hit_block_index=parent_block_idx
                )
                flattened_results.append(result)
            continue

        if block_type == BlockType.TEXT.value and block.get("parent_index") is None:
            result["content"] = block.get("data","")
        elif block_type == BlockType.CODE.value and block.get("parent_index") is None:
            # Without this a top-level code hit is dropped here and never reaches
            # build_message_content_array, however well it scored.
            if is_block_group:
                # A class hit is its header unit (code_units.class_header_unit), the bounded text its
                # point embedded: the group's own text is the whole class, which can be the whole file.
                meta_dict = block.get("code_metadata") if isinstance(block.get("code_metadata"), dict) else {}
                result["content"] = result.get("content") or meta_dict.get("signature") or ""
            else:
                result["content"] = _safe_stringify_content(block.get("data", ""))
            result["qualified_name"] = block_qualified_name(block)
        elif block_type == BlockType.IMAGE.value:
            data = block.get("data")
            if data:
                if from_retrieval_service:
                    # Search shows this as the passage; the placeholder is only for an image with no text.
                    result["content"] = image_block_text(block) or f"image_{image_index}"
                    image_index += 1
                else:
                    if is_multimodal_llm:
                        image_uri = data.get("uri")
                        if image_uri:
                            existing = result.get("content", "")
                            if existing and not is_base64_image(existing):
                                result["image_description"] = existing
                            result["content"] = image_uri
                        else:
                            # No pixels to send (an image point carries only the
                            # text description when embeddings are text-only —
                            # see `image_block_text`). Keep that text: dropping
                            # the hit here loses a block that matched the query.
                            existing = result.get("content", "")
                            description = (
                                existing if existing and not is_base64_image(existing)
                                else image_block_text(block)
                            )
                            if not description:
                                continue
                            # `build_message_content_array` renders a non-base64
                            # IMAGE result as "[n|ref] (image) <text>".
                            result["content"] = description
                    else:
                        if result.get("content") and is_base64_image(result.get("content")):
                            continue
            else:
                continue
        elif block_type == BlockType.TABLE_ROW.value:
            block_group_index = block.get("parent_index")
            if block_group_index is None:
                logger.warning("Table row %d has no table, vrid=%s", index, virtual_record_id)
                continue
            rows_key = f"{virtual_record_id}_{block_group_index}"
            _queue_rows(chunk_id, rows_key, index, meta, blocks, float(result.get("score", 0.0)))
            continue
        elif block_type == GroupType.TABLE.value:
            table_metadata = block.get("table_metadata", {})
            children = block.get("children")

            # Handle both old and new children formats
            if children:
                if isinstance(children, dict) and 'block_ranges' in children:
                    # New range-based format
                    block_ranges = children.get('block_ranges', [])
                    first_block_index = block_ranges[0].get('start') if block_ranges else None
                    # Get all block indices from ranges
                    all_block_indices = []
                    for range_obj in block_ranges:
                        start = range_obj.get('start')
                        end = range_obj.get('end')
                        if start is not None and end is not None:
                            all_block_indices.extend(range(start, end + 1))
                else:
                    # Old format (list of BlockContainerIndex)
                    first_block_index = children[0].get("block_index") if len(children) > 0 else None
                    all_block_indices = [child.get("block_index") for child in children if child.get("block_index") is not None]
            else:
                first_block_index = None
                all_block_indices = []

            result["block_index"] = first_block_index
            if first_block_index is not None:
                num_of_cells = table_metadata.get("num_of_cells", None) if isinstance(table_metadata, dict) else None
                if num_of_cells is None:
                    is_large_table = True
                else:
                    is_large_table = num_of_cells > MAX_CELLS_IN_TABLE_THRESHOLD
                table_summary = table_group_summary_text(block)

                if not is_large_table:
                    child_results=[]
                    table_row_ids = []
                    for child_block_index in all_block_indices:
                        child_id = f"{virtual_record_id}-{child_block_index}"
                        if child_id in seen_chunks:
                            continue
                        seen_chunks.add(child_id)
                        table_row_ids.append(child_id)
                        if child_block_index < len(blocks):
                            child_block = blocks[child_block_index]
                            row_text = child_block.get("data", {}).get("row_natural_language_text", "")
                            if row_text:
                                child_results.append({
                                    "content": row_text,
                                    "block_type": BlockType.TABLE_ROW.value,
                                    "virtual_record_id": virtual_record_id,
                                    "block_index": child_block_index,
                                    "metadata": get_enhanced_metadata(record, child_block, meta),
                                    "score": float(result.get("score",0.0)),
                                    "citationType": "vectordb|document",
                                })
                            else:
                                # Container TABLE_ROW with image-split fragments:
                                # emit each fragment in reading order under the container's block_index.
                                fmap = fragment_maps.setdefault(virtual_record_id, _build_fragment_map(blocks))
                                container_idx = child_block.get("index")
                                if container_idx is not None and container_idx in fmap:
                                    for frag in sorted(fmap[container_idx], key=lambda b: b.get("index", 0)):
                                        frag_type = frag.get("type")
                                        if frag_type == BlockType.TEXT.value:
                                            frag_data = frag.get("data", "")
                                            if frag_data:
                                                child_results.append({
                                                    "content": _safe_stringify_content(frag_data),
                                                    "block_type": BlockType.TEXT.value,
                                                    "virtual_record_id": virtual_record_id,
                                                    "block_index": child_block_index,
                                                    "metadata": get_enhanced_metadata(record, child_block, meta),
                                                    "score": float(result.get("score", 0.0)),
                                                    "citationType": "vectordb|document",
                                                })
                                        elif frag_type == BlockType.IMAGE.value:
                                            uri = (frag.get("data") or {}).get("uri")
                                            if is_multimodal_llm and uri:
                                                child_results.append({
                                                    "content": uri,
                                                    "block_type": BlockType.IMAGE.value,
                                                    "virtual_record_id": virtual_record_id,
                                                    "block_index": child_block_index,
                                                    "metadata": get_enhanced_metadata(record, child_block, meta),
                                                    "score": float(result.get("score", 0.0)),
                                                    "citationType": "vectordb|document",
                                                })
                                            else:
                                                frag_text = image_block_text(frag)
                                                if frag_text:
                                                    # Pixels can't go; the caption/description still can.
                                                    child_results.append({
                                                        "content": frag_text,
                                                        "block_type": BlockType.TEXT.value,
                                                        "virtual_record_id": virtual_record_id,
                                                        "block_index": child_block_index,
                                                        "metadata": get_enhanced_metadata(record, child_block, meta),
                                                        "score": float(result.get("score", 0.0)),
                                                        "citationType": "vectordb|document",
                                                    })

                    table_result = {
                        "content":(table_summary,child_results),
                        "block_type": GroupType.TABLE.value,
                        "virtual_record_id": virtual_record_id,
                        "block_index": first_block_index,
                        "block_group_index": index,
                        "metadata": get_enhanced_metadata(record,block,meta),
                    }
                    for row_id in table_row_ids:
                        emitted_table_rows[row_id] = table_result
                    # The table point hit again, more strongly: its rows take that score.
                    on_repeat_hit[chunk_id] = functools.partial(_raise_children, table_result)
                    flattened_results.append(table_result)
                    continue
                else:
                    rows_to_be_included[f"{virtual_record_id}_{index}"]=[]
                    continue
            else:
                continue
        elif block.get("parent_index") is not None:
            parent_index = block.get("parent_index")

            target_index = parent_index
            # Every item of a list expands to the whole list, so hits on two of
            # its items would otherwise take two ranked slots with one unit.
            group_chunk_id = f"{virtual_record_id}-{target_index}-block_group"
            if group_chunk_id in seen_chunks:
                if group_chunk_id in emitted_groups:
                    _raise_group_score(emitted_groups[group_chunk_id], float(result.get("score", 0.0)), index)
                    on_repeat_hit[chunk_id] = functools.partial(
                        _raise_group_score, emitted_groups[group_chunk_id], hit_block_index=index
                    )
                continue

            fmap = fragment_maps.setdefault(virtual_record_id, _build_fragment_map(blocks))
            group_text_result = get_group_label_n_first_child(block_groups, target_index)
            group_blocks = (
                build_group_blocks(
                    block_groups, blocks, target_index, virtual_record_id, record, result,
                    is_multimodal_llm=is_multimodal_llm, fragment_map=fmap,
                )
                if group_text_result
                else None
            )

            if not group_text_result or not group_blocks:
                continue
            seen_chunks.add(group_chunk_id)

            label, first_child_block_index = group_text_result
            result["content"] = ("", group_blocks)
            result["block_type"] = label
            result["group_caption"] = _caption_of(block_groups[target_index])
            result["virtual_record_id"] = virtual_record_id
            result["block_index"] = first_child_block_index
            result["block_group_index"] = target_index
            # The item the search matched, which the list is expanded around.
            result["hit_block_scores"] = {index: float(result.get("score", 0.0))}
            result["metadata"] = get_enhanced_metadata(record, blocks[first_child_block_index], meta)
            emitted_groups[group_chunk_id] = result
            on_repeat_hit[chunk_id] = functools.partial(_raise_group_score, result, hit_block_index=index)
            flattened_results.append(result)
            continue
        else:
            continue


        if "block_index" not in result:
            result["block_index"] = index
        enhanced_metadata = get_enhanced_metadata(record,block,meta)
        result["metadata"] = enhanced_metadata
        flattened_results.append(result)
        on_repeat_hit[chunk_id] = functools.partial(_raise_passage, result)

    for key,rows_tuple in rows_to_be_included.items():
        sorted_rows_tuple = sorted(rows_tuple)
        virtual_record_id,block_group_index = key.rsplit("_", 1)
        block_group_index = int(block_group_index)
        record = virtual_record_id_to_result[virtual_record_id]
        if record is None:
            continue
        block_container = record.get("block_containers",{})
        blocks = block_container.get("blocks",[])
        block_groups = block_container.get("block_groups",[])
        if not 0 <= block_group_index < len(block_groups):
            logger.warning(
                "Table group index %d out of bounds (len=%d), vrid=%s",
                block_group_index, len(block_groups), virtual_record_id,
            )
            continue
        block_group = block_groups[block_group_index]
        table_summary = table_group_summary_text(block_group)
        child_results = []
        for row_index, row_score, qdrant_content in sorted_rows_tuple:
            if row_index < len(blocks):
                block = blocks[row_index]
                block_type = block.get("type")
                if block_type == BlockType.TABLE_ROW.value:
                    block_text = block.get("data",{}).get("row_natural_language_text","")
                    if block_text:
                        enhanced_metadata = get_enhanced_metadata(record,block,{})
                        child_results.append({
                            "content": block_text,
                            "block_type": block_type,
                            "metadata": enhanced_metadata,
                            "virtual_record_id": virtual_record_id,
                            "block_index": row_index,
                            "citationType": "vectordb|document",
                            "score": row_score,
                        })
                    else:
                        # Container TABLE_ROW with image-split fragments:
                        # emit each fragment in reading order under the container's block_index.
                        fmap = fragment_maps.setdefault(virtual_record_id, _build_fragment_map(blocks))
                        container_idx = block.get("index")
                        if container_idx is not None and container_idx in fmap:
                            enhanced_metadata = get_enhanced_metadata(record, block, {})
                            for frag in sorted(fmap[container_idx], key=lambda b: b.get("index", 0)):
                                frag_type = frag.get("type")
                                if frag_type == BlockType.TEXT.value:
                                    frag_data = frag.get("data", "")
                                    if frag_data:
                                        child_results.append({
                                            "content": _safe_stringify_content(frag_data),
                                            "block_type": BlockType.TEXT.value,
                                            "metadata": enhanced_metadata,
                                            "virtual_record_id": virtual_record_id,
                                            "block_index": row_index,
                                            "citationType": "vectordb|document",
                                            "score": row_score,
                                        })
                                elif frag_type == BlockType.IMAGE.value:
                                    uri = (frag.get("data") or {}).get("uri")
                                    if is_multimodal_llm and uri:
                                        child_results.append({
                                            "content": uri,
                                            "block_type": BlockType.IMAGE.value,
                                            "metadata": enhanced_metadata,
                                            "virtual_record_id": virtual_record_id,
                                            "block_index": row_index,
                                            "citationType": "vectordb|document",
                                            "score": row_score,
                                        })
                                    else:
                                        frag_text = image_block_text(frag)
                                        if frag_text:
                                            child_results.append({
                                                "content": frag_text,
                                                "block_type": BlockType.TEXT.value,
                                                "metadata": enhanced_metadata,
                                                "virtual_record_id": virtual_record_id,
                                                "block_index": row_index,
                                                "citationType": "vectordb|document",
                                                "score": row_score,
                                            })
            elif qdrant_content:
                # Block not in blob (SQL row limit) — use Qdrant page_content
                logger.debug(f"Using Qdrant page_content for row {row_index} of virtual record {virtual_record_id}")
                synthetic_block = {
                    "type": BlockType.TABLE_ROW.value,
                    "data": {"row_natural_language_text": qdrant_content},
                    "index": row_index,
                }
                enhanced_metadata = get_enhanced_metadata(record, synthetic_block, {})
                child_results.append({
                    "content": qdrant_content,
                    "block_type": BlockType.TABLE_ROW.value,
                    "metadata": enhanced_metadata,
                    "virtual_record_id": virtual_record_id,
                    "block_index": row_index,
                    "citationType": "vectordb",
                    "score": row_score,
                })
        # Skip creating table_result if no rows were found
        if not sorted_rows_tuple:
            continue
        first_child_block_index = sorted_rows_tuple[0][0]

        table_result = {
            "content":(table_summary,child_results),
            "block_type": GroupType.TABLE.value,
            "virtual_record_id": virtual_record_id,
            "block_index": first_child_block_index,
            "block_group_index": block_group_index,
            "metadata": get_enhanced_metadata(record,block_group,{}),
        }
        flattened_results.append(table_result)



    # Store point_id_to_blockIndex mappings separately for old type results
    # This mapping is used to convert point_id from search results to block index
    point_id_to_blockIndex_mappings = {}

    for result in old_type_results:
        virtual_record_id = result.get("metadata",{}).get("virtualRecordId")
        meta = result.get("metadata",{})

        if virtual_record_id not in virtual_record_id_to_result:
            record,point_id_to_blockIndex = await create_record_from_vector_metadata(
                meta, org_id, virtual_record_id, blob_store
            )
            virtual_record_id_to_result[virtual_record_id] = record
            point_id_to_blockIndex_mappings[virtual_record_id] = point_id_to_blockIndex

        point_id = meta.get("point_id")
        point_id_to_blockIndex = point_id_to_blockIndex_mappings.get(virtual_record_id, {})
        if point_id not in point_id_to_blockIndex:
            logger.warning("Missing point_id mapping: virtual_record_id=%s point_id=%s", virtual_record_id, str(point_id))
            continue
        index = point_id_to_blockIndex[point_id]
        chunk_id = f"{virtual_record_id}-{index}"
        if chunk_id in seen_chunks:
            continue
        seen_chunks.add(chunk_id)

        record = virtual_record_id_to_result[virtual_record_id]
        if record is None:
            continue
        block_container = record.get("block_containers",{})
        blocks = block_container.get("blocks",[])
        block_groups = block_container.get("block_groups",[])

        block = blocks[index]
        block_type = block.get("type")
        result["block_type"] = block_type
        # What a text block is within its document (heading, paragraph, list item...),
        # when the parser said: /retrieve joins a lone heading to the passage it heads.
        if sub_type := hit_sub_type(block):
            result["block_sub_type"] = sub_type
        result["virtual_record_id"] = virtual_record_id
        result["block_index"] = index
        enhanced_metadata = get_enhanced_metadata(record,block,meta)
        result["metadata"] = enhanced_metadata
        flattened_results.append(result)

    return flattened_results

def get_enhanced_metadata(record:dict[str, Any],block:dict[str, Any]|None,meta:dict[str, Any]) -> dict[str, Any]:
        try:
            record = as_blob_record(record)
            virtual_record_id = record.get("virtual_record_id", "")
            block_type = block.get("type") if block else BlockType.RECORD_SUMMARY.value
            citation_metadata = block.get("citation_metadata") if block else None
            if citation_metadata:
                page_num =  citation_metadata.get("page_number",None)
            else:
                page_num = None
            data = block.get("data") if block else None
            if block_type == BlockType.IMAGE.value and block:
                # The words read off the image (a scan, a slide, a poster) are what its citation quotes.
                block_text = image_block_text(block) or IMAGE_PLACEHOLDER_TEXT
            elif data:
                if block_type == GroupType.TABLE.value:
                    # Handle both dict and string data types
                    if isinstance(data, dict):
                        # Use table_summary instead of table_markdown, with fallback for backward compatibility
                        block_text = data.get("table_summary", "") or data.get("table_markdown", "")
                    else:
                        block_text = str(data)
                elif block_type == BlockType.TABLE_ROW.value:
                    # Handle both dict and string data types
                    if isinstance(data, dict):
                        block_text = data.get("row_natural_language_text","")
                    else:
                        block_text = str(data)
                elif block_type == BlockType.TEXT.value:
                    block_text = data
                elif block_type == BlockType.CODE.value:
                    # Code blocks store source text in data["text"]
                    if isinstance(data, dict):
                        if "text" in data:
                            block_text = _safe_stringify_content(data["text"])
                        else:
                            block_text = ""
                    else:
                        block_text = str(data)
                else:
                    block_text = meta.get("blockText","")
            else:
                block_text = ""

            mime_type = record.get("mime_type")
            if not mime_type:
                mime_type = meta.get("mimeType")

            extension = meta.get("extension")
            if extension is None:
                extension = get_extension_from_mimetype(mime_type)
            # An .xlsm's rows are cited as an .xlsx's are, a .docm's text as a .docx's.
            cited_as = file_types.blocks_like(extension)

            # A passage with no real place (a record summary, a sheet's table, a row without its number) names none:
            # a default row 1 would open a row that does not hold the cited text.
            row_number = data.get("row_number") if isinstance(data, dict) else None
            block_num = meta.get("blockNum")
            if block_num is None and block:
                if cited_as == "xlsx" or cited_as == "tsv":
                    block_num = [row_number] if row_number is not None else None
                elif cited_as == "csv":
                    block_num = [row_number - 1] if row_number is not None else None
                else:
                    block_num = [block.get("index", 0) + 1]

            preview_renderable = meta.get("previewRenderable")
            if preview_renderable is None:
                preview_renderable = record.get("preview_renderable", True)

            # Either flag hides the link: a hit cannot reopen a link its record hides.
            hide_weburl = hides_web_url(
                meta.get("hideWeburl") or record.get("hide_weburl"), meta.get("connector") or record.get("connector_name"),
                meta.get("connectorId") or record.get("connector_id"),
            )

            web_url = meta.get("webUrl") or record.get("weburl", "")
            origin = meta.get("origin") or record.get("origin", "")
            recordId = meta.get("recordId") or record.get("id", "")
            record_type = record.get("record_type", "")
            # A live record was never saved: no record page exists to link or preview.
            live = is_live_record_id(recordId)
            if live:
                preview_renderable = False
            if hide_weburl:
                # Never the stored link: the record's own page, or none for a live record or one with no id.
                web_url = f"/record/{recordId}" if recordId and not live else ""
            elif (
                web_url
                and origin != "UPLOAD"
                and record_type != RecordType.MAIL.value
                and block_type not in _NO_TEXT_FRAGMENT_BLOCK_TYPES
            ):
                web_url = generate_text_fragment_url(
                    web_url, block_text, _fragment_source_format(block, block_type)
                )
            if not web_url and recordId and not live:
                web_url = f"/record/{recordId}"

            record_updated_at_ms = record.get("updated_at")
            if record_updated_at_ms is None:
                record_updated_at_ms = record.get("updatedAtTimestamp")
            record_updated_at_iso = None
            if record_updated_at_ms is not None:
                try:
                    from datetime import datetime, timezone
                    record_updated_at_iso = datetime.fromtimestamp(
                        int(record_updated_at_ms) / 1000, tz=timezone.utc
                    ).isoformat()
                except (ValueError, TypeError, OSError, OverflowError):
                    pass

            enhanced_metadata = {
                        "orgId": meta.get("orgId") or record.get("org_id", ""),
                        "recordId": recordId,
                        "virtualRecordId": virtual_record_id,
                        "recordName": meta.get("recordName") or record.get("record_name", ""),
                        "recordType": record_type,
                        "recordVersion": record.get("version", ""),
                        "origin": origin,
                        "connector": meta.get("connector") or record.get("connector_name", ""),
                        "connectorId": meta.get("connectorId") or record.get("connector_id", ""),
                        "connectorInstanceName": meta.get("connectorInstanceName") or record.get("connector_instance_name") or "",
                        "blockText": block_text,
                        "blockType": str(block_type),
                        "bounding_box": extract_bounding_boxes(block.get("citation_metadata")) if block else None,
                        "pageNum":[page_num],
                        "extension": extension,
                        "mimeType": mime_type,
                        "blockNum":block_num,
                        "webUrl": web_url,
                        "previewRenderable": preview_renderable,
                        "hideWeburl": hide_weburl,
                        "updatedAt": record_updated_at_iso,
                    }
            if live:
                enhanced_metadata.update(live_citation_metadata(record))
            enhanced_metadata.update(citation_fields(record, block, record_id=recordId))
            if is_chat_record(record, recordId):
                # Reduced to references once resolved as the answer's citation (`finish_answer_citations`).
                enhanced_metadata["sourceKind"] = CHAT_SOURCE_KIND
            slide_number = (citation_metadata or {}).get("slide_number") or meta.get("slideNumber")
            if slide_number:
                enhanced_metadata["slideNumber"] = slide_number
            if cited_as == "xlsx" or meta.get("sheetName"):
                if isinstance(data, dict):
                    enhanced_metadata["sheetName"] = data.get("sheet_name", "")
                else:
                    enhanced_metadata["sheetName"] = meta.get("sheetName", "")
            sheet_num = data.get("sheet_number") if isinstance(data, dict) else meta.get("sheetNum")
            if sheet_num:
                enhanced_metadata["sheetNum"] = sheet_num
            return enhanced_metadata
        except Exception as e:
            raise e

def extract_bounding_boxes(citation_metadata) -> list[dict[str, float]]:  # noqa: ANN001
        """Safely extract bounding box data from citation metadata"""
        if not citation_metadata or not citation_metadata.get("bounding_boxes"):
            return None

        bounding_boxes = citation_metadata.get("bounding_boxes")
        if not isinstance(bounding_boxes, list):
            return None

        try:
            result = []
            for point in bounding_boxes:
                if "x" in point and "y" in point:
                    result.append({"x": point.get("x"), "y": point.get("y")})
                else:
                    return None
            return result
        except Exception as e:
            raise e

async def get_record(virtual_record_id: str,virtual_record_id_to_result: dict[str, dict[str, Any]],blob_store: BlobStorage,org_id: str,virtual_to_record_map: dict[str, dict[str, Any]]=None,graph_provider: IGraphDBProvider | None = None,frontend_url: str | None = None,lookup_result: dict[str, Any] | None = None,type_docs: dict[str, dict[str, Any]] | None = None,*,user_id: str | None = None) -> None:
    """Read a stored record into ``virtual_record_id_to_result``, described from its own graph document.

    ``user_id`` is who the record is read for: a deal's text lists the products
    this person can open, and none without one. So the record belongs to this
    reader's run and is not to be handed to another's.
    """
    async def readable_ids(ids: set[str]) -> set[str]:
        return await accessible_node_ids(graph_provider, ids, user_id or "", org_id)

    try:
        record = await record_artifact_reader(blob_store).read_record(virtual_record_id, org_id, lookup=lookup_result)
        if record:
            mark_fetched(record)
            # A stored copy's source fields are never this record's: the content is one copy for every record with the
            # same bytes. They come from the record's own graph document below, or the record holds none.
            record.pop("edition_fields", None)
            graphDb_record = (virtual_to_record_map or {}).get(virtual_record_id)
            if graphDb_record and graph_provider is not None:
                # The link rule reads the record's app (``keeps_source_link``).
                await learn_app_types(graph_provider, [graphDb_record.get("connectorId")])
            if graphDb_record:
                record_type = graphDb_record.get("recordType")
                record_key = graphDb_record.get("id") or graphDb_record.get("_key")
                copy_of_another = bool(record_key) and record.get("id") not in (None, record_key)

                record["id"] = record_key
                record["org_id"] = org_id
                record["record_name"] = graphDb_record.get("recordName")
                record["record_type"] = record_type
                record["version"] = graphDb_record.get("version")
                record["origin"] = graphDb_record.get("origin")
                record["connector_name"] = graphDb_record.get("connectorName")
                record["connector_id"] = graphDb_record.get("connectorId")
                record["connector_instance_name"] = graphDb_record.get("connectorInstanceName")
                record["weburl"] = graphDb_record.get("webUrl")
                record["preview_renderable"] = graphDb_record.get("previewRenderable", True)
                record["hide_weburl"] = graphDb_record.get("hideWeburl", False)
                record["mime_type"] = graphDb_record.get("mimeType")
                await prepare_shown_fields([graphDb_record])
                edition_fields = edition_fields_of(graphDb_record)
                if edition_fields:
                    # Journaled with the read, for an edition that decides by what the source said of the item: only
                    # what a reader of the record is shown (the result reaches the run's journal and its tools).
                    from app.core.org_context import org_of

                    record["edition_fields"] = shown_edition_fields(edition_fields, org_of(graphDb_record))
                record["source_created_at"] = graphDb_record.get("sourceCreatedAtTimestamp")
                record["source_updated_at"] = graphDb_record.get("sourceLastModifiedTimestamp")
                _put_graph_dates(record, graphDb_record, copy_of_another=copy_of_another)
                # Put in front of the model while its version time is still owed: read first by its connector's next run.
                await note_version_time_demand([graphDb_record])
                if graphDb_record.get("location"):
                    record["location"] = graphDb_record["location"]
                    if graphDb_record.get(LOCATION_GROUP_IDS_KEY):
                        record[LOCATION_GROUP_IDS_KEY] = graphDb_record[LOCATION_GROUP_IDS_KEY]
                if graphDb_record.get("publicationId"):
                    # Only a publication put this record in reach (P2.13): labels and raw reads key off it.
                    record["publicationId"] = graphDb_record["publicationId"]
                    record["publicationMode"] = graphDb_record.get("publicationMode")
                graph_external_id = graphDb_record.get("externalRecordId")
                if graph_external_id:
                    record["external_record_id"] = graph_external_id

                # Fetch type-specific metadata and generate formatted string
                graph_doc = (type_docs or {}).get(record_key)
                if graph_doc is None and graph_provider and record_key:
                    try:
                        # Determine collection name based on record type

                        collection = collection_map.get(record_type)

                        if collection:
                            graph_doc = await graph_provider.get_document(
                                document_key=record_key,
                                collection=collection
                            )
                    except Exception as e:
                        # Log but don't fail - graceful degradation
                        logger.error(f"Error fetching type-specific metadata for record {record_key}: {error_text(e)}")

                record_instance = create_record_instance_from_dict(record, graph_doc)
                if isinstance(record_instance, MessageRecord):
                    # Records that bundle several Slack messages, and the first
                    # record of a thread, were stored with hasReplies False; the
                    # messages' own "Reply Count" lines say otherwise.
                    record_instance.has_replies = corrected_has_replies(
                        record, has_replies=record_instance.has_replies,
                    )
                if record_instance:
                    if isinstance(record_instance, DealRecord):
                        record["context_metadata"] = await record_instance.to_llm_context_with_graph(
                            frontend_url=frontend_url,
                            graph_provider=graph_provider,
                            readable_ids=readable_ids if user_id else None,
                        )
                    else:
                        record["context_metadata"] = record_instance.to_llm_context(
                            frontend_url=frontend_url
                        )
                else:
                    record["context_metadata"] = ""

                # Code blocks are addressed by (file path, symbol id), and the
                # path exists only on the codeFiles node -- not in the blob.
                if graph_doc and graph_doc.get("filePath"):
                    record["file_path"] = graph_doc.get("filePath")

            record["frontend_url"] = frontend_url or ""
            record["virtual_record_id"] = virtual_record_id
            virtual_record_id_to_result[virtual_record_id] = record
        else:
            virtual_record_id_to_result[virtual_record_id] = None

    except Exception as e:
        raise e

async def create_record_from_vector_metadata(
    metadata: dict[str, Any],
    org_id: str,
    virtual_record_id: str,
    blob_store: BlobStorage,
    collection_registry: Optional["CollectionRegistry"] = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    try:
        # Lazy import to avoid circular dependency: chat_helpers -> ContainerUtils -> RetrievalService -> chat_helpers
        from app.containers.utils.utils import ContainerUtils
        summary = metadata.get("summary", "")
        categories = [metadata.get("categories", "")]
        topics = metadata.get("topics", "")
        sub_category_level_1 = metadata.get("subcategoryLevel1","")
        sub_category_level_2 = metadata.get("subcategoryLevel2","")
        sub_category_level_3 = metadata.get("subcategoryLevel3","")
        languages = metadata.get("languages", "")
        departments = metadata.get("departments", "")
        semantic_metadata = {
            "summary": summary,
            "categories": categories,
            "topics": topics,
            "sub_category_level_1": sub_category_level_1,
            "sub_category_level_2": sub_category_level_2,
            "sub_category_level_3": sub_category_level_3,
            "languages": languages,
            "departments": departments,
        }

        extension = get_extension_from_mimetype(metadata.get("mimeType",""))

        record = {
            "id": metadata.get("recordId", ""),
            "org_id": org_id,
            "record_name": metadata.get("recordName", ""),
            "record_type": metadata.get("recordType", ""),
            "external_record_id": metadata.get("externalRecordId", virtual_record_id),
            "external_revision_id": metadata.get("externalRevisionId"),
            "version": metadata.get("version",""),
            "origin": metadata.get("origin",""),
            "connector_name": metadata.get("connector") or metadata.get("connectorName",""),
            "connector_id": metadata.get("connectorId", ""),
            "virtual_record_id": virtual_record_id,
            "mime_type": metadata.get("mimeType",""),
            "created_at": metadata.get("createdAtTimestamp", ""),
            "updated_at": metadata.get("updatedAtTimestamp", ""),
            "source_created_at": metadata.get("sourceCreatedAtTimestamp", ""),
            "source_updated_at": metadata.get("sourceLastModifiedTimestamp", ""),
            "weburl": metadata.get("webUrl", ""),
            "semantic_metadata": semantic_metadata,
            "extension": extension,
        }
        container_utils = ContainerUtils()

        vector_db_service = await container_utils.get_vector_db_service(blob_store.config_service)
        if collection_registry is None:
            # Built alongside the vector DB service this function already
            # constructs, so the marginal cost is a memoised strategy read.
            # The parameter exists so a caller wired through DI can hand one in
            # instead, without this becoming a required argument everywhere.
            collection_registry = await container_utils.create_collection_registry(
                logger=logger,
                config_service=blob_store.config_service,
                vector_db_service=vector_db_service,
            )
        collection_names = await collection_registry.resolve_for_query(
            QueryContext(org_id=org_id)
        )

        # Create filter
        payload_filter = await vector_db_service.filter_collection(must={
            "orgId": org_for_filter(org_id),
            "virtualRecordId": virtual_record_id,
        })

        # Page until the provider says there is no more. A single large-limit
        # call silently truncates: OpenSearch caps size at 10k and RediSearch at
        # MAXSEARCHRESULTS, so an oversized limit returns a partial set that
        # looks complete.
        # Every collection the strategy resolves, not just the first: under a
        # strategy that splits by connector type, one VRID's blocks can be
        # spread across several, and reconstructing from one would silently
        # drop the rest of the document.
        points = []
        for collection_name in collection_names:
            next_offset = None
            seen_offsets: set = set()
            while True:
                try:
                    result = await vector_db_service.scroll(
                        collection_name=collection_name,
                        scroll_filter=payload_filter,
                        limit=SCROLL_PAGE_SIZE,
                        offset=next_offset,
                    )
                except RuntimeError as e:
                    # A provider result ceiling (RediSearch MAXSEARCHRESULTS) is a
                    # hard stop, not a reason to fail the whole rebuild: reconstruct
                    # from what we have and say plainly that it is partial.
                    logger.error(
                        "Vector scroll for %s in %s stopped early after %d points: %s",
                        virtual_record_id,
                        collection_name,
                        len(points),
                        error_text(e),
                    )
                    break
                points.extend(result.points)
                next_offset = result.next_offset
                if not next_offset:
                    break
                # Termination depends entirely on the provider advancing the cursor.
                # A provider that repeats one refetches and re-appends the same page
                # for ever, on a request path, so treat a repeat as the end.
                if next_offset in seen_offsets:
                    logger.error(
                        "Vector scroll for %s in %s repeated offset %r after %d "
                        "points; stopping with a partial result",
                        virtual_record_id,
                        collection_name,
                        next_offset,
                        len(points),
                    )
                    break
                seen_offsets.add(next_offset)
                if len(points) >= MAX_SCROLL_POINTS:
                    logger.error(
                        "Vector scroll for %s hit the %d point ceiling; "
                        "result is partial",
                        virtual_record_id,
                        MAX_SCROLL_POINTS,
                    )
                    break
            if len(points) >= MAX_SCROLL_POINTS:
                break

        point_id_to_blockIndex = {}
        new_payloads = []

        # Each point is carried with the block it produced, so the mapping can
        # be built from final positions. Recording `enumerate(points)` instead
        # was wrong twice over: the index skipped no payload-less point, and it
        # described the pre-sort order while the caller indexes the sorted list
        # (`blocks[index]`), so a citation could resolve to another block
        # entirely. Points arrive from several collections under a
        # multi-collection strategy, so they are not in block order.
        points_and_blocks = []

        for point in points:
            payload = point.payload
            if payload:
                meta = payload.get("metadata")
                page_content = payload.get("page_content")
                block = create_block_from_metadata(meta,page_content)
                points_and_blocks.append((point.id, block))
                new_payloads.append({"metadata":{
                    "virtualRecordId": virtual_record_id,
                    "blockIndex": block.get("index"),
                    "orgId": org_id,
                    "isBlockGroup": False,
                    "isBlock": False,
                },
                "page_content": payload.get("page_content")
                })

        points_and_blocks.sort(key=lambda pair: pair[1].get("index", 0))
        sorted_blocks = [block for _, block in points_and_blocks]
        for i,(point_id,block) in enumerate(points_and_blocks):
            block["index"] = i
            point_id_to_blockIndex[point_id] = i

        record["block_containers"] = {
            "blocks": sorted_blocks,
            "block_groups": []
        }

        return record,point_id_to_blockIndex
    except Exception as e:
        raise e


def create_block_from_metadata(metadata: dict[str, Any],page_content: str) -> dict[str, Any]:
    try:
        page_num = metadata.get("pageNum")
        if isinstance(page_num, (list,tuple)):
            page_num = page_num[0] if page_num else None

        citation_metadata = {
            "page_number": page_num,
            "bounding_boxes": metadata.get("bounding_box")
        }

        block_type = metadata.get("blockType","text")

        extension = metadata.get("extension")
        if block_type == BlockType.IMAGE.value:
            # Image points never carry the raw base64 URI in page_content (only a
            # text description, or empty — see VectorStore._build_image_points).
            # Wrap as a dict with no "uri" so downstream image handling in
            # _process_flattened_results takes its existing "missing uri" skip
            # path instead of crashing on `str.get`.
            data = {"uri": None, "description": page_content}
        elif file_types.blocks_like(extension) == "docx":
            data = page_content
        else:
            data = metadata.get("blockText",page_content)

        block_id = metadata.get("blockId")
        # The point's own block id, or none: a made-up id would be published as the cited block's identity.
        return {
            **({"id": block_id} if isinstance(block_id, str) and block_id else {}),
            "index": metadata.get("blockNum")[0] if metadata.get("blockNum") and len(metadata.get("blockNum")) > 0 else 0, # TODO: blockNum indexing might be different for different file types
            "type": block_type,
            "format": "txt",
            "comments": [],
            "source_creation_date": metadata.get("sourceCreatedAtTimestamp"),
            "source_update_date": metadata.get("sourceLastModifiedTimestamp"),
            "data": data,
            "weburl": metadata.get("webUrl"),
            "citation_metadata": citation_metadata,
        }
    except Exception as e:
        raise e

MAX_CELLS_IN_TABLE_THRESHOLD = 250  # Equivalent to ~700 words assuming ~2-3 words per cell


def _find_first_block_index_recursive(block_groups: list[dict[str, Any]], children: dict[str, Any] | list[dict[str, Any]]) -> int | None:
    """Recursively search through the first child to find the first block_index.

    Args:
        block_groups: List of block groups
        children: BlockGroupChildren object or List of child container indices (old format)

    Returns:
        First block_index found in the first child, or None if not found
    """
    if not children:
        return None

    # Handle new range-based format
    if isinstance(children, dict) and 'block_ranges' in children:
        block_ranges = children.get('block_ranges', [])
        if block_ranges:
            # Return the first index from the first range
            return block_ranges[0].get('start')

        # If no block ranges, check block group ranges
        block_group_ranges = children.get('block_group_ranges', [])
        if block_group_ranges:
            first_bg_index = block_group_ranges[0].get('start')
            if first_bg_index is not None and 0 <= first_bg_index < len(block_groups):
                nested_group = block_groups[first_bg_index]
                nested_children = nested_group.get("children")
                if nested_children:
                    return _find_first_block_index_recursive(block_groups, nested_children)
        return None

    # Handle old format (list of BlockContainerIndex)
    if isinstance(children, list) and len(children) > 0:
        first_child = children[0]
        block_index = first_child.get("block_index")
        if block_index is not None:
            return block_index

        block_group_index = first_child.get("block_group_index")
        if block_group_index is not None and 0 <= block_group_index < len(block_groups):
            nested_group = block_groups[block_group_index]
            nested_children = nested_group.get("children", [])
            if nested_children:
                return _find_first_block_index_recursive(block_groups, nested_children)

    return None


def _extract_text_content_recursive(
    block_groups: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    children: dict[str, Any] | list[dict[str, Any]],
    virtual_record_id: str = None,
    seen_chunks: set = None,
    depth: int = 0,
) -> str:
    """Recursively extract text content from children and nested children.

    Args:
        block_groups: List of block groups
        blocks: List of blocks
        children: BlockGroupChildren object or List of child container indices (old format)
        virtual_record_id: Optional virtual record ID for tracking seen chunks
        seen_chunks: Optional set to track seen chunks

    Returns:
        Concatenated text content from all children and nested children
    """
    content = ""
    indent = "  " * depth

    # Handle new range-based format
    if isinstance(children, dict) and ('block_ranges' in children or 'block_group_ranges' in children):
        # Process block ranges
        block_ranges = children.get('block_ranges', [])
        for range_obj in block_ranges:
            start = range_obj.get('start')
            end = range_obj.get('end')
            if start is not None and end is not None:
                for block_index in range(start, end + 1):
                    # Track seen chunks
                    if virtual_record_id is not None and seen_chunks is not None:
                        child_id = f"{virtual_record_id}-{block_index}"
                        seen_chunks.add(child_id)

                    # Extract text from block
                    if 0 <= block_index < len(blocks):
                        child_block = blocks[block_index]
                        if child_block.get("type") == BlockType.TEXT.value:
                            content += f"{indent}{child_block.get('data', '')}\n"

        # Process block group ranges
        block_group_ranges = children.get('block_group_ranges', [])
        for range_obj in block_group_ranges:
            start = range_obj.get('start')
            end = range_obj.get('end')
            if start is not None and end is not None:
                for block_group_index in range(start, end + 1):
                    # Track seen chunks
                    if virtual_record_id is not None and seen_chunks is not None:
                        child_id = f"{virtual_record_id}-{block_group_index}-block_group"
                        seen_chunks.add(child_id)

                    # Recursively process nested children
                    if 0 <= block_group_index < len(block_groups):
                        nested_group = block_groups[block_group_index]
                        nested_children = nested_group.get("children")
                        if nested_children:
                            content += _extract_text_content_recursive(
                                block_groups, blocks, nested_children, virtual_record_id, seen_chunks, depth + 1
                            )
        return content

    # Handle old format (list of BlockContainerIndex)
    if not isinstance(children, list):
        return content

    for child in children:
        block_index = child.get("block_index")
        block_group_index = child.get("block_group_index")

        # Track seen chunks if virtual_record_id is provided
        if virtual_record_id is not None and seen_chunks is not None:
            if block_index is not None:
                child_id = f"{virtual_record_id}-{block_index}"
                seen_chunks.add(child_id)
            elif block_group_index is not None:
                child_id = f"{virtual_record_id}-{block_group_index}-block_group"
                seen_chunks.add(child_id)

        # If child has a direct block_index, extract text from that block
        if block_index is not None and 0 <= block_index < len(blocks):
            child_block = blocks[block_index]
            if child_block.get("type") == BlockType.TEXT.value:
                content += f"{indent}{child_block.get('data', '')}\n"

        # If child has a block_group_index, recursively process nested children
        elif block_group_index is not None and 0 <= block_group_index < len(block_groups):
            nested_group = block_groups[block_group_index]
            nested_children = nested_group.get("children", [])
            if nested_children:
                content += _extract_text_content_recursive(
                    block_groups, blocks, nested_children, virtual_record_id, seen_chunks, depth + 1
                )

    return content


def get_group_label_n_first_child(block_groups: list[dict[str, Any]], parent_index: int) -> tuple[str, int] | None:
    """Extract grouped text content and first child index for supported group types.

    Returns (label, first_child_block_index, content) or None if invalid or unsupported.
    """
    if parent_index is None or parent_index < 0 or parent_index >= len(block_groups):
        return None

    parent_block = block_groups[parent_index]
    label = parent_block.get("type")


    if label not in valid_group_labels:
        return None

    children = parent_block.get("children", [])
    if not children:
        return None

    first_child_block_index = _find_first_block_index_recursive(block_groups, children)
    if first_child_block_index is None:
        logger.warning(
            "get_group_label_n_first_child: first_child_block_index is None for parent_index=%s",
            parent_index
        )
        return None

    return label, first_child_block_index


def _build_fragment_map(blocks: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    """Build a reverse map: container block index → its image-split fragment children.

    Fragment blocks have ``parent_block_index`` set to the index of the container
    block they were split from (due to inline images inside a list or table row).
    This map lets callers expand a container without a second O(n) scan.
    """
    fmap: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        pbi = block.get("parent_block_index")
        if pbi is not None:
            fmap.setdefault(pbi, []).append(block)
    return fmap


def _render_blocks_with_images(
    blocks_list: list[dict[str, Any]],
    is_multimodal_llm: bool,  # noqa: FBT001
    image_budget: "ImageBudget | None" = None,
    collected_images: list[dict[str, Any]] | None = None,
    allow_inline_images: bool = True,  # noqa: FBT001, FBT002
    image_admission: "ImageAdmission | None" = None,
    image_origin: "ImageOrigin" = ImageOrigin.FETCHED_RECORD,
) -> list[dict[str, Any]]:
    """Render a list of block entries (with possible IMAGE types) into LLM content entries.

    Groups consecutive entries sharing the same block_index so that the
    `[idx|ref]` header is emitted only once per container, with all
    fragment content listed underneath it.

    When `collected_images` is provided (tool-result callers, see
    `build_message_content_array`), inline table/group images are routed
    into that side-channel instead of being embedded directly as
    `image_url` content blocks — `ToolMessage` only gets images via its
    multipart `content`, never buried inside a text-typed tool result
    string. Direct-embedding callers (attachments) leave `collected_images`
    `None` and keep the original inline behavior.

    `allow_inline_images` is False for callers that can deliver neither way
    (a tool result with no `collected_images` sink joins text only), so an
    image that would be dropped downstream does not silently consume a slot
    of the shared `image_budget`.

    `image_admission` is the request's arbiter. These images live inside a
    table or group, so they are fragments -- and the caller's up-front
    `admit_record_images` pass only collects blocks with no parent, which is
    how a figure inside a table came to skip admission entirely: no per-model
    cap, no dedup, and no downscale to the provider's per-image limits. Each
    one is admitted here as it is reached. That is first-come rather than
    ranked (the walk has already begun by this point), but it debits the same
    budget and applies the same limits as every other image.
    """
    if image_budget is None:
        image_budget = ImageBudget(MAX_IMAGES_IN_CONVERSATION)
    admission = admission_for(image_admission, image_budget)
    content: list[dict[str, Any]] = []
    for _block_idx, group_iter in groupby(blocks_list, key=lambda b: b.get("block_index")):
        group = list(group_iter)
        first = group[0]
        block_idx = first.get("block_index")
        citation_ref = first.get("citation_ref", "")

        has_images_in_group = any(
            g.get("block_type") == BlockType.IMAGE.value for g in group
        )

        if len(group) == 1 and not has_images_in_group:
            content.append({
                "type": "text",
                "text": f"[{block_idx}|{citation_ref}] {first.get('content')}\n",
            })
        else:
            content.append({
                "type": "text",
                "text": f"[{block_idx}|{citation_ref}]\n",
            })
            for item in group:
                if item.get("block_type") == BlockType.IMAGE.value:
                    if is_multimodal_llm:
                        img_uri = item.get("content", "")
                        item_ref = item.get("citation_ref", "")
                        if img_uri and is_base64_image(img_uri):
                            deliverable = collected_images is not None or allow_inline_images
                            outcome = (
                                admission.admit([ImageCandidate(
                                    ref=item_ref,
                                    data_uri=img_uri,
                                    origin=image_origin,
                                    block_index=int(item.get("block_index") or 0),
                                    virtual_record_id=item.get("virtual_record_id"),
                                )])
                                if deliverable and is_multimodal_llm
                                else None
                            )
                            if outcome is not None and outcome.admitted:
                                wire_uri = outcome.admitted[0].data_uri
                                if collected_images is not None:
                                    collected_images.append({
                                        "ref": item_ref,
                                        "block_index": item.get("block_index"),
                                        "image_url": {"url": wire_uri},
                                        "virtual_record_id": item.get("virtual_record_id"),
                                    })
                                    # Side-channel callers still need a text
                                    # anchor in `content` — without it, the
                                    # image (delivered separately via
                                    # `collected_images`) has no `[ref]`
                                    # citation the model can point back to.
                                    content.append({
                                        "type": "text",
                                        "text": f"    [{item_ref}] (image)\n",
                                    })
                                else:
                                    content.append({
                                        "type": "image_url",
                                        "image_url": {"url": wire_uri},
                                    })
                            elif not deliverable:
                                # No sink and no way to inline (a tool result
                                # joins text only). Emit the anchor without
                                # spending budget an undeliverable image would
                                # otherwise take from a later one.
                                content.append({
                                    "type": "text",
                                    "text": f"    [{item_ref}] (image)\n",
                                })
                            else:
                                degraded_reason = (
                                    outcome.degraded[0].reason
                                    if outcome is not None and outcome.degraded
                                    else None
                                )
                                content.append({
                                    "type": "text",
                                    "text": "    " + image_marker_text(
                                        f"[{item_ref}]", reason=degraded_reason,
                                    ).rstrip() + "\n",
                                })
                    continue
                content.append({
                    "type": "text",
                    "text": f"    {item.get('content')}\n",
                })
    return content


def _group_block_indices(block_groups: list[dict[str, Any]], group_index: int) -> list[int]:
    """Block indices of a group in reading order, including those of nested groups that expand as text
    (a list inside a panel or comment), not nested tables, which are their own units."""
    found: set[int] = set()
    seen: set[int] = set()
    pending = [group_index]
    while pending:
        gi = pending.pop()
        if gi in seen or not 0 <= gi < len(block_groups):
            continue
        seen.add(gi)
        children = block_groups[gi].get("children")
        if not isinstance(children, dict):
            continue
        for key, into in (("block_ranges", None), ("block_group_ranges", pending)):
            for r in children.get(key) or []:
                start, end = r.get("start"), r.get("end")
                if start is None or end is None:
                    continue
                if into is None:
                    found.update(range(start, end + 1))
                else:
                    into.extend(
                        i for i in range(start, end + 1)
                        if 0 <= i < len(block_groups) and block_groups[i].get("type") in valid_group_labels
                    )
    return sorted(found)


def build_group_blocks(block_groups: list[dict[str, Any]], blocks: list[dict[str, Any]], parent_index: int, virtual_record_id: str = None, record: dict[str, Any] = None, result: dict[str, Any] = None, is_multimodal_llm: bool = False, fragment_map: dict[int, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:  # noqa: FBT001, FBT002
    if parent_index < 0 or parent_index >= len(block_groups):
        return None
    parent_block = block_groups[parent_index]

    children = parent_block.get("children")
    if not children:
        return []

    result_blocks = []

    # Handle new range-based format
    if isinstance(children, dict) and 'block_ranges' in children:
        for block_index in _group_block_indices(block_groups, parent_index):
            if 0 <= block_index < len(blocks):
                if blocks[block_index].get("type") == BlockType.IMAGE.value:
                    continue
                result_blocks.append(blocks[block_index])
    # Handle old format (list of BlockContainerIndex)
    elif isinstance(children, list):
        for child in children:
            block_index = child.get("block_index")
            if block_index is not None and 0 <= block_index < len(blocks):
                if blocks[block_index].get("type") == BlockType.IMAGE.value:
                    continue
                result_blocks.append(blocks[block_index])

    child_results = []
    meta = result.get("metadata", {})
    for block in result_blocks:
        data = block.get("data")
        if data:
            data = _safe_stringify_content(data)
        if not data:
            # Container block (image-split): emit each fragment child in reading order.
            # All fragments share the container's block_index → single citation ID downstream.
            if fragment_map is not None:
                container_block_index = block.get("index")
                if container_block_index is not None and container_block_index in fragment_map:
                    for frag in sorted(fragment_map[container_block_index], key=lambda b: b.get("index", 0)):
                        frag_type = frag.get("type")
                        if frag_type == BlockType.TEXT.value:
                            frag_data = frag.get("data", "")
                            if frag_data:
                                child_results.append({
                                    "content": _safe_stringify_content(frag_data),
                                    "block_type": BlockType.TEXT.value,
                                    "virtual_record_id": virtual_record_id,
                                    "block_index": container_block_index,
                                    "metadata": get_enhanced_metadata(record, block, meta),
                                    "score": float(result.get("score", 0.0)),
                                    "citationType": "vectordb|document",
                                })
                        elif frag_type == BlockType.IMAGE.value:
                            uri = (frag.get("data") or {}).get("uri")
                            if is_multimodal_llm and uri:
                                child_results.append({
                                    "content": uri,
                                    "block_type": BlockType.IMAGE.value,
                                    "virtual_record_id": virtual_record_id,
                                    "block_index": container_block_index,
                                    "metadata": get_enhanced_metadata(record, block, meta),
                                    "score": float(result.get("score", 0.0)),
                                    "citationType": "vectordb|document",
                                })
                            else:
                                frag_text = image_block_text(frag)
                                if frag_text:
                                    child_results.append({
                                        "content": frag_text,
                                        "block_type": BlockType.TEXT.value,
                                        "virtual_record_id": virtual_record_id,
                                        "block_index": container_block_index,
                                        "metadata": get_enhanced_metadata(record, block, meta),
                                        "score": float(result.get("score", 0.0)),
                                        "citationType": "vectordb|document",
                                    })
            continue
        child = {
            "content": data,
            "block_type": block.get("type"),
            "virtual_record_id": virtual_record_id,
            "block_index": block.get("index"),
            "qualified_name": block_qualified_name(block),
            "metadata": get_enhanced_metadata(record, block, meta),
            "score": float(result.get("score",0.0)),
            "citationType": "vectordb|document",
        }
        # As for a top-level hit: /retrieve tells a lone heading by it.
        if sub_type := hit_sub_type(block):
            child["block_sub_type"] = sub_type
        child_results.append(child)
    return child_results


CITE_BLOCK_REFS_HINT = (
    "\n\nCite facts from the above using each block's `[refN]` id "
    "as a markdown link, e.g. [source](ref2). Do NOT use external URLs as citations."
)


class _TableFraming:
    """What `table_prompt` adds around a table's rows, measured from the
    template itself so the charge follows any change to its wording."""

    def __init__(self, block_group_index: object, summary: str) -> None:
        self._template = compiled_template(table_prompt)
        self._group_index = block_group_index
        self._summary = summary
        # "\n\n" is what the renderer appends after the table.
        self.header = len(self.render([])) + 2
        empty_row = {"block_index": "", "citation_ref": "", "content": ""}
        self._per_row = len(self.render([empty_row])) - (self.header - 2)

    def render(self, rows: list[dict[str, Any]]) -> str:
        return self._template.render(
            block_group_index=self._group_index,
            block_group_web_url="",
            table_summary=self._summary,
            table_rows=rows,
        )

    def row(self, block_index: object, ref: str, content: str) -> int:
        return self._per_row + len(str(block_index)) + len(ref) + len(content)


_TABLE_CONTINUED = "continued"
_TABLE_SUMMARY_OMITTED = "summary omitted to fit"


def _table_row_children(
    block: dict[str, Any],
    row_index: int,
    block_web_url: str,
    fragment_map: dict[int, list[dict[str, Any]]],
    *,
    is_multimodal_llm: bool,
) -> list[dict[str, Any]]:
    """What one table row renders as, before a citation ref is minted: its
    natural-language text, or -- for a row split around images -- each
    fragment in reading order under the row's index."""
    block_data = block.get("data", {})
    row_text = (
        block_data.get("row_natural_language_text", "")
        if isinstance(block_data, dict) else str(block_data)
    )
    if row_text:
        return [{
            "content": row_text,
            "block_type": BlockType.TABLE_ROW.value,
            "block_index": row_index,
            "block_web_url": block_web_url,
        }]
    container_idx = block.get("index")
    if container_idx is None or container_idx not in fragment_map:
        return []
    children: list[dict[str, Any]] = []
    for frag in sorted(fragment_map[container_idx], key=lambda b: b.get("index", 0)):
        frag_type = frag.get("type")
        if frag_type == BlockType.TEXT.value:
            frag_data = frag.get("data", "")
            if frag_data:
                children.append({"content": _safe_stringify_content(frag_data), "block_type": BlockType.TEXT.value})
        elif frag_type == BlockType.IMAGE.value:
            uri = (frag.get("data") or {}).get("uri")
            if is_multimodal_llm and uri:
                children.append({"content": uri, "block_type": BlockType.IMAGE.value})
            else:
                frag_text = image_block_text(frag)
                if frag_text:
                    children.append({"content": frag_text, "block_type": BlockType.TEXT.value})
    for child in children:
        child["block_index"] = row_index
        child["block_web_url"] = block_web_url
    return children


@dataclass(frozen=True)
class _PendingImage:
    """An image block rendered during a record walk, awaiting admission."""

    position: int
    block_index: int
    ref: str
    description: str
    image_uri: str
    candidate: "ImageCandidate"


def _max_image_text_chars(ref: str, description: str) -> int:
    """Longest text an image block can end up as, whatever admission decides."""
    marker = f"[{ref}]"
    forms = [
        image_marker_text(marker, description),
        f"{marker} {description}" if description else marker,
        *(image_marker_text(marker, description, reason=reason) for reason in DegradeReason),
    ]
    return max(len(form) for form in forms)


def _resolve_pending_images(
    content: list[dict[str, Any]],
    pending: list[_PendingImage],
    admission: "ImageAdmission",
    collected_images: list[dict[str, Any]] | None,
    virtual_record_id: str | None,
) -> list[dict[str, Any]]:
    """Admit the images whose blocks rendered and put each one's final form
    in place of its placeholder."""
    decisions = admit_record_images(admission, [p.candidate for p in pending])
    replacements: dict[int, list[dict[str, Any]]] = {}
    for image in pending:
        marker = f"[{image.ref}]"
        admitted = image.block_index in decisions and decisions[image.block_index] is None
        if not admitted:
            replacements[image.position] = [{
                "type": "text",
                "text": image_marker_text(
                    marker, image.description, reason=decisions.get(image.block_index),
                ),
            }]
            continue
        # What goes on the wire: admission downscales an image over the
        # model's per-image limits, so the bytes are looked up, not re-read.
        wire_uri = admission.rendered_uri(image.image_uri)
        if collected_images is not None:
            collected_images.append({
                "ref": image.ref,
                "block_index": image.block_index,
                "image_url": {"url": wire_uri},
                "virtual_record_id": virtual_record_id,
            })
            replacements[image.position] = [
                {"type": "text", "text": image_marker_text(marker, image.description)},
            ]
        else:
            label = f"{marker} {image.description}" if image.description else marker
            replacements[image.position] = [
                {"type": "text", "text": label},
                {"type": "image_url", "image_url": {"url": wire_uri}},
            ]
    resolved: list[dict[str, Any]] = []
    for position, item in enumerate(content):
        resolved.extend(replacements.get(position, [item]))
    return resolved


def _image_item_bound(ref: str) -> int:
    """Longest line `_render_blocks_with_images` prints for one image item."""
    marker = f"[{ref}]"
    forms = [f"    {marker} (image)\n"]
    forms += [
        "    " + image_marker_text(marker, reason=reason).rstrip() + "\n"
        for reason in (None, *DegradeReason)
    ]
    return max(len(form) for form in forms)


def _images_render_bound(blocks_list: list[dict[str, Any]]) -> int:
    """An upper bound on the text `_render_blocks_with_images` prints for these
    entries, whatever admission decides for their images. Mirrors its layout:
    one `[idx|ref]` line per block index, then each fragment indented."""
    total = 0
    for _block_idx, group_iter in groupby(blocks_list, key=lambda b: b.get("block_index")):
        group = list(group_iter)
        first = group[0]
        label = f"[{first.get('block_index')}|{first.get('citation_ref', '')}]"
        if len(group) == 1 and first.get("block_type") != BlockType.IMAGE.value:
            total += len(f"{label} {first.get('content')}\n")
            continue
        total += len(f"{label}\n")
        for item in group:
            if item.get("block_type") == BlockType.IMAGE.value:
                total += _image_item_bound(item.get("citation_ref", ""))
            else:
                total += len(f"    {item.get('content')}\n")
    return total


def _without_pixels(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries with each image replaced by a text placeholder: the form a unit
    takes when it must be clipped to fit, where its pixels cannot go."""
    return [
        {**entry, "block_type": BlockType.TEXT.value, "content": "(image, not shown)"}
        if entry.get("block_type") == BlockType.IMAGE.value else entry
        for entry in entries
    ]


def _group_text(
    template: "Template", group_index: object, label: object, entries: list[dict[str, Any]], file_path: str,
    caption: str = "",
) -> str:
    """A group's children in `block_group_prompt`'s form."""
    return template.render(
        block_group_index=group_index,
        block_group_web_url="",
        label=label,
        caption=caption,
        blocks=entries,
        file_path=file_path,
    )


def _group_header(label: object, group_index: object, caption: str) -> str:
    """The header line of a group rendered block by block (one with images)."""
    return f"[{label} #{group_index}{f': {one_line(caption)}' if caption else ''}]\n"


def _caption_of(block_group: Mapping[str, Any]) -> str:
    return group_caption(block_group.get("sub_type"), block_group.get("name"), block_group.get("description"))


def _mint_refs(
    entries: list[dict[str, Any]], ref_mapper: "CitationRefMapper", frontend_url: str, record_id: str,
) -> None:
    """Give rendered group entries their block URL and citation ref, and only
    those: a ref minted for a child that is not shown cites nothing."""
    for entry in entries:
        if isinstance(entry.get("block_index"), int):
            entry["block_web_url"] = build_block_web_url(frontend_url, record_id, entry["block_index"])
            entry["citation_ref"] = ref_mapper.get_or_create_ref(entry["block_web_url"])


_METADATA_TRUNCATED = "\n[…metadata truncated to fit]"
_FK_TRUNCATED = "\n[…foreign keys truncated to fit]\n"
# A frame that leaves less than this for the body is cut, to leave
# `_MIN_BODY_CHARS` (or half the room), so a read whose metadata fills the
# room still shows (a clipped prefix of) a block and advances. The first
# `_MIN_METADATA_CHARS` of the metadata, the record's id and name, are kept.
_MIN_PROGRESS_CHARS = 64
_MIN_BODY_CHARS = 1_000
_MIN_METADATA_CHARS = 200


def _fit_text(text: str, room: int, marker: str) -> str:
    """`text` cut to `room` characters with `marker` saying so, or "" when not
    even the marker fits."""
    if len(text) <= room:
        return text
    if room < len(marker):
        return ""
    return text[:room - len(marker)] + marker


def _record_header(context_metadata: str) -> str:
    return f"<record>\n{context_metadata}\n\nRecord blocks (sorted):\n\n"


def _carries_content(block: dict[str, Any], fragment_map: dict[int, list[dict[str, Any]]]) -> bool:
    """Whether a top-level block has something to show, so a read that did
    not show it cannot count as reading the record in full."""
    block_type = block.get("type")
    data = block.get("data")
    if block.get("index") in fragment_map:
        return True
    if block_type == BlockType.IMAGE.value:
        return bool(image_block_text(block)) or (isinstance(data, dict) and bool(data.get("uri")))
    if block_type == BlockType.TABLE_ROW.value:
        return bool(data.get("row_natural_language_text")) if isinstance(data, dict) else bool(data)
    if block_type in (BlockType.TEXT.value, BlockType.CODE.value):
        return bool(_safe_stringify_content(data).strip()) if data else False
    return False


def _fk_lines_text(record: dict[str, Any]) -> str:
    """The foreign-key tables a SQL table record points to, or ""."""
    linked_tables_shown(record)
    fk_parent = record.get("fk_parent_record_ids")
    fk_child = record.get("fk_child_record_ids")
    if not (fk_parent or fk_child):
        return ""
    fk_lines = ["\nForeign Key Related Tables:"]
    fk_lines.extend(
        f"  - Parent Table: {fk.get('parentTable', '')} (Record ID: {fk.get('record_id', '')}, "
        f"FK: {fk.get('sourceColumn', '')} -> {fk.get('targetColumn', '')})"
        for fk in fk_parent or []
    )
    fk_lines.extend(
        f"  - Child Table: {fk.get('childTable', '')} (Record ID: {fk.get('record_id', '')}, "
        f"FK: {fk.get('sourceColumn', '')} -> {fk.get('targetColumn', '')})"
        for fk in fk_child or []
    )
    return "\n".join(fk_lines) + "\n"


def _slide_line(slide: object, last: object) -> str:
    """The line that says where a deck's next slide starts: its blocks carry the slide as metadata only, so without
    it the model cannot tell one slide's text, table or notes from the next one's."""
    return f"Slide {slide}:\n" if slide and slide != last else ""


def _slide_of(block: dict[str, Any]) -> int | None:
    meta = block.get("citation_metadata")
    return meta.get("slide_number") if isinstance(meta, dict) else None


def record_to_message_content(
    record: dict[str, Any],
    ref_mapper: CitationRefMapper | None = None,
    is_multimodal_llm: bool = False,  # noqa: FBT001, FBT002
    *,
    start_block: int = 0,
    max_blocks: int | None = None,
    collected_images: list[dict[str, Any]] | None = None,
    image_budget: "ImageBudget | None" = None,
    image_admission: "ImageAdmission | None" = None,
    image_origin: "ImageOrigin" = ImageOrigin.FETCHED_RECORD,
    budget: "RenderBudget | None" = None,
    include_blocks: set[int] | None = None,
    hints: ReadHints = FETCH_RECORD_HINTS,
) -> tuple[list[dict[str, Any]], CitationRefMapper]:
    """
    Convert a record JSON object to message content format matching get_message_content.

    Args:
        record: The record JSON object containing block_containers and other metadata
        ref_mapper: Optional shared CitationRefMapper for tiny-ref generation
        is_multimodal_llm: Whether the LLM supports image/vision input
        start_block: Skip blocks with index < start_block (for windowed reads).
        max_blocks: Maximum number of renderable blocks to include. When the
            record has more renderable blocks than this window a continuation
            hint is appended: "Showing blocks N-M of T. Call
            dynamic_fetch_full_record with start_block=M+1 for the rest."
            None means no cap (today's default behaviour).
        collected_images: When provided, IMAGE blocks are routed into this
            list (`{"ref", "block_index", "image_url", "virtual_record_id"}`
            dicts) instead of being embedded inline as `image_url` content
            entries — used by tool callers (e.g. `_FetchFullRecordTool`)
            that must deliver images via `ToolMessage`'s multipart content
            rather than buried in the returned content list. `None` (the
            default) preserves the original inline-embedding behavior for
            direct UserMessage callers (attachment resolution).
        image_budget: Conversation-wide `ImageBudget` to enforce the
            50-image cap across all sources. Defaults to a fresh
            (unbounded-in-practice) per-call budget when not shared by the
            caller.
        budget: The fetch's `RenderBudget`. The record header, gap markers,
            the trailing hint and the closing tag are charged to it with the
            blocks, so what it reports is what the model receives.
        include_blocks: A relevance selection; blocks outside it are skipped
            and the gaps announced. A table entered through a selected row
            reads its rows in order from that row.
        hints: How the gap markers and the trailing hint say to read more.
            The fetch tool's phrasing unless the caller reads some other way
            (the record-content API).

    Returns:
        Tuple of (content list, ref_mapper)
    """
    if ref_mapper is None:
        ref_mapper = CitationRefMapper()
    if image_budget is None:
        image_budget = ImageBudget(MAX_IMAGES_IN_CONVERSATION)
    admission = admission_for(image_admission, image_budget)
    # A caller that passes no budget is bounded only by `max_blocks`, exactly
    # as before: `_UNBOUNDED_RENDER_CHARS` is larger than any record.
    render_budget = budget if budget is not None else RenderBudget(
        max_chars=_UNBOUNDED_RENDER_CHARS, max_blocks=max_blocks,
    )
    record_key = str(record.get("id") or record.get("virtual_record_id") or "")
    render_budget.begin_record(record_key)
    _all_block_indices = _renderable_block_indices(record)
    gap_markers = (
        describe_gaps(include_blocks, _all_block_indices, hints) if include_blocks is not None else {}
    )
    gaps_emitted = False

    try:
        content = []
        context_metadata = record_header_metadata(record, hints)
        fk_text = _fk_lines_text(record)
        trailer_reserve = record_trailer_reserve(
            record, selection=include_blocks is not None, hints=hints,
        )
        # A frame that leaves no room to show a block is cut, not overrun:
        # what is printed has to be what was charged. The cut leaves room for
        # one (clipped) block so the read advances, keeps the start of the
        # metadata (the record's id and name), and FK lines yield after it.
        available = render_budget.chars_remaining
        fixed = len(_record_header("")) + trailer_reserve
        if fixed + len(context_metadata) + len(fk_text) + _MIN_PROGRESS_CHARS > available:
            body_room = min(_MIN_BODY_CHARS, available // 2)
            kept_metadata = min(len(context_metadata), _MIN_METADATA_CHARS, max(0, available - fixed))
            fk_text = _fit_text(fk_text, available - fixed - body_room - kept_metadata, _FK_TRUNCATED)
            context_metadata = _fit_text(
                context_metadata,
                min(available - fixed, max(kept_metadata, available - fixed - body_room - len(fk_text))),
                _METADATA_TRUNCATED,
            )
        record_header = _record_header(context_metadata)
        render_budget.charge_framing(record_header)
        content.append({"type": "text", "text": record_header})
        # Held back before the walk so the hint and closing tag cannot push
        # the result past what the budget reported.
        render_budget.charge_framing_chars(trailer_reserve + len(fk_text))
        # Process blocks
        block_containers = record.get("block_containers", {})
        blocks = block_containers.get("blocks", [])
        block_groups = block_containers.get("block_groups", [])
        fragment_map = _build_fragment_map(blocks)

        # Per table or group, the last block index its render covered. A unit
        # renders its children only up to the next block it does not own (a
        # figure parented to it, a nested list), which the walk prints in
        # place before re-entering the unit after it.
        covered_until: dict[str, float] = {}

        def _next_foreign(after: int, owned: set[int]) -> int | None:
            if not owned:
                return None
            last = max(owned)
            for index in _all_block_indices[bisect.bisect_right(_all_block_indices, after):]:
                if index >= last:
                    return None
                if index not in owned:
                    return index
            return None

        blocks_by_index = {b.get("index", 0): b for b in blocks if isinstance(b, dict)}
        rec_frontend_url = record.get("frontend_url", "")
        rec_record_id = record.get("id", "")
        record_file_path = record.get("file_path", "") or ""

        record_vrid = record.get("virtual_record_id")
        # Admitted after the walk, and only for image blocks that rendered:
        # deciding up front spent image slots on blocks a budget stop never reached.
        pending_images: list[_PendingImage] = []

        _renderable_rendered = 0
        _truncated_at: int | None = None  # first block_index not rendered due to cap

        # Index order, not list order: the walk compares `block.index` against
        # the window, and nothing guarantees the stored list is sorted.
        # `blocks` itself stays untouched — group expansion indexes into it.
        # What introduces a block (the gap before it, the slide it starts):
        # its place, its size, whether it is a gap, and the slide it names.
        pending_marker: tuple[int, int, bool, int | None] | None = None
        shown_slide: int | None = None

        def _settle_marker() -> None:
            nonlocal pending_marker, gaps_emitted, shown_slide
            if pending_marker is None:
                return
            position, chars, is_gap, slide = pending_marker
            if len(content) - 1 == position:
                content.pop()
                render_budget.refund_framing_chars(chars)
            else:
                gaps_emitted = gaps_emitted or is_gap
                shown_slide = slide or shown_slide
            pending_marker = None

        for block in sorted(blocks, key=lambda b: b.get("index", 0)):
            _settle_marker()
            block_index = block.get("index", 0)
            block_type = block.get("type")

            # Skip fragment blocks — they are rendered via their container's group expansion.
            if block.get("parent_block_index") is not None:
                continue

            # Windowing: skip blocks before start_block.
            if block_index < start_block:
                continue

            # Relevance selection (over-budget records): everything outside the
            # chosen set is skipped, and the gaps are announced so the model
            # knows it is not reading a contiguous document.
            if include_blocks is not None and block_index not in include_blocks:
                continue
            # A row or child of a table or group already rendered (or one
            # that ran out of room) was covered by it; announcing a gap before
            # it would describe blocks the model did read.
            # Images are the exception: a group's render leaves them out, and
            # the image branch below is what prints a figure parented to it.
            if block.get("parent_index") is not None and block_type != BlockType.IMAGE.value and (
                block_index <= covered_until.get(
                    f"{record.get('virtual_record_id', '')}-{block.get('parent_index')}", -1,
                )
            ):
                continue

            # Stop on either ceiling: the block count or the character
            # allowance, which is what actually bounds size.
            if render_budget.blocks_exhausted or render_budget.exhausted:
                if _truncated_at is None:
                    _truncated_at = block_index
                render_budget.stop_at(
                    block_index, "blocks" if render_budget.blocks_exhausted else "chars",
                )
                break

            # Printed tentatively: taken back below if the block it
            # introduces prints nothing, so no gap ever dangles.
            if block_index in gap_markers and not render_budget.can_afford(gap_markers[block_index]):
                if _truncated_at is None:
                    _truncated_at = block_index
                render_budget.stop_at(block_index)
                break
            marker = gap_markers.get(block_index, "")
            slide = _slide_of(block)
            slide_line = _slide_line(slide, shown_slide)
            block_needs = _MIN_PROGRESS_CHARS
            if block_type != BlockType.TABLE_ROW.value:  # a table prints its header too, or is clipped with a marker
                block_needs = min(block_needs, estimate_block_chars(block) + BLOCK_RENDER_OVERHEAD)
            if slide_line and render_budget.can_afford_chars(len(marker) + len(slide_line) + block_needs):
                marker += slide_line
            elif slide_line and _renderable_rendered:
                # Without its line the block would read as part of the slide
                # before it; the next read starts here and names it.
                if _truncated_at is None:
                    _truncated_at = block_index
                render_budget.stop_at(block_index)
                break
            else:
                slide = None
            if marker:
                render_budget.charge_framing(marker)
                content.append({"type": "text", "text": marker})
                pending_marker = (len(content) - 1, len(marker), block_index in gap_markers, slide)

            block_web_url = build_block_web_url(rec_frontend_url, rec_record_id, block_index)
            # Minted only once the block is printed: a ref for a block that is
            # not shown cites nothing.
            ref = ref_mapper.peek_ref(block_web_url)
            data = block.get("data", "")

            if block_type == BlockType.IMAGE.value:
                # Text first, unconditionally: it is the only representation of
                # the image a text-only model, or one that lost its slot, will
                # ever get (see `image_block_text` / `image_marker_text`).
                description = image_block_text(block)
                image_uri = data.get("uri", "") if isinstance(data, dict) else ""
                has_image = bool(image_uri) and is_base64_image(image_uri)
                candidate = (
                    image_candidate_from_block(
                        block, ref=ref, origin=image_origin, virtual_record_id=record_vrid,
                    )
                    if has_image and is_multimodal_llm else None
                )
                if candidate is not None and not render_budget.can_afford_chars(
                    _max_image_text_chars(ref, description),
                ) and _renderable_rendered == 0:
                    # The first unit of a read must make progress: its text is
                    # clipped like a text block's, and its pixels are not sent.
                    candidate = None
                if candidate is not None:
                    # Which marker it gets is known only after admission, so the
                    # longest one is charged now and the plan cannot overrun.
                    reserve = _max_image_text_chars(ref, description)
                    if not render_budget.can_afford_chars(reserve):
                        if _truncated_at is None:
                            _truncated_at = block_index
                        render_budget.stop_at(block_index)
                        break
                    render_budget.charge_chars(reserve)
                    ref_mapper.get_or_create_ref(block_web_url)
                    pending_images.append(_PendingImage(
                        position=len(content), block_index=block_index, ref=ref,
                        description=description, image_uri=image_uri, candidate=candidate,
                    ))
                    content.append({"type": "text", "text": ""})
                    _renderable_rendered += 1
                    render_budget.count_block()
                    render_budget.note_shown((block_index,))
                elif has_image or description:
                    reason = DegradeReason.TEXT_ONLY_MODEL if has_image else None
                    marker = render_budget.take(
                        image_marker_text(f"[{ref}]", description, reason=reason)
                    )
                    if marker is None:
                        if _truncated_at is None:
                            _truncated_at = block_index
                        render_budget.stop_at(block_index)
                        break
                    ref_mapper.get_or_create_ref(block_web_url)
                    content.append({"type": "text", "text": marker})
                    _renderable_rendered += 1
                    render_budget.count_block()
                    render_budget.note_shown((block_index,))
                continue
            elif block_type == BlockType.TEXT.value and block.get("parent_index") is None:
                emitted = render_budget.take(f"[{ref}] {data}\n\n")
                if emitted is None:
                    if _truncated_at is None:
                        _truncated_at = block_index
                    render_budget.stop_at(block_index)
                    break
                ref_mapper.get_or_create_ref(block_web_url)
                content.append({"type": "text", "text": emitted})
                _renderable_rendered += 1
                render_budget.count_block()
                render_budget.note_shown((block_index,))
            elif block_type == BlockType.CODE.value and block.get("parent_index") is None:
                # Top-level code -- module functions, imports, module-level
                # statements. These belong to no group, so without this branch
                # they fall to `else: continue` and a file with no classes
                # reaches the model empty.
                locator = format_code_locator(record_file_path, block_qualified_name(block))
                header = f"[{ref}] {locator}\n" if locator else f"[{ref}] "
                emitted = render_budget.take(f"{header}{_safe_stringify_content(data)}\n\n")
                if emitted is None:
                    if _truncated_at is None:
                        _truncated_at = block_index
                    render_budget.stop_at(block_index)
                    break
                ref_mapper.get_or_create_ref(block_web_url)
                content.append({"type": "text", "text": emitted})
                _renderable_rendered += 1
                render_budget.count_block()
                render_budget.note_shown((block_index,))
            elif block_type == BlockType.TABLE_ROW.value:
                block_group_index = block.get("parent_index")
                block_group_id = f"{record.get('virtual_record_id', '')}-{block_group_index}"
                reentered = block_group_id in covered_until
                covered_until[block_group_id] = math.inf
                # A row whose table is missing is skipped like a row with no table at all.
                if block_group_index is not None and 0 <= block_group_index < len(block_groups):
                    corresponding_block_group = block_groups[block_group_index]

                    block_type = corresponding_block_group.get("type")
                    data = corresponding_block_group.get("data", {})

                    if block_type == GroupType.TABLE.value:
                        children = corresponding_block_group.get("children")
                        rows_to_be_included_list = []
                        if children:
                            if isinstance(children, dict) and 'block_ranges' in children:
                                for range_obj in children.get('block_ranges', []):
                                    start = range_obj.get('start')
                                    end = range_obj.get('end')
                                    if start is not None and end is not None:
                                        rows_to_be_included_list.extend(range(start, end + 1))
                            elif isinstance(children, list):
                                rows_to_be_included_list = [child.get("block_index") for child in children if child.get("block_index") is not None]
                        rows_to_be_included_list = sorted(set(rows_to_be_included_list))
                        barrier = _next_foreign(block_index, set(rows_to_be_included_list))
                        if barrier is not None:
                            covered_until[block_group_id] = barrier - 1

                        child_results = []
                        rows_rendered: list[int] = []
                        has_row_images = False
                        rows_total = len(rows_to_be_included_list)
                        rows_shown = 0
                        rows_exhausted = False
                        # Resuming inside a table: skip the rows already read.
                        # A selection enters a table at its first selected row
                        # and reads on from there, after the gap it announced.
                        first_row = start_block if include_blocks is None else max(start_block, block_index)
                        # A continuation into the middle of a table already
                        # showed its summary (a SQL table's DDL) with the first
                        # rows; repeating it can leave no room for the cells.
                        continuing = reentered or (
                            include_blocks is None and bool(rows_to_be_included_list)
                            and min(rows_to_be_included_list) < start_block
                        )
                        # A selection reads only its own rows of the table; the rows
                        # between are announced inside the table, where the walk
                        # will not reach them again.
                        rows_to_be_included_list = [
                            r for r in rows_to_be_included_list
                            if r >= first_row and (include_blocks is None or r in include_blocks)
                            and (barrier is None or r < barrier)
                        ]
                        # The header (a SQL table's DDL included) and each row's
                        # `[index|ref]` prefix are part of what the model reads,
                        # so they are charged with the rows, along with room for
                        # the "rest did not fit" line should the rows run out.
                        summary = _TABLE_CONTINUED if continuing else table_group_summary_text(corresponding_block_group)
                        framing = _TableFraming(block_group_index, summary)
                        image_table_header = f"[Table #{block_group_index}: {summary}]\n"
                        truncation_reserve = framing.row(
                            block_index, "",
                            f"[… showing {rows_total} of {rows_total} rows; the rest did not fit …]",
                        )
                        table_charged = 0
                        unfit_row: tuple[int, list[dict[str, Any]], str] | None = None
                        last_row = rows_to_be_included_list[-1] if rows_to_be_included_list else None
                        for row_index in rows_to_be_included_list:
                            row_block = blocks_by_index.get(row_index)
                            if row_block is None:
                                continue
                            child_block_web_url = build_block_web_url(rec_frontend_url, rec_record_id, row_index)
                            row_children = _table_row_children(
                                row_block, row_index, child_block_web_url, fragment_map,
                                is_multimodal_llm=is_multimodal_llm,
                            )
                            if not row_children:
                                continue
                            peeked_ref = ref_mapper.peek_ref(child_block_web_url)
                            cost = sum(
                                framing.row(row_index, peeked_ref, child["content"])
                                if child["block_type"] != BlockType.IMAGE.value
                                else framing.row(row_index, peeked_ref, "")
                                for child in row_children
                            )
                            if is_multimodal_llm:
                                # A table with an image row prints every row in
                                # the image form, so a row costs the larger of
                                # the two.
                                cost = max(cost, _images_render_bound(
                                    [{**child, "citation_ref": peeked_ref} for child in row_children],
                                ))
                            if table_charged == 0:
                                cost += max(framing.header, len(image_table_header))
                            gap_row = None
                            if rows_rendered and row_index in gap_markers:
                                gap_row = {
                                    "content": gap_markers[row_index].strip(),
                                    "block_type": BlockType.TABLE_ROW.value,
                                    "block_index": "…",
                                    "block_web_url": "",
                                    "citation_ref": "",
                                }
                                cost += framing.row("…", "", gap_row["content"])
                            reserve = 0 if row_index == last_row else truncation_reserve
                            if not render_budget.can_afford_chars(cost + reserve):
                                rows_exhausted = True
                                unfit_row = (row_index, row_children, child_block_web_url)
                                break
                            render_budget.charge_chars(cost)
                            table_charged += cost
                            if gap_row is not None:
                                child_results.append(gap_row)
                                gaps_emitted = True
                            child_citation_ref = ref_mapper.get_or_create_ref(child_block_web_url)
                            for child in row_children:
                                child["citation_ref"] = child_citation_ref
                                has_row_images = has_row_images or child["block_type"] == BlockType.IMAGE.value
                            child_results.extend(row_children)
                            rows_rendered.append(row_index)
                            rows_shown += 1

                        if rows_exhausted:
                            render_budget.note_table_truncation(
                                block_group_index or 0, rows_shown, rows_total,
                            )
                            if _truncated_at is None:
                                _truncated_at = block_index
                            if rows_shown == 0 and _renderable_rendered > 0:
                                # Not even the first row fits after earlier blocks:
                                # the table waits for the continuation instead of
                                # arriving as a header with no rows.
                                render_budget.stop_at(unfit_row[0])
                                break
                            if rows_shown == 0 and unfit_row is not None:
                                # The first unit of this read: waiting would send
                                # every retry back to this row, so it is clipped
                                # like a text block and reading resumes after it.
                                row_index, row_children, row_url = unfit_row
                                row_ref = ref_mapper.get_or_create_ref(row_url)
                                row_text = [
                                    {**child, "citation_ref": row_ref, "content": (
                                        "(image)" if child["block_type"] == BlockType.IMAGE.value
                                        else child["content"]
                                    )}
                                    for child in row_children
                                ]
                                # Without the summary, so the clip keeps the cells.
                                clip_framing = _TableFraming(block_group_index, _TABLE_SUMMARY_OMITTED)
                                clipped = render_budget.take(f"{clip_framing.render(row_text)}\n\n")
                                if not clipped:
                                    render_budget.stop_at(row_index)
                                    break
                                render_budget.stop_at(row_index + 1)
                                content.append({"type": "text", "text": clipped})
                                _renderable_rendered += 1
                                render_budget.count_block()
                                # A no-op when the row was actually clipped.
                                render_budget.note_shown((row_index,))
                                break
                            if unfit_row is not None:
                                render_budget.stop_at(unfit_row[0])
                            child_results.append({
                                "content": (
                                    f"[… showing {rows_shown} of {rows_total} rows; "
                                    f"the rest did not fit …]"
                                ),
                                "block_type": BlockType.TABLE_ROW.value,
                                "block_index": block_index,
                                "block_web_url": "",
                                "citation_ref": "",
                            })

                        if child_results:
                            if not has_row_images:
                                table_text = f"{framing.render(child_results)}\n\n"
                                if len(table_text) > table_charged:
                                    render_budget.charge_framing_chars(len(table_text) - table_charged)
                                content.append({"type": "text", "text": table_text})
                            else:
                                printed = [{"type": "text", "text": image_table_header}]
                                printed.extend(_render_blocks_with_images(
                                    child_results, is_multimodal_llm, image_budget, collected_images,
                                    image_admission=admission, image_origin=image_origin,
                                ))
                                printed_chars = sum(len(item.get("text", "")) for item in printed)
                                if printed_chars > table_charged:
                                    render_budget.charge_framing_chars(printed_chars - table_charged)
                                content.extend(printed)
                            _renderable_rendered += 1
                            render_budget.count_block()
                            render_budget.note_shown(rows_rendered)
                        if rows_exhausted:
                            # Nothing after a table that ran out of room may
                            # render: the continuation resumes at its next row.
                            break
            elif(block.get("parent_index") is not None):
                parent_index = block.get("parent_index")
                block_group_id = f"{record.get('virtual_record_id', '')}-{parent_index}"
                template = compiled_template(block_group_prompt)
                if parent_index >= len(block_groups):
                    continue
                block_group = block_groups[parent_index]
                block_group_type = block_group.get("type")
                if block_group_type not in valid_group_labels:
                    continue

                virtual_record_id = record.get("virtual_record_id", "")
                group_blocks = build_group_blocks(block_groups, blocks, parent_index, virtual_record_id, record, {}, is_multimodal_llm=is_multimodal_llm, fragment_map=fragment_map)

                if not group_blocks:
                    continue
                barrier = _next_foreign(block_index, {
                    gb["block_index"] for gb in group_blocks if isinstance(gb.get("block_index"), int)
                })
                covered_until[block_group_id] = barrier - 1 if barrier is not None else math.inf
                has_images = any(gb.get("block_type") == BlockType.IMAGE.value for gb in group_blocks)
                label = block_group.get("type")
                caption = _caption_of(block_group)
                # A group renders child by child, like a table: a continuation
                # resumes at its child, and a selection reads its own children
                # with the ones between announced inside the group.
                first_child = max(start_block, block_index)
                units = [
                    list(entries)
                    for index, entries in groupby(group_blocks, key=lambda gb: gb.get("block_index"))
                    if isinstance(index, int) and index >= first_child
                    and (include_blocks is None or index in include_blocks)
                    and (barrier is None or index < barrier)
                ]
                units.sort(key=lambda unit: unit[0]["block_index"])
                if not units:
                    continue
                widest_ref = f"ref{len(ref_mapper.ref_to_url) + len(group_blocks)}"
                empty_text = _group_text(template, parent_index, label, [], record_file_path, caption)
                image_header = _group_header(label, parent_index, caption)
                spent = len(image_header) if has_images else len(empty_text) + 2
                kept: list[dict[str, Any]] = []
                kept_indices: list[int] = []
                unfit_unit: list[dict[str, Any]] | None = None
                for unit in units:
                    unit_index = unit[0]["block_index"]
                    gap_entry = None
                    if kept_indices and unit_index in gap_markers:
                        gap_entry = {"block_index": "…", "citation_ref": "", "block_type": BlockType.TEXT.value,
                                     "content": gap_markers[unit_index].strip()}
                    priced = [{**entry, "citation_ref": widest_ref} for entry in unit]
                    if gap_entry is not None:
                        priced = [gap_entry, *priced]
                    cost = (
                        _images_render_bound(priced) if has_images
                        else len(_group_text(template, parent_index, label, priced, record_file_path, caption))
                        - len(empty_text)
                    )
                    if not render_budget.can_afford_chars(spent + cost):
                        unfit_unit = unit
                        break
                    spent += cost
                    if gap_entry is not None:
                        kept.append(gap_entry)
                        gaps_emitted = True
                    kept.extend(unit)
                    kept_indices.append(unit_index)

                if not kept_indices:
                    if unfit_unit is None or _renderable_rendered > 0:
                        if _truncated_at is None:
                            _truncated_at = block_index
                        render_budget.stop_at(unfit_unit[0]["block_index"] if unfit_unit else block_index)
                        break
                    # The first unit of a read must make progress: its text is
                    # clipped like a text block's, its pixels are not sent, and
                    # reading resumes at the child after it.
                    _mint_refs(unfit_unit, ref_mapper, rec_frontend_url, rec_record_id)
                    clipped_text = _group_text(
                        template, parent_index, label, _without_pixels(unfit_unit), record_file_path, caption,
                    )
                    emitted = render_budget.take(f"{clipped_text}\n\n")
                    if not emitted:
                        if _truncated_at is None:
                            _truncated_at = unfit_unit[0]["block_index"]
                        render_budget.stop_at(unfit_unit[0]["block_index"])
                        break
                    content.append({"type": "text", "text": emitted})
                    _renderable_rendered += 1
                    render_budget.count_block()
                    # A no-op when the child was actually clipped.
                    render_budget.note_shown((unfit_unit[0]["block_index"],))
                    render_budget.stop_at(unfit_unit[0]["block_index"] + 1)
                    break

                _mint_refs(kept, ref_mapper, rec_frontend_url, rec_record_id)
                if has_images:
                    printed = [{"type": "text", "text": image_header}]
                    printed.extend(_render_blocks_with_images(
                        kept, is_multimodal_llm, image_budget, collected_images,
                        image_admission=admission, image_origin=image_origin,
                    ))
                else:
                    group_text = _group_text(template, parent_index, label, kept, record_file_path, caption)
                    printed = [{"type": "text", "text": f"{group_text}\n\n"}]
                render_budget.charge_chars(sum(len(item.get("text", "")) for item in printed))
                content.extend(printed)
                _renderable_rendered += 1
                # A group is one renderable unit, the same as a table or a
                # top-level block. Without this it cost nothing against
                # `max_blocks`, and left `blocks_rendered` at zero -- which is
                # what `execute_fetch_record` reads to decide a resumed fetch
                # found nothing, so it appended "no blocks at offset N" under
                # the group it had just rendered.
                render_budget.count_block()
                render_budget.note_shown(kept_indices)
                if unfit_unit is not None:
                    # Nothing after a group that ran out of room may render:
                    # the continuation resumes at its next child.
                    if _truncated_at is None:
                        _truncated_at = block_index
                    render_budget.stop_at(unfit_unit[0]["block_index"])
                    break
            else:
                continue

        _settle_marker()
        if pending_images:
            content = _resolve_pending_images(
                content, pending_images, admission, collected_images, record_vrid,
            )

        record_label = record.get("id") or record.get("virtual_record_id") or ""
        if include_blocks is None:
            walked = render_budget.outcome(record_key)
            if walked.stopped_at_block is None and any(
                index >= start_block and index not in walked.shown_blocks
                and _carries_content(blocks_by_index.get(index, {}), fragment_map)
                for index in _all_block_indices
            ):
                # A block of a shape the renderer cannot show (a row of a group
                # that is not a table, a child of an unknown group type) is
                # missing from this read, so it must not count as complete.
                render_budget.note_unshown()
        outcome = render_budget.outcome(record_key)
        # The budget knows the first block not shown -- inside a table, the
        # first row that did not fit -- which is where reading resumes.
        next_start = outcome.stopped_at_block if outcome.stopped_at_block is not None else _truncated_at
        unshown = [
            i for i in _all_block_indices if i >= start_block and i not in outcome.shown_blocks
        ] if include_blocks is not None else []

        if unshown and gaps_emitted:
            # A selection that ran out of room before its last block says
            # where it stopped, so the rest can still be read.
            resume = (
                outcome.stopped_at_block
                if outcome.stop_reason in ("chars", "blocks") and outcome.stopped_at_block in include_blocks
                else None
            )
            render_budget.note_selection(unshown[0])
            content.append({
                "type": "text",
                "text": selection_hint(
                    record_label, len(outcome.shown_blocks), len(_all_block_indices), resume, hints,
                ),
            })
        else:
            if unshown and next_start is None:
                # A selection that came out contiguous is an in-order read
                # cut short, and is continued like one.
                render_budget.stop_at(unshown[0], "chars")
                next_start = unshown[0]
            if next_start is not None and _renderable_rendered == 0:
                content.append({"type": "text", "text": no_fit_hint(record_label, next_start, hints)})
            elif next_start is not None:
                total_blocks = len([b for b in blocks if b.get("parent_block_index") is None])
                content.append({
                    "type": "text",
                    "text": continuation_hint(
                        record_label, start_block, next_start - 1, total_blocks, next_start, hints,
                    ),
                })

        if fk_text:
            content.append({"type": "text", "text": fk_text})

        # Closes the tag opened at the top. Without it a result carrying
        # several records is a run of unbalanced `<record>` openings and the
        # model has to guess where one ends — the search-path renderer has
        # always closed its own.
        content.append({"type": "text", "text": RECORD_CLOSE})

        return content, ref_mapper
    except Exception as e:
        raise Exception(f"Error in record_to_message_content: {e}") from e


def record_to_text(record: dict[str, Any]) -> str:
    """Convert a record JSON object into a single plain-text string.

    Text-only counterpart of record_to_message_content: same <record> header,
    block/table/group traversal, and foreign-key footer, but with the per-block
    Citation ID and Block Index scaffolding removed (this string is returned as-is
    by the get_record_content endpoint, so citation refs have no consumer) and
    images omitted. Uses agent_block_group_prompt — the ref-free group template
    already used by Record.to_llm_full_context — for tables and groups.
    """
    try:
        content: list[str] = []
        # This string is what the record-content API returns.
        context_metadata = record_header_metadata(record, API_READ_HINTS)
        content.append(f"""<record>\n{context_metadata}\n\nRecord blocks (sorted):\n\n""")

        block_containers = record.get("block_containers", {})
        blocks = block_containers.get("blocks", [])
        block_groups = block_containers.get("block_groups", [])
        fragment_map = _build_fragment_map(blocks)

        seen_block_groups = set()
        shown_slide = slide = None

        def show(text: str) -> None:
            nonlocal shown_slide
            content.append(f"{_slide_line(slide, shown_slide)}{text}")
            shown_slide = slide

        for block in blocks:
            slide = _slide_of(block)
            block_type = block.get("type")

            # Skip fragment blocks — they are rendered via their container's group expansion.
            if block.get("parent_block_index") is not None:
                continue

            data = block.get("data", "")

            if block_type == BlockType.IMAGE.value:
                continue
            elif block_type == BlockType.TEXT.value and block.get("parent_index") is None:
                show(f"* Block Type: {block_type}\n* Block Content: {data}\n\n")
            elif block_type == BlockType.CODE.value and block.get("parent_index") is None:
                locator = format_code_locator(
                    record.get("file_path", "") or "", block_qualified_name(block)
                )
                header = f"* Symbol: {locator}\n" if locator else ""
                show(
                    f"* Block Type: {block_type}\n{header}"
                    f"* Block Content: {_safe_stringify_content(data)}\n\n"
                )
            elif block_type == BlockType.TABLE_ROW.value:
                block_group_index = block.get("parent_index")
                block_group_id = f"{record.get('virtual_record_id', '')}-{block_group_index}"
                if block_group_id in seen_block_groups:
                    continue
                seen_block_groups.add(block_group_id)
                # A row whose table is missing is skipped like a row with no table at all.
                if block_group_index is not None and 0 <= block_group_index < len(block_groups):
                    corresponding_block_group = block_groups[block_group_index]

                    block_type = corresponding_block_group.get("type")
                    data = corresponding_block_group.get("data", {})

                    if block_type == GroupType.TABLE.value:
                        children = corresponding_block_group.get("children")
                        rows_to_be_included_list = []
                        if children:
                            if isinstance(children, dict) and 'block_ranges' in children:
                                for range_obj in children.get('block_ranges', []):
                                    start = range_obj.get('start')
                                    end = range_obj.get('end')
                                    if start is not None and end is not None:
                                        rows_to_be_included_list.extend(range(start, end + 1))
                            elif isinstance(children, list):
                                rows_to_be_included_list = [child.get("block_index") for child in children if child.get("block_index") is not None]

                        child_results = []
                        for row_index in rows_to_be_included_list:
                            if row_index < len(blocks):
                                block = blocks[row_index]  # noqa: PLW2901
                                block_data = block.get("data", {})
                                if isinstance(block_data, dict):
                                    row_text = block_data.get("row_natural_language_text", "")
                                else:
                                    row_text = str(block_data)
                                if row_text:
                                    child_results.append({"content": row_text})
                                else:
                                    # Container TABLE_ROW with image-split fragments:
                                    # keep the text fragments in reading order (images omitted).
                                    container_idx = block.get("index")
                                    if container_idx is not None and container_idx in fragment_map:
                                        for frag in sorted(fragment_map[container_idx], key=lambda b: b.get("index", 0)):
                                            if frag.get("type") == BlockType.TEXT.value:
                                                frag_data = frag.get("data", "")
                                                if frag_data:
                                                    child_results.append({"content": _safe_stringify_content(frag_data)})

                        if child_results:
                            template = compiled_template(agent_block_group_prompt)
                            rendered_form = template.render(
                                block_group_index=block_group_index,
                                label=GroupType.TABLE.value,
                                blocks=child_results,
                            )
                            show(f"{rendered_form}\n\n")
            elif(block.get("parent_index") is not None):
                parent_index = block.get("parent_index")
                block_group_id = f"{record.get('virtual_record_id', '')}-{parent_index}"
                if block_group_id in seen_block_groups:
                    continue
                template = compiled_template(agent_block_group_prompt)
                if parent_index >= len(block_groups):
                    continue
                block_group = block_groups[parent_index]
                block_group_type = block_group.get("type")
                if block_group_type not in valid_group_labels:
                    continue

                virtual_record_id = record.get("virtual_record_id", "")
                group_blocks = build_group_blocks(block_groups, blocks, parent_index, virtual_record_id, record, {}, is_multimodal_llm=False, fragment_map=fragment_map)

                if not group_blocks:
                    continue
                seen_block_groups.add(block_group_id)
                rendered_form = template.render(
                    block_group_index=parent_index,
                    label=block_group.get("type"),
                    caption=_caption_of(block_group),
                    blocks=group_blocks,
                    file_path=record.get("file_path", "") or "",
                )
                show(f"{rendered_form}\n\n")
            else:
                continue

        fk_parent = record.get("fk_parent_record_ids")
        fk_child = record.get("fk_child_record_ids")
        if fk_parent or fk_child:
            fk_lines = ["\nForeign Key Related Tables:"]
            if fk_parent:
                for fk in fk_parent:
                    parent_table = fk.get("parentTable", "")
                    src_col = fk.get("sourceColumn", "")
                    tgt_col = fk.get("targetColumn", "")
                    rid = fk.get("record_id", "")
                    fk_lines.append(
                        f"  - Parent Table: {parent_table} (Record ID: {rid}, "
                        f"FK: {src_col} -> {tgt_col})"
                    )
            if fk_child:
                for fk in fk_child:
                    child_table = fk.get("childTable", "")
                    src_col = fk.get("sourceColumn", "")
                    tgt_col = fk.get("targetColumn", "")
                    rid = fk.get("record_id", "")
                    fk_lines.append(
                        f"  - Child Table: {child_table} (Record ID: {rid}, "
                        f"FK: {src_col} -> {tgt_col})"
                    )
            content.append("\n".join(fk_lines) + "\n")

        return "".join(content)
    except Exception as e:
        raise Exception(f"Error in record_to_text: {e}") from e


def context_includes_jira_tickets(
    flattened_results: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, Any],
) -> bool:
    vrids = {r.get("virtual_record_id") for r in flattened_results if r.get("virtual_record_id")}
    return any(
        is_jira_ticket_record(virtual_record_id_to_result.get(vrid))
        for vrid in vrids
    )


def get_message_content(
    flattened_results: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, Any],
    user_data: str,
    query: str,
    ref_mapper: CitationRefMapper | None = None,
) -> tuple[list[dict[str, Any]], CitationRefMapper]:
    """Build the user message content for the no-tools (Ollama/simple) path.

    Renders ``qna_prompt_simple`` with deduplicated, citation-enriched chunks.
    """
    if ref_mapper is None:
        ref_mapper = CitationRefMapper()
    content = []
    chunks = []
    seen_blocks: set[str] = set()
    for result in flattened_results:
        virtual_record_id = result.get("virtual_record_id")
        block_index = result.get("block_index")
        result_id = f"{virtual_record_id}_{block_index}"

        if result_id not in seen_blocks:
            seen_blocks.add(result_id)
            block_type = result.get("block_type")

            if block_type == BlockType.IMAGE.value:
                continue

            block_web_url = ""
            record = virtual_record_id_to_result.get(virtual_record_id) or {}
            frontend_url = record.get("frontend_url", "")
            record_id = record.get("id", "")
            block_web_url = build_block_web_url(frontend_url, record_id, block_index) if frontend_url and record_id else ""
            citation_ref = ref_mapper.get_or_create_ref(block_web_url) if block_web_url else ""

            if block_type == GroupType.TABLE.value:
                table_summary, _ = result.get("content")
                content_text = f"Table: {table_summary}"
            else:
                content_text = result.get("content", "")

            chunks.append({
                "metadata": {
                    "blockText": content_text,
                    "recordName": result.get("metadata", {}).get("recordName", ""),
                    "block_web_url": block_web_url,
                    "citation_ref": citation_ref,
                }
            })

    rendered_form = compiled_template(qna_prompt_simple).render(query=query, chunks=chunks)
    content.append({"type": "text", "text": rendered_form})
    return content, ref_mapper

def build_message_content_array(
    flattened_results: list[dict[str, Any]],
    virtual_record_id_to_result: dict[str, Any],
    is_multimodal_llm: bool = False,  # noqa: FBT001, FBT002
    ref_mapper: CitationRefMapper | None = None,
    from_tool: bool = True,  # noqa: FBT001, FBT002
    record_id_shortener: "RecordIdShortener | None" = None,
    collected_images: list[dict[str, Any]] | None = None,
    image_budget: "ImageBudget | None" = None,
    image_admission: "ImageAdmission | None" = None,
) -> tuple[list[list[dict[str, Any]]], CitationRefMapper]:
    """
    Args (new):
        collected_images: When `from_tool=True` and provided, IMAGE blocks
            (standalone and inline table/group images) are routed into
            this list instead of being silently dropped or embedded
            inline — the side-channel a tool wrapper (e.g. `retrieval.py`)
            reads to build a multipart `ToolOutput`. `None` preserves the
            pre-existing behavior for each `from_tool` value.
        image_budget: Conversation-wide `ImageBudget` (50-image cap by
            default) shared across every image source in the turn.
            Defaults to a fresh per-call budget when not supplied.
    """
    if ref_mapper is None:
        ref_mapper = CitationRefMapper()
    if image_budget is None:
        image_budget = ImageBudget(MAX_IMAGES_IN_CONVERSATION)
    admission = admission_for(image_admission, image_budget)
    # Same up-front decision as `record_to_message_content`: rank the whole
    # result set before emitting any of it, so a high-scoring figure is not
    # beaten to the last slot by whichever image sorted first. Keyed on the
    # result object itself -- block_index alone repeats across records.
    image_decisions = _admit_search_result_images(
        flattened_results, admission, is_multimodal_llm=is_multimodal_llm,
    )
    all_contents = []
    content = []
    seen_virtual_record_ids = set()
    seen_blocks = set()
    current_frontend_url = ""
    current_record_id = ""
    current_file_path = ""
    # True so the first record's blocks get "Record blocks (sorted):"; later records reopen
    # pending when the previous record is closed, before the next record's metadata.
    pending_record_blocks_sorted_header = True
    shown_slide = None
    result_slide = None
    record_page_url_for_summary: str | None = None
    summary_citation_insert_index: int | None = None
    current_record_has_blocks = False
    # Table/group inline images only go through the collected_images side
    # channel when the caller both wants tool-result delivery (from_tool)
    # AND supplied somewhere to put them — preserves the from_tool=False
    # direct-embed behavior (currently unused in practice, kept for API
    # parity with the top-level IMAGE-block branch below).
    _group_collected_images = collected_images if from_tool else None

    def insert_summary_citation_if_needed() -> None:
        nonlocal record_page_url_for_summary, summary_citation_insert_index, current_record_has_blocks
        if (
            record_page_url_for_summary
            and not current_record_has_blocks
            and summary_citation_insert_index is not None
        ):
            overview_ref = ref_mapper.get_or_create_ref(record_page_url_for_summary)
            content.insert(summary_citation_insert_index, {
                "type": "text",
                "text": (
                    f"* Citation ID for summary: {overview_ref}\n"
                ),
            })
        record_page_url_for_summary = None
        summary_citation_insert_index = None
        current_record_has_blocks = False

    def prepend_record_blocks_sorted_header(text: str) -> str:
        nonlocal pending_record_blocks_sorted_header, shown_slide
        text = f"{_slide_line(result_slide, shown_slide)}{text}"
        shown_slide = result_slide
        if pending_record_blocks_sorted_header:
            pending_record_blocks_sorted_header = False
            return f"Record blocks (sorted):\n{text}"
        return text

    # Records that are gone or were never fetched. Their later hits must be skipped
    # too: rendering them would cite the previous record's URL.
    unavailable_vrids: set = set()
    for result in flattened_results:
        virtual_record_id = result.get("virtual_record_id")
        if virtual_record_id in unavailable_vrids:
            continue
        if virtual_record_id not in seen_virtual_record_ids:
            record = virtual_record_id_to_result.get(virtual_record_id)
            if record is None:
                unavailable_vrids.add(virtual_record_id)
                continue
            if content:
                insert_summary_citation_if_needed()
                content.append({
                    "type": "text",
                    "text": "</record>"
                })
                pending_record_blocks_sorted_header = True
                all_contents.append(content)
                content = []
            seen_virtual_record_ids.add(virtual_record_id)
            shown_slide = None

            current_frontend_url = record.get("frontend_url", "")
            current_record_id = record.get("id", "")
            current_file_path = record.get("file_path", "") or ""

            template = compiled_template(qna_prompt_context)
            rendered_form = template.render(
                context_metadata=record.get("context_metadata", ""),
            )
            record_header_text = rendered_form
            parent_info = build_parent_info(result)
            if parent_info:
                record_header_text = f"{record_header_text}{parent_info}"
            relations_info = build_node_relations_info(record)
            if relations_info:
                record_header_text = f"{record_header_text}{relations_info}"
            address_links_info = build_address_links_info(record)
            if address_links_info:
                record_header_text = f"{record_header_text}{address_links_info}"
            if record_id_shortener is not None:
                record_header_text = record_id_shortener.shorten_record_ids_in_text(record_header_text)
            content.append({
                "type": "text",
                "text": record_header_text
            })
            record_page_url_for_summary = build_record_page_web_url(
                current_frontend_url, current_record_id
            ) or None
            summary_citation_insert_index = len(content)
            current_record_has_blocks = False

        result_id = f"{virtual_record_id}_{result.get('block_index')}"
        if result_id not in seen_blocks:
            seen_blocks.add(result_id)
            block_type = result.get("block_type")
            block_index = result.get("block_index")
            result_slide = (result.get("metadata") or {}).get("slideNumber")
            block_web_url = build_block_web_url(current_frontend_url, current_record_id, block_index)
            result["block_web_url"] = block_web_url
            ref = ref_mapper.get_or_create_ref(block_web_url)
            result["citation_ref"] = ref
            if block_type == BlockType.IMAGE.value:
                image_content = result.get("content")
                if is_base64_image(image_content) and is_multimodal_llm:
                    current_record_has_blocks = True
                    decision = image_decisions.get(id(result), DegradeReason.OVER_REQUEST_CAP)
                    if decision is None:
                        if from_tool and collected_images is not None:
                            # ToolMessage only carries images via its
                            # multipart content (see agent_loop_lib
                            # messages.py) — never inline them into the
                            # text-typed content list a tool result's text
                            # is built from.
                            collected_images.append({
                                "ref": ref,
                                "block_index": block_index,
                                "image_url": {"url": admission.rendered_uri(image_content)},
                                "virtual_record_id": virtual_record_id,
                            })
                            content.append({
                                "type": "text",
                                "text": prepend_record_blocks_sorted_header(
                                    f"[{block_index}|{ref}] (image)\n\n"
                                ),
                            })
                        elif not from_tool:
                            content.append({
                                "type": "text",
                                "text": prepend_record_blocks_sorted_header(
                                    f"[{block_index}|{ref}]"
                                ),
                            })
                            content.append({
                                "type": "image_url",
                                "image_url": {"url": admission.rendered_uri(image_content)},
                            })
                        else:
                            # from_tool=True with no collected_images sink:
                            # the caller has no way to carry an image
                            # through its tool result, so fall back to a
                            # text-only placeholder rather than inlining an
                            # image_url block that would just be dropped by
                            # a text-only join downstream.
                            content.append({
                                "type": "text",
                                "text": prepend_record_blocks_sorted_header(
                                    f"[{block_index}|{ref}] (image) "
                                    f"{result.get('image_description', '')}\n\n"
                                ),
                            })
                    else:
                        # Lost its slot (or the model takes none): the text
                        # still goes, and the marker says the picture did not.
                        content.append({
                            "type": "text",
                            "text": prepend_record_blocks_sorted_header(
                                image_marker_text(
                                    f"[{block_index}|{ref}]",
                                    str(result.get("image_description") or ""),
                                    reason=decision,
                                )
                            ),
                        })
                else:
                    if is_base64_image(image_content):
                        continue
                    current_record_has_blocks = True
                    content.append({
                        "type": "text",
                        "text": prepend_record_blocks_sorted_header(
                            f"[{block_index}|{ref}] (image) {image_content}\n\n"
                        ),
                    })
            elif block_type == GroupType.TABLE.value:
                table_summary,child_results = result.get("content")
                block_group_index = result.get("block_group_index")
                fk_info = build_fk_info(result)
                linked_tables_shown(result)
                if not child_results:
                    child_results = []
                has_row_images = any(cr.get("block_type") == BlockType.IMAGE.value for cr in child_results)
                for child in child_results:
                    child["block_web_url"] = build_block_web_url(current_frontend_url, current_record_id, child.get("block_index", 0))
                    child["citation_ref"] = ref_mapper.get_or_create_ref(child["block_web_url"])
                current_record_has_blocks = True
                if not has_row_images:
                    template = compiled_template(table_prompt)
                    rendered_form = template.render(
                        block_group_index=block_group_index,
                        block_group_web_url="",
                        table_summary=table_summary,
                        table_rows=child_results,
                    )
                    content.append({
                        "type": "text",
                        "text": prepend_record_blocks_sorted_header(f"{rendered_form}{fk_info}\n\n"),
                    })
                else:
                    header = f"[Table #{block_group_index}: {table_summary}]\n"
                    content.append({
                        "type": "text",
                        "text": prepend_record_blocks_sorted_header(f"{header}{fk_info}"),
                    })
                    content.extend(_render_blocks_with_images(
                        child_results, is_multimodal_llm, image_budget, _group_collected_images,
                        allow_inline_images=not from_tool, image_admission=admission,
                        image_origin=ImageOrigin.SEARCH_HIT,
                    ))
            elif block_type == BlockType.TEXT.value:
                current_record_has_blocks = True
                content.append({
                    "type": "text",
                    "text": prepend_record_blocks_sorted_header(
                        f"[{block_index}|{ref}] {result.get('content')}\n\n"
                    ),
                })
            elif block_type == BlockType.CODE.value and group_child_results(result) is None:
                # A code group shares the "code" label; it is rendered by the group
                # branch below. A code hit is addressed by (file path, symbol id) so
                # the model can pass it straight to the codegraph tools.
                current_record_has_blocks = True
                locator = format_code_locator(
                    current_file_path, result.get("qualified_name", "") or ""
                )
                prefix = f"[{block_index}|{ref}]"
                if locator:
                    prefix = f"{prefix} {locator}"
                content.append({
                    "type": "text",
                    "text": prepend_record_blocks_sorted_header(
                        f"{prefix}\n{_safe_stringify_content(result.get('content'))}\n\n"
                    ),
                })
            elif block_type in valid_group_labels:
                block_group_index = result.get("block_group_index")
                group_blocks = result.get("content")[1] if isinstance(result.get("content"), tuple) else []
                if not group_blocks:
                    continue
                has_images = any(gb.get("block_type") == BlockType.IMAGE.value for gb in group_blocks)
                for gb in group_blocks:
                    gb["block_web_url"] = build_block_web_url(current_frontend_url, current_record_id, gb.get("block_index", 0))
                    gb["citation_ref"] = ref_mapper.get_or_create_ref(gb["block_web_url"])

                if not has_images:
                    template = compiled_template(block_group_prompt)
                    rendered_form = template.render(
                        block_group_index=block_group_index,
                        block_group_web_url="",
                        label=block_type,
                        caption=result.get("group_caption", ""),
                        blocks=group_blocks,
                        file_path=current_file_path,
                    )
                    current_record_has_blocks = True
                    content.append({
                        "type": "text",
                        "text": prepend_record_blocks_sorted_header(f"{rendered_form}\n\n"),
                    })
                else:
                    # Emit blocks in reading order to preserve text/image interleaving.
                    header = _group_header(block_type, block_group_index, result.get("group_caption", ""))
                    current_record_has_blocks = True
                    content.append({
                        "type": "text",
                        "text": prepend_record_blocks_sorted_header(header),
                    })
                    content.extend(_render_blocks_with_images(
                        group_blocks, is_multimodal_llm, image_budget, _group_collected_images,
                        allow_inline_images=not from_tool, image_admission=admission,
                        image_origin=ImageOrigin.SEARCH_HIT,
                    ))
            else:
                continue
        else:
            continue

    if content:
        insert_summary_citation_if_needed()
        content.append({
            "type": "text",
            "text": "</record>"
        })
        all_contents.append(content)

    return all_contents, ref_mapper


_FK_RELATION_KEYS = (
    "fk_parent_relations", "fk_child_relations", "implicit_fk_parent_relations", "implicit_fk_child_relations",
    "fk_parent_record_ids", "fk_child_record_ids",
)


def linked_tables_shown(result: dict[str, Any]) -> None:
    """The tables a SQL record's FK relation lists and shared-concept context name, with their record ids,
    are given to the model with it, so the answer's label names them as shown."""
    if ids := _linked_table_ids(result):
        note_shown(records=ids)


def _linked_table_ids(result: dict[str, Any]) -> list[str]:
    ids = [
        str(rel["record_id"]) for key in _FK_RELATION_KEYS for rel in result.get(key) or []
        if isinstance(rel, dict) and rel.get("record_id")
    ]
    if result.get("concept_context"):
        ids.extend(str(rid) for rid in result.get("concept_context_record_ids") or [] if rid)
    return ids


def _address_link_ids(record: dict[str, Any]) -> list[str]:
    links = record.get("address_links") or {}
    return [str(row.get("record_id") or "") for direction, _ in _ADDRESS_LINK_SECTIONS for row in links.get(direction) or []]


_LOCATION_LINE = re.compile(r"^Location: ", re.MULTILINE)
_LOCATION_ID = re.compile(r"\((App ID|Record Group ID|Record ID): ([^()\s]+)\)")
_OWN_APP_LINE = re.compile(r"^Connector ID: (\S+)$", re.MULTILINE)


def _location_ids(record: dict[str, Any]) -> list[str]:
    """The folders, groups and apps the ``Location:`` line of a record's header names, except the record's own app.

    Read from the header as it is printed: a related record has only that, not the fields it was made from. A record
    still held as its graph document has no header yet, so its ``location`` is read. From the line to the end of the
    header, since a folder's name can hold a line break.
    The line is checked for the asker only, so whoever reads the answer is judged by what it names. This is the one
    place that says so: if the line stops naming folders, return nothing here."""
    header = str(record.get("context_metadata") or f"Location: {record.get('location') or ''}")
    line = _LOCATION_LINE.search(header)
    if line is None:
        return []
    own_app = record.get("connector_id") or record.get("connectorId")
    if not own_app and (said := _OWN_APP_LINE.search(header)):
        own_app = said.group(1)
    return [i for kind, i in _LOCATION_ID.findall(header, line.end()) if kind != "App ID" or i != own_app]


def _own_text_ids(record: dict[str, Any]) -> list[str]:
    """The other records and containers a record's own header names: its location, a deal's products, and the issues a
    ticket's live fields name. A link's ``Linked Record ID`` is an id with no name or text, so it is not one of them."""
    return [
        *_location_ids(record),
        *_RECORD_REF.findall(str(record.get("context_metadata") or "")),
        *(record.get("live_issue_ids") or []),
    ]


def note_search_neighbours(
    state: dict[str, Any] | None, units: Iterable[dict[str, Any]], records: Mapping[str, Any],
    *, hinted: Iterable[dict[str, Any]] = (),
) -> None:
    """The other records a rendered search result names beside its hits (``build_message_content_array``): the record a
    hit depends on, related and linked records, a table's linked tables, what the headers name (``_own_text_ids``).
    The answer is judged by them too. ``hinted`` are the entries of the keyword hint, which prints a record's header
    and nothing else beside it."""
    ids: list[str] = []
    seen: set[str] = set()
    for unit in units:
        vrid = unit.get("virtual_record_id") or ""
        record = records.get(vrid)
        if not isinstance(record, dict):
            continue
        parent = unit.get("parent_node_relation") or {}
        ids.append(str(parent.get("record_id") or ""))
        ids.extend(_own_text_ids(parent))
        if unit.get("block_type") == GroupType.TABLE.value:
            ids.extend(_linked_table_ids(unit))
        if vrid not in seen:
            seen.add(vrid)
            for rel in record.get("node_relations") or []:
                if isinstance(rel, dict):
                    ids.extend([str(rel.get("record_id") or ""), *_own_text_ids(rel)])
            ids.extend(_address_link_ids(record))
            ids.extend(_own_text_ids(record))
    for entry in hinted:
        record = records.get(entry.get("virtual_record_id") or "")
        if isinstance(record, dict):
            ids.extend(_own_text_ids(record))
    note_named(state, records=[i for i in dict.fromkeys(ids) if i])


def note_read_neighbours(state: dict[str, Any] | None, record: dict[str, Any]) -> None:
    """``note_search_neighbours`` for a record read by id (``record_to_message_content``)."""
    ids = [*_address_link_ids(record), *_linked_table_ids(record), *_own_text_ids(record)]
    note_named(state, records=[i for i in dict.fromkeys(ids) if i])


def build_fk_info(result: dict[str, Any]) -> str:
    """Build FK relations info string from a result's fk_parent_relations and fk_child_relations."""
    fk_parent_relations = result.get("fk_parent_relations", [])
    fk_child_relations = result.get("fk_child_relations", [])
    fk_info = ""
    if fk_parent_relations or fk_child_relations:
        fk_info = "\n* FK Relations (use fetch_full_record tool with these record_ids to get related table data):"
        if fk_parent_relations:
            fk_info += "\n  - Parent Tables (this table references):"
            for rel in fk_parent_relations:
                parent_table = rel.get("parentTable", "")
                source_col = rel.get("sourceColumn", "")
                target_col = rel.get("targetColumn", "")
                record_id = rel.get("record_id", "")
                fk_info += f"\n    - {parent_table} (via source column:{source_col} -> target column:{target_col}) [record_id: {record_id}]"
        if fk_child_relations:
            fk_info += "\n  - Child Tables (reference this table):"
            for rel in fk_child_relations:
                child_table = rel.get("childTable", "")
                source_col = rel.get("sourceColumn", "")
                target_col = rel.get("targetColumn", "")
                record_id = rel.get("record_id", "")
                fk_info += f"\n    - {child_table} (via source column:{source_col} -> target column:{target_col}) [record_id: {record_id}]"
        logger.debug(f"FK info: {fk_info}")
    return fk_info




def count_tokens_in_content_list(content: list[dict[str, Any]],enc) -> int:  # noqa: ANN001
    total_tokens = 0
    for item in content:
        if item.get("type") == "text":
            total_tokens += count_tokens_text(item.get("text", ""), enc)

    return total_tokens


# Vision providers charge image inputs separately; base64 in data URIs is not meaningful cl100k text.
_DEFAULT_VISION_IMAGE_TOKEN_ESTIMATE = 1700


def count_tokens_in_messages(messages: list[Any],enc) -> int:  # noqa: ANN001
    """
    Count the total number of tokens in a messages array.
    Supports both dict messages and LangChain message objects.

    Args:
        messages: List of message dictionaries or LangChain message objects

    Returns:
        Total number of tokens across all messages
    """
    logger.debug(
        "count_tokens_in_messages: starting token count for %d messages",
        len(messages) if messages else 0,
    )

    total_tokens = 0

    for message in messages:
        # Handle LangChain message objects (AIMessage, HumanMessage, ToolMessage, etc.)
        if hasattr(message, "content"):
            content = getattr(message, "content", "")
        # Handle dict messages
        elif isinstance(message, dict):
            content = message.get("content", "")
        else:
            # Skip unknown types
            logger.debug("count_tokens_in_messages: skipping unknown message type")
            continue

        # Handle different content types
        if isinstance(content, str):
            total_tokens += count_tokens_text(content,enc)
        elif isinstance(content, list):
            # Handle content as list of content objects (like in get_message_content)
            for content_item in content:
                if isinstance(content_item, dict):
                    if content_item.get("type") == "text":
                        text_content = content_item.get("text", "")
                        total_tokens += count_tokens_text(text_content,enc)
                    # Skip image_url and other non-text content for token counting
                elif isinstance(content_item, str):
                    total_tokens += count_tokens_text(content_item,enc)
        else:
            # Convert other types to string
            total_tokens += count_tokens_text(str(content),enc)

    return total_tokens


def count_tokens_text(text: str,enc) -> int:  # noqa: ANN001
    """Count tokens in text using tiktoken or fallback heuristic"""
    if not text:
        return 0
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            logger.warning("tiktoken encoding failed, falling back to heuristic.")
            pass
    else:
        try:
            import tiktoken  # type: ignore
            try:
                enc = tiktoken.get_encoding("cl100k_base")
                return len(enc.encode(text))
            except Exception:
                logger.warning("tiktoken encoding failed, falling back to heuristic.")
                pass
        except Exception:
            logger.warning("tiktoken encoding failed, falling back to heuristic.")
            pass

    return max(1, len(text) // 4)

def count_tokens(messages: list[Any], message_contents: list[list[dict[str, Any]]]) -> tuple[int, int]:
    # Lazy import tiktoken; fall back to a rough heuristic if unavailable
    enc = None
    try:
        import tiktoken  # type: ignore
        try:
            enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            logger.warning("tiktoken encoding failed, falling back to heuristic.")
            enc = None
    except Exception:
        logger.warning("tiktoken import failed, falling back to heuristic.")
        enc = None


    current_message_tokens = count_tokens_in_messages(messages,enc)
    new_tokens = 0

    flattened_message_contents = [item for sublist in message_contents for item in sublist]

    for message in flattened_message_contents:
        text_content = message.get("text", "") if message.get("type") == "text" else ""
        if text_content:
            new_tokens += count_tokens_text(text_content,enc)

    return current_message_tokens, new_tokens
