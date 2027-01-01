"""search_code: find code by an identifier, or by exact text or a regex in file bodies (A-9).

Identifier search is the symbol index (``nameFolded``), exact and indexed.
Text search reads the stored source of files and matches it exactly. With a
path, it reads the files the path selects. Without one, the vector store's
lexical index proposes the files holding the pattern's rarest whole word, and
the result says whether that proposal can have missed a match (``complete``).
"""
from __future__ import annotations

import asyncio
import logging
import re
import re._parser as sre_parse
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import regex

from app.agents.agent_loop.public_error import public_error
from app.config.constants.arangodb import Connectors
from app.modules.artifacts.reader import record_artifact_reader
from app.modules.code_graph.version import EMBED_UNITS_VERSION
from app.modules.indexing.class_units_backfill import FLAG_PREFIX
from app.modules.parsers.code_parser.file_role import generated_source
from app.modules.retrieval.lexical_search import LexicalSearchUnavailableError
from app.utils.exact_text_index import (
    INDEX_CANDIDATE_CHUNKS,
    _word_specificity,
    anchor_words,
)
from app.utils.grep_lines import (
    LINE_MATCH_TIMEOUT_SECS,
    MAX_LINE_TIMEOUTS,
    search_line,
)

from .neighbours import page_note
from .ops import (
    _BLOCKS,
    _RECORDS,
    GENERATED_ROLE,
    TEST_ROLE,
    RecordAccess,
    SymbolRef,
    _readable_only,
    _repo_matches,
    _text_records_for_path,
    _unwrap,
    attach_file_paths,
    get_record_roles,
    indexing_behind,
    name_repos_of_shared_paths,
    repo_names,
    symbols_only_in_scope,
)
from .query import files_by_pattern, path_matches
from .read import _outer_spans
from .repos import repo_not_found_message
from .results import UNTRUSTED_NOTE, saw_commit
from .semantic import _repo_groups
from .text_lines import text_lines_of

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.utils.exact_text_index import LexicalSearcher

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_SEARCH_LIMIT", "SEARCH_MODES", "search_code_impl"]

SEARCH_MODES = ("identifier", "text", "regex", "external")
DEFAULT_SEARCH_LIMIT = 50
MAX_SEARCH_LIMIT = 200
# Blocks an external search reads before the name narrows them; the cap is reported, never silent.
_EXTERNAL_ROWS = 2000
# What follows a module in a longer specifier: `django.db` -> `django.db.models`, `lodash` -> `lodash/fp`,
# `tokio` -> `tokio::sync` (Rust), `Illuminate\Http` -> `Illuminate\Http\Request` (PHP); neither occurs in a
# Python or JS specifier.
_SUBMODULE_SEPARATORS = (".", "/", "::", "\\")
# Files whose source a text search reads, and how many at once: each is a
# blob fetch (~3 ms), and repeat scans are served from the line cache below.
# The cap is reported, never applied silently.
_TEXT_SEARCH_FILES = 1000
# Paths a text search lists before reading: key and path only, so a whole repo's
# list is cheap, and its data and locale files cannot crowd its code out of the cap.
_TEXT_SCAN_LIMIT = 20000
_IDENTIFIER_ROWS = 400
_BLOB_CONCURRENCY = 8
# The line matching of a text search, off the event loop. Its own two threads, not the loop's default pool, which the worker's
# DNS and storage calls share: a match holds its thread throughout, and more than two add no speed under the GIL.
_MATCH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="codegraph-grep")
# A file's lines by (virtual record id, record update time): a repo's text is
# scanned again and again (every caller list scans it for unlinked call sites),
# and a blob fetch is the whole cost. Only indexed records go in, so a reindex,
# which moves the record off COMPLETED first, never serves the old text.
# shortcut: one process-local LRU bounded by characters; move to a shared cache if workers multiply.
_LINE_CACHE: OrderedDict[tuple[str, Any], list[tuple[int, str]]] = OrderedDict()
_LINE_CACHE_CHARS = 64_000_000
_line_cache_size = 0
# A model-written regex runs in-process; these bound what one can cost.
_MAX_PATTERN = 200
_MAX_LINE = 1000
# One search's line matching, from when it gets its thread; each line has its own limit too (LINE_MATCH_TIMEOUT_SECS).
_MATCH_SECS = 10.0
# A quantified group that is itself quantified, e.g. (a+)+ -- the classic
# catastrophic-backtracking shape. Only an early, clear refusal: other shapes
# are as costly, and the time limits are what bound them.
_NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*][^()]*\)\s*[+*{]")
# The items a pattern may come to with its repeat counts multiplied out: ``regex`` can build a state per repetition,
# and compiling has no time limit.
_MAX_PATTERN_ITEMS = 5000
_REPEATS = (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT, sre_parse.POSSESSIVE_REPEAT)
_REPEATS_TOO_MUCH = "the regex's repeat counts are too large; use smaller ones, or * or +"
# Group 1: what holds a brace or bracket that is not plain text (a named character, an escape, a comment, a set, a repeat count).
# Group 2: a flag that turns verbose mode on. What follows one has other rules (``# [`` is a comment there, not a set).
_BRACE = re.compile(
    r"(\\N\{[^}]*\}|\\.|\(\?#(?:\\.|[^)\\])*\)|\[\^?\]?(?:\\.|[^\]\\])*\]|\{(?:\d+(?:,\d*)?|,\d*)\})"
    r"|(\(\?[aiLmsu]*x)|\{", re.DOTALL)
_NO_VERBOSE = "verbose mode, the regex flag (?x), is not supported; write the regex without it, spaces and comments left out"
_TOO_SLOW = ("Matching the pattern took too long, so some lines were not checked; use a simpler pattern or a "
             "narrower `path`.")
_RECORD_FIELDS = ["_key", "orgId", "connectorId", "recordGroupId", "virtualRecordId",
                  "updatedAtTimestamp", "indexingStatus", "connectorName", "externalRecordId", "recordType"]
_NEEDS_PATH = ("Text and regex search without `path` need the keyword index, which is not "
               "available here. Give `path`: a directory ('src/'), a file or a glob ('src/**/*.py').")
_READ_IN_FULL = "Give `path` to read a directory in full."
_REPO_CONNECTOR = Connectors.LOCAL_REPO.value
_UNINDEXED_FILLER = ("Short spans outside function bodies (imports, short assignments and comments, class "
                     "header lines) of files indexed before they were added to the keyword index aren't in "
                     "it yet.")


_GENERATED_NOTE = ("Matches marked `generated` are machine-written (e.g. gRPC stubs) and listed last; "
                   "edit their source (`generated_from`) instead.")


def _line_matcher(pattern: str) -> regex.Pattern[str]:
    """``pattern``, valid for ``re`` and not verbose, compiled by ``regex``: its searches take a time limit and can release the GIL.

    ``regex`` reads a brace after a character as fuzzy matching (``"{e}`` is a quote with any errors), where ``re``
    reads plain text, which source code is full of: such a brace is escaped, so the pattern means what it did."""
    return regex.compile(_BRACE.sub(lambda m: m.group(1) or m.group(2) or r"\{", pattern))


def _is_verbose(pattern: str) -> bool:
    """Whether ``pattern`` turns verbose mode on, for all of it or for a group."""
    return any(m.group(2) for m in _BRACE.finditer(pattern))


def _pattern_items(node: Any) -> int:  # noqa: ANN401 - a parsed pattern, or the argument of one of its items
    """How many items a parsed pattern comes to with its repeat counts, nested ones too, multiplied out."""
    if isinstance(node, sre_parse.SubPattern):
        items = 0
        for op, arg in node:
            if op in _REPEATS:
                low, high, body = arg
                times = low if high == sre_parse.MAXREPEAT else high
                items += max(1, times) * max(1, _pattern_items(body))
            else:
                items += 1 + _pattern_items(arg)
        return items
    return sum(map(_pattern_items, node)) if isinstance(node, (tuple, list)) else 0


async def search_code_impl(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - the arguments of ``_search_code``
    """``_search_code``, with a note when a match is from generated code (told only when it applies)."""
    out = await _search_code(**kwargs)
    if isinstance(out, dict) and any(isinstance(m, dict) and m.get("generated") for m in out.get("matches") or ()):
        out["note"] = " ".join(filter(None, (out.get("note"), _GENERATED_NOTE)))
    return out


async def _search_code(
    *,
    graph_provider: IGraphDBProvider,
    blob_store: BlobStorage,
    connector_id: str,
    org_id: str,
    user_id: str,
    pattern: str,
    mode: str = "identifier",
    path: str | None = None,
    repo: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
    include_tests: bool = False,
    max_limit: int = MAX_SEARCH_LIMIT,
    name: str | None = None,
    retrieval_service: LexicalSearcher | None = None,
) -> dict[str, Any]:
    """``max_limit`` lifts the cap on ``limit`` for in-process callers that filter the
    matches themselves; a model's request is held to MAX_SEARCH_LIMIT. ``name`` narrows
    ``mode="external"`` to one name of the module ``pattern`` names."""
    pattern = (pattern or "").strip()
    if not pattern:
        return public_error("pattern is required")
    if mode not in SEARCH_MODES:
        return public_error(f"mode must be one of {', '.join(SEARCH_MODES)}")
    limit = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), max_limit))
    access = RecordAccess(graph_provider, org_id, user_id)
    if mode == "identifier":
        out = await _by_identifier(graph_provider, org_id, connector_id, pattern, path, repo,
                                   limit, include_tests=include_tests, access=access)
        if out["matches"] or blob_store is None or len(pattern) > _MAX_PATTERN:
            return out
        # Models send grep lines (`foo(x)`, `self.foo = 1`) as names; their text matches beat an empty answer.
        matcher = _line_matcher(re.escape(pattern))
        if path:
            text = await _by_text(graph_provider, blob_store, org_id, connector_id, matcher, "text", path,
                                  repo, limit, include_tests=include_tests, access=access)
        else:
            text = await _by_index(graph_provider, retrieval_service, blob_store, org_id, user_id, connector_id,
                                   matcher, "text", repo, limit, include_tests=include_tests, access=access)
        if not text.get("matches"):
            if text.get("truncated") and "error" not in text:
                # The text search stopped short (time, or a file cap), so its finding nothing is no proof.
                out["truncated"] = True
                out["note"] = " ".join(filter(None, (out.get("note"), text.get("note"))))
            return out
        text["note"] = " ".join(filter(None, (
            "No definition has that name; these are text matches for the pattern.", text.get("note"))))
        return text
    if mode == "external":
        return await _by_external(graph_provider, org_id, connector_id, pattern, (name or "").strip() or None,
                                  path, repo, limit, include_tests=include_tests, access=access)
    if len(pattern) > _MAX_PATTERN:
        return public_error(f"pattern is longer than {_MAX_PATTERN} characters")
    if mode == "regex":
        if _NESTED_QUANTIFIER.search(pattern):
            return public_error("nested quantifiers like (a+)+ are not allowed; simplify the regex")
        try:
            if _pattern_items(sre_parse.parse(pattern)) > _MAX_PATTERN_ITEMS:  # parsing does not expand a repeat
                return public_error(_REPEATS_TOO_MUCH)
            re.compile(pattern)  # decides what is valid, and words the error
            if _is_verbose(pattern):
                return public_error(_NO_VERBOSE)
            matcher = _line_matcher(pattern)
        except OverflowError:  # a count past what ``re`` can hold
            return public_error(_REPEATS_TOO_MUCH)
        except (re.error, regex.error) as exc:
            return {"error": f"invalid regex: {exc}"}
    else:
        matcher = _line_matcher(re.escape(pattern))
    if blob_store is None:
        return {"error": "Blob storage is not available."}
    if not path:
        return await _by_index(graph_provider, retrieval_service, blob_store, org_id, user_id, connector_id,
                               matcher, mode, repo, limit, include_tests=include_tests, access=access)
    return await _by_text(graph_provider, blob_store, org_id, connector_id, matcher, mode, path,
                          repo, limit, include_tests=include_tests, access=access)


async def _by_identifier(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, name: str, path: str | None,
    repo: str | None, limit: int, *, include_tests: bool, access: RecordAccess,
) -> dict[str, Any]:
    """Every definition named ``name`` (case-insensitive), exactly, from the index."""
    bare = _identifier_name(name)
    folded = {"orgId": org_id, "connectorId": connector_id, "nameFolded": bare.lower()}
    # The name as typed is read on its own first: the case-insensitive read stops at _IDENTIFIER_ROWS, and
    # ``Disposable`` must not be lost past hundreds of ``disposable`` fields. Same index, one more filter.
    exact = await graph_provider.get_documents_paginated(
        collection=_BLOCKS, limit=_IDENTIFIER_ROWS, filters={**folded, "name": bare}, sort_field="_key",
        raise_on_error=True,
    )
    rows = await graph_provider.get_documents_paginated(
        collection=_BLOCKS,
        limit=_IDENTIFIER_ROWS,
        filters=folded,
        sort_field="_key",
        raise_on_error=True,
    )
    seen = {r.get("_key") for r in exact or []}
    blocks = [r for r in [*(exact or []), *(r for r in rows or [] if r.get("_key") not in seen)]
              if r.get("orgId") == org_id]
    if repo:
        names = await repo_names(graph_provider, org_id, (b.get("recordGroupId") for b in blocks))
        blocks = [b for b in blocks if _repo_matches(repo, b.get("recordGroupId"), names)]
    blocks, hidden = await _in_scope(graph_provider, org_id, blocks, path,
                                     include_tests=include_tests, access=access)
    # The name as typed before its other cases, so a page of ``limit`` keeps the exact one (``Disposable`` among
    # hundreds of ``disposable`` fields), hand-written before generated code; file order holds within each, the sort being stable.
    blocks.sort(key=lambda b: (b.get("name") != bare, bool(b.get("generated"))))
    out: dict[str, Any] = {
        "mode": "identifier",
        "connector_id": connector_id,
        "matches": [SymbolRef.from_block(b) for b in blocks[:limit]],
        "total": len(blocks),
        "truncated": len(blocks) > limit or len(rows or []) >= _IDENTIFIER_ROWS,
    }
    if hidden:
        out["hidden_tests"] = hidden
    if not blocks:
        out["hint"] = ("No definition has that name. For text inside bodies (a string, a "
                       "call site), use mode='text'.")
    return out


_GREP_KEYWORD = re.compile(r"^(?:async\s+def|def|class)\s+")
# Up to the call's ``(``; C++ ``operator()`` keeps its own parentheses, being stored under that name.
_UP_TO_CALL = re.compile(r"(?:operator\(\)|[^(])*")


def _identifier_name(pattern: str) -> str:
    """The name in a grep-style pattern: ``def foo(x):``, ``class Foo:``, ``self.foo(``, ``mod:Foo``, ``a.b.foo``."""
    name = _UP_TO_CALL.match(_GREP_KEYWORD.sub("", pattern)).group().strip().rstrip(":").strip()
    # The last dotted part, so ``self.`` / ``cls.`` and module prefixes go too.
    return name.rsplit(":", 1)[-1].rsplit(".", 1)[-1]


async def _in_scope(
    graph_provider: IGraphDBProvider, org_id: str, blocks: list[dict[str, Any]], path: str | None,
    *, include_tests: bool, access: RecordAccess,
) -> tuple[list[dict[str, Any]], int]:
    """The blocks the caller may read, under *path*, tests left out unless asked, in file order,
    with their paths and generated code marked: ``(blocks, test files left out)``."""
    blocks = await _readable_only(access, blocks)
    hidden = 0
    roles = await get_record_roles(graph_provider, org_id, {b.get("recordId") for b in blocks if b.get("recordId")})
    if not include_tests:
        kept = [b for b in blocks if roles.get(b.get("recordId")) != TEST_ROLE]
        hidden = len({b.get("recordId") for b in blocks} - {b.get("recordId") for b in kept})
        blocks = kept
    await attach_file_paths(graph_provider, org_id, blocks)
    for b in blocks:
        if roles.get(b.get("recordId")) == GENERATED_ROLE:
            _mark_generated(b, b.get("filePath") or "")
    if path:
        blocks = [b for b in blocks if path_matches(b.get("filePath") or "", path)]
    blocks.sort(key=lambda b: (b.get("filePath") or "", b.get("startLine") or 0))
    return blocks, hidden


def _mark_generated(target: dict[str, Any], file_path: str, head: bytes | None = None, *, snake: bool = False) -> None:
    """Mark a result from a generated file, with the schema it was written from when that can be told."""
    names = ("generated", "generated_from", "generated_from_inferred") if snake else ("generated", "generatedFrom", "generatedFromInferred")
    target[names[0]] = True
    if (found := generated_source(file_path, head)) is not None:
        target[names[1]] = found[0]
        if found[1]:
            target[names[2]] = True


def _external_ref_matches(ref: str, module: str, name: str | None) -> bool:
    """Whether `specifier:name` (the specifier may hold a colon, `node:fs`) is *module* or one of its
    submodules and, given *name*, is that name, one of its members, or reached through a binding."""
    specifier, _, ref_name = ref.rpartition(":")
    if specifier != module and not specifier.startswith(tuple(module + s for s in _SUBMODULE_SEPARATORS)):
        return False
    return name is None or ref_name == name or ref_name.startswith(f"{name}.") or ref_name.endswith(f".{name}")


async def _by_external(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, module: str, name: str | None,
    path: str | None, repo: str | None, limit: int, *, include_tests: bool, access: RecordAccess,
) -> dict[str, Any]:
    """Blocks calling into an external *module* (or its *name*), from the refs the edge build wrote."""
    groups = None
    if repo:
        # In the query, so other repos' callers cannot use up the row cap.
        groups = await _repo_groups(graph_provider, org_id, connector_id, repo)
        if not groups:
            return {"error": repo_not_found_message(repo)}
    # One row past the cap tells "exactly the cap" from "more than the cap".
    rows = await graph_provider.find_blocks_by_external_ref_prefix(
        org_id=org_id, connector_id=connector_id, limit=_EXTERNAL_ROWS + 1, raise_on_error=True,
        prefixes=[module + s for s in (":", *_SUBMODULE_SEPARATORS)], record_group_ids=groups,
    ) or []
    capped = len(rows) > _EXTERNAL_ROWS
    blocks = []
    for row in rows[:_EXTERNAL_ROWS]:
        refs = [r for r in row.get("externalRefs") or () if _external_ref_matches(r, module, name)]
        if refs:
            blocks.append({**row, "externalRefs": refs})
    blocks, hidden = await _in_scope(graph_provider, org_id, blocks, path,
                                     include_tests=include_tests, access=access)
    blocks.sort(key=lambda b: bool(b.get("generated")))  # hand-written callers first, file order within each (a stable sort)
    out: dict[str, Any] = {
        "mode": "external",
        "connector_id": connector_id,
        "module": module,
        **({"name": name} if name else {}),
        "matches": [{**SymbolRef.from_block(b), "external_refs": b["externalRefs"]} for b in blocks[:limit]],
        "total": len(blocks),
        "truncated": len(blocks) > limit or capped,
    }
    if hidden:
        out["hidden_tests"] = hidden
    if not blocks:
        out["hint"] = _no_external_callers_hint(name, capped=capped, hidden=bool(hidden))
    return out


def _no_external_callers_hint(name: str | None, *, capped: bool, hidden: bool) -> str:
    """Why an external search found nothing, so an empty answer is not read as "the library is unused"."""
    target = f"`{name}` of that module" if name else "that module"
    reasons = [f"No block you can read calls {target} through an import"
               + (f" among the first {_EXTERNAL_ROWS} blocks calling into the module; narrow `repo` or `path`"
                  if capped else "") + "."]
    if hidden:
        reasons.append("Test files were left out; set include_tests to search them.")
    reasons.append("Library calls are recorded per block at edge build from the file's imports; a call on an "
                   "untyped value (`resp.json()`) names no module. For call sites by text, use mode='text' "
                   "with a `path`.")
    return " ".join(reasons)


async def _by_text(
    graph_provider: IGraphDBProvider, blob_store: BlobStorage, org_id: str, connector_id: str,
    matcher: regex.Pattern[str], mode: str, path: str, repo: str | None, limit: int,
    *, include_tests: bool, access: RecordAccess,
) -> dict[str, Any]:
    """Lines matching ``matcher`` in the stored source of the files ``path`` selects."""
    asked = path
    path, paths, records, scan_capped, commits = await _scoped_files(
        graph_provider, org_id, connector_id, path, repo, access)
    if not records:
        return {"error": await _missing_path_message(graph_provider, org_id, connector_id, asked, repo, access),
                **({"truncated": True} if scan_capped else {})}
    grep = await _grep(graph_provider, blob_store, org_id, matcher, paths, records, include_tests=include_tests)
    await grep.note_shown(graph_provider, org_id, limit, commits)
    out = grep.result(mode, connector_id, limit, capped=scan_capped)
    if grep.files_capped or scan_capped:
        out["note"] = " ".join(filter(None, (f"Only the first {_TEXT_SEARCH_FILES} files under {path!r} were read, so "
                                             "a match may be missing; narrow `path` to search the rest.", out.get("note"))))
    if not grep.complete:
        out["note"] = " ".join(filter(None, (_TOO_SLOW, out.get("note"))))
    if path != asked:
        out["path"] = path
    return out


async def _by_index(
    graph_provider: IGraphDBProvider, retrieval_service: LexicalSearcher | None, blob_store: BlobStorage,
    org_id: str, user_id: str, connector_id: str, matcher: regex.Pattern[str], mode: str, repo: str | None,
    limit: int, *, include_tests: bool, access: RecordAccess,
) -> dict[str, Any]:
    """Lines matching ``matcher`` in the files the lexical index proposes, with whether any can be missing."""
    if retrieval_service is None:
        return public_error(_NEEDS_PATH)
    lookup = _lookup_word(matcher.pattern)
    if lookup is None:
        return public_error("The pattern has no whole word to look up in the keyword index, so it "
                            "needs `path`: a directory ('src/'), a file or a glob ('src/**/*.py').")
    word, whole = lookup
    groups = None
    if repo:
        groups = set(await _repo_groups(graph_provider, org_id, connector_id, repo))
        if not groups:
            return {"error": repo_not_found_message(repo)}
    try:
        vrids, partial = await _lexical_candidates(retrieval_service, word, user_id, org_id, connector_id)
    except LexicalSearchUnavailableError:
        return public_error(_NEEDS_PATH)
    paths, records, commits = await _records_holding(graph_provider, org_id, connector_id, vrids, groups, access)
    grep = await _grep(graph_provider, blob_store, org_id, matcher, paths, records, include_tests=include_tests)
    await grep.note_shown(graph_provider, org_id, limit, commits)
    out = grep.result(mode, connector_id, limit)
    # Residue units put every line holding a word in the index, but files indexed before them gain theirs
    # only from the backfill: until it is done, a missing line in such a file proves nothing.
    reasons = [] if await _residue_backfilled(retrieval_service) else [_UNINDEXED_FILLER]
    if await indexing_behind(graph_provider, org_id, connector_id, groups):
        reasons.append("Some files here are synced but not indexed yet (or failed to index), so the keyword "
                       "index doesn't hold them.")
    if await symbols_only_in_scope(graph_provider, org_id, connector_id, groups):
        reasons.append("Generated files here are indexed for code navigation only, so the keyword index doesn't hold them.")
    if partial:
        reasons.append(partial)
    if not whole:
        reasons.append(f"The index finds whole words, and {word!r} can be part of a longer word.")
    if grep.files_capped:
        reasons.append(f"Only {_TEXT_SEARCH_FILES} of the files it proposed were read.")
    if grep.unreadable:
        reasons.append("Some files it proposed could not be read.")
    if not grep.complete:
        reasons.append(_TOO_SLOW)
    out["candidates"] = len(records)
    out["complete"] = not reasons
    if reasons:
        out["note"] = " ".join(filter(None, [*reasons, "A match may be missing.", _READ_IN_FULL, out.get("note")]))
    return out


async def _residue_backfilled(retrieval_service: Any) -> bool:  # noqa: ANN401 - RetrievalService
    """Whether the units backfill for this EMBED_UNITS_VERSION is done with no record failed (a failed
    record still lacks its residue); any doubt is a no."""
    try:
        # Bounded: a cached "done" that outlived its invalidation would claim a complete search.
        flag = await retrieval_service.config_service.get_config(
            f"{FLAG_PREFIX}{EMBED_UNITS_VERSION}", use_cache=True, max_age_seconds=60)
    except Exception:
        logger.warning("search_code: the units backfill flag is unreadable", exc_info=True)
        return False
    return isinstance(flag, dict) and flag.get("done") is True and not flag.get("failed")


def _lookup_word(source: str) -> tuple[str, bool] | None:
    """``(word, whole)``: the rarest word every match holds, and whether it holds it as a whole word.

    A match is a substring, so a word at the pattern's edge can be part of a longer word of the
    text (``connect`` in ``reconnect``), which a whole-word index does not find. Inside a group, an
    edge word counts as such, so the words left are whole in every match. The group captures: the
    parser inlines a non-capturing one.
    """
    whole = anchor_words(f"({source})")
    words = whole or anchor_words(source)
    if not words:
        return None
    return max(words, key=_word_specificity), bool(whole)


async def _lexical_candidates(
    retrieval_service: LexicalSearcher, word: str, user_id: str, org_id: str, connector_id: str,
) -> tuple[list[str], str | None]:
    """The virtual records whose chunks hold ``word``, and why that list can lack one (None: it cannot).

    Scoped to the connector only: a repo scope the store cannot apply yet would come back as no
    hits, which reads as "nothing matched", so the repo is applied on the records instead.
    """
    result = await retrieval_service.search_lexical(
        [word], user_id, org_id, filter_groups={"apps": [connector_id]}, limit=INDEX_CANDIDATE_CHUNKS,
    )
    vrids = list(dict.fromkeys(hit.virtual_record_id for hit in (result.hits or [[]])[0]))
    if result.failed_collections or result.degraded:
        return vrids, "Part of the keyword index could not be searched."
    if result.capped and result.capped[0]:
        return vrids, f"More code holds {word!r} than one index lookup returns."
    if result.empty_query and result.empty_query[0]:
        return vrids, f"The keyword index keeps no term of {word!r}."
    return vrids, None


async def _records_holding(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, vrids: list[str],
    groups: set[str] | None, access: RecordAccess,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, str | None]]:
    """``(record id -> path, record id -> record, record id -> commit)`` for the readable code files with
    these contents.

    One content can be several files (a vendored copy); each is checked on its own record.
    """
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_RECORDS, field_name="virtualRecordId", field_values=sorted(vrids),
        return_fields=_RECORD_FIELDS, raise_on_error=True,
    ) if vrids else []
    records = _in_connector(rows, org_id, connector_id)
    if groups is not None:
        records = {k: r for k, r in records.items() if r.get("recordGroupId") in groups}
    readable = await access.readable(records)
    if not readable:
        return {}, {}, {}
    info = await graph_provider.get_file_paths_for_records(
        org_id=org_id, record_ids=sorted(readable), raise_on_error=True)
    paths = {key: found.file_path for key in readable if (found := info.get(key)) and found.file_path}
    commits = {k: info[k].commit_sha for k in paths}
    # A file the code graph has no node for (indexed as text) is named by its path in the repository connector's own records.
    for key in readable:
        if key not in paths and (path := _text_path(records[key])):
            paths[key], commits[key] = path, None
    return paths, {k: records[k] for k in paths}, commits


def _text_path(record: dict[str, Any]) -> str | None:
    """The repo-relative path of a file record of the Local Repository connector, the one that names each file by its path.

    GitHub and GitLab name a file by an id or a web path, but each of their files has a ``codeFiles`` node (written at
    sync with its path), so the code-file lookup finds them and this one is not needed.
    """
    path = record.get("externalRecordId")
    if (record.get("connectorName") == _REPO_CONNECTOR and record.get("recordType") in ("FILE", "CODE_FILE")
            and isinstance(path, str) and path):
        return path
    return None


def _in_connector(rows: list[dict[str, Any]] | None, org_id: str, connector_id: str) -> dict[str, dict[str, Any]]:
    return {
        (r.get("_key") or r.get("id")): r for r in map(_unwrap, rows or [])
        if r.get("orgId") == org_id and r.get("connectorId") == connector_id
    }


class _Lines(list):
    """A file's ``(line number, text)`` pairs; ``source`` says when they come from indexed text, and how exact their numbers are."""

    source: str | None = None


_TEXT_EXACT = "indexed_text"
_TEXT_APPROXIMATE = "indexed_text_approximate"
_TEXT_SOURCE_NOTES = {
    _TEXT_EXACT: "Some matches are in files with no code index, read from their indexed text (`source`): the lines are the file's own.",
    _TEXT_APPROXIMATE: ("Some matches are in files read from text indexed by an earlier reader that rewrites a file: those lines "
                        "(`source: indexed_text_approximate`) are a rendering, their numbers may not be the file's, and a re-index fixes it."),
}


def _worst(sources: set[str]) -> str:
    return _TEXT_APPROXIMATE if _TEXT_APPROXIMATE in sources else _TEXT_EXACT


@dataclass
class _Grep:
    matches: list[dict[str, Any]]
    record_ids: list[str]  # the record each match is in
    files_searched: int
    files_capped: bool
    hidden: int
    unreadable: int
    text_sources: set[str] = field(default_factory=set)
    complete: bool = True  # False: a line, or the rest of the files, was given up on for time

    async def note_shown(
        self, graph_provider: IGraphDBProvider, org_id: str, limit: int, commits: dict[str, str | None],
    ) -> None:
        """Note the commits of the files whose matches are shown, naming the repo on a path two repos share."""
        # Only the shown files: another readable copy of a path must not blank their commit.
        shown = list(zip(self.record_ids[:limit], self.matches[:limit]))
        for key, match in shown:
            saw_commit(match["file_path"], key, commits.get(key))
        await name_repos_of_shared_paths(graph_provider, org_id, shown, "file_path")

    def result(self, mode: str, connector_id: str, limit: int, *, capped: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": mode,
            "connector_id": connector_id,
            "matches": self.matches[:limit],
            "total": len(self.matches),
            "files_searched": self.files_searched,
            "truncated": len(self.matches) > limit or self.files_capped or capped or not self.complete,
            "untrusted": UNTRUSTED_NOTE,
        }
        if self.hidden:
            out["hidden_tests"] = self.hidden
        if self.unreadable:
            out["files_unreadable"] = self.unreadable
        if self.text_sources:
            out["note"] = " ".join(filter(None, (out.get("note"), _TEXT_SOURCE_NOTES[_worst(self.text_sources)])))
        return out


async def _grep(
    graph_provider: IGraphDBProvider, blob_store: BlobStorage, org_id: str, matcher: regex.Pattern[str],
    paths: dict[str, str], records: dict[str, dict[str, Any]], *, include_tests: bool,
) -> _Grep:
    """Lines matching ``matcher`` in the stored source of ``records``, read in path order."""
    hidden = 0
    roles = await get_record_roles(graph_provider, org_id, set(records)) if records else {}
    if not include_tests and records:
        tests = {k for k in records if roles.get(k) == TEST_ROLE}
        hidden, records = len(tests), {k: r for k, r in records.items() if k not in tests}
    generated = {k for k in records if roles.get(k) == GENERATED_ROLE}

    # Only records with stored source count toward the cap: a repo's images, locale
    # and data files would otherwise take the slots and leave its code unread.
    # Generated files after the hand-written ones (path order within each), before the cap: stubs never push the code people
    # edit out of the read, and a page of matches shows it first. The record id breaks a tie between repos sharing a path,
    # so offset pages do not follow set order.
    ordered = sorted((k for k in records if records[k].get("virtualRecordId")), key=lambda k: (k in generated, paths[k], k))
    files_capped = len(ordered) > _TEXT_SEARCH_FILES
    ordered = ordered[:_TEXT_SEARCH_FILES]
    semaphore = asyncio.Semaphore(_BLOB_CONCURRENCY)
    reader = record_artifact_reader(blob_store)

    async def load(key: str) -> tuple[str, _Lines | None]:
        record = records[key]
        cache_key = (record.get("virtualRecordId"), record.get("updatedAtTimestamp"))
        if (lines := _LINE_CACHE.get(cache_key)) is not None:
            _LINE_CACHE.move_to_end(cache_key)
            return key, lines
        async with semaphore:
            try:
                blob = await reader.read_record(record.get("virtualRecordId"), org_id)
            except Exception:
                logger.warning("search_code: blob for %s unreadable", paths[key], exc_info=True)
                return key, None
        if blob is None:
            return key, None
        lines = _loaded_lines(blob)
        if record.get("indexingStatus") == "COMPLETED":
            _remember(cache_key, lines)
        return key, lines

    loaded = await asyncio.gather(*(load(k) for k in ordered))
    # Matching every line of up to _TEXT_SEARCH_FILES files is CPU-bound: off the event loop, so the worker's
    # other requests are served meanwhile. The lists it reads are not changed while it runs. A cancelled
    # request's match still runs to its end (bounded by _MATCH_SECS).
    found, sources, searched, complete = await asyncio.get_running_loop().run_in_executor(
        _MATCH_POOL, _match_lines, matcher, paths, generated, loaded)
    unreadable = sum(lines is None for _, lines in loaded)
    return _Grep([match for _, match in found], [key for key, _ in found], searched,
                 files_capped, hidden, unreadable, sources - {None}, complete)


def _match_lines(
    matcher: regex.Pattern[str], paths: dict[str, str], generated: set[str], loaded: list[tuple[str, "_Lines | None"]],
) -> tuple[list[tuple[str, dict[str, Any]]], set[str | None], int, bool]:
    """``((record id, match) in ``loaded``'s order, text sources, files searched, complete)`` for the lines of ``loaded``
    that ``matcher`` finds. A line past its time limit is skipped; after ``MAX_LINE_TIMEOUTS`` of them, or
    ``_MATCH_SECS`` in all, the rest is left unread. Either makes ``complete`` False."""
    found: list[tuple[str, dict[str, Any]]] = []
    sources: set[str | None] = set()
    searched = timeouts = 0
    deadline = time.monotonic() + _MATCH_SECS
    for key, lines in loaded:  # ``ordered``'s order (gather keeps it): hand-written files first, then by path
        if lines is None:
            continue
        searched += 1
        head = "\n".join(text for _no, text in list(lines)[:40]).encode() if key in generated else None
        for at, (line_no, text) in enumerate(lines):
            budget = min(LINE_MATCH_TIMEOUT_SECS, deadline - time.monotonic())
            if budget <= 0:  # at a file's first line, that file was not searched
                return found, sources, searched if at else searched - 1, False
            try:
                hit = search_line(matcher, text[:_MAX_LINE], budget)
            except TimeoutError:
                timeouts += 1
                if timeouts >= MAX_LINE_TIMEOUTS:
                    return found, sources, searched, False
                continue
            if hit:
                match = {"file_path": paths[key], "line": line_no, "text": text.strip()[:200]}
                if key in generated:
                    _mark_generated(match, paths[key], head, snake=True)
                if getattr(lines, "source", None):
                    match["source"] = lines.source
                found.append((key, match))
                sources.add(getattr(lines, "source", None))
    return found, sources, searched, not timeouts


async def _scoped_files(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, path: str,
    repo: str | None, access: RecordAccess,
) -> tuple[str, dict[str, str], dict[str, dict[str, Any]], bool, dict[str, str | None]]:
    """``(path searched, record id -> path, record id -> record, scan_capped, record id -> commit)``.

    The records are the readable ones in this connector (and ``repo``). A path
    written for the caller's checkout (``src/app/models``, ``repo/src/**``) can
    carry a leading directory the repo was indexed without, so on a miss the
    longest suffix that selects such records answers instead. Only a prefix may
    go: a suffix never starts with a wildcard, so ``src/**`` or ``src/x/**`` is
    never widened to the whole repo.
    """
    parts = [p for p in path.split("/") if p and p != "."]
    candidates = [path]
    for i in range(1, len(parts)):
        if "*" in parts[i]:
            break
        candidates.append("/".join(parts[i:]))
    any_capped = False
    for candidate in candidates:
        paths, capped, commits = await files_by_pattern(graph_provider, org_id, candidate, scan_limit=_TEXT_SCAN_LIMIT,
                                                        connector_id=connector_id, repo=repo)
        any_capped = any_capped or capped
        records = await _in_repo(graph_provider, org_id, connector_id, repo, await access.readable(paths))
        if records:
            return candidate, paths, records, capped, commits
    # No code file: a literal file path may name a file indexed as text, which the connector holds by that path.
    if "*" not in path and "?" not in path:
        found = await _text_file_at(graph_provider, org_id, connector_id, path, repo, access)
        if found:
            return found
    # A capped scan that matched nothing may have stopped short of the files asked for.
    return path, {}, {}, any_capped, {}


async def _text_file_at(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, path: str, repo: str | None, access: RecordAccess,
) -> tuple[str, dict[str, str], dict[str, dict[str, Any]], bool, dict[str, str | None]] | None:
    """The one file indexed as text at ``path`` (or its longest indexed suffix), in the shape ``_scoped_files`` returns."""
    async def choose(ids: list[str]) -> list[str]:
        return sorted(await _in_repo(graph_provider, org_id, connector_id, repo, await access.readable(ids)))

    keys, found = await _text_records_for_path(graph_provider, org_id, path, choose, connector_id=connector_id)
    if not keys:
        return None
    records = await _in_repo(graph_provider, org_id, connector_id, repo, set(keys))
    return found, dict.fromkeys(records, found), records, False, dict.fromkeys(records)


async def _in_repo(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, repo: str | None, ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Of the record ids ``ids``, those in this connector (and ``repo``), with their records."""
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_RECORDS, field_name="_key", field_values=sorted(ids),
        return_fields=_RECORD_FIELDS, raise_on_error=True,
    ) if ids else []
    records = _in_connector(rows, org_id, connector_id)
    if repo:
        names = await repo_names(graph_provider, org_id, {repo, *(r.get("recordGroupId") for r in records.values())})
        records = {k: r for k, r in records.items() if _repo_matches(repo, r.get("recordGroupId"), names)}
    return records


NO_FILE_UNDER = "No indexed file is under "  # the error of a `path` that selects no file


async def _missing_path_message(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, path: str, repo: str | None,
    access: RecordAccess,
) -> str:
    """Say that ``path`` selects no file, and what the nearest existing directory holds.

    An empty match list would read as "the text is not there"; the model must
    learn instead that the path was wrong.
    """
    parts = [p for p in path.split("*", 1)[0].split("/") if p and p != "."]
    for i in range(len(parts) - 1, -1, -1):
        base = "/".join(parts[:i])
        # As far as the search scans: the scan reads this connector's (and repo's) files once the org's scope is
        # filled; before that it is org-wide, and another repo's files can fill it and leave this repo's out.
        found, capped, _ = await files_by_pattern(graph_provider, org_id, base, scan_limit=_TEXT_SCAN_LIMIT,
                                                  connector_id=connector_id, repo=repo)
        # Scoped like the search: another repo's names may lie outside a connected app's limit.
        readable = await _in_repo(graph_provider, org_id, connector_id, repo, await access.readable(found))
        if readable:
            prefix = f"{base}/" if base else ""
            subs = sorted({found[k][len(prefix):].split("/", 1)[0] for k in readable})
            # A capped scan read only the first paths in order, so later directories are missing.
            shown = ", ".join(subs[:25]) + (", ..." if len(subs) > 25 or capped else "")
            return (f"{NO_FILE_UNDER}{path!r}; nothing was searched. "
                    f"{prefix or 'The repo root'!s} holds: {shown}. Paths are repo-relative.")
    return f"{NO_FILE_UNDER}{path!r}; nothing was searched."


def _remember(key: tuple[str, Any], lines: list[tuple[int, str]]) -> None:
    global _line_cache_size  # noqa: PLW0603
    if key in _LINE_CACHE:
        return
    _LINE_CACHE[key] = lines
    _line_cache_size += sum(len(t) + 50 for _, t in lines)
    while _line_cache_size > _LINE_CACHE_CHARS and len(_LINE_CACHE) > 1:
        _, old = _LINE_CACHE.popitem(last=False)
        _line_cache_size -= sum(len(t) + 50 for _, t in old)


def _loaded_lines(record: dict[str, Any]) -> _Lines:
    """The lines of a stored file: its code spans', or, for a file indexed as text (no spans), its text blocks'."""
    lines = _Lines()
    spans = _outer_spans(record)
    for span in spans:
        for offset, text in enumerate(span["code"].split("\n")):
            lines.append((span["start_line"] + offset, text))
    if not spans and (found := text_lines_of(record)) is not None:
        lines.extend(found.numbered())
        lines.source = _TEXT_EXACT if found.exact else _TEXT_APPROXIMATE
    return lines


def page_of(out: dict[str, Any], offset: int, limit: int) -> dict[str, Any]:
    """Matches ``offset`` to ``offset + limit`` of a search run with ``limit=offset + limit``, and how to go on.

    shortcut: every page re-runs the whole search (each text page re-reads its files), so a re-index between
    pages can shift offsets, and `indexed_commit` may name the commits of matches before *offset* too; page in
    the impls if paging deep ever shows up in the tool-call counts."""
    if "error" in out:
        return out
    shown = (out.get("matches") or [])[offset:offset + limit]
    out["matches"] = shown
    if offset:
        out["offset"] = offset
    total = out.get("total") or 0
    if total > offset + len(shown):
        out["next"] = page_note(offset, offset + len(shown), total, "matches")
    return out
