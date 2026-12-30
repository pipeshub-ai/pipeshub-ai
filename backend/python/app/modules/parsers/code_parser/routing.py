"""How a file on the code path is read.

A source file with a tree-sitter grammar goes to the code parser. Everything
else used to be parsed whole as Markdown, whatever it was: a 50 MB CSV export,
a lock file, a minified bundle. This module names the reader that fits instead,
or, for a file synced from a code repository, the reason it is skipped.

Pure functions, so the whole table is testable without a parser or a graph.
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass
from enum import Enum

from app.config import file_types
from app.config.constants.arangodb import ExtensionTypes
from app.modules.parsers.code_parser import engine
from app.modules.parsers.code_parser.file_role import (
    has_generator_header,
    is_generated_content,
    is_generated_file_name,
    is_minified_content,
)
from app.modules.parsers.code_parser.lang_config import config_for_extension
from app.modules.parsers.code_parser.secret_scan import MAX_SCAN_BYTES
from app.utils.user_errors import (
    BINARY_FILE_SKIPPED,
    GENERATED_FILE_SKIPPED,
    LFS_POINTER_SKIPPED,
    PUSHED_SOURCE_NOT_UTF8,
    pushed_source_file_too_large,
    text_file_too_large,
    unsupported_file_type,
)

__all__ = ["CodeFilePlan", "CodeFileRoute", "SkipCause", "has_grammar", "name_skip", "plan_code_file", "plan_reads_as_lines", "pushed_source_skip", "repository_skip", "repository_text_skip", "skipped_by_name"]


class CodeFileRoute(str, Enum):
    CODE = "code"
    DELIMITED = "delimited"
    STRUCTURED = "structured"
    TEXT = "text"
    SKIP = "skip"


class SkipCause(str, Enum):
    GENERATED = "generated"
    NO_PARSER = "no_parser"
    TOO_LARGE = "too_large"
    BINARY = "binary"
    LFS_POINTER = "lfs_pointer"


@dataclass(frozen=True)
class CodeFilePlan:
    route: CodeFileRoute
    # The language for CODE; the parser registry key for DELIMITED and STRUCTURED.
    parser: str | None = None
    # For CODE, the extension the grammar was chosen by. The parsing service
    # picks its parser from an extension, and the record's own may disagree
    # with its name or be missing.
    extension: str | None = None
    skip_cause: SkipCause | None = None
    # Stored on the record and shown to people, so written for them.
    skip_reason: str | None = None
    # CODE: a generated file the connector indexes for code navigation only (parsed and linked, not embedded or classified).
    symbols_only: bool = False
    # SKIP GENERATED of a file that would be symbols-only were generated code kept: the caller may ask the switch and plan again.
    generated_candidate: bool = False


_DELIMITED = {
    ExtensionTypes.CSV.value: ExtensionTypes.CSV.value,
    ExtensionTypes.TSV.value: ExtensionTypes.TSV.value,
}
_STRUCTURED = {
    ExtensionTypes.JSON.value: ExtensionTypes.JSON.value,
    ExtensionTypes.YAML.value: ExtensionTypes.YAML.value,
    ExtensionTypes.YML.value: ExtensionTypes.YAML.value,
}
# One record per line: the JSON parser rejects them and as prose they are noise.
_DATA_WITHOUT_A_PARSER = frozenset({"ndjson", "jsonl"})

# A Git LFS pointer: the repo stores this stub in place of the file (P-9).
_LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1\n"
_LFS_POINTER_MAX_BYTES = 1024

# What git reads to call a file binary.
_BINARY_SNIFF_BYTES = 8000
# UTF-16 and UTF-32 text is full of NUL bytes and still decodes.
_WIDE_TEXT_BOMS = (
    codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE,
)


def _extension(file_name: str | None) -> str:
    base = (file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    _, dot, ext = base.rpartition(".")
    return ext.lower() if dot else ""


def _declared_extension(extension: str | None) -> str:
    ext = (extension or "").lower().lstrip(".")
    return "" if ext == "unknown" else ext


def _looks_binary(content: bytes) -> bool:
    head = content[:_BINARY_SNIFF_BYTES]
    return not head.startswith(_WIDE_TEXT_BOMS) and b"\x00" in head


def _skip(cause: SkipCause, reason: str) -> CodeFilePlan:
    return CodeFilePlan(CodeFileRoute.SKIP, skip_cause=cause, skip_reason=reason)


def plan_code_file(
    record_name: str,
    file_path: str | None,
    extension: str | None,
    content: bytes,
    *,
    repository_file: bool,
    repository_connector: bool = False,
    generated_ok: bool = False,
    generated_role: bool = False,
) -> CodeFilePlan:
    """Pick the reader for one file on the code path, or the reason to skip it.

    *repository_file* is True for a file a connector synced out of a code
    repository (a ``CODE_FILE`` record). Only those are filtered: generated
    files (by name, or by minified or generator-marked content), data dumps with no parser and binary content are skipped, and the
    text fallback is held to the code size limit. A source file someone
    uploaded keeps what it had before, the code parser's own size limit and an
    unlimited text fallback.

    CSV, TSV, JSON and YAML go to the parsers an upload of that type gets, with
    those parsers' own limits and nothing added here.

    *repository_connector* is True for any file of a repository connector, including one its connector files as a plain ``FILE``
    (a pushed repository): an LFS pointer is a stand-in for the file, not its content, and is refused for those as it is for
    a ``CODE_FILE``. Nothing else in the plan depends on it.

    A repository file with a generator header, or whose connector gave it the generated role (*generated_role*), is skipped
    as generated unless *generated_ok*; then a file with a grammar is planned CODE with ``symbols_only``. A minified body and
    a lock file, bundle, map or snapshot name are skipped either way.
    """
    path = file_path or record_name
    if (repository_file or repository_connector) and len(content) <= _LFS_POINTER_MAX_BYTES \
            and content.startswith(_LFS_POINTER_PREFIX):
        return _skip(SkipCause.LFS_POINTER, LFS_POINTER_SKIPPED)
    declared = _declared_extension(extension)
    # The file's own name decides before the extension the record declares.
    candidates = (_extension(record_name), _extension(path), declared)
    grammar = next(
        ((ext, cfg) for ext in candidates if ext and (cfg := config_for_extension(ext))), None
    )
    symbols_only = False
    if repository_file and (
        is_generated_file_name(record_name) or is_generated_file_name(path)
        or is_minified_content(content, record_name, path, f".{declared}")
    ):
        return _skip(SkipCause.GENERATED, GENERATED_FILE_SKIPPED)
    if repository_file and (generated_role or has_generator_header(content)):
        if not (generated_ok and grammar):
            # A file with no grammar has no symbols to keep: it is skipped as generated whatever the switch.
            return CodeFilePlan(
                CodeFileRoute.SKIP, skip_cause=SkipCause.GENERATED, skip_reason=GENERATED_FILE_SKIPPED,
                generated_candidate=grammar is not None,
            )
        symbols_only = True

    size = len(content)
    limit = engine.MAX_FILE_SIZE_BYTES
    too_large = text_file_too_large(size, limit, repository_file=repository_file)
    if grammar:
        if size > limit:
            return _skip(SkipCause.TOO_LARGE, too_large)
        grammar_extension, cfg = grammar
        return CodeFilePlan(CodeFileRoute.CODE, parser=cfg.name, extension=grammar_extension, symbols_only=symbols_only)

    lines = next(
        ((e, lang) for e in candidates if e and (lang := file_types.CODE_LANGUAGE_BY_EXTENSION.get(e))), None
    )
    if lines and repository_file:
        if size > limit:
            return _skip(SkipCause.TOO_LARGE, too_large)
        if _looks_binary(content):
            return _skip(SkipCause.BINARY, BINARY_FILE_SKIPPED)
        return CodeFilePlan(CodeFileRoute.CODE, parser=lines[1], extension=lines[0])

    ext = next((ext for ext in candidates if ext), "")
    if ext in _DELIMITED:
        return CodeFilePlan(CodeFileRoute.DELIMITED, parser=_DELIMITED[ext])
    if ext in _STRUCTURED:
        return CodeFilePlan(CodeFileRoute.STRUCTURED, parser=_STRUCTURED[ext])
    if not repository_file:
        return CodeFilePlan(CodeFileRoute.TEXT)
    if ext in _DATA_WITHOUT_A_PARSER:
        return _skip(SkipCause.NO_PARSER, unsupported_file_type(ext))
    return repository_text_skip(content) or CodeFilePlan(CodeFileRoute.TEXT)


def name_skip(record_name: str | None, file_path: str | None = None) -> CodeFilePlan | None:
    """The skip a repository file gets from its name alone (a lock file, a minified bundle, a line-delimited data file), else None."""
    name = record_name or ""
    if is_generated_file_name(name) or (file_path and is_generated_file_name(file_path)):
        return _skip(SkipCause.GENERATED, GENERATED_FILE_SKIPPED)
    ext = _extension(name)
    if ext in _DATA_WITHOUT_A_PARSER:
        return _skip(SkipCause.NO_PARSER, unsupported_file_type(ext))
    return None


def has_grammar(record_name: str | None, *extensions: str | None) -> bool:
    """Whether the code route parses this file with a tree-sitter grammar, by its name or any of the extensions given.

    The one question the repository lines route asks about code: a language the registry knows without a grammar (read as line
    spans, or as text) is not code here, so this does not depend on which languages exist.
    """
    candidates = (_extension(record_name), *(_declared_extension(e) for e in extensions))
    return any(ext and config_for_extension(ext) is not None for ext in candidates)


def plan_reads_as_lines(record_name: str | None, *extensions: str | None) -> bool:
    """Whether the code route reads a repository file of this name as data or text (its lines), not as code.

    It asks the planner itself, so a language with a grammar, one read as line spans, or any the registry adds later is code
    here exactly when the code route says so.
    """
    declared = next((e for e in extensions if e), None)
    plan = plan_code_file(record_name or "", None, declared, b"x\n", repository_file=True)
    return plan.route in (CodeFileRoute.STRUCTURED, CodeFileRoute.TEXT)


def repository_skip(record_name: str | None, file_path: str | None, content: bytes) -> CodeFilePlan | None:
    """Every skip a repository file read as lines gets, as the code route gives it: by name, an LFS pointer, generated content,
    over the size limit, or binary."""
    if (skip := name_skip(record_name, file_path)) is not None:
        return skip
    if len(content) <= _LFS_POINTER_MAX_BYTES and content.startswith(_LFS_POINTER_PREFIX):
        return _skip(SkipCause.LFS_POINTER, LFS_POINTER_SKIPPED)
    if is_generated_content(content, record_name, file_path):
        return _skip(SkipCause.GENERATED, GENERATED_FILE_SKIPPED)
    return repository_text_skip(content)


def skipped_by_name(record_name: str | None) -> bool:
    """Whether a repository file is skipped by its name alone."""
    return name_skip(record_name) is not None


def pushed_source_skip(content: bytes) -> CodeFilePlan | None:
    """The skip for a pushed source file a text, data or source reader would take: over the code size limit, or with a
    NUL byte anywhere. The secret scan reads UTF-8, and what it cannot read must not be indexed (UTF-16 and UTF-32
    text always has a NUL). The limit never passes what the scan takes."""
    limit = min(engine.MAX_FILE_SIZE_BYTES, MAX_SCAN_BYTES)
    if len(content) > limit:
        return _skip(SkipCause.TOO_LARGE, pushed_source_file_too_large(limit))
    return _skip(SkipCause.BINARY, PUSHED_SOURCE_NOT_UTF8) if b"\x00" in content else None


def repository_text_skip(content: bytes) -> CodeFilePlan | None:
    """The skip for a repository file read as text that is over the code size limit or binary, else None.

    The text fallback applies it, and so does a data file (JSON, YAML) a repository indexes as its own lines.
    """
    size = len(content)
    limit = engine.MAX_FILE_SIZE_BYTES
    if size > limit:
        return _skip(SkipCause.TOO_LARGE, text_file_too_large(size, limit, repository_file=True))
    if _looks_binary(content):
        return _skip(SkipCause.BINARY, BINARY_FILE_SKIPPED)
    return None
