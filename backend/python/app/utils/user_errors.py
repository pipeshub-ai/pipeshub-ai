"""Plain-language reasons for why a file wasn't indexed.

A record's ``reason`` is shown to people in the knowledge base ("Failed - <reason>"),
so it must say what went wrong in their terms and what to do next. Exception text
never goes there: it names internals (vector store, batches, record ids) and is
often a repr. Callers log the exception and store ``to_user_reason(exc)``.
"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app.agents.agent_loop.error_classification import classify_error
from app.config.constants.arangodb import Connectors, OriginTypes, RecordTypes
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    BlockContainerValidationError,
    ChunkingError,
    DocumentProcessingError,
    EmbeddingError,
    EmbeddingModelUnavailableError,
    EmbeddingNotConfiguredError,
    ExtractionError,
    MultimodalModelNotConfiguredError,
    PasswordProtectedError,
    ProcessingError,
    ProviderRateLimitedTooLongError,
    RecordStatusUpdateError,
    VectorStoreError,
)
from app.exceptions.storage_exceptions import StorageRequestRejectedError
from app.modules.parsers.worker_deaths import is_retrying_death
from app.services.base_client import ServiceCallError
from app.services.messaging.error_classifier import is_budget_refusal
from app.services.parsing.interface import ParseErrorCode
from app.services.vector_db.embedder_fingerprint import (
    EmbedderLabelMissingError,
    EmbedderMismatchError,
)
from app.utils.api_call import ApiCallError
from app.utils.embedding_retry import is_quota_exhausted

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

# "Reindex" is the action's label in the knowledge base.
GENERIC_FAILURE = (
    "We couldn't index this file. Try Reindex; if it keeps failing, ask your admin for help."
)
RETRIES_EXHAUSTED = (
    "Indexing kept failing after several tries. Try Reindex; if it keeps failing, "
    "ask your admin for help."
)
SERVER_TOO_BUSY = (
    "PipesHub was too busy to read this file: it waited for a free slot several times and gave up. Nothing is "
    "wrong with the file. Try Reindex when fewer files are being indexed."
)
TEMPORARY_PROBLEM = (
    "PipesHub had a temporary problem while indexing this file. Try Reindex in a few minutes."
)
RETRY_SCHEDULED = "Indexing hit a temporary problem and will retry automatically."
UNREADABLE_FILE = (
    "We couldn't read this file. It may be damaged or in a format we can't open. "
    "Open it on your computer, save a fresh copy (or export it as PDF), and upload it again."
)
PASSWORD_PROTECTED = (
    "This file is password-protected, so we can't read it. Remove the password, "
    "then upload it again."
)
FILE_TOO_LARGE = "This file is too large to index. Split it into smaller files and upload them."
# A connector refused to send the file for its size and gave no reason of its own: the file stays at its source.
SOURCE_FILE_TOO_LARGE = (
    "This file is over its connector's size limit, so its content is not indexed. It can still be found by its name."
)
# The connector's source failed or did not answer on every try. ``for_synced_item`` names the source.
SOURCE_UNAVAILABLE = (
    "The source this file comes from could not be reached or did not respond properly, so the file isn't "
    "searchable. Try Reindex later; if it keeps failing, ask your admin for help."
)
PROCESSING_TIMED_OUT = (
    "This file took too long to process. Try Reindex; if it keeps failing, split it "
    "into smaller files and upload them."
)
SCANNED_DOCUMENT_NEEDS_OCR = (
    "This looks like a scanned document, and reading scanned pages needs an AI model "
    "that can read images. An admin can add one in Workspace → AI Models, then Reindex the file."
)
EMBEDDING_NOT_CONFIGURED = (
    "No embedding model is set up for this workspace, so this file couldn't be made "
    "searchable. An admin can add one in Workspace → AI Models, then Reindex the file."
)
EMBEDDING_UNAVAILABLE = (
    "PipesHub couldn't reach the embedding model, so this file wasn't made searchable. "
    "Try Reindex; if it keeps failing, an admin can check the embedding model in "
    "Workspace → AI Models."
)
# The write was refused because the search index's entry names no embedding model (EmbedderLabelMissingError).
INDEX_MODEL_LABEL_MISSING = (
    "This file wasn't indexed because the search index is missing its embedding-model label. "
    "An admin can restore the label, then Reindex the file."
)
# The write was refused because the index holds vectors of another embedding model (EmbedderMismatchError).
INDEX_BUILT_WITH_ANOTHER_MODEL = (
    "This file wasn't indexed because the knowledge base was indexed with a different embedding model than the one "
    "now configured. An admin can switch back to that model, or reindex."
)
CONNECTOR_OFF = (
    "This file's connector is turned off, so it wasn't indexed. Turn the connector on "
    "again (or ask your admin to), and the file will be indexed."
)
# The reason of a record whose indexing was stopped by hand (AUTO_INDEX_OFF). Its queued messages are then skipped.
INDEXING_STOPPED = "Indexing of this file was stopped by an administrator. Reindex it to start again."
CONNECTOR_REMOVED = "The connector this file came from was removed, so the file won't be indexed."
ENRICHMENT_STOPPED_CONNECTOR_OFF = (
    "This file is searchable, but its connector was turned off before PipesHub finished "
    "adding extra details such as its topics and categories. Turn the connector on again "
    "and Reindex the file to add them."
)
ENRICHMENT_STOPPED_CONNECTOR_REMOVED = (
    "This file is searchable, but the connector it came from was removed before PipesHub "
    "finished adding extra details such as its topics and categories."
)
FOLDER_NOTHING_TO_INDEX = "Folders have no content of their own to index."
FIELDS_ONLY_NOTHING_TO_INDEX = "Releases and iterations are found by their fields; they have no content of their own to index."
ENRICHMENT_FAILED = (
    "This file is searchable, but PipesHub couldn't add extra details such as its "
    "topics and categories. Try Reindex to add them."
)
# The model refused the classify request for its size. What is sent is cut to the model's configured context length, so
# lowering that, or a smaller file, is what makes it fit; the same file sent again never does.
ENRICHMENT_TOO_LARGE = (
    "This file is searchable, but it is too large for the AI model to add extra details such as its topics and "
    "categories. An admin can lower the model's context length in Workspace → AI Models, then Reindex the file (for a "
    "file of a code repository, the whole repository). Splitting it into smaller files also helps."
)
RECOVERY_REQUEUED = "Indexing was interrupted and has been queued to run again."
RECOVERY_RETRY = "Indexing was interrupted and will be retried automatically."
STORED_CONTENT_MISSING = (
    "We couldn't find this file's saved contents. Try Reindex; if that fails, "
    "upload the file again."
)
STORED_CONTENT_DAMAGED = (
    "This file's processed contents are missing or damaged. Try Reindex; if that fails, "
    "upload the file again."
)
EPUB_UNREADABLE = (
    "We couldn't open this e-book. It may be damaged or not really an EPUB file. "
    "Check that it opens in an e-book reader, save a fresh copy from there, and upload it again."
)
EPUB_COPY_PROTECTED = (
    "This book is copy-protected (DRM), so it can't be indexed. Upload a copy without "
    "copy protection, such as one from the publisher or author."
)
EPUB_TOO_LARGE = (
    "This e-book is too large to index: it unpacks to more data or more files than PipesHub "
    "reads from one book. Split it into smaller books, or remove large pictures, and upload it again."
)
EPUB_UNSAFE_PATHS = (
    "This e-book contains files stored outside the book's own folder, so PipesHub didn't open it. "
    "Save a fresh copy from an e-book app and upload that."
)
EPUB_NO_READABLE_CHAPTERS = (
    "This e-book has no chapters we could read. Check that it opens in an e-book reader, "
    "save a fresh copy from there, and upload it again."
)
EXCEL_TOO_LARGE = (
    "This spreadsheet is too large to index: it holds more data than PipesHub reads from one workbook. "
    "Split it into several smaller workbooks, or remove unused rows and columns, and upload it again."
)
PARSE_WORKER_UNAVAILABLE = (
    "PipesHub could not start the process that reads this file, so it wasn't indexed. "
    "Try Reindex; if it keeps failing, ask your admin for help."
)
GENERATED_FILE_SKIPPED = (
    "This is a generated file (a lock file, minified bundle, source map, test snapshot or "
    "a file its generator marked DO NOT EDIT), "
    "so PipesHub skips it to keep search results useful. Nothing needs fixing."
)
# Stored on a generated file the connector indexes symbols-only (``Index Generated Code``); the code tools read it as the
# file's generated mark, so the text is matched exactly.
GENERATED_SYMBOLS_ONLY = "Generated code: indexed for code navigation only, not embedded or classified."
# A generated file the code graph cannot hold: it is never embedded as text instead (``Index Generated Code``).
GENERATED_NOT_PARSED = (
    "This is generated code whose definitions could not be read (it has too many, or reading them took too long), "
    "so PipesHub does not index it. Nothing needs fixing."
)
LFS_POINTER_SKIPPED = (
    "This file is stored with Git LFS, so the repository holds only a pointer to it, not "
    "its content. PipesHub skips the pointer. Nothing needs fixing."
)
BINARY_FILE_SKIPPED = (
    "This file holds binary data rather than text, so PipesHub can't read it. If it is "
    "meant to be text, commit it as plain text (UTF-8) and the next sync will index it."
)
PARSE_WORKER_OUT_OF_MEMORY = (
    "PipesHub ran out of memory while reading this file, so it wasn't indexed. Split it "
    "into smaller files and sync or upload them again; if it keeps failing, ask your admin "
    "to give PipesHub more memory."
)
PARSE_WORKER_KILLED_RETRYING = (
    "The process reading this file was stopped because the server was short of memory, "
    "which is not a problem with the file. PipesHub will retry it automatically."
)
WAITING_FOR_PARSING_CAPACITY = "Waiting for parsing capacity. Indexing continues automatically."
WAITING_FOR_AI_SETTINGS = "Waiting for the workspace's AI settings to be readable. Indexing continues automatically."


def _queued_reason_of(exc: BaseException | None) -> str | None:
    """The ``queued_reason`` of ``exc`` or of an exception it was explicitly raised from, nearest first.

    Looked up by attribute, never by type: the hand-back class lives in a module that imports this one. Only the
    explicit ``__cause__`` chain is followed, so an exception that merely happened to be handled at the time
    (``__context__``) does not lend its reason to a failure that has nothing to do with it.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        reason = getattr(exc, "queued_reason", None)
        if isinstance(reason, str) and reason:
            return reason
        exc = exc.__cause__
    return None


def _waits_for_capacity(exc: BaseException | None) -> bool:
    """Whether ``exc``, or an exception it was explicitly raised from, is a wait for capacity: a parse slot or a share
    of the memory budget (``waits_for_capacity``). By attribute, as ``_queued_reason_of``: those classes live in
    modules that import this one. Only ``__cause__`` is followed: an error raised while a wait was being handled is
    its own verdict."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(exc, "waits_for_capacity", False) is True:
            return True
        exc = exc.__cause__
    return False


def retry_reason(exc: BaseException | None) -> str:
    """The reason to store on a record that failed this time and is queued to run again.

    A hand-back that says what the record waits for (``queued_reason``) is stored as it says it. A parse worker
    killed under memory pressure says so: the next delivery usually succeeds once the other work has eased, and
    nobody needs to split the file yet. Any other failure is the generic text.
    """
    queued = _queued_reason_of(exc)
    if queued is not None:
        return queued
    if is_retrying_death(exc):
        return PARSE_WORKER_KILLED_RETRYING
    return RETRY_SCHEDULED


# Written for people by the code that raised them, and more specific than any
# reason derived from the exception type, so they are stored as they are.
_STORED_AS_WRITTEN = frozenset({
    SCANNED_DOCUMENT_NEEDS_OCR,
    EPUB_UNREADABLE,
    EPUB_COPY_PROTECTED,
    EPUB_TOO_LARGE,
    EPUB_UNSAFE_PATHS,
    EPUB_NO_READABLE_CHAPTERS,
    EXCEL_TOO_LARGE,
    UNREADABLE_FILE,
    PARSE_WORKER_OUT_OF_MEMORY,
    PARSE_WORKER_UNAVAILABLE,
    PROCESSING_TIMED_OUT,
})


def unsupported_file_type(extension: str | None, *, envelope: str | None = None) -> str:
    ext = (extension or "").strip().lstrip(".").lower()
    if envelope and ext == envelope:
        return (
            f"PipesHub reads a signed file (.{envelope}) when its name says what it holds, like contract.pdf.{envelope}. "
            "Rename the file that way to make it searchable."
        )
    what = f".{ext} files" if ext and ext not in {"unknown", "none"} else "this type of file"
    return f"PipesHub can't read {what} yet. Convert the file to PDF, DOCX or TXT to make it searchable."


def signed_file_without_content() -> str:
    return (
        "This signed file (.p7m) holds no document PipesHub can read: the signature is kept apart from the file it "
        "signs, or the file is encrypted. Add the original document to make it searchable."
    )


def _size_label(size: int) -> str:
    return f"{size // (1024 * 1024)} MB" if size >= 1024 * 1024 else f"{size // 1024} KiB"


def file_too_large_to_read(extension: str | None) -> str:
    from app.config.file_types import TEXT_LOG_HARD_LIMIT_BYTES

    ext = (extension or "").strip().lstrip(".").lower()
    what = f".{ext} file" if ext and ext not in {"unknown", "none"} else "file"
    return (
        f"This {what} is too large to index (over {_size_label(TEXT_LOG_HARD_LIMIT_BYTES)}). "
        "It can still be found by its name."
    )


# A fixed product limit of this edition, kept on purpose: PDFs over it are indexed only by the edition
# _EDITION_TEXT names. Do not raise it, remove it, make it configurable or read it from a hook.
MAX_INDEXED_PDF_PAGES = 500

_EDITION_TEXT = "Supported in Enterprise Edition."


def pdf_over_page_limit(pages: int) -> str:
    return f"This PDF has {pages:,} pages; PDFs over {MAX_INDEXED_PDF_PAGES} pages are not indexed. {_EDITION_TEXT}"


PDF_PAGE_LIMIT_NOTE = (
    f"Indexed before the {MAX_INDEXED_PDF_PAGES}-page limit; it stays indexed until a change to its bytes is detected. "
    f"PDFs over {MAX_INDEXED_PDF_PAGES} pages: {_EDITION_TEXT}"
)


# The record field for a note on how a record was indexed (shown on a COMPLETED record), kept apart
# from `reason`, which says why a record or one of its stages was not done.
INDEXING_NOTE_FIELD = "indexingNote"


_UNREADABLE_PAGES_SUFFIX = "could not be fully read and may be missing from search and chat."


def unreadable_pages_note(pages: list[int]) -> str:
    """The note on a record whose OCR read some pages only in part or not at all, naming them as ranges (``1, 3–5``)."""
    numbers = sorted(set(pages))
    runs: list[list[int]] = []
    for number in numbers:
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    named = ", ".join(str(run[0]) if len(run) == 1 else f"{run[0]}–{run[-1]}" for run in runs)
    label = "page" if len(numbers) == 1 else "pages"
    return f"Text on {label} {named} {_UNREADABLE_PAGES_SUFFIX}"


_PAGE_DETECTION_FAILED_NOTE = (
    "Pages without a text layer could not be looked for, so any such pages in this file may be missing from search and chat."
)


def page_detection_failed_note() -> str:
    """The note on a record whose search for pages without a text layer failed; a clean re-parse clears it."""
    return _PAGE_DETECTION_FAILED_NOTE


def is_page_detection_failed_note(value: object) -> bool:
    return value == _PAGE_DETECTION_FAILED_NOTE


_IMAGES_WITHOUT_ADDRESS_NOTE = (
    "Some images could not be read because their full web address (starting with https://) is not given, "
    "so they are missing from search and chat."
)


def images_without_address_note() -> str:
    """The note on a record whose images were left out because it does not say where on the web they are."""
    return _IMAGES_WITHOUT_ADDRESS_NOTE


def is_images_without_address_note(value: object) -> bool:
    return value == _IMAGES_WITHOUT_ADDRESS_NOTE


_UNSUPPORTED_CONTENT_PREFIX = "Some content on this page is of a type "
_UNSUPPORTED_CONTENT_SUFFIX = "'s API does not provide, so it is missing from search and chat."


def unsupported_content_note(source: str) -> str:
    """The note on a page of which ``source`` ("Notion") does not hand over some content."""
    return f"{_UNSUPPORTED_CONTENT_PREFIX}{source}{_UNSUPPORTED_CONTENT_SUFFIX} Open the page in {source} to see it."


def is_unsupported_content_note(value: object) -> bool:
    return (
        isinstance(value, str) and value.startswith(_UNSUPPORTED_CONTENT_PREFIX) and _UNSUPPORTED_CONTENT_SUFFIX in value
    )


_UNREAD_PICTURES_NOTE = (
    "Some pictures or charts in this file could not be read, so they are missing from search and chat. "
    "To include them, insert them in the file again as PNG or JPEG pictures."
)


def unread_pictures_note() -> str:
    """The note on a Word file's record when some of its pictures could not be read; a clean re-parse clears it."""
    return _UNREAD_PICTURES_NOTE


def is_unread_pictures_note(value: object) -> bool:
    return value == _UNREAD_PICTURES_NOTE


def is_unreadable_pages_note(value: object) -> bool:
    return isinstance(value, str) and value.endswith(_UNREADABLE_PAGES_SUFFIX)


def partly_indexed_text() -> str:
    from app.config.file_types import TEXT_LOG_MAX_BYTES

    return (
        "Only the first and last part of this file is indexed "
        f"(file is larger than {_size_label(TEXT_LOG_MAX_BYTES)})."
    )


_STORAGE_LIMIT = re.compile(r"larger than (?:the )?(\d[\d,]*(?:\.\d+)?\s?(?:[KMGTP]i?B|bytes|B)\b)", re.IGNORECASE)


def storage_limit(detail: str | None) -> str | None:
    """The size limit the storage service named in its refusal ("46 MiB"), or None."""
    match = _STORAGE_LIMIT.search(detail or "")
    return match.group(1) if match else None


def stored_content_too_large(limit: str | None) -> str:
    """The reason for a file whose indexed content (its rows, pages or text) is more than storage takes for one
    record: the file itself was accepted, so the reason names the limit that refused it."""
    what = f"the {limit} limit" if limit else "the limit"
    return (
        f"This file's indexed content (its text, rows or pages) is larger than {what} PipesHub can store for "
        "one file, so it couldn't be saved. Split it into smaller files and upload them."
    )


# A picture read by the local OCR route (a Private AI mode) that has nothing to index. Not failures: the record ends
# EMPTY with one of these as its reason.
IMAGE_HAS_NO_TEXT = "This image contains no text, so there is nothing in it to search."
IMAGE_TEXT_NOT_READ = (
    "The text in this image could not be read: it may be in a script PipesHub can't read yet, or reading it took "
    "too long. Try Reindex; if it keeps happening, convert the image to a PDF with text."
)
IMAGE_TOO_WIDE = (
    "This image is too wide or too tall to read its text (more than 65 thousand pixels on a side). "
    "Split it into smaller images, or save it as a PDF, and upload it again."
)
IMAGE_TOO_LARGE_FOR_MEMORY = (
    "This image is too large for the configured memory to read its text. Save a smaller copy and upload it again, "
    "or ask your admin to raise the memory limit for reading images."
)
_UNREAD_FRAME_REASONS = {
    "pixel_budget": "over the pixel limit for one picture",
    "image_too_large": "over the pixel limit for one picture",
    "page_cap": "past the page limit",
    "image_too_wide": "wider or taller than 65 thousand pixels",
    "memory_limit": "over the memory limit for reading pictures",
}


def is_image_partly_read_note(value: object) -> bool:
    return isinstance(value, str) and value.startswith("Read the text of ") and " pages of this image;" in value


def image_partly_read(read: int, frames: int, reasons: object, max_megapixels: float) -> str:
    """The note on a picture whose text was read on some pages only: how many, and why the rest were not."""
    why = sorted({_UNREAD_FRAME_REASONS.get(str(r), "unreadable") for r in reasons})  # type: ignore[attr-defined]
    limit = f" ({max_megapixels:g} megapixels)" if "over the pixel limit for one picture" in why else ""
    return f"Read the text of {read} of {frames} pages of this image; the others were {' or '.join(why)}{limit}."


def image_too_large_to_read(max_megapixels: float) -> str:
    return (
        f"This image is too large to read its text (more than {max_megapixels:g} megapixels a page). "
        "Save a smaller copy and upload it again."
    )


def image_over_its_caps(reasons: object, max_megapixels: float, max_pages: int) -> str:
    """The reason for a picture of which no page was read because of the caps, naming the cap that stopped it: one
    page over the pixel limit, the pixels of all its pages together, or the number of pages."""
    found = {str(r) for r in reasons}  # type: ignore[attr-defined]
    if "image_too_large" in found:
        return image_too_large_to_read(max_megapixels)
    if "pixel_budget" in found:
        return (
            f"This image is too large to read its text (its pages together are more than {max_megapixels:g} "
            "megapixels). Save a smaller copy, or fewer pages, and upload it again."
        )
    return (
        f"This image has more pages than are read (the limit is {max_pages}), and none of the pages read had text. "
        "Split it into smaller files and upload them."
    )


def text_encoding_not_read(extension: str | None) -> str:
    ext = (extension or "").strip().lstrip(".").lower()
    what = f".{ext} file" if ext and ext not in {"unknown", "none"} else "file"
    return (
        f"This {what} is UTF-16 text with no byte-order mark, an encoding PipesHub can't read here. "
        "Save it as UTF-8 (or as UTF-16 with a byte-order mark) and upload it again."
    )


def binary_text_file(extension: str | None) -> str:
    ext = (extension or "").strip().lstrip(".").lower()
    what = f".{ext} file" if ext and ext not in {"unknown", "none"} else "file"
    return f"This {what} holds binary data, not text, so PipesHub can't read it."


# What a synced item is called in a reason. Some sources let a file be fixed
# where it lives, but not all (a mail attachment can't be edited), so reasons
# say what a new copy in the source leads to rather than asking for an edit.
_SYNCED_FILE_TYPES = frozenset({RecordTypes.FILE.value, RecordTypes.CODE_FILE.value})
_SYNCED_ITEM_KINDS = {
    RecordTypes.ATTACHMENT.value: "attachment",
    RecordTypes.MAIL.value: "email",
    RecordTypes.GROUP_MAIL.value: "email",
    RecordTypes.MESSAGE.value: "message",
    RecordTypes.TICKET.value: "ticket",
    RecordTypes.PULL_REQUEST.value: "pull request",
    RecordTypes.WEBPAGE.value: "page",
    RecordTypes.SHAREPOINT_PAGE.value: "page",
    RecordTypes.COMMENT.value: "comment",
    RecordTypes.WEBPAGE_COMMENT.value: "comment",
    RecordTypes.MEETING.value: "meeting",
    RecordTypes.CASE.value: "case",
    RecordTypes.TASK.value: "task",
}
# The app refuses Reindex on one record of a code repository and points at a
# reindex of the whole repository instead (isRecordReindexBlocked in
# frontend/app/(main)/knowledge-base/utils/reindex-label.ts).
_CODE_REPO_CONNECTORS = frozenset({
    Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value,
    Connectors.GITLAB.value, Connectors.GITLAB_PERSONAL.value,
})


def _for_pushed_item(reason: str, record_type: str | None) -> str:
    """``for_synced_item`` for a source that sends its items to PipesHub: nothing is synced from it, so the next step is
    to send the item again."""
    kind = "file" if record_type in _SYNCED_FILE_TYPES else _SYNCED_ITEM_KINDS.get(record_type or "", "item")
    return {
        UNREADABLE_FILE: (
            f"We couldn't read this {kind}. It may be damaged or in a format we can't open, so it isn't "
            "searchable. Save a fresh copy (or a PDF export) and send it again."
        ),
        FILE_TOO_LARGE: (
            f"This {kind} is too large to index, so it isn't searchable. Split it into smaller files and send those."
        ),
        PASSWORD_PROTECTED: (
            f"This {kind} is password-protected, so we can't read it and it isn't searchable. "
            "Remove the password and send it again."
        ),
        PROCESSING_TIMED_OUT: (
            f"This {kind} took too long to process. Send it again; if it keeps failing, ask your admin for help."
        ),
    }.get(reason, reason)


def for_synced_item(
    reason: str, record_type: str | None, source: str | None, connector: str | None = None,
    *, has_indexed_copy: bool = False,
) -> str:
    """``reason`` for an item a connector synced from ``source``.

    The reasons below tell someone to upload the file again, which they never
    did and can't do for a synced item, or leave out which source failed. Any
    other reason is returned as it is.
    ``connector`` is the record's connector type, which decides whether the
    item can be reindexed on its own.
    ``has_indexed_copy``: a version indexed before is still searchable, so an
    outage at the source does not say the item isn't.
    """
    if (connector or "").strip().upper() == Connectors.CUSTOM_SOURCE.value:
        return _for_pushed_item(reason, record_type)
    src = source or "the source"
    code_repo = (connector or "").strip().upper() in _CODE_REPO_CONNECTORS
    retry = "Reindex the whole repository from the knowledge hub" if code_repo else "Try Reindex"
    if reason == SOURCE_UNAVAILABLE:
        what = "file" if record_type in _SYNCED_FILE_TYPES else _SYNCED_ITEM_KINDS.get(record_type or "", "item")
        effect = "search still uses the copy indexed earlier" if has_indexed_copy else "it isn't searchable"
        return (
            f"PipesHub couldn't get this {what} from {src}, which could not be reached or did not respond "
            f"properly, so {effect}. {retry} later; if it keeps failing, ask your admin for help."
        )
    if record_type in _SYNCED_FILE_TYPES:
        return {
            UNREADABLE_FILE: (
                f"We couldn't read this file from {src}. It may be damaged or in a format we "
                f"can't open, so it isn't searchable. A fresh copy (or a PDF export) added to "
                f"{src} is indexed on the next sync."
            ),
            FILE_TOO_LARGE: (
                f"This file from {src} is too large to index, so it isn't searchable. Smaller "
                f"files split from it and added to {src} are indexed on the next sync."
            ),
            PASSWORD_PROTECTED: (
                f"This file from {src} is password-protected, so we can't read it and it isn't "
                f"searchable. A copy without the password added to {src} is indexed on the "
                "next sync."
            ),
            PROCESSING_TIMED_OUT: (
                f"This file from {src} took too long to process. {retry}; if it keeps "
                "failing, ask your admin for help."
            ),
        }.get(reason, reason)
    kind = _SYNCED_ITEM_KINDS.get(record_type or "", "item")
    after_change = (
        f"It's indexed again on the next sync after it changes in {src}" if code_repo
        else f"Try Reindex after it changes in {src}"
    )
    return {
        UNREADABLE_FILE: (
            f"We couldn't read this {kind} from {src}: part of its content is in a form "
            f"PipesHub can't process, so it isn't searchable. {after_change}; if it keeps "
            "failing, ask your admin for help."
        ),
        FILE_TOO_LARGE: (
            f"This {kind} from {src} is larger than PipesHub can index, so it isn't "
            f"searchable. Nothing is wrong with it in {src}; if you need it in search, "
            "ask your admin for help."
        ),
        PASSWORD_PROTECTED: (
            f"This {kind} from {src} is password-protected, so we can't read it and it "
            "isn't searchable. If you need it in search, ask your admin for help."
        ),
        PROCESSING_TIMED_OUT: (
            f"This {kind} from {src} took too long to process. {retry}; if it keeps "
            "failing, ask your admin for help."
        ),
    }.get(reason, reason)


def _megabytes(size_bytes: int, *, round_up: bool = False) -> str:
    tenths = size_bytes / (1024 * 1024) * 10
    return f"{(math.ceil(tenths) if round_up else round(tenths)) / 10:.1f}".removesuffix(".0")


def text_file_too_large(size_bytes: int, limit_bytes: int, *, repository_file: bool) -> str:
    # A record marked "File Type Not Supported" has no Reindex action of its
    # own, and a sync skips a repository that has not changed. What brings the
    # file back is the repository row's own action, which reads "Index all":
    # record groups carry no indexing status, so the UI never offers them
    # "Re-index all" (frontend reindex-label.ts).
    after_raising = (
        "choose Index all on the repository" if repository_file else "upload it again"
    )
    # Rounded up, so a file one byte over a 5 MB limit never reads as "5 MB".
    return (
        f"This file is {_megabytes(size_bytes, round_up=True)} MB, and PipesHub reads code "
        f"and plain-text files up to {_megabytes(limit_bytes)} MB. Split it into smaller "
        "files, or ask your admin to raise the limit (CODE_FILE_MAX_SIZE_MB) and then "
        f"{after_raising}."
    )


PUSHED_SOURCE_NOT_UTF8 = "This source file is not plain text in UTF-8. Save it as UTF-8 and send it again."


def pushed_source_file_too_large(limit_bytes: int) -> str:
    return (
        f"This file is over {_megabytes(limit_bytes)} MB, the limit for source files. "
        "Send a smaller one, for example split into parts."
    )


def duplicate_password_protected(primary_reason: str | None) -> str:
    base = "An identical file is password-protected, so this copy was skipped."
    return f"{base} {primary_reason}" if primary_reason else base


def duplicate_failed(primary_reason: str | None) -> str:
    base = "An identical file failed to index, so this copy was skipped."
    return f"{base} {primary_reason}" if primary_reason else base


def _utc_time(at_ms: int, now_ms: int) -> str:
    at = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc)
    now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    if at.date() == now.date():
        return at.strftime("%H:%M UTC")
    return f"{at.strftime('%H:%M UTC')} on {at.day} {at.strftime('%b')}"


def rate_limited_will_retry(source: str | None, retry_at_ms: int, now_ms: int) -> str:
    # The UI shows a QUEUED record's reason only when it reads "is limiting how
    # often PipesHub can read from it" (frontend/lib/utils/rate-limit-pause.ts).
    return (
        f"{source or 'The source'} is limiting how often PipesHub can read from it, so "
        f"indexing this file is paused. It will retry automatically after "
        f"{_utc_time(retry_at_ms, now_ms)}."
    )


def rate_limited_gave_up(
    source: str | None, retry_at_ms: int, now_ms: int, max_wait_hours: float
) -> str:
    when = _utc_time(retry_at_ms, now_ms)
    return (
        f"{source or 'The source'} kept limiting how often PipesHub can read from it and "
        f"would not allow it again until {when}, more than {max_wait_hours:g} hours after "
        f"indexing this file was first paused, so PipesHub stopped trying. Reindex it "
        f"after {when}."
    )


def source_settling_will_retry(waits_for: str, retry_at_ms: int, now_ms: int) -> str:
    """A record waiting for its source to settle: ``waits_for`` is the connector's own words."""
    return f"{waits_for} PipesHub tries again after {_utc_time(retry_at_ms, now_ms)}."


def source_settling_gave_up(waits_for: str, max_wait_hours: float) -> str:
    return (
        f"{waits_for} It was still waiting {max_wait_hours:g} hours after it began, so PipesHub stopped trying. "
        "Reindex it after the next sync."
    )


def _ai_messages(model: str) -> dict[str, str]:
    unreachable = (
        f"The {model} didn't respond, so this file wasn't indexed. Reindex it in a few "
        "minutes; if it keeps failing, ask your admin to check the model in "
        "Workspace → AI Models."
    )
    return {
        "rate_limit": (
            f"The {model} is busy right now, so this file wasn't indexed. Reindex it in "
            "a few minutes."
        ),
        "quota_exceeded": (
            f"The {model}'s provider account is out of credit, so this file wasn't indexed. "
            "An admin can add credit with the provider or choose another model in "
            "Workspace → AI Models, then Reindex the file."
        ),
        "budget_exceeded": (
            f"The {model}'s usage limit has been reached, so this file wasn't indexed. It is tried "
            "again on its own; an admin can raise the limit or choose another model in "
            "Workspace → AI Models."
        ),
        "auth_error": (
            f"The {model} rejected PipesHub's API key, so this file wasn't indexed. An "
            "admin can update the key in Workspace → AI Models, then Reindex the file."
        ),
        "model_not_found": (
            f"The {model}'s provider couldn't find the model it names at its endpoint, so "
            "this file wasn't indexed. An admin can check the model name and endpoint in "
            "Workspace → AI Models, then Reindex the file."
        ),
        "access_blocked": (
            f"The {model}'s provider refused access to the model (model access, billing "
            "or account policy), so this file wasn't indexed. An admin can check the "
            "model's access in the provider's console, then Reindex the file."
        ),
        "permission_denied": (
            f"The {model}'s credentials work but aren't allowed to use the model, so this "
            "file wasn't indexed. An admin can grant them access to the model (on Bedrock, "
            "bedrock:InvokeModel and bedrock:InvokeModelWithResponseStream on the model or "
            "inference profile), then Reindex the file."
        ),
        "server_error": unreachable,
        "timeout": unreachable,
        "content_filter": (
            f"The {model} refused to process this file. Ask your admin to check the "
            "model's settings in Workspace → AI Models."
        ),
        "request_too_large": (
            f"This file has more text than the {model} can take in at once. Split it "
            "into smaller files and upload them."
        ),
        "invalid_request": (
            f"The {model} couldn't process this file's contents, so it wasn't indexed. "
            "Reindex it; if it keeps failing, ask your admin to check the model in "
            "Workspace → AI Models."
        ),
    }


def _ai_message(model: str, code: str) -> str:
    """Every AI failure gets an AI message; none reads as a damaged file."""
    messages = _ai_messages(model)
    return messages.get(code, messages["invalid_request"])


# Packages whose errors come from an AI provider rather than from PipesHub itself,
# each matched as a whole package ("openai" or "openai.x"). LangChain is listed
# per model integration: its vector-store integrations (langchain_qdrant, …)
# are storage. Google's AI SDKs are named exactly: googleapiclient errors come
# from connectors, not models.
_PROVIDER_MODULES = (
    "openai", "anthropic", "google.genai", "google.generativeai", "vertexai",
    "groq", "mistralai", "cohere", "litellm", "voyageai", "together", "fireworks",
    "ollama", "xai_sdk",
    "langchain_core.exceptions", "langchain_openai", "langchain_anthropic",
    "langchain_google_genai", "langchain_google_vertexai", "langchain_aws",
    "langchain_mistralai", "langchain_cohere", "langchain_ollama", "langchain_groq",
    "langchain_fireworks", "langchain_xai", "langchain_huggingface",
    "langchain_together", "langchain_voyageai", "langchain_community.chat_models",
    "langchain_community.embeddings", "langchain_community.llms",
)
# Plain HTTP clients. While a file is being processed, the outside services it
# calls over HTTP are AI models (table summaries, image checks); PipesHub's own
# services are reached through ServiceCallError or a database client instead.
_HTTP_CLIENT_MODULES = ("httpx", "aiohttp", "requests", "urllib3")
# Packages whose errors mean one of PipesHub's own stores was briefly unreachable.
_STORE_MODULES = (
    "neo4j", "arango", "qdrant_client", "redis", "aiokafka", "kafka", "pymongo",
    "motor", "opensearchpy", "grpc", "etcd3",
)
_CONTENT_ERRORS = (
    DocumentProcessingError, ExtractionError, ChunkingError, ProcessingError,
    BlockContainerValidationError,
)
_STORAGE_ERRORS = (VectorStoreError, RecordStatusUpdateError)
_EMBEDDING_ERRORS = (EmbeddingError, EmbeddingModelUnavailableError)
# Exception types libraries raise for a locked file, by module and class name (a bare name is not enough: jwt and nats
# also have an ``InvalidKeyError``). Only the type counts: an error's text can quote a file's name or content.
_PASSWORD_ERROR_TYPES = frozenset({
    "pypdf.errors.FileNotDecryptedError", "pypdf.errors.WrongPasswordError", "PyPDF2.errors.FileNotDecryptedError",
    "PyPDF2.errors.WrongPasswordError", "pikepdf._core.PasswordError", "pikepdf.PasswordError",
    "msoffcrypto.exceptions.InvalidKeyError", "msoffcrypto.exceptions.DecryptionError",
})
_TOO_LARGE_HINTS = ("file too large", "file is too large", "file size exceeds", "exceeds the maximum")
_TOO_LARGE_FOR_MODEL_HINTS = (
    "context length", "context_length", "maximum context", "too many tokens", "token limit",
    "context window",  # Azure OpenAI, MiniMax
    "string too long", "string_above_max_length",  # OpenAI, one message over its character limit
    "prompt is too long", "exceed context limit",  # Anthropic, Fireworks
    "maximum number of tokens allowed", "payload size exceeds",  # Gemini, by tokens and by bytes
    "input is too long",  # Bedrock
    "maximum prompt length",  # xAI
    "available context size", "exceed_context_size",  # llama.cpp, LM Studio
)


_TOO_LARGE_TYPE_NAMES = ("ContextWindow", "ContextLength", "ContextOverflow")


def _is_too_large_type(exc: BaseException) -> bool:
    return any(part in type(exc).__name__ for part in _TOO_LARGE_TYPE_NAMES)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 20:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _module(exc: BaseException) -> str:
    return type(exc).__module__ or ""


def _from(exc: BaseException, packages: tuple[str, ...]) -> bool:
    module = _module(exc)
    return any(module == package or module.startswith(package + ".") for package in packages)


def _ours(exc: BaseException) -> bool:
    return _module(exc).startswith("app.")


def _status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    # google-genai keeps the HTTP status on `code`; its `status` is a name like "UNAUTHENTICATED".
    code = getattr(exc, "code", None)
    if _from(exc, ("google.genai",)) and isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    # botocore's ClientError keeps the parsed response as a dict.
    if isinstance(response, dict):
        value = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        return value if isinstance(value, int) else None
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


# What Bedrock says when the key itself is wrong. All of them are HTTP 403, like
# a permission denial, and AWS words the three most common ones the same way.
_BEDROCK_CREDENTIAL_MARKERS = (
    "(unrecognizedclientexception)",
    "(invalidclienttokenid)",
    "(expiredtokenexception)",
    "(expiredtoken)",
    "(invalidsignatureexception)",
    "(signaturedoesnotmatch)",
    "(incompletesignature)",
    "security token included in the request is invalid",
    "security token included in the request is expired",
    "signature we calculated does not match",
)


def bedrock_access_denied_cause(exc: BaseException | None) -> str | None:
    """Why Bedrock refused a call: ``credentials``, ``account``, ``marketplace``,
    ``scp``, ``iam``, ``other``, or None when there is no exception to read.

    All of these are HTTP 403, but each has a different fix. ``credentials`` (an
    unknown, mistyped or expired key, secret or session token) is the caller's
    to re-enter. ``iam`` is fixed by the caller's policy. ``account`` (the model
    is not enabled for the AWS account) needs AWS Support; ``marketplace`` (the
    model's subscription failed, e.g. INVALID_PAYMENT_INSTRUMENT) needs billing
    fixed; ``scp`` needs the Organizations admin. An unrecognised denial is
    ``other`` so it is not mistaken for an IAM problem.
    """
    if exc is None:
        return None
    for current in _chain(exc):
        text = str(current).lower()
        if any(marker in text for marker in _BEDROCK_CREDENTIAL_MARKERS):
            return "credentials"
        if "not available for this account" in text:
            return "account"
        if "marketplace subscription" in text or "payment instrument" in text:
            return "marketplace"
        if "service control policy" in text:
            return "scp"
        if "not authorized to perform" in text or "(notauthorized)" in text:
            return "iam"
    return "other"


def _aws_error_code(exc: BaseException) -> str | None:
    """botocore's error code (``AccessDeniedException``, ``NotAuthorized``, ...)."""
    if not _from(exc, ("botocore",)):
        return None
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    code = error.get("Code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def _bad_request_code(exc: BaseException) -> str:
    text = str(exc).lower()
    return "request_too_large" if any(h in text for h in _TOO_LARGE_FOR_MODEL_HINTS) else "invalid_request"


def _current_answer(chain: Iterable[BaseException]) -> list[BaseException]:
    """The provider's errors, up to the latest one that holds a refusal's HTTP status. What follows it only wraps the
    same answer, or is the refusal of an earlier attempt, kept as the implicit context of the one made while handling it."""
    theirs: list[BaseException] = []
    for e in chain:
        if _ours(e):
            continue
        theirs.append(e)
        if (_status_code(e) or 0) >= 400:
            break
    return theirs


def _provider_code(chain: list[BaseException]) -> str:
    """How an AI call failed: by status code, then error type, then text.

    PipesHub's own errors are skipped: their messages carry counts ("45000
    chars") that read as status codes, and their status codes are ours.
    """
    theirs = _current_answer(chain)
    # A gateway's budget refusal is read from its body, whatever status it came with (400, 401, 402, 403 or 429
    # by gateway version), before any status advice that would blame the file or the settings.
    if chain and is_budget_refusal(chain[0]):
        return "budget_exceeded"
    for e in theirs:
        # Bedrock documents NotAuthorized, a missing permission, as HTTP 400,
        # which would otherwise read as a request the model could not process.
        if _aws_error_code(e) == "NotAuthorized":
            return "auth_error"
        status = _status_code(e)
        # An empty balance: OpenAI answers it 429 and Anthropic 400, and neither is fixed by waiting.
        if status in (400, 402, 429) and is_quota_exhausted(e):
            return "quota_exceeded"
        if status == 429:
            return "rate_limit"
        if status in (401, 403):
            return "auth_error"
        if status == 404:
            return "model_not_found"
        if status == 413:
            return "request_too_large"
        if status == 400:
            return "request_too_large" if _is_too_large_type(e) else _bad_request_code(e)
        if status == 422 and _bad_request_code(e) == "request_too_large":
            return "request_too_large"
        if status is not None and status >= 500:
            return "server_error"
    for e in theirs:
        name = type(e).__name__
        if "RateLimit" in name:
            return "quota_exceeded" if is_quota_exhausted(e) else "rate_limit"
        if "Authentication" in name or "PermissionDenied" in name:
            return "auth_error"
        if _is_too_large_type(e):
            return "request_too_large"
        if "BadRequest" in name:
            return _bad_request_code(e)
        if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "Timeout" in name:
            return "timeout"
        if isinstance(e, ConnectionError) or any(
            part in name for part in ("Connection", "ConnectError", "InternalServer", "ServiceUnavailable")
        ):
            return "server_error"
    for e in reversed(theirs):
        code, _ = classify_error(f"{type(e).__name__}: {e}")
        if code != "unknown":
            return code
    return "unknown"


# Bedrock refusals where the key is fine and something on the AWS side says no.
_BEDROCK_BLOCKED_CAUSES = frozenset({"account", "marketplace", "scp", "other"})


# bedrock-runtime operations PipesHub's chat and embedding models call. botocore
# stays out of _PROVIDER_MODULES: a connector's S3 ClientError is a store failure,
# and the operation name is what tells the two apart.
_BEDROCK_MODEL_OPERATIONS = frozenset(
    {"Converse", "ConverseStream", "InvokeModel", "InvokeModelWithResponseStream"}
)


def _bedrock_model_error(exc: BaseException) -> bool:
    """A botocore error raised by a Bedrock model call, which langchain_aws lets out unwrapped."""
    return _from(exc, ("botocore",)) and getattr(exc, "operation_name", None) in _BEDROCK_MODEL_OPERATIONS


def _ai_failure_code(chain: list[BaseException]) -> str:
    """`_provider_code`, except a Bedrock denial that is not a bad key.

    botocore answers those with the same 403 as a bad key, which reads as
    "rejected PipesHub's API key" and sends the admin to rotate a key that works.
    """
    code = _provider_code(chain)
    if code != "auth_error" or not any(_bedrock_model_error(e) for e in chain):
        return code
    cause = bedrock_access_denied_cause(chain[0])
    if cause == "iam":
        return "permission_denied"
    if cause in _BEDROCK_BLOCKED_CAUSES:
        return "access_blocked"
    return code


def provider_error_code(exc: BaseException) -> str:
    """`classify_error`'s code for an exception raised by an AI provider's SDK."""
    return _provider_code(list(_chain(exc)))


def provider_response_status(exc: BaseException) -> int | None:
    """The HTTP status of the response an AI provider sent, or ``None`` when no response arrived."""
    return next((status for e in _chain(exc) if not _ours(e) and (status := _status_code(e)) is not None), None)


def refused_as_too_large(exc: BaseException) -> bool:
    """Whether an AI provider refused the request for its size, as it would every time.

    Its answer has to say so, by status or by error type: the words alone can be a document's, quoted in another error.
    """
    if provider_error_code(exc) != "request_too_large":
        return False
    return provider_response_status(exc) in (400, 413, 422) or any(map(_is_too_large_type, _current_answer(_chain(exc))))


def enrichment_failed_reason(stage_reason: str | None) -> str:
    """What a searchable record shows when its classification failed. The stage's own reason can quote the document,
    so only the one written for people is passed on."""
    return ENRICHMENT_TOO_LARGE if stage_reason == ENRICHMENT_TOO_LARGE else ENRICHMENT_FAILED


def provider_denied_model(exc: BaseException) -> bool:
    """A gateway's 403 for a model this key may not call, or has no model by that name.

    LiteLLM marks it ``key_model_access_denied`` (``team_``, ``user_``, ``org_`` for the other scopes).
    """
    return any(
        not _ours(e) and str(getattr(e, "type", "") or "").endswith("model_access_denied") for e in _chain(exc)
    )


def _llm_not_configured(exc: BaseException) -> bool:
    try:
        from app.utils.llm import LLMNotConfiguredError
    except ImportError:  # pragma: no cover - llm.py always ships with the indexer
        return False
    return isinstance(exc, LLMNotConfiguredError)


def _llm_unavailable(exc: BaseException) -> bool:
    try:
        from app.utils.llm import LLMUnavailableError
    except ImportError:  # pragma: no cover - llm.py always ships with the indexer
        return False
    return isinstance(exc, LLMUnavailableError)


def _store_outage(chain: list[BaseException]) -> bool:
    return any(
        _from(e, _STORE_MODULES) or isinstance(e, (ServiceCallError, ConnectionError))
        for e in chain
    )


def _file_problem(chain: list[BaseException]) -> str | None:
    text = " ".join(str(e) for e in chain).lower()
    if any(isinstance(e, MemoryError) for e in chain) or any(h in text for h in _TOO_LARGE_HINTS):
        return FILE_TOO_LARGE
    if any(f"{type(e).__module__}.{type(e).__qualname__}" in _PASSWORD_ERROR_TYPES for e in chain):
        return PASSWORD_PROTECTED
    return None


def too_large_refusal(exc: BaseException | None) -> StorageRequestRejectedError | None:
    """The storage service's refusal of the record's content for its size, if that is what failed.

    Narrower than ``to_user_reason(exc) == FILE_TOO_LARGE``, which also covers
    running out of memory and parser messages about size.
    """
    if exc is None:
        return None
    return next(
        (e for e in _chain(exc) if isinstance(e, StorageRequestRejectedError) and e.too_large), None
    )


def to_user_reason(
    exc: BaseException | None,
    *,
    record: Mapping[str, object] | None = None,
    source: str | None = None,
) -> str:
    """The reason to store on a record that failed to index because of ``exc``.

    The outermost PipesHub error says what was being done (embedding, storing,
    reading the file); the errors under it say why. Checked in that order, so a
    processing timeout reads as a slow file and a storage timeout as an outage.

    Several reasons tell someone to upload the file again. For a ``record``
    synced by a connector they say what to do in ``source`` (the connector's
    name) instead, see ``for_synced_item``.
    """
    reason = _reason(exc)
    # Storage refused the file's indexed content for its size: the reason names the limit it gave.
    refusal = too_large_refusal(exc) if reason == FILE_TOO_LARGE else None
    limit = storage_limit(refusal.detail or str(refusal)) if refusal is not None else None
    if record is not None and record.get("origin") == OriginTypes.CONNECTOR.value:
        record_type = record.get("recordType")
        connector = record.get("connectorName")
        synced = for_synced_item(
            reason,
            record_type if isinstance(record_type, str) else None,
            source,
            connector if isinstance(connector, str) else None,
            has_indexed_copy=record.get("hasIndexedCopy") is True,
        )
        return f"{synced} PipesHub stores at most {limit} of indexed content for one item." if limit else synced
    return stored_content_too_large(limit) if refusal is not None else reason


def is_password_protected(exc: BaseException | None) -> bool:
    """Whether the file itself was found to need a password, which ends its indexing as
    ``PASSWORD_PROTECTED`` rather than ``FAILED``.

    Only the typed error counts, or the parsing service's PASSWORD_REQUIRED code.
    The wording of an error does not. A library's own error type can still give the reason (``_PASSWORD_ERROR_TYPES``)
    for a file nothing recognised as encrypted.
    """
    if exc is None:
        return False
    return any(
        isinstance(e, PasswordProtectedError)
        or getattr(e, "code", None) == ParseErrorCode.PASSWORD_REQUIRED
        for e in _chain(exc)
    )


def _reason(exc: BaseException | None) -> str:
    if exc is None:
        return GENERIC_FAILURE
    chain = list(_chain(exc))

    # The final text of a record whose worker was killed: the retry promised while it waited did not come, so this
    # is the second death (or the last attempt) and the advice is to make the file smaller.
    if is_retrying_death(exc):
        return PARSE_WORKER_OUT_OF_MEMORY

    # A wait for capacity, however it was wrapped, is not a fact about the file.
    if _waits_for_capacity(exc):
        return SERVER_TOO_BUSY

    for e in chain:
        # The source refused the item, and the connector said why in its own words.
        if isinstance(e, ApiCallError) and e.source_reason:
            return e.source_reason
        if isinstance(e, ApiCallError) and e.source_outage:
            return SOURCE_UNAVAILABLE
        if isinstance(e, PasswordProtectedError):
            return PASSWORD_PROTECTED
        # ParseError raised in-process, or ParsingClientError carrying the
        # parsing service's answer: the same code and details either way.
        if getattr(e, "code", None) == ParseErrorCode.UNSUPPORTED_FORMAT:
            details = getattr(e, "details", None) or {}
            return unsupported_file_type(details.get("extension"))
        # A file found damaged says why in its own words, ahead of the processing error
        # that wraps it in-process (which would read as a generic unreadable file).
        if getattr(e, "code", None) in (ParseErrorCode.PARSE_FAILED, ParseErrorCode.POD_MEMORY_TOO_SMALL):
            user_reason = (getattr(e, "details", None) or {}).get("user_reason")
            if isinstance(user_reason, str) and user_reason:
                return user_reason
        if isinstance(e, ProviderRateLimitedTooLongError):
            return str(e)
        if _llm_not_configured(e):
            return str(e)
        if e.args and isinstance(e.args[0], str) and e.args[0] in _STORED_AS_WRITTEN:
            return e.args[0]
        if isinstance(e, EmbeddingNotConfiguredError):
            return EMBEDDING_NOT_CONFIGURED
        if isinstance(e, EmbedderLabelMissingError):
            return INDEX_MODEL_LABEL_MISSING
        if isinstance(e, EmbedderMismatchError):
            return INDEX_BUILT_WITH_ANOTHER_MODEL
        if isinstance(e, MultimodalModelNotConfiguredError):
            return SCANNED_DOCUMENT_NEEDS_OCR
        if isinstance(e, AISettingsUnavailableError):
            return TEMPORARY_PROBLEM
        if isinstance(e, StorageRequestRejectedError):
            # Refused for what it is, not for when it was sent: not a temporary problem.
            return FILE_TOO_LARGE if e.too_large else GENERIC_FAILURE

    embedding = any(isinstance(e, _EMBEDDING_ERRORS) for e in chain)
    storage = any(isinstance(e, _STORAGE_ERRORS) for e in chain)
    content = any(isinstance(e, _CONTENT_ERRORS) for e in chain)
    provider = [i for i, e in enumerate(chain) if _from(e, _PROVIDER_MODULES) or _bedrock_model_error(e)]
    http = [i for i, e in enumerate(chain) if _from(e, _HTTP_CLIENT_MODULES)]

    if embedding:
        code = _ai_failure_code(chain)
        return _ai_messages("embedding model").get(code, EMBEDDING_UNAVAILABLE)

    # Storing a file means embedding it first, so a provider error under a
    # storage wrapper is the embedding model's.
    model = "embedding model" if storage else "AI model"
    if provider:
        return _ai_message(model, _ai_failure_code(chain[provider[0]:]))

    if storage:
        return TEMPORARY_PROBLEM

    if content:
        if _store_outage(chain):
            return TEMPORARY_PROBLEM
        if http:
            return _ai_message(model, _provider_code(chain[http[0]:]))
        if any(_llm_unavailable(e) for e in chain):  # the model's fault, never the file's
            return TEMPORARY_PROBLEM
        file_problem = _file_problem(chain)
        if file_problem:
            return file_problem
        if any(isinstance(e, (asyncio.TimeoutError, TimeoutError)) for e in chain) or any(
            "timed out" in str(e).lower() for e in chain if isinstance(e, _CONTENT_ERRORS)
        ):
            return PROCESSING_TIMED_OUT
        return UNREADABLE_FILE

    if _store_outage(chain) or http or isinstance(chain[-1], (asyncio.TimeoutError, TimeoutError)):
        return TEMPORARY_PROBLEM
    return _file_problem(chain) or GENERIC_FAILURE
