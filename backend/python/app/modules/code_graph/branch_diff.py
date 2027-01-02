"""A tracked branch's code graph, kept as a diff over the repo's base graph.

The base graph stays in the graph store as it is. For a tracked branch, the files changed in ``merge-base..branch``
(three-dot, as a pull request shows them) are applied on top of the current base graph, and what that changes is
kept as one ``BranchDiff``: one gzip JSON document in the blob store (``branch_store``). Nothing about a branch is
written to the graph store but a pointer sync point. A branch answer is the base graph with the diff applied, and must
equal a full build of the three-dot target indexed as its own repo; ``merged_edges`` is that rule over edge rows,
the reference the read side's per-row merge must agree with.

What a diff holds, and why:

- the changed files (A/M), with their rows (``records``, ``codeFiles``, ``blocks``) in the stores' shape and their
  parsed records. A modified file keeps its live base record id, so every unchanged qualified name keeps its block
  key and the base edges from unchanged files into it stay valid; a new file gets ``branch_record_id``.
- every edge whose source is a changed file: the builder's, the projection's structural ones (CONTAINS, DEFINES,
  METHOD) and those sourced from ``records/<id>``. Every base edge sourced from a changed or deleted file is void.
- tombstones: deleted records, blocks of qualified names a modified file no longer has, and base edges of unchanged
  files the branch build no longer has (the edge delta, with the edges it adds); block rows of unchanged files the
  build rewrote (external refs).
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import zlib
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.modules.code_graph.version import (
    EDGE_RULES_VERSION,
    PARSER_VERSION,
    parser_version_for,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

__all__ = [
    "BRANCH_RECORD_PREFIX",
    "FORMAT_VERSION",
    "MAX_ARTIFACT_BYTES",
    "MAX_CHANGED_FILES",
    "BranchDiff",
    "BranchDiffFormatError",
    "ChangeStatus",
    "Classified",
    "DiffFile",
    "DiffHeader",
    "LiveFile",
    "PathChange",
    "TooDivergent",
    "branch_record_id",
    "classify_changes",
    "decode",
    "diff_from_rows",
    "edge_identity",
    "encode",
    "merged_edges",
    "versions_match",
]

FORMAT_VERSION = 1
BRANCH_RECORD_PREFIX = "br-"
#: GitHub's compare returns at most 300 files and truncates silently, so a list of 300 may be partial: a branch with
#: this many changed paths or more, or past ``MAX_ARTIFACT_BYTES`` stored, is ``too_divergent``.
MAX_CHANGED_FILES = 300
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
# Bounds what one decode holds: json.loads peaks at several times the raw size, on a shared pod. 4x the stored cap: the
# largest diff measured (5.9 MB gz) fits even at gzip's 10x on source text; encode refuses what decode would.
_MAX_INFLATED_BYTES = 4 * MAX_ARTIFACT_BYTES
_BLOCKS = "blocks"
_RECORDS = "records"
# Fields a rebuild rewrites without changing what an edge means; every other field is part of its meaning.
_VOLATILE_FIELDS = frozenset({"_key", "_id", "_rev", "buildId", "buildGeneration", "createdAtTimestamp", "updatedAtTimestamp"})


class TooDivergent(Exception):
    """The branch is too far from its base to keep as a diff; tools say so and never answer from the base instead."""


class BranchDiffFormatError(ValueError):
    """A stored diff that this code cannot read (another format version, corrupt, or over the size caps)."""


class ChangeStatus(str, Enum):
    ADDED = "A"
    MODIFIED = "M"
    DELETED = "D"
    RENAMED = "R"


@dataclass(frozen=True)
class PathChange:
    """One entry of the three-dot compare: status, path, the old path of a rename, the blob sha at the branch head."""
    status: ChangeStatus
    path: str
    old_path: str | None = None
    sha: str | None = None


@dataclass(frozen=True)
class LiveFile:
    """A path's live (not trashed) record in the current base graph, and its blob sha when known."""
    record_id: str
    sha: str | None = None


@dataclass(frozen=True)
class DiffFile:
    path: str
    record_id: str
    new: bool                       # True: a ``br-`` id, no record in the base graph
    also_changed_on_base: bool = False


@dataclass
class Classified:
    files: list[DiffFile] = field(default_factory=list)
    deleted: dict[str, str] = field(default_factory=dict)       # path -> live base record id
    skipped: list[str] = field(default_factory=list)            # byte-identical to the base


def branch_record_id(record_group_id: str, branch: str, path: str) -> str:
    """The record id of a file the base graph has no live record for: deterministic, so a rebuild keeps its block keys."""
    digest = hashlib.sha256(f"{record_group_id}\0{branch}\0{path}".encode()).hexdigest()[:28]
    return f"{BRANCH_RECORD_PREFIX}{digest}"


def classify_changes(changes: Iterable[PathChange], live: Mapping[str, LiveFile], *, record_group_id: str,
                     branch: str) -> Classified:
    """Each changed path against the *current* base graph, not the compare's status: the base may have trashed, added or
    moved the path since the merge-base. ``live`` holds only live records (a trashed one would be denied by the
    record access check, so a branch file on its path is new)."""
    changes = list(changes)
    if len(changes) >= MAX_CHANGED_FILES:
        raise TooDivergent(f"{len(changes)} changed paths (a compare of {MAX_CHANGED_FILES} may be cut short)")
    out = Classified()
    taken: set[str] = set()
    seen: set[str] = set()
    pending_deletes: list[str] = []

    def put(path: str, sha: str | None, inherit: LiveFile | None) -> None:
        here = live.get(path)
        if here is not None and sha is not None and sha == here.sha:
            out.skipped.append(path)
            taken.add(here.record_id)
            return
        base = here or inherit
        if base is not None and base.record_id not in taken:
            taken.add(base.record_id)
            out.files.append(DiffFile(path, base.record_id, new=False))
        else:
            out.files.append(DiffFile(path, branch_record_id(record_group_id, branch, path), new=True))

    for change in changes:
        paths = [change.path, *([change.old_path] if change.status is ChangeStatus.RENAMED and change.old_path else [])]
        for path in paths:
            if path in seen:
                raise ValueError(f"path listed twice in one compare: {path!r}")
            seen.add(path)
        if change.status is ChangeStatus.DELETED:
            pending_deletes.append(change.path)
        elif change.status is ChangeStatus.RENAMED and change.old_path:
            # The new path keeps the old path's record (and its history), as the base sync does on a move, unless the
            # base already has a live record at the new path.
            put(change.path, change.sha, None if change.path in live else live.get(change.old_path))
            pending_deletes.append(change.old_path)
        else:
            put(change.path, change.sha, None)
    for path in pending_deletes:
        here = live.get(path)
        if here is not None and here.record_id not in taken:
            out.deleted[path] = here.record_id
    return out


@dataclass
class DiffHeader:
    org_id: str
    connector_id: str
    record_group_id: str
    branch: str
    branch_head: str
    merge_base: str
    base_commit: str | None
    base_generation: int
    edge_rules_version: str = EDGE_RULES_VERSION
    parser_versions: dict[str, str] = field(default_factory=dict)       # language -> parser_version_for(language)
    code_facts_version: str | None = PARSER_VERSION
    built_at_ms: int = 0
    behind: int | None = None                                           # commits on base since the merge-base


def versions_match(header: DiffHeader) -> bool:
    """Whether the diff was built by the parser and rules this code runs; one that was not is rebuilt, never served."""
    return (header.edge_rules_version == EDGE_RULES_VERSION and header.code_facts_version == PARSER_VERSION
            and all(parser_version_for(lang) == version for lang, version in header.parser_versions.items()))


@dataclass
class BranchDiff:
    header: DiffHeader
    files: list[DiffFile] = field(default_factory=list)
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)     # collection -> rows of the changed files
    parsed: dict[str, dict[str, Any]] = field(default_factory=dict)         # record id -> parsed record, as stored
    deleted_records: list[str] = field(default_factory=list)
    block_tombstones: list[str] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)               # every edge sourced from a changed file
    edge_adds: list[dict[str, Any]] = field(default_factory=list)           # new edges of unchanged files
    edge_tombstones: list[tuple[str, str, str]] = field(default_factory=list)
    block_overrides: list[dict[str, Any]] = field(default_factory=list)     # rewritten blocks of unchanged files

    def replaced_records(self) -> set[str]:
        """Records whose every base edge source is void: the changed and the deleted files."""
        return {f.record_id for f in self.files} | set(self.deleted_records)

    def hidden_nodes(self) -> set[str]:
        """Base node ids the branch has no more."""
        return ({f"{_RECORDS}/{r}" for r in self.deleted_records}
                | {f"{_BLOCKS}/{k}" for k in self.block_tombstones})


def edge_identity(edge: Mapping[str, Any]) -> tuple[str, str, str]:
    return edge["_from"], edge["_to"], edge["relationshipType"]


def _meaning(row: Mapping[str, Any]) -> str:
    return json.dumps({k: v for k, v in row.items() if k not in _VOLATILE_FIELDS}, sort_keys=True, default=str)


def _record_of_node(node_id: str, record_of_block: Callable[[str], str | None]) -> str | None:
    collection, _, key = node_id.partition("/")
    if collection == _RECORDS:
        return key
    return record_of_block(key) if collection == _BLOCKS else None


def merged_edges(base_edges: Iterable[Mapping[str, Any]], diff: BranchDiff,
                 record_of_block: Callable[[str], str | None]) -> list[dict[str, Any]]:
    """The branch's edges: base edges minus those the diff voids, plus the diff's. ``record_of_block`` names a base
    block's record (a block of a changed file keeps its base key, so its record is the same on both sides)."""
    replaced, hidden, deleted = diff.replaced_records(), diff.hidden_nodes(), set(diff.deleted_records)
    dropped = set(diff.edge_tombstones)
    kept = [
        dict(e) for e in base_edges
        if _record_of_node(e["_from"], record_of_block) not in replaced
        and e["_to"] not in hidden and _record_of_node(e["_to"], record_of_block) not in deleted
        and edge_identity(e) not in dropped
    ]
    return kept + [dict(e) for e in diff.edges] + [dict(e) for e in diff.edge_adds]


def diff_from_rows(
    header: DiffHeader, files: list[DiffFile], deleted: Mapping[str, str], *,
    before_blocks: Iterable[Mapping[str, Any]], after_blocks: Iterable[Mapping[str, Any]],
    before_edges: Iterable[Mapping[str, Any]], after_edges: Iterable[Mapping[str, Any]],
    rows: Mapping[str, list[dict[str, Any]]] | None = None, parsed: Mapping[str, dict[str, Any]] | None = None,
) -> BranchDiff:
    """The diff between the base graph (``before``) and a build of the branch on top of it (``after``).

    ``before`` holds the base rows of the changed and deleted files and of every unchanged file the build re-resolved
    (blocks with ``recordId``; edges sourced from them); ``after`` the same files' rows once the branch's files are
    projected and the build ran. Rows of unchanged files the build did not touch may be left out of both sides.
    """
    after_edges = list(after_edges)      # read twice below; a generator would be spent by the first read
    changed = {f.record_id for f in files}
    replaced = changed | set(deleted.values())
    before_by_key = {b["_key"]: b for b in before_blocks}
    after_by_key = {b["_key"]: b for b in after_blocks}
    block_record = {k: b.get("recordId") for k, b in {**before_by_key, **after_by_key}.items()}

    def source_record(edge: Mapping[str, Any]) -> str | None:
        return _record_of_node(edge["_from"], block_record.get)

    tombstoned = sorted(k for k, b in before_by_key.items()
                        if b.get("recordId") in changed and k not in after_by_key)
    overrides = [dict(b) for k, b in sorted(after_by_key.items())
                 if b.get("recordId") not in replaced and k in before_by_key and _meaning(b) != _meaning(before_by_key[k])]
    own = [dict(e) for e in after_edges if source_record(e) in changed]
    before_rest = {_meaning(e): e for e in before_edges if source_record(e) not in replaced}
    after_rest = {_meaning(e): e for e in after_edges if source_record(e) not in replaced}
    adds = [dict(after_rest[m]) for m in sorted(after_rest.keys() - before_rest.keys())]
    tombs = sorted({edge_identity(before_rest[m]) for m in before_rest.keys() - after_rest.keys()})
    return BranchDiff(
        header=header, files=list(files), rows={k: list(v) for k, v in (rows or {}).items()},
        parsed=dict(parsed or {}), deleted_records=sorted(deleted.values()), block_tombstones=tombstoned,
        edges=own, edge_adds=adds, edge_tombstones=tombs, block_overrides=overrides,
    )


def encode(diff: BranchDiff) -> bytes:
    """The stored document: gzip of the diff as JSON. Past a cap (``MAX_CHANGED_FILES``, bytes stored or inflated):
    ``TooDivergent``."""
    if len(diff.files) + len(diff.deleted_records) >= MAX_CHANGED_FILES:
        raise TooDivergent(f"{len(diff.files) + len(diff.deleted_records)} changed files (fewer than {MAX_CHANGED_FILES})")
    doc = {
        "formatVersion": FORMAT_VERSION,
        "header": asdict(diff.header),
        "files": [asdict(f) for f in diff.files],
        "rows": diff.rows,
        "parsed": diff.parsed,
        "deletedRecords": diff.deleted_records,
        "blockTombstones": diff.block_tombstones,
        "edges": diff.edges,
        "edgeAdds": diff.edge_adds,
        "edgeTombstones": [list(t) for t in diff.edge_tombstones],
        "blockOverrides": diff.block_overrides,
    }
    raw = json.dumps(doc, separators=(",", ":"), default=str).encode()
    if len(raw) > _MAX_INFLATED_BYTES:
        raise TooDivergent(f"diff of {len(raw)} bytes inflated (at most {_MAX_INFLATED_BYTES})")
    data = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(data) > MAX_ARTIFACT_BYTES:
        raise TooDivergent(f"diff of {len(data)} bytes stored (at most {MAX_ARTIFACT_BYTES})")
    return data


def decode(data: bytes) -> BranchDiff:
    """Read a stored document back; anything this code cannot read raises ``BranchDiffFormatError``."""
    if len(data) > MAX_ARTIFACT_BYTES:
        raise BranchDiffFormatError("stored diff over the size cap")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            raw = stream.read(_MAX_INFLATED_BYTES + 1)
        if len(raw) > _MAX_INFLATED_BYTES:
            raise BranchDiffFormatError("stored diff inflates past the cap")
        doc = json.loads(raw)
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        if isinstance(exc, BranchDiffFormatError):
            raise
        raise BranchDiffFormatError("stored diff is not a readable gzip JSON document") from exc
    if not isinstance(doc, dict) or doc.get("formatVersion") != FORMAT_VERSION:
        raise BranchDiffFormatError("stored diff has another format version")
    try:
        return BranchDiff(
            header=DiffHeader(**doc["header"]),
            files=[DiffFile(**f) for f in doc["files"]],
            rows=doc["rows"],
            parsed=doc["parsed"],
            deleted_records=doc["deletedRecords"],
            block_tombstones=doc["blockTombstones"],
            edges=doc["edges"],
            edge_adds=doc["edgeAdds"],
            edge_tombstones=[(a, b, c) for a, b, c in doc["edgeTombstones"]],
            block_overrides=doc["blockOverrides"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise BranchDiffFormatError("stored diff is missing a part") from exc
