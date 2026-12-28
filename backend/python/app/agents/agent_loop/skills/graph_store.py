"""`GraphSkillStore`: agent_loop_lib's `SkillStore` + `SkillHistoryReader` +
`SkillCandidateStore` backed by `IGraphDBProvider` — works unmodified
against either `ArangoHTTPProvider` or `Neo4jProvider` since it only calls
the generic, backend-agnostic surface of that interface (`get_document`,
`create_node_if_absent`, `update_node_if_match`, `update_node_fields_if_match`,
`delete_node_if_match`, `batch_upsert_nodes`, `delete_nodes`, `batch_create_edges`,
`batch_delete_edges`, `get_edges_from_node`, `get_nodes_by_filters`) — never
`execute_query` (that method is explicitly database-specific: AQL for
Arango, Cypher for Neo4j, so using it here would silently break whichever
backend isn't the one currently deployed).

Constructed per request with `(graph_provider, org_id, user_id)` — tenant
scoping is bound at construction (same pattern as every other PipesHub
adapter), so none of the `SkillStore`/`SkillHistoryReader`/
`SkillCandidateStore` methods take an org/user parameter themselves. Every
read applies a hard `orgId` equality filter (the tenant boundary); every
write stamps `orgId`/`createdBy` and (but for a seeded builtin) creates an OWNER `permission` edge
from the acting user to the skill, so fine-grained user/team visibility
can be layered on later (the edges already exist) without a migration.

Document design (see `app/schema/arango/documents.py` for the exact JSON
Schemas): `agentSkills` stores the full rendered SKILL.md in `content`
plus every frontmatter field denormalized for fast, no-parse listing;
`agentSkillVersions` is an append-only log of prior full snapshots, one
document per revision; `agentSkillRelation` edges materialize
`related`/`requires`/`replaced_by` as a real skill-to-skill graph,
re-synced from frontmatter on every create/update.

Because Neo4j node properties only allow primitives or arrays of
primitives (no nested maps), anything map-shaped is stored as
index-aligned parallel arrays that both backends accept natively:
bundled resources as `resourcePaths`/`resourceDocIds`/`resourceSizes`/
`resourceSha256`/`resourceContentTypes` (the files themselves are blob
documents, see `resource_blobs.py` and `_ResourceRef`) and the
`AuditGovernor` trail as `auditActions`/`auditActorIds`/`auditReasons`/
`auditTimestamps`. A document written before blob storage still holds its
files inline (`resourcePaths`/`resourceContents`): it is read as it is, and
moved to blob storage by its next write or by
`skill_resources_blob_migration`.

`get_nodes_by_filters` does plain equality filtering only, and — critically
— the two backends disagree on what "no `return_fields`" returns in a way
that matters here: ArangoDB hands back the raw document (`_key`/`_id`),
Neo4j hands back the node's own properties (which already include an
`id` property — see `_arango_to_neo4j_node`). This store therefore passes
`return_fields` only to read a few columns of every version
(`_VERSION_OWNER_FIELDS`, naming the id `_key`, which every provider
projects as the node's id), always reads the identifier via
`doc.get("id") or doc.get("_key")`, and applies any filter beyond a flat
`orgId`/`status`/`name` equality check (list-membership filters like
`tags`/`concepts`) in Python after the fetch — the catalog is hundreds of
documents per org, not millions, so this stays cheap.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NamedTuple

from cachetools import LRUCache

from app.agent_loop_lib.commands.render import CommandArgument, parse_arguments
from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    Skill,
    SkillAlreadyExistsError,
    SkillCandidate,
    SkillConflictError,
    SkillFilter,
    SkillMetadata,
    SkillNameReservedError,
    SkillPermissionError,
    SkillProvenance,
    SkillReferentialUsage,
    SkillSource,
    SkillStatus,
    SkillVersionInfo,
    matches_filter,
)
from app.agent_loop_lib.modules.providers.skills.loader import (
    parse_skill_md,
    render_skill_md,
)
from app.agent_loop_lib.modules.providers.skills.store import (
    SkillCandidateStore,
    SkillHistoryReader,
    SkillStore,
)
from app.agent_loop_lib.modules.providers.skills.validator import (
    SkillValidator,
    resource_bytes,
)
from app.agents.agent_loop.skills.audit_governor import audit_columns
from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.provenance import (
    UNKNOWN_LABEL,
    content_label,
    join_wire,
)
from app.agents.agent_loop.skills.resource_blobs import (
    TEXT_CONTENT_TYPE,
    SkillResourcesDamaged,
    SkillResourcesUnavailable,
    content_type_for,
    fetch_many,
    purge_many,
    skill_files_refusal_text,
    skill_resource_blobs,
)
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import org_of
from app.modules.agents.privacy.ledger import SkillOrigin
from app.services.skills.binary_resources import AdmittedBytes, file_warning
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping

    from app.agents.agent_loop.skills.bundle_source import SkillCheck
    from app.agents.agent_loop.skills.ledger_manager import SkillOrigins
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

__all__ = [
    "GraphSkillStore",
    "ShareTarget",
    "SkillLabels",
    "SkillRole",
    "SkillScope",
    "SkillShare",
    "SkillSharing",
    "SkillVisibility",
    "erase_org_skill_candidates",
    "erase_session_learned_skills",
    "erase_session_skill_candidates",
    "erase_skill_author",
    "member_teams",
    "move_skills",
    "unchecked_text",
]

logger = logging.getLogger(__name__)

_SKILLS = CollectionNames.AGENT_SKILLS.value
_VERSIONS = CollectionNames.AGENT_SKILL_VERSIONS.value
_CANDIDATES = CollectionNames.AGENT_SKILL_CANDIDATES.value
_RELATION = CollectionNames.AGENT_SKILL_RELATION.value
_PERMISSION = CollectionNames.PERMISSION.value
_USERS = CollectionNames.USERS.value
_AGENT_HAS_SKILL = CollectionNames.AGENT_HAS_SKILL.value
_AGENT_INSTANCES = CollectionNames.AGENT_INSTANCES.value

# Trust checks one listing runs at a time: each may read a skill's files.
_TRUST_CHECKS = 8
# What a listing shows of a skill's own text.
_WORDS_SHOWN = frozenset({
    "description", "category", "subcategory", "tags", "concepts", "related", "requires", "deprecatedReason",
    "commandArguments",
})

_FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
# A frontmatter with none of these has no label and is no agent's: a key can be written with an escape, so that counts.
_LABEL_WORDS = ("label", "agent_created", "\\")
# A listed text's name and label by the digest of the text, which alone decides them; bounded by the sources kept.
_labels_by_text: LRUCache[bytes, tuple[Any, dict | None]] = LRUCache(
    maxsize=100_000, getsizeof=lambda found: 1 + len((found[1] or {}).get("sources") or ()),
)

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _bump_patch(version: str) -> str:
    """Storage-level semver bump (the plan's "versioning is a storage
    concern") — a non-semver or missing version resets to '1.0.1' rather
    than raising, since a version string is never user-validated input."""
    match = _SEMVER_RE.match(version or "")
    if not match:
        return "1.0.1"
    major, minor, patch = (int(x) for x in match.groups())
    return f"{major}.{minor}.{patch + 1}"


def _next_updated_at(existing: Any, now: int | None = None) -> int:
    """If-Match tokens are millisecond timestamps. Two writes in the same
    millisecond must still advance the token, or a later CAS still matches
    the prior value."""
    clock = get_epoch_timestamp_in_ms() if now is None else now
    prev = int(existing or 0)
    return clock if clock > prev else prev + 1


def _content_text(skill: Skill) -> str:
    unversioned = skill.metadata.model_copy(update={"version": "", "created_at": None, "updated_at": None})
    return render_skill_md(skill.model_copy(update={"metadata": unversioned}))


def _command_arguments(doc: dict) -> list[CommandArgument]:
    raw = doc.get("commandArguments")
    return parse_arguments(json.loads(raw)) if isinstance(raw, str) and raw else []


def _candidate_label(doc: dict) -> dict[str, Any] | None:
    """A candidate's recorded label; present but unreadable reads as unknown (``{}``), never as none."""
    raw = doc.get("label")
    if raw is None:
        return None
    try:
        label = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return {}
    return label if isinstance(label, dict) else {}


class SkillGraphUnreadable(RuntimeError):
    """A skill read the graph could not answer. It may be retried; it never means the skill is absent."""


class SkillScope:
    """The widest audience a skill is shared with, for display: only its author, a team, or the whole org. A skill
    stored before shares had roles holds only this (and `teamId`); it reads as a viewer share (`_shares_of`)."""

    PERSONAL = "personal"
    TEAM = "team"
    ORG = "org"
    SHARED = frozenset({"team", "org"})


class SkillRole:
    """What a person may do with a custom skill: its owner (author) everything; an editor its content and files;
    a viewer read and use it. Only the owner shares, disables or deletes it."""

    OWNER = "owner"
    EDITOR = "editor"
    VIEWER = "viewer"
    SHARED = frozenset({"editor", "viewer"})


class ShareTarget:
    USER = "user"
    TEAM = "team"
    ORG = "org"
    ALL = frozenset({"user", "team", "org"})


@dataclass(frozen=True, slots=True)
class SkillShare:
    """One share of a skill: a person (their graph user key), a team (its key) or the whole org (no id), and the
    role it gives. Stored as ``target:id:role`` text in the skill's ``shares`` (Neo4j holds no maps)."""

    target: str
    id: str | None
    role: str

    def stored(self) -> str:
        return f"{self.target}:{self.id or ''}:{self.role}"

    @classmethod
    def parse(cls, text: Any) -> SkillShare | None:  # noqa: ANN401
        if not isinstance(text, str):
            return None
        target, _, rest = text.partition(":")
        share_id, _, role = rest.rpartition(":")
        if target not in ShareTarget.ALL or role not in SkillRole.SHARED or (target == ShareTarget.ORG) == bool(share_id):
            return None
        return cls(target, share_id or None, role)

    def applies_to(self, viewers: Collection[str], teams: Collection[str]) -> bool:
        if self.target == ShareTarget.ORG:
            return True
        return self.id in (teams if self.target == ShareTarget.TEAM else viewers)


def _shares_of(doc: Mapping[str, Any]) -> tuple[SkillShare, ...]:
    """A skill's shares; one stored before shares had roles reads its team or org scope as a viewer share."""
    stored = doc.get("shares")
    if isinstance(stored, list):
        return tuple(s for s in (SkillShare.parse(t) for t in stored) if s is not None)
    if doc.get("scope") == SkillScope.ORG:
        return (SkillShare(ShareTarget.ORG, None, SkillRole.VIEWER),)
    if doc.get("scope") == SkillScope.TEAM and doc.get("teamId"):
        return (SkillShare(ShareTarget.TEAM, str(doc["teamId"]), SkillRole.VIEWER),)
    return ()


# Storage columns a content edit carries forward unchanged: sharing is set by `share`, never by SKILL.md.
_SHARING_FIELDS = ("scope", "teamId", "shares", "authorFormer")
# What an erasure decides by, copied onto each version (`_snapshot_revision`) for when the skill is gone.
_OWNERSHIP_FIELDS = ("createdBy", "scope", "shares", "sourceSessionIds")


# What other writers keep on the skill document (an approval, the audit trail): a content edit replaces the whole
# document, so it carries these forward.
_KEPT_FIELDS = (
    "approvedBy", "approvedAtTimestamp", "auditActions", "auditActorIds", "auditReasons", "auditTimestamps", "auditLog",
)


def _kept_columns(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {f: doc[f] for f in (*_SHARING_FIELDS, *_KEPT_FIELDS) if f in doc}


# Availability is the owner's (moderation): a content write by an editor keeps the live values, whatever the
# saved or restored SKILL.md says.
_LIFECYCLE_FIELDS = ("status", "deprecatedReason", "replacedBy")


def _as_saved(metadata: SkillMetadata, doc: Mapping[str, Any]) -> SkillMetadata:
    """``metadata`` with the lifecycle ``doc`` saves (an editor's write keeps the live one), for the answer and the
    relation edges."""
    return metadata.model_copy(update={
        "status": SkillStatus(doc.get("status") or metadata.status.value),
        "deprecated_reason": doc.get("deprecatedReason"),
        "replaced_by": doc.get("replacedBy"),
    })


def _label_columns(doc: Mapping[str, Any], change_note: str | None) -> dict[str, Any]:
    """A new version's labels: the display name it keeps, and its own note (none: the last one's does not carry
    over, so it is written empty: an upsert that merges would otherwise keep it). Neo4j holds no null property."""
    columns: dict[str, Any] = {"changeNote": change_note or ""}
    if doc.get("displayName"):
        columns["displayName"] = doc["displayName"]
    return columns


@dataclass(frozen=True, slots=True)
class SkillSharing:
    """A stored skill's sharing: its widest scope and a team it is shared with (for display), its author (``None``
    once the author was erased, O3), and its shares."""

    scope: str
    team_id: str | None
    author_id: str | None
    author_former: bool
    shares: tuple[SkillShare, ...] = ()

    @classmethod
    def of(cls, doc: Mapping[str, Any]) -> SkillSharing:
        shares = _shares_of(doc)
        teams = [s.id for s in shares if s.target == ShareTarget.TEAM]
        scope = (
            SkillScope.ORG if any(s.target == ShareTarget.ORG for s in shares)
            else SkillScope.TEAM if teams else SkillScope.PERSONAL
        )
        return cls(
            scope=scope,
            team_id=teams[0] if scope == SkillScope.TEAM else None,
            author_id=skill_author(doc),
            author_former=doc.get("authorFormer") is True,
            shares=shares,
        )

    @property
    def shared(self) -> bool:
        return bool(self.shares)

    def role_for(self, viewers: Iterable[str | None], teams: Iterable[str] = ()) -> str | None:
        """The role of the person stamped under ``viewers`` who is in ``teams``: owner when they wrote it, else the
        strongest share that names them, their team or the org; None when nothing does. A team that is gone has no
        members, so its share no longer applies."""
        ids = {v for v in viewers if v}
        if self.author_id and self.author_id in ids:
            return SkillRole.OWNER
        team_ids = set(teams)
        roles = {s.role for s in self.shares if s.applies_to(ids, team_ids)}
        return SkillRole.EDITOR if SkillRole.EDITOR in roles else SkillRole.VIEWER if roles else None


@dataclass(frozen=True, slots=True)
class SkillLabels:
    """What people read about a stored skill beside its content (UI-B4): the name they see, and the note its author
    gave the current version. Neither is content, so neither makes a version."""

    display_name: str | None
    change_note: str | None
    # UI-ADOPT2: the user id of whoever approved the proposal it came from (null: it was not a proposal). Kept apart
    # from `createdBy`, the learner who owns it, so an admin's approval never takes the skill.
    approved_by: str | None = None

    @classmethod
    def of(cls, doc: Mapping[str, Any]) -> SkillLabels:
        return cls(
            display_name=doc.get("displayName") or None,
            change_note=doc.get("changeNote") or None,
            approved_by=doc.get("approvedBy") or None,
        )


MAX_DISPLAY_NAME = 120


def _display_key(text: str) -> str:
    return " ".join(text.split()).casefold()


async def member_teams(graph: IGraphDBProvider, org_id: str, user_keys: Iterable[str | None]) -> frozenset[str]:
    """The org's teams any of ``user_keys`` belongs to, for the team shares that apply to them (an id that is no
    graph user key belongs to none). A read that fails raises: an unreadable membership is never taken for none."""
    teams: set[str] = set()
    for key in dict.fromkeys(k for k in user_keys if k):
        rows = await graph.get_user_team_roles(key, org_id)
        teams.update(str(r["teamId"]) for r in rows or [] if r.get("teamId"))
    return frozenset(teams)


def _doc_id(doc: dict) -> str | None:
    """Backend-agnostic identifier read — see module docstring."""
    return doc.get("id") or doc.get("_key")


_USAGE_FIELDS = (
    "usageTotalActivations", "usageSuccessfulOutcomes", "usageFailedOutcomes",
    "usageLastActivated", "usageFailureModes", "usageImprovementNotes",
)


def _default_usage() -> dict[str, Any]:
    return {
        "usageTotalActivations": 0,
        "usageSuccessfulOutcomes": 0,
        "usageFailedOutcomes": 0,
        "usageLastActivated": None,
        "usageFailureModes": [],
        "usageImprovementNotes": [],
    }


def _extract_usage(doc: dict) -> dict[str, Any]:
    """Pulls `GraphUsageTracker`'s counters off an existing `agentSkills`
    doc so a content edit (`update_skill`/`rollback`) can carry them
    forward into its full-document overwrite — see `_skill_to_doc`."""
    usage = _default_usage()
    for field in _USAGE_FIELDS:
        if field in doc and doc[field] is not None:
            usage[field] = doc[field]
    return usage


@dataclass(frozen=True, slots=True)
class _ResourceRef:
    """One bundled file as the graph keeps it: the blob document holding it and what identifies its content."""

    document_id: str
    size: int
    sha256: str
    content_type: str
    # What people should know of the file (`binary_resources.FileVerdict.warning`), "" for nothing.
    warning: str = ""


_RESOURCE_ARRAYS = ("resourcePaths", "resourceDocIds", "resourceSizes", "resourceSha256", "resourceContentTypes")
# Index-aligned with `resourcePaths` too, but optional: a document written before warnings has none.
_RESOURCE_WARNINGS = "resourceWarnings"
_MOVE_ATTEMPTS = 3


class InlineMove(NamedTuple):
    """What `GraphSkillStore.move_inline_files` did with one skill's documents."""

    moved: int
    later: int
    skipped: int


def _is_blob_shaped(doc: Mapping[str, Any]) -> bool:
    """Written since files moved to blob storage (an empty list counts: a skill with no files). Inline contents win:
    a writer from before blob storage that merged its files into a moved document wrote them last, and every writer
    since writes `resourceContents` empty."""
    return doc.get("resourceDocIds") is not None and not doc.get("resourceContents")


def _holds_inline_files(doc: Mapping[str, Any]) -> bool:
    """Whether any file content is still in the graph document itself, in either inline shape."""
    if doc.get("resourceContents") or doc.get("resources"):
        return True
    return doc.get("resourceDocIds") is None and bool(doc.get("resourcePaths"))


class _MalformedFiles(SkillResourcesDamaged):
    """A document's file columns cannot be paired up (a partial write, or a value of the wrong type). Retrying does not
    help: the migration skips such a document and readers fail on it."""


def _unreadable(doc: Mapping[str, Any], what: str) -> _MalformedFiles:
    key = doc.get("id") or doc.get("_key")
    logger.warning("skill document %s has %s; its files are not served", key, what)
    return _MalformedFiles(f"the files of skill document {key!r} are unreadable: {what}")


def _inline_resources(doc: Mapping[str, Any]) -> dict[str, str]:
    """The files a document written before blob storage holds itself: `resourcePaths`/`resourceContents`, or the
    older nested `resources` map of the first Arango docs. Arrays of different lengths (a partial write) or a
    content that is not text raise `SkillResourcesUnavailable`: pairing them up would put one file's content under
    another's path."""
    paths = doc.get("resourcePaths")
    if paths is not None:
        contents = doc.get("resourceContents") or []
        if len(contents) != len(paths):
            raise _unreadable(doc, "inline file arrays of different lengths")
        files = dict(zip(paths, contents, strict=True))
    else:
        legacy = doc.get("resources")
        files = dict(legacy) if isinstance(legacy, dict) else {}
    if not all(isinstance(p, str) and isinstance(c, str) for p, c in files.items()):
        raise _unreadable(doc, "an inline file that is not text")
    return files


def _refs_of(doc: Mapping[str, Any]) -> dict[str, _ResourceRef]:
    """A blob-shaped document's refs. Arrays of different lengths (a partial write) raise
    `SkillResourcesUnavailable` rather than serve one file's document under another's path; with no paths left the
    skill simply has no files."""
    columns = [doc.get(name) or [] for name in _RESOURCE_ARRAYS]
    if len({len(c) for c in columns}) != 1:
        if not columns[0]:
            return {}
        raise _unreadable(doc, "file metadata arrays of different lengths")
    refs: dict[str, _ResourceRef] = {}
    # A warning is advice, not part of the file: a column that does not line up is dropped, not made unreadable.
    warnings = [str(w or "") for w in doc.get(_RESOURCE_WARNINGS) or []]
    if len(warnings) != len(columns[0]):
        warnings = [""] * len(columns[0])
    for (path, doc_id, stored_size, sha, ctype), warning in zip(zip(*columns, strict=True), warnings, strict=True):
        # A size that is not a whole number (or a path that is not text) is a partial or foreign write: unreadable,
        # as misaligned arrays are, rather than an error no caller expects.
        size = int(stored_size) if isinstance(stored_size, float) and stored_size.is_integer() else stored_size
        if not isinstance(path, str) or isinstance(size, bool) or not isinstance(size, (int, str)):
            raise _unreadable(doc, "a file metadata value of the wrong type")
        try:
            refs[path] = _ResourceRef(str(doc_id), int(size), str(sha), str(ctype), warning)
        except ValueError:
            raise _unreadable(doc, "a file size that is not a number") from None
    return refs


def _inline_fields(doc: Mapping[str, Any]) -> dict[str, list[Any]]:
    """An inline document's files as the arrays a document from before blob storage holds (a version snapshot
    keeps them so, needing no blob storage)."""
    files = _inline_resources(doc)
    paths = sorted(files)
    return {"resourcePaths": paths, "resourceContents": [files[p] for p in paths]}


def _snapshot_inline_fields(doc: Mapping[str, Any]) -> dict[str, list[Any]]:
    """`_inline_fields`, or for an inline document whose files cannot be paired up, its listing and whatever text
    contents it holds (Neo4j stores no null in a list): the snapshot reads back as unreadable as the document did,
    and the skill can still be deleted, or repaired by writing its files again."""
    try:
        return _inline_fields(doc)
    except _MalformedFiles:
        contents = list(doc.get("resourceContents") or [])
        return {
            "resourcePaths": [str(p) for p in _resource_paths(doc)],
            "resourceContents": contents if all(isinstance(c, str) for c in contents) else [],
        }


def _resource_fields(refs: Mapping[str, _ResourceRef]) -> dict[str, list[Any]]:
    """`{path: ref}` -> index-aligned arrays. Neo4j node properties can only be primitives or arrays thereof, so a
    nested map works on Arango but throws `Neo.ClientError.Statement.TypeError` on Neo4j. `resourceContents` is
    emptied: the files are in blob storage now."""
    paths = sorted(refs)
    return {
        "resourcePaths": paths,
        "resourceDocIds": [refs[p].document_id for p in paths],
        "resourceSizes": [refs[p].size for p in paths],
        "resourceSha256": [refs[p].sha256 for p in paths],
        "resourceContentTypes": [refs[p].content_type for p in paths],
        _RESOURCE_WARNINGS: [refs[p].warning for p in paths],
        "resourceContents": [],
    }


def _resource_paths(doc: Mapping[str, Any]) -> list[str]:
    """The listing, from the paths alone (both shapes keep them in `resourcePaths`): a listing serves no content, so
    a malformed document still lists."""
    paths = doc.get("resourcePaths")
    if paths or doc.get("resourceDocIds") is not None:
        return [str(p) for p in paths or []]
    legacy = doc.get("resources")
    return [str(p) for p in legacy] if isinstance(legacy, dict) else []


def _signature(resources: Mapping[str, str | bytes]) -> dict[str, tuple[str, str]]:
    """What a set of files is, for comparing contents without reading blobs: `{path: (sha256, content type)}`."""
    return {
        path: (hashlib.sha256(resource_bytes(c)).hexdigest(), content_type_for(path, c))
        for path, c in resources.items()
    }


def _doc_signature(doc: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    if _is_blob_shaped(doc):
        return {path: (ref.sha256, ref.content_type) for path, ref in _refs_of(doc).items()}
    return _signature(_inline_resources(doc))


def _resource_sizes(doc: Mapping[str, Any]) -> dict[str, int]:
    if _is_blob_shaped(doc):
        return {path: ref.size for path, ref in _refs_of(doc).items()}
    return {path: len(resource_bytes(c)) for path, c in _inline_resources(doc).items()}


def _seeded(doc: Mapping[str, Any]) -> bool:
    """A seeded built-in's skill or version document (a version keeps `createdBy`, not `source`), for log lines."""
    return doc.get("createdBy") == SEED_IDENTITY


def _decoded(path: str, data: bytes, ref: _ResourceRef) -> str | bytes:
    if hashlib.sha256(data).hexdigest() != ref.sha256:
        logger.warning("skill file %r (document %s) does not match its stored hash", path, ref.document_id)
        raise SkillResourcesDamaged(f"skill file {path!r} does not match its stored hash")
    return data.decode("utf-8") if ref.content_type == TEXT_CONTENT_TYPE else data


async def _read_resources(org_id: str, doc: Mapping[str, Any], only: str | None = None) -> dict[str, str | bytes]:
    """The files of a skill or version document (all of them, or just ``only``): text as `str`, binary as bytes."""
    if not _is_blob_shaped(doc):
        inline: dict[str, str | bytes] = dict(_inline_resources(doc))
        return inline if only is None else {p: c for p, c in inline.items() if p == only}
    refs = {p: r for p, r in _refs_of(doc).items() if only is None or p == only}
    data = await fetch_many(
        org_id, {p: r.document_id for p, r in refs.items()}, {p: r.sha256 for p, r in refs.items()},
        builtin=_seeded(doc),
    )
    return {p: _decoded(p, data[p], refs[p]) for p in refs}


def _blob_fields_as_stored(doc: Mapping[str, Any]) -> dict[str, Any]:
    """A blob-shaped document's file columns for its snapshot; columns that can't be paired up are kept as they are
    (the version stays damaged, as the document was) rather than blocking the write that replaces them."""
    try:
        return _resource_fields(_refs_of(doc))
    except _MalformedFiles:
        return {k: doc[k] for k in (*_RESOURCE_ARRAYS, _RESOURCE_WARNINGS) if k in doc}


def _document_ids(docs: Iterable[Mapping[str, Any]]) -> set[str]:
    """Every blob document the docs name, whatever their shape: an erase purges what a partly overwritten document
    still names too."""
    return {str(d) for doc in docs for d in doc.get("resourceDocIds") or [] if d}


def _resource_listing(resources: Iterable[str]) -> dict[str, list[str]]:
    """Paths (or a `{path: ...}` map) -> `{kind: [paths]}`, matching the shape
    `Skill.resources` uses everywhere else (level-3 progressive
    disclosure — a listing, never eagerly-loaded content). A root-level
    path (no subdirectory) groups under the synthetic `"files"` kind —
    same convention as `loader.discover_resources` — since a real
    community skill can have reference files sitting directly beside
    SKILL.md (e.g. Anthropic's `pdf` skill's `forms.md`/`reference.md`),
    not only inside `scripts/`/`references/`/`assets/`."""
    listing: dict[str, list[str]] = {}
    for path in sorted(resources):
        kind = path.split("/", 1)[0] if "/" in path else "files"
        listing.setdefault(kind, []).append(path)
    return listing


def edge_source_key(edge: dict[str, Any]) -> str:
    """Extract an edge's source-node bare key, regardless of graph provider
    shape: ArangoDB's `get_edges_to_node` returns raw documents with a full
    `_from` id (`"collection/key"`), while Neo4j's returns a generic
    `from_id` that is already the bare key (see `Neo4jProvider.get_edges_to_node`).
    Returns "" if neither field is present/non-empty."""
    from_id = edge.get("from_id")
    if from_id:
        return str(from_id)
    return (edge.get("_from") or "").split("/", 1)[-1]


def _requires_bound_to(edge: Mapping[str, Any], skill: Mapping[str, Any]) -> bool:
    """Whether a `requires` edge was written for this creation of the skill. Neo4j links only
    to a node that exists; ArangoDB and PostgreSQL also keep an edge to a name nobody holds
    yet, which would claim whatever skill is created under it later. An edge written before
    edges carried `toGeneration` counts when it is not older than the creation."""
    if "toGeneration" in edge:
        return edge["toGeneration"] == skill.get("generation")
    return int(edge.get("createdAtTimestamp") or 0) >= int(skill.get("createdAtTimestamp") or 0)


async def collect_referential_usage(
    graph: "IGraphDBProvider",
    org_id: str,
    name: str,
    *,
    skill: Mapping[str, Any],
) -> SkillReferentialUsage:
    """Who currently depends on `skill`, the doc read under `name` — `AGENT_HAS_SKILL`
    assignments and the `agentSkillRelation` `type == "requires"` edges written for that
    creation — whoever may see them. Only `GraphSkillStore.get_referential_usage` calls it,
    and narrows the result to what its caller may see."""
    skill_full_id = f"{_SKILLS}/{org_id}_{name}"

    # Every read raises: a usage check that could not read the graph must fail, never let a delete go ahead.
    try:
        agent_edges = await graph.get_edges_to_node(skill_full_id, _AGENT_HAS_SKILL, raise_on_error=True)
        used_by_agents: list[dict[str, Any]] = []
        for edge in agent_edges:
            agent_id = edge_source_key(edge)
            if not agent_id:
                continue
            agent_doc = await graph.get_document(agent_id, _AGENT_INSTANCES, raise_on_error=True)
            # A deleted agent's assignment goes when the agent is purged; it doesn't hold the skill.
            if agent_doc and not agent_doc.get("isDeleted"):
                used_by_agents.append({"id": agent_id, "name": agent_doc.get("name", agent_id)})
        relation_edges = await graph.get_edges_to_node(skill_full_id, _RELATION, raise_on_error=True)
    except Exception as e:
        raise SkillGraphUnreadable(f"Who uses skill {name!r} could not be read") from e
    required_by_skills = sorted({
        edge_source_key(edge).removeprefix(f"{org_id}_")
        for edge in relation_edges
        if edge.get("type") == "requires" and edge_source_key(edge) and _requires_bound_to(edge, skill)
    })
    return SkillReferentialUsage(
        used_by_agents=used_by_agents,
        required_by_skills=required_by_skills,
    )


def is_seeded_builtin(doc: Mapping[str, Any]) -> bool:
    """A builtin written by the seeder. `source` alone proves nothing: it is
    read from the SKILL.md frontmatter, which an importer supplies."""
    return doc.get("source") == SkillSource.BUILTIN.value and doc.get("createdBy") == SEED_IDENTITY


def _stored_source(doc: Mapping[str, Any]) -> SkillSource:
    """A member's skill stored as builtin before the store refused that is an ordinary skill of its creator."""
    source = SkillSource(doc.get("source") or "manual")
    return SkillSource.MANUAL if source == SkillSource.BUILTIN and not is_seeded_builtin(doc) else source


def is_builtin(doc: Mapping[str, Any]) -> bool:
    """A builtin skill, which is the whole org's: one the seeder wrote (`is_seeded_builtin`)."""
    return is_seeded_builtin(doc)


def skill_author(doc: Mapping[str, Any]) -> str | None:
    """Who owns a custom skill: its `createdBy`, unless that person was removed (`authorFormer`). A removed author's
    id stays in `createdBy` only so an admin can still transfer the skill (`move_skills`); it gives them nothing."""
    return None if doc.get("authorFormer") is True else doc.get("createdBy")


def is_creator(doc: Mapping[str, Any], user_key: str | None, account_id: str | None = None) -> bool:
    """Whether the person with graph user key `user_key` created this skill. `createdBy` holds the
    creator's user key; a skill a run created before runs stamped the key holds the creator's account
    id instead, so `account_id`, when given, is compared with it. Each is compared with its own kind."""
    created_by = skill_author(doc)
    if not isinstance(created_by, str) or not created_by:
        return False
    return created_by in {person for person in (user_key, account_id) if person}


def held_back_text(name: str) -> str:
    """What a load by name is told of a skill the trust check refuses."""
    return (
        f"Skill {name!r} is not approved for use: the safety check held it back. "
        "Its owner can see why, and change it, on the Skills page"
    )


def unchecked_text(name: str) -> str:
    """What a load by name is told of a skill the trust check could not decide on."""
    return f"Skill {name!r} can't be checked right now, so it can't be used; try again shortly"


@dataclass(frozen=True, slots=True)
class SkillVisibility:
    """Which of an org's skills a reader sees: builtins always; a custom skill when one of ``viewers`` owns it,
    when one of its shares names one of ``viewers``, one of ``teams`` or the org (`SkillSharing.role_for`), or
    when it is ``shared`` with the reader by name, which means assigned to the agent they run. ``viewers=None``
    reads every skill: only the builtin seeder and the reader of content a run already pinned use it. ``teams``
    unset: no team's share applies."""

    viewers: frozenset[str] | None
    shared: frozenset[str] = frozenset()
    teams: frozenset[str] | None = None

    @classmethod
    def everyone(cls) -> SkillVisibility:
        return cls(None)

    @classmethod
    def of(
        cls, viewers: Iterable[str | None], shared: Iterable[str] = (), *, teams: Iterable[str] | None = None,
    ) -> SkillVisibility:
        """One principal can be stamped under several ids (the runtime writes its user id, the REST API and agent
        assignment the graph user key), so all of them are the viewer."""
        return cls(
            frozenset(v for v in viewers if v), frozenset(shared), None if teams is None else frozenset(teams),
        )

    def allows(self, doc: Mapping[str, Any]) -> bool:
        if self.viewers is None or is_seeded_builtin(doc):
            return True
        if skill_author(doc) in self.viewers or doc.get("name") in self.shared:
            return True
        return SkillSharing.of(doc).role_for(self.viewers, self.teams or ()) is not None


def skill_visible_to(
    doc: Mapping[str, Any], viewer: str | None, account_id: str | None = None, teams: Iterable[str] = (),
) -> bool:
    """Whether `viewer` (a user key) may see this skill, by `SkillVisibility`'s rule: a builtin is the whole org's,
    any other skill its creator's (`is_creator`, with the viewer's `account_id` when known) and theirs it is shared
    with (`teams`: the viewer's). `None` is the org-wide view. Callers use the rule
    `app.edition_services.skill_visible_to` names, which an edition may replace together with the store."""
    if viewer is None:
        return SkillVisibility.everyone().allows(doc)
    return SkillVisibility.of([viewer, account_id], teams=teams).allows(doc)


class GraphSkillStore(SkillStore, SkillHistoryReader, SkillCandidateStore):
    def __init__(
        self,
        graph_provider: "IGraphDBProvider",
        org_id: str,
        user_id: str,
        *,
        validator: SkillValidator | None = None,
        visibility: SkillVisibility | None = None,
        allow_builtin_writes: bool = False,
        provenance: Callable[[], SkillProvenance] | None = None,
        is_admin: bool = False,
        reserved_names: Callable[[], Collection[str]] | None = None,
        also_visible: "Collection[str]" = (),
        origins: "SkillOrigins | None" = None,
        own_skills: bool = True,
        account_id: str | None = None,
        agent_grant_owners: Iterable[str] | None = None,
        agent_grant_teams: Iterable[str] = (),
        run_writes: bool = False,
        trust: SkillCheck | None = None,
        pinned: Collection[str] = (),
        held_back: dict[str, str] | None = None,
    ) -> None:
        """`visibility` decides which of the org's skills a read sees (`SkillVisibility`; unstated, the acting
        user's). For a run: `also_visible` names the agent's assigned skills, which its creator chose for everyone
        who uses it, and a read sees them. Given `agent_grant_owners` (the agent owner's ids, none when the owner is
        gone) and `agent_grant_teams` (their teams), an assigned skill, whether named by `also_visible` or by the
        visibility's `shared`, is seen only while that owner can still see it: a share taken back, or the owner
        leaving the team a share names, ends it. `run_writes`: the store of a run, whose writes are the model's; it
        changes no skill that is shared, whoever owns it. `origins` is told where each skill read or created came from,
        and whether the person can open it by themself, for the answer's label (see `ledger_manager.py`);
        `own_skills=False` (a run whose answer others read) leaves out the person's own skills, so a read then sees
        the builtins, the `also_visible` skills and those this store created. `account_id` is the person's account
        id, which a skill a run created before runs stamped the graph user key holds as its `createdBy`.
        `trust` (a run's store): an imported skill it does not admit is left out of `list_skills`, what a load of it
        is told is kept by name in `held_back`, and its content is not handed out; None (the Skills page): its owner
        still reads it. A `pinned` skill stays listed whatever it became: the run reads the content it was admitted with, checked there.

        `is_admin` is set only by a caller that has itself checked the acting
        user's organization role (never from a request body). It lets the store
        change the availability of a builtin; it gives no access to anyone's skill.
        `reserved_names` lists names only the seeder may create."""
        self._graph = graph_provider
        self._is_admin = is_admin
        self._reserved_names = reserved_names
        self._org_id = org_id
        self._user_id = user_id
        self._validator = validator or SkillValidator()
        # Unstated, a store reads as its acting user: an org-wide read must be asked for (CPS SK-4).
        visibility = visibility or SkillVisibility.of([user_id])
        # The agent owner's view, through which alone an assigned skill is seen; None: no owner given.
        self._agent_owner: SkillVisibility | None = None
        if agent_grant_owners is not None:
            also_visible = frozenset(also_visible) | visibility.shared
            visibility = replace(visibility, shared=frozenset())
            self._agent_owner = SkillVisibility.of(agent_grant_owners, teams=agent_grant_teams)
        self._visibility = visibility
        self._run_writes = run_writes
        self._trust = trust
        self._pinned = frozenset(pinned)
        self._held_back = held_back if held_back is not None else {}
        self._allow_builtin_writes = allow_builtin_writes
        # A run's store: every write is that run's model's, stamped with the run's label as it stands then.
        self._provenance = provenance
        # Where each skill a run reads came from, for its answer's label: the agent's assignment, the person's own,
        # a builtin, one this run wrote.
        self._also_visible = frozenset(also_visible)
        self._origins = origins
        self._own_skills = own_skills
        self._account_id = account_id
        # The creation (`_creation`) of each skill this store created.
        self._created: set[tuple[Any, Any]] = set()

    # Which skills are the whole org's. An edition's store may replace it.
    is_builtin = staticmethod(is_builtin)

    def _key(self, name: str) -> str:
        return f"{self._org_id}_{name}"

    @staticmethod
    def _creation(doc: Mapping[str, Any]) -> tuple[Any, Any] | None:
        """What tells one creation of a skill's name from a later one: when it was created."""
        created_at = doc.get("createdAtTimestamp")
        return None if created_at is None else (doc.get("name"), created_at)

    def _created_here(self, doc: Mapping[str, Any]) -> bool:
        creation = self._creation(doc)
        return creation is not None and creation in self._created

    def _origin(self, doc: Mapping[str, Any]) -> SkillOrigin:
        if self.is_builtin(doc):
            return SkillOrigin.BUILTIN
        if self._created_here(doc):
            return SkillOrigin.RUN
        if self._granted(doc):
            return SkillOrigin.AGENT
        return SkillOrigin.PERSON

    def _granted(self, doc: Mapping[str, Any]) -> bool:
        """Whether the run's agent gives this skill: it is assigned, and its owner, when given, can still see it."""
        if doc.get("name") not in self._also_visible:
            return False
        owner = self._agent_owner
        # No owner id (gone, switched off, of another org): nothing is given, not even what the org shares.
        return owner is None or (bool(owner.viewers) and owner.allows(doc))

    def _opens(self, doc: Mapping[str, Any]) -> bool:
        """Whether the person can open this skill by themself, whatever their agent was given. A store
        with no person to ask about says no."""
        viewers = self._visibility.viewers
        if viewers is None:
            return False
        own = SkillVisibility.of([*viewers, self._account_id], teams=self._visibility.teams)
        return own.allows(doc)

    def _seen(self, doc: Mapping[str, Any]) -> None:
        """Tells the run's ledger where a skill it reads came from, for the answer's label."""
        name = doc.get("name")
        if self._origins is not None and isinstance(name, str) and name:
            self._origins.record(name, self._origin(doc), opens=self._opens(doc), label=self._listed_label(doc))

    def _sees(self, doc: Mapping[str, Any]) -> bool:
        """Visible to the reader: theirs, shared with them, or a builtin (`SkillVisibility`). What the agent gives
        (`_granted`) and the skills this store created are always seen; a run whose answer others read (`own_skills=False`)
        sees only those and the builtins, never the person's own or those shared with them."""
        if self._granted(doc) or self._created_here(doc):
            return True
        owner = self._agent_owner
        if owner is not None and doc.get("name") in self._also_visible and not self.is_builtin(doc):
            # Assigned by an agent: given by its owner alone (`in_force`), not by the person's own access; an owner
            # who is gone or switched off (no ids) gives nothing. The assistant, no saved agent, is granted by the
            # person who runs it (`build_runtime_skill_manager`).
            return False
        if not self._own_skills:
            return self.is_builtin(doc)
        return self._visibility.allows(doc)

    def _role(self, doc: Mapping[str, Any]) -> str | None:
        """The acting user's role on a custom skill (`SkillRole`), by each id they are stamped under."""
        if is_creator(doc, self._user_id, self._account_id):
            return SkillRole.OWNER
        ids = {*(self._visibility.viewers or ()), self._user_id, self._account_id}
        return SkillSharing.of(doc).role_for(ids, self._visibility.teams or ())

    def can_see(self, doc: dict) -> bool:
        """The store's visibility rule for one skill document, for the readers built beside it
        (`GraphUsageTracker`), so a skill's usage answers only for what the caller may see."""
        return self._sees(doc)

    def _check_writable(self, name: str, doc: Mapping[str, Any], *, moderation: bool = False) -> None:
        """Raises for a skill the caller can see but may not change. Content, resources, versions and rollback: its
        owner or an editor. `moderation` (sharing, availability and delete): its owner only; for a builtin, a vetted
        admin (availability). A run's model changes no shared skill, even its owner's: what others run is changed
        by people (a prompt could otherwise rewrite it)."""
        if self.is_builtin(doc):
            if not (self._allow_builtin_writes or (moderation and self._is_admin)):
                raise SkillPermissionError(name, "Built-in skills are read-only")
            return
        if self._run_writes and SkillSharing.of(doc).shared:
            raise SkillPermissionError(name, "A shared skill can be changed only from the Skills page")
        role = self._role(doc)
        if role != SkillRole.OWNER and (moderation or role != SkillRole.EDITOR):
            raise SkillPermissionError(name)

    async def _get_writable_doc(self, name: str, *, moderation: bool = False) -> dict | None:
        """The doc to write to, or None when there is none the caller can see.

        Every write that follows is one conditional call bound to this doc with
        `_bound_to`, never a write by key: the doc can be deleted and the name
        created again by someone else between this read and the write. A failed read raises."""
        doc = await self._get_org_doc(name, raise_on_error=True)
        if doc is not None:
            self._check_writable(name, doc, moderation=moderation)
        return doc

    @staticmethod
    def _bound_to(doc: Mapping[str, Any]) -> dict[str, Any]:
        """The expectation that holds only for the doc that was read: its creation (a
        doc stored before generations existed has none, and `None` matches only such a
        doc) and its last write."""
        return {"generation": doc.get("generation"), "updatedAtTimestamp": doc.get("updatedAtTimestamp")}

    async def _missed(self, name: str, read: Mapping[str, Any]) -> SkillConflictError:
        """The error for a conditional write that did not land. The current version is
        reported only while the name still holds the creation that was read; another
        creation, or none, says nothing about what holds the name now."""
        current = await self._get_unscoped_org_doc(name)
        if current is None or current.get("generation") != read.get("generation"):
            return SkillConflictError(name, current_updated_at=0)
        return SkillConflictError(
            name,
            current_updated_at=int(current.get("updatedAtTimestamp") or 0),
            current_version=current.get("version"),
        )

    async def _update_fields(self, name: str, read: Mapping[str, Any], updates: dict[str, Any]) -> None:
        if not await self._graph.update_node_fields_if_match(self._key(name), _SKILLS, updates, self._bound_to(read)):
            raise await self._missed(name, read)

    def _validate_source(self, skill: Skill) -> None:
        if skill.metadata.source == SkillSource.BUILTIN and not self._allow_builtin_writes:
            raise RegistryError("Only the built-in seeder can write built-in skills")

    def _without_seeder_fields(self, skill: Skill) -> Skill:
        """Only the seeder stores a builtin. Everyone else's skill loses the builtin
        source and the pack fields that came in with its SKILL.md."""
        if self._allow_builtin_writes:
            return skill
        source = SkillSource.MANUAL if skill.metadata.source == SkillSource.BUILTIN else skill.metadata.source
        return skill.model_copy(update={"metadata": skill.metadata.model_copy(update={
            "source": source, "pack_name": None, "pack_version": None,
        })})

    # ---- internal doc <-> domain-model mapping -----------------------------

    def _doc_to_metadata(self, doc: dict) -> SkillMetadata:
        """Fast path for listing: builds `SkillMetadata` straight from the
        denormalized doc fields, no SKILL.md parse. Kept in sync with
        `_skill_to_doc` by construction — both read/write the identical
        set of frontmatter fields."""
        return SkillMetadata(
            name=doc["name"],
            description=doc.get("description", ""),
            version=doc.get("version") or "1.0.0",
            category=doc.get("category"),
            subcategory=doc.get("subcategory"),
            tags=list(doc.get("tags") or []),
            concepts=list(doc.get("concepts") or []),
            related=list(doc.get("related") or []),
            requires=list(doc.get("requires") or []),
            status=SkillStatus(doc.get("status") or "active"),
            source=_stored_source(doc),
            created_at=str(doc["createdAtTimestamp"]) if doc.get("createdAtTimestamp") is not None else None,
            updated_at=str(doc["updatedAtTimestamp"]) if doc.get("updatedAtTimestamp") is not None else None,
            deprecated_reason=doc.get("deprecatedReason"),
            replaced_by=doc.get("replacedBy"),
            pack_name=doc.get("packName"),
            pack_version=doc.get("packVersion"),
            invocation_user=doc.get("invocationUser") is True,
            invocation_model=doc.get("invocationModel") is not False,
            arguments=_command_arguments(doc),
        )

    def _doc_to_skill(self, doc: dict) -> Skill:
        """Full body path: parses the stored `content` (always kept
        consistent with the denormalized fields — see `_skill_to_doc`) and
        overlays the resource *listing* derived from the stored
        `resourcePaths` (metadata only: no file is read).

        Lifecycle fields (`updated_at`, status, deprecation) live on the
        graph document, not in SKILL.md — copy them onto metadata so
        GET /skills/:name can round-trip the If-Match token."""
        skill = parse_skill_md(doc["content"], expected_name=doc.get("name"), validator=self._validator)
        graph_meta = self._doc_to_metadata(doc)
        return skill.model_copy(update={
            "resources": _resource_listing(_resource_paths(doc)),
            "metadata": skill.metadata.model_copy(update={
                "created_at": graph_meta.created_at,
                "updated_at": graph_meta.updated_at,
                "status": graph_meta.status,
                "source": graph_meta.source,
                "version": graph_meta.version,
                "deprecated_reason": graph_meta.deprecated_reason,
                "replaced_by": graph_meta.replaced_by,
            }),
        })

    def _skill_to_doc(
        self,
        skill: Skill,
        *,
        resources: Mapping[str, _ResourceRef],
        created_by: str,
        created_at: int,
        updated_at: int,
        updated_by: str | None = None,
        usage: dict[str, Any] | None = None,
        generation: str | None = None,
    ) -> dict[str, Any]:
        """The single place a `Skill` becomes a document — `content` is
        ALWAYS re-rendered from `skill` here (never the caller's raw input
        string) specifically so the denormalized fields below and the full
        SKILL.md text can never drift apart.

        `usage` (the `GraphUsageTracker` counters — see `graph_tracker.py`)
        defaults to zeroed-out fresh values: every CRUD path here does a
        full-document `batch_upsert_nodes` overwrite, so a caller updating
        an EXISTING skill must pass `_extract_usage(existing_doc)` through,
        or that skill's accumulated usage history is silently wiped on
        every edit."""
        m = skill.metadata
        doc: dict[str, Any] = {
            "id": self._key(m.name),
            "orgId": self._org_id,
            "name": m.name,
            "description": m.description,
            "content": render_skill_md(skill),
            **_resource_fields(resources),
            "category": m.category,
            "subcategory": m.subcategory,
            "tags": list(m.tags),
            "concepts": list(m.concepts),
            "related": list(m.related),
            "requires": list(m.requires),
            "status": m.status.value,
            "source": m.source.value,
            "version": m.version,
            "deprecatedReason": m.deprecated_reason,
            "replacedBy": m.replaced_by,
            "packName": m.pack_name,
            "packVersion": m.pack_version,
            # Flat: a Neo4j property holds no maps, so the arguments travel as JSON text.
            "invocationUser": m.invocation_user,
            "invocationModel": m.invocation_model,
            "commandArguments": json.dumps([a.wire() for a in m.arguments]) if m.arguments else None,
            "createdBy": created_by,
            "updatedBy": updated_by,
            "createdAtTimestamp": created_at,
            "updatedAtTimestamp": updated_at,
        }
        doc.update(usage if usage is not None else _default_usage())
        if generation:
            doc["generation"] = generation
        return doc

    @staticmethod
    def _apply_category_defaults(skill: Skill, category: str | None, subcategory: str | None) -> Skill:
        """An explicit frontmatter value always wins — `category`/
        `subcategory` args are only a default for skills whose SKILL.md
        didn't declare them, matching `FilesystemSkillStore`'s precedence."""
        updates: dict[str, str] = {}
        if category is not None and skill.metadata.category is None:
            updates["category"] = category
        if subcategory is not None and skill.metadata.subcategory is None:
            updates["subcategory"] = subcategory
        if not updates:
            return skill
        return skill.model_copy(update={"metadata": skill.metadata.model_copy(update=updates)})

    def _stamped(
        self, skill: Skill, existing: dict | None, provenance: SkillProvenance | None,
    ) -> tuple[Skill, list[str]]:
        """``skill`` with the label its content now carries, and the conversations it derives from. Labels only
        rise: the stored skill's label, the one the content brings and the writing run's are joined, so neither
        an edit nor a rollback sheds what a run put in (FOLLOWUPS1-1)."""
        sessions = [str(s) for s in (existing or {}).get("sourceSessionIds") or []]
        labels = [skill.metadata.label]
        if existing is not None:
            labels.append(self._stored_label(existing))
        if provenance is not None:
            labels.append(provenance.label if provenance.label is not None else dict(UNKNOWN_LABEL))
            if provenance.session_id and provenance.session_id not in sessions:
                sessions.append(provenance.session_id)
        label = join_wire(labels)
        if label != skill.metadata.label:
            skill = skill.model_copy(update={"metadata": skill.metadata.model_copy(update={"label": label})})
        return skill, sessions

    def _stored_label(self, doc: Mapping[str, Any]) -> dict | None:
        """The label of the stored text (`content_label`), which the listing's own columns don't hold."""
        try:
            stored = parse_skill_md(doc["content"], expected_name=doc.get("name"), validator=self._validator)
        except Exception:
            # Unparseable stored content cannot show it holds nothing a run wrote, whoever created the skill.
            return dict(UNKNOWN_LABEL)
        return content_label(stored.metadata)

    def _listed_label(self, doc: Mapping[str, Any]) -> dict | None:
        """`_stored_label` for the skills of every run's catalog: a text that can't carry a label is not parsed for it,
        and any other only once."""
        content = doc.get("content")
        if not isinstance(content, str):
            return self._stored_label(doc)
        head = _FRONTMATTER.match(content)
        if head is not None and not any(word in head[1] for word in _LABEL_WORDS):
            return None
        digest = hashlib.sha256(content.encode("utf-8", "surrogatepass")).digest()
        if digest not in _labels_by_text:
            _labels_by_text[digest] = (doc.get("name"), self._stored_label(doc))
        name, label = _labels_by_text[digest]
        return label if name == doc.get("name") else self._stored_label(doc)

    def _stamped_columns(self, doc: dict) -> dict[str, Any]:
        """A run's resource write changes no SKILL.md text, but its label and conversation go on the skill."""
        provenance = self._write_provenance()
        if provenance is None:
            return {}
        skill, sessions = self._stamped(self._doc_to_skill(doc), doc, provenance)
        return {"content": render_skill_md(skill), "sourceSessionIds": sessions}

    def _write_provenance(self) -> SkillProvenance | None:
        """The run a write is stamped with. Every write that stamps content or queues a candidate asks for it
        first, so a store with no user (a run whose user could not be identified) refuses those writes here."""
        if not self._user_id:
            raise RegistryError("Skills can't be changed in this run: your account could not be identified.")
        return self._provenance() if self._provenance is not None else None

    async def _get_org_doc(self, name: str, *, transaction: str | None = None, raise_on_error: bool = True) -> dict | None:
        doc = await self._get_unscoped_org_doc(name, transaction=transaction, raise_on_error=raise_on_error)
        if doc is None or not self._sees(doc):
            return None
        self._seen(doc)
        return doc

    async def _get_unscoped_org_doc(
        self, name: str, *, transaction: str | None = None, raise_on_error: bool = True
    ) -> dict | None:
        """The org's doc for `name` whoever created it, before the visibility check `_get_org_doc` adds. Creates
        and deletes decide on this, never on the visibility-scoped view: a skill the caller cannot see still holds
        the key. A failed read raises `SkillGraphUnreadable` unless ``raise_on_error`` is False: it is not absence."""
        read = {"raise_on_error": True} if raise_on_error else {}
        try:
            doc = await self._graph.get_document(self._key(name), _SKILLS, transaction=transaction, **read)
        except Exception as e:
            raise SkillGraphUnreadable(f"Skill {name!r} could not be read") from e
        if doc is None or org_of(doc) != self._org_id:
            return None
        return doc

    async def _org_skill_docs(self) -> list[dict]:
        """Every skill doc of the org, unscoped. A failed read raises `SkillGraphUnreadable`: it is not "none"."""
        try:
            return await self._graph.get_nodes_by_filters(_SKILLS, {"orgId": self._org_id}, raise_on_error=True)
        except Exception as e:
            raise SkillGraphUnreadable("The org's skills could not be listed") from e

    async def _require_trusted(self, doc: Mapping[str, Any] | None) -> None:
        """Raises `RegistryError` for an imported skill whose content, as `doc` holds it, a run may not use."""
        if self._trust is None or doc is None:
            return
        from app.agents.agent_loop.skills.bundle_source import check_document
        from app.harness.supply_chain.skills import SkillUntrusted

        name = doc["name"]
        try:
            _ = await check_document(self, self._org_id, doc, self._trust)
        except SkillUntrusted as e:
            raise RegistryError(unchecked_text(name) if e.undecided else held_back_text(name)) from e
        except SkillResourcesUnavailable as e:
            # Unread is unchecked: not handed out, but not called refused either.
            raise RegistryError(skill_files_refusal_text(name, e)) from e

    async def _trusted(self, docs: list[dict]) -> list[dict]:
        """``docs`` without those a run may not use. A pinned one stays, but with none of the words it holds now. So
        does a disabled import, unchecked: no run loads it, and nothing of it is shown."""
        from app.harness.supply_chain.skills import IMPORTED, skill_source

        gate = asyncio.Semaphore(_TRUST_CHECKS)

        def wordless(doc: dict) -> dict:
            return {k: v for k, v in doc.items() if k not in _WORDS_SHOWN}

        async def usable(doc: dict) -> dict | None:
            if self._trust is not None and doc.get("status") == SkillStatus.DISABLED.value:
                imported = skill_source({"SKILL.md": str(doc.get("content") or "").encode("utf-8")}) == IMPORTED
                return wordless(doc) if imported else doc
            try:
                async with gate:
                    await self._require_trusted(doc)
            except RegistryError as e:
                if doc["name"] in self._pinned:
                    return wordless(doc)
                if isinstance(e.__cause__, SkillResourcesUnavailable):
                    logger.warning("skill %r: its files could not be read for the trust check, not listed", doc["name"])
                else:
                    self._held_back[doc["name"]] = str(e)
                return None
            _ = self._held_back.pop(doc["name"], None)
            return doc

        return [doc for doc in await asyncio.gather(*(usable(doc) for doc in docs)) if doc is not None]

    # ---- SkillReader --------------------------------------------------

    async def list_skills(self, filter: SkillFilter | None = None) -> list[SkillMetadata]:
        # Raises: a failed read answered as no skills would drop every assigned skill from a run's offer.
        docs = await self._org_skill_docs()
        docs = await self._trusted([d for d in docs if self._sees(d)])
        for doc in docs:
            self._seen(doc)
        metadatas = [self._doc_to_metadata(d) for d in docs]
        if filter is not None:
            metadatas = [m for m in metadatas if matches_filter(m, filter)]
        return metadatas

    async def get_skill(self, name: str) -> Skill | None:
        doc = await self._get_org_doc(name, raise_on_error=True)  # a failed read is not a missing skill
        await self._require_trusted(doc)
        return self._doc_to_skill(doc) if doc is not None else None

    async def get_resource(self, skill_name: str, resource_path: str) -> str | bytes | None:
        doc = await self._get_org_doc(skill_name, raise_on_error=True)
        await self._require_trusted(doc)
        if doc is None:
            return None
        return (await _read_resources(self._org_id, doc, only=resource_path)).get(resource_path)

    async def get_resources(self, skill_name: str) -> dict[str, str | bytes]:
        """Overrides `SkillReader`'s default N+1 loop: one `get_document`
        call names every file, which are then read from blob storage
        together — see `SkillBundleResolver`, the caller this exists for."""
        doc = await self._get_org_doc(skill_name, raise_on_error=True)  # {} would stage the skill with no files
        await self._require_trusted(doc)
        if doc is None:
            return {}
        return await _read_resources(self._org_id, doc)

    async def _content_doc(self, name: str, version: str | None) -> dict | None:
        current = await self._get_unscoped_org_doc(name, raise_on_error=True)  # None here reads as "no content"
        if current is not None and version in (None, current.get("version") or "1.0.0"):
            return current
        if version is None:
            return None
        return await self._get_version_doc(name, version, current)

    async def content_files(self, name: str, version: str | None = None) -> dict[str, str | bytes] | None:
        """`SKILL.md` and resources of the current content, or of `version`
        (current or archived), ignoring visibility scoping and deletion: a run
        pinned the content when it was granted, and the version log keeps
        what a deleted skill held. None for an unknown skill or version."""
        doc = await self._content_doc(name, version)
        if doc is None:
            return None
        return {**await _read_resources(self._org_id, doc), "SKILL.md": doc.get("content") or ""}

    async def content_manifest(self, name: str, version: str | None = None) -> dict[str, tuple[str, int]] | None:
        """`{path: (sha256, size)}` of what `content_files` returns, from metadata alone: no file is read, so a
        pin's digest can be found without downloading the files."""
        doc = await self._content_doc(name, version)
        if doc is None:
            return None
        content = doc.get("content") or ""
        if not isinstance(content, str):
            return None  # no SKILL.md text: nothing a run could pin
        skill_md = content.encode("utf-8")
        if _is_blob_shaped(doc):
            manifest = {path: (ref.sha256, ref.size) for path, ref in _refs_of(doc).items()}
        else:
            manifest = {
                path: (hashlib.sha256(data).hexdigest(), len(data))
                for path, data in ((p, resource_bytes(c)) for p, c in _inline_resources(doc).items())
            }
        return {**manifest, "SKILL.md": (hashlib.sha256(skill_md).hexdigest(), len(skill_md))}

    async def content_versions(self, name: str) -> list[str]:
        """Every version `content_files` can return, current first."""
        current = await self._get_unscoped_org_doc(name)
        versions: list[str] = []
        if current is not None:
            versions.append(current.get("version") or "1.0.0")
        for doc in sorted(await self._version_docs(name, current), key=lambda d: int(d.get("createdAtTimestamp") or 0), reverse=True):
            version = doc.get("version") or "0.0.0"
            if version not in versions:
                versions.append(version)
        return versions

    # ---- One stored document's content, for pinned reads ---------------
    # A pin is matched on a document's manifest and then served from that same document, so an edit between the
    # two reads cannot put other bytes under the matched digest (`bundle_source.GraphSkillSource.pinned_files`).

    async def content_document(self, name: str, version: str | None = None) -> dict | None:
        """The stored document `content_files(name, version)` reads (current when ``version`` is None), as read
        now; pass it to `document_manifest` / `document_file_bytes`. None for an unknown skill or version."""
        return await self._content_doc(name, version)

    @staticmethod
    def document_manifest(doc: Mapping[str, Any]) -> dict[str, tuple[str, int]]:
        """`content_manifest` of one document read by `content_document`: `{path: (sha256, size)}`, SKILL.md
        included, from metadata alone."""
        skill_md = (doc.get("content") or "").encode("utf-8")
        if _is_blob_shaped(doc):
            manifest = {path: (ref.sha256, ref.size) for path, ref in _refs_of(doc).items()}
        else:
            manifest = {
                path: (hashlib.sha256(data).hexdigest(), len(data))
                for path, data in ((p, resource_bytes(c)) for p, c in _inline_resources(doc).items())
            }
        return {**manifest, "SKILL.md": (hashlib.sha256(skill_md).hexdigest(), len(skill_md))}

    async def document_file_bytes(self, doc: Mapping[str, Any]) -> dict[str, bytes]:
        """Every file of one document read by `content_document`, SKILL.md included, as stored bytes (a text file
        is not decoded): each blob is checked against the hash that document records for it."""
        skill_md = (doc.get("content") or "").encode("utf-8")
        if not _is_blob_shaped(doc):
            return {**{p: resource_bytes(c) for p, c in _inline_resources(doc).items()}, "SKILL.md": skill_md}
        refs = _refs_of(doc)
        data = await fetch_many(
            self._org_id, {p: r.document_id for p, r in refs.items()}, {p: r.sha256 for p, r in refs.items()},
            builtin=_seeded(doc),
        )
        for path, ref in refs.items():
            if hashlib.sha256(data[path]).hexdigest() != ref.sha256:
                logger.warning("skill file %r (document %s) does not match its stored hash", path, ref.document_id)
                raise SkillResourcesDamaged(f"skill file {path!r} does not match its stored hash")
        return {**data, "SKILL.md": skill_md}

    async def in_force(self, name: str, agent_key: str | None, viewers: Iterable[str | None] = ()) -> bool:
        """Whether a run pinned to ``name`` may still use it: the skill exists and is not disabled, and it is still
        offered to the run (``skills.offer``): a builtin, assigned to the run's agent while the agent's owner can
        still see it, or the run's person's own
        (``viewers``) or shared with them while the agent assigns none. Deletion, disabling and unassignment narrow runs in flight (FB-11); an edit does not, since a
        run reads its pinned content from history."""
        key = self._key(name)
        # Every read raises: a failed read must not withdraw a pinned skill as if it were gone.
        doc = await self._graph.get_document(key, _SKILLS, raise_on_error=True)
        if doc is None or org_of(doc) != self._org_id or doc.get("status") == SkillStatus.DISABLED.value:
            return False
        if is_seeded_builtin(doc):
            return True
        if agent_key is not None and await self._graph.get_edge(
            from_id=agent_key, from_collection=_AGENT_INSTANCES, to_id=key, to_collection=_SKILLS,
            collection=_AGENT_HAS_SKILL, raise_on_error=True,
        ) is not None:
            return await self._agent_owner_sees(agent_key, doc)
        # The person's own skill, or one shared with them (with no agent, too: a withdrawn share ends the pin), is
        # offered only while the agent assigns none: an assignment replaces them.
        ids = {v for v in viewers if v}
        if skill_author(doc) not in ids:
            sharing = SkillSharing.of(doc)
            if not sharing.shared or sharing.role_for(ids, await member_teams(self._graph, self._org_id, ids)) is None:
                return False
        return agent_key is None or not await self._graph.get_edges_from_node(
            f"{_AGENT_INSTANCES}/{agent_key}", _AGENT_HAS_SKILL, raise_on_error=True,
        )

    async def _agent_owner_sees(self, agent_key: str, doc: Mapping[str, Any]) -> bool:
        """Whether the owner of the agent ``agent_key`` can still see ``doc`` (`edition_services.skill_visible_to`): an
        assignment gives a skill only while they can. An owner who is gone, switched off or of another org gives
        nothing."""
        from app.edition_services import skill_visible_to
        from app.utils.user_lookup import is_live_identity

        # A failed read raises: an unreadable owner is not a gone one, which would withdraw the skill.
        agent = await self._graph.get_document(agent_key, _AGENT_INSTANCES, raise_on_error=True)
        owner = agent.get("createdBy") if isinstance(agent, dict) else None
        if not isinstance(owner, str) or not owner:
            return False
        user = await self._graph.get_document(owner, _USERS, raise_on_error=True)
        if not isinstance(user, dict):
            # An agent stored before owner keys names its owner's account id.
            user = await self._graph.get_user_by_user_id(owner, raise_on_error=True, org_id=self._org_id)
        key = user.get("_key") if isinstance(user, dict) else None
        if not key or org_of(user) != self._org_id or not is_live_identity(user):
            return False
        return skill_visible_to(doc, key, user.get("userId"), await member_teams(self._graph, self._org_id, [key]))

    async def exists(self, name: str) -> bool:
        return await self._get_org_doc(name) is not None

    async def created_by(self, name: str) -> str | None:
        """Who wrote the org's skill ``name``, whoever may see it; None: no such skill."""
        doc = await self._get_unscoped_org_doc(name)
        return doc.get("createdBy") if doc is not None else None

    async def get_status(self, name: str, *, transaction: str | None = None) -> str | None:
        """The stored status of a skill the caller may see (a doc without one is active), or None.
        Read inside `transaction` when the caller writes in one: the agent builder links skills
        inside the agent's write."""
        doc = await self._get_org_doc(name, transaction=transaction)
        return (doc.get("status") or SkillStatus.ACTIVE.value) if doc is not None else None

    async def creation(self, name: str, *, transaction: str | None = None) -> dict[str, Any] | None:
        """Which creation of the org's skill of this name holds it now, whoever may see it (``generation``,
        ``createdAtTimestamp`` and ``createdBy``), or None when there is none: an agent's save tells the skill it linked from one created
        under that name since. A read that fails raises, so the save rolls back rather than drop a link it could not
        check."""
        doc = await self._get_org_doc(name, transaction=transaction, raise_on_error=True) or (
            await self._get_unscoped_org_doc(name, transaction=transaction, raise_on_error=True)
        )
        if doc is None:
            return None
        return {
            "generation": doc.get("generation"),
            "createdAtTimestamp": int(doc.get("createdAtTimestamp") or 0),
            "createdBy": doc.get("createdBy"),
        }

    async def hidden_reason(self, name: str, *, transaction: str | None = None) -> str:
        """Why `get_status` answered None, for the log line only: "unknown" (no skill of this name in the
        bound org) or "not_owned" (the org has one the caller may not see); "visible" when there is nothing to explain."""
        if await self._get_org_doc(name, transaction=transaction) is not None:
            return "visible"
        return "unknown" if await self._get_unscoped_org_doc(name, transaction=transaction) is None else "not_owned"

    async def get_provenance(self, name: str) -> dict[str, Any] | None:
        """`{created_by, updated_by, pack_name, pack_version}` off the raw
        stored doc, or None if unknown — used by `BuiltinSkillSeeder` to
        detect whether an org has edited a builtin-sourced skill since it
        was last seeded. Deliberately not part of `SkillReader`: who
        wrote/touched a skill is a storage-provenance concern the portable
        `SkillMetadata`/`Skill` domain model has no business carrying."""
        doc = await self._get_org_doc(name)
        if doc is None:
            return None
        return {
            "created_by": doc.get("createdBy"),
            "updated_by": doc.get("updatedBy"),
            "pack_name": doc.get("packName"),
            "pack_version": doc.get("packVersion"),
        }

    async def sharing(self, name: str) -> SkillSharing | None:
        doc = await self._get_org_doc(name, raise_on_error=True)
        return SkillSharing.of(doc) if doc is not None else None

    async def owns(self, name: str) -> bool:
        """Whether the caller owns this skill: a builtin (shipped with the product) or one they created. A skill
        the caller cannot see, or only sees because it was shared with them or their agent, is not theirs."""
        doc = await self._get_org_doc(name)
        return doc is not None and (self.is_builtin(doc) or is_creator(doc, self._user_id, self._account_id))

    async def sharings(self) -> dict[str, SkillSharing]:
        """Every visible skill's sharing by name, in one read, for a listing."""
        docs = await self._org_skill_docs()
        return {d["name"]: SkillSharing.of(d) for d in docs if self._sees(d)}

    async def share(
        self, name: str, shares: Iterable[SkillShare], expected_updated_at: int | None = None,
    ) -> SkillSharing:
        """Sets who a skill is shared with, replacing its shares (one per person, team or the org; the last given
        wins). Only its owner may. The change is kept in the skill's audit trail. `expected_updated_at`: the last
        save the caller read the shares at; a skill saved since is a conflict, so a list read before another change
        never replaces it."""
        doc = await self._get_writable_doc(name, moderation=True)
        if doc is None:
            raise RegistryError(f"Skill {name!r} not found")
        if self.is_builtin(doc):
            raise SkillPermissionError(name, "Built-in skills are read-only")
        observed = int(doc.get("updatedAtTimestamp") or 0)
        if expected_updated_at is not None and observed != expected_updated_at:
            raise SkillConflictError(name, current_updated_at=observed, current_version=doc.get("version"))
        stored = list({(s.target, s.id): s.stored() for s in shares}.values())
        columns = {
            # A skill from before generations has its history stamped first: who may have written it changes here.
            "generation": (await self._with_generation(doc))["generation"],
            "shares": stored,
            # The scope a skill held before shares had roles no longer applies: `shares` says it all.
            "scope": SkillScope.PERSONAL,
            "teamId": None,
            "updatedBy": self._user_id,
            "updatedAtTimestamp": _next_updated_at(doc.get("updatedAtTimestamp")),
            **audit_columns(doc, "shared", self._user_id, ",".join(stored)),
        }
        await self._update_fields(name, doc, columns)
        return SkillSharing.of({**doc, **columns})

    async def labels(self) -> dict[str, SkillLabels]:
        """Every visible skill's labels by name, in one read, for a listing."""
        docs = await self._org_skill_docs()
        return {d["name"]: SkillLabels.of(d) for d in docs if self._sees(d)}

    async def label(self, name: str) -> SkillLabels | None:
        doc = await self._get_org_doc(name)
        return SkillLabels.of(doc) if doc is not None else None

    async def file_warnings(self, name: str) -> dict[str, str]:
        """`{path: warning}` of the skill's files that carry one (a macro, an external link, ...), as stored with
        them when they were added. A file stored before warnings, or a document whose files can't be read, has none."""
        doc = await self._get_org_doc(name)
        if doc is None or not _is_blob_shaped(doc):
            return {}
        try:
            refs = _refs_of(doc)
        except _MalformedFiles:
            return {}
        return {path: ref.warning for path, ref in refs.items() if ref.warning}

    async def rename(self, name: str, display_name: str | None, expected_updated_at: int | None = None) -> SkillLabels:
        """Give a skill the name people see (UI-B4); ``None`` goes back to its id. Its ``name`` stays: agents,
        installations, commands and history reach it by that, so nothing that names it changes. A name another skill
        of the org shows (its display name or, without one, its id) is refused, whoever can see that skill."""
        doc = await self._get_writable_doc(name)
        if doc is None:
            raise RegistryError(f"Skill {name!r} not found")
        if is_seeded_builtin(doc):
            raise SkillPermissionError(name, "Built-in skills are read-only")
        wanted = " ".join((display_name or "").split()) or None
        if wanted is not None and len(wanted) > MAX_DISPLAY_NAME:
            raise RegistryError(f"A skill name is at most {MAX_DISPLAY_NAME} characters")
        if wanted is not None:
            key = _display_key(wanted)
            for other in await self._org_skill_docs():
                if other.get("name") == name:
                    continue
                if key in {_display_key(str(other.get("displayName") or "")), _display_key(str(other.get("name") or ""))}:
                    raise RegistryError("Skill name is unavailable")
        if (doc.get("displayName") or None) == wanted:
            return SkillLabels.of(doc)
        observed = int(doc.get("updatedAtTimestamp") or 0)
        if expected_updated_at is not None and observed != expected_updated_at:
            raise SkillConflictError(name, current_updated_at=observed, current_version=doc.get("version"))
        merged = {
            **{k: v for k, v in doc.items() if k != "displayName"},
            **({"displayName": wanted} if wanted is not None else {}),
            "updatedBy": self._user_id,
            "updatedAtTimestamp": _next_updated_at(observed),
        }
        if not await self._graph.update_node_if_match(
            self._key(name), _SKILLS, merged, "updatedAtTimestamp", observed,
            expected={"generation": self._bound_to(doc)["generation"]},
        ):
            raise await self._missed(name, doc)
        return SkillLabels.of(merged)

    # ---- SkillWriter ----------------------------------------------------

    def _validate_resources(self, resources: Mapping[str, str | bytes], skill_md: str) -> None:
        """Paths and sizes of the files a write will hold, with the SKILL.md text it writes beside them: a run pins
        the two together, under the harness's limits."""
        for path in resources:
            self._validator.validate_resource_path(path)
        self._validator.validate_resource_budget(resources, skill_md=skill_md)

    async def _store_files(
        self, name: str, resources: Mapping[str, str | bytes], reuse: Mapping[str, _ResourceRef] | None = None,
        *, verify: bool = True,
    ) -> dict[str, _ResourceRef]:
        """Puts each file in blob storage, unless ``reuse`` (refs this skill already holds) has the same content and
        its blob still holds it (``verify``): uploading a file again is how a missing or damaged one is repaired.
        A write whose commit then fails reclaims what nothing names (`_reclaim`; a create, `_discard_unsaved_files`).
        shortcut: when the graph can't be asked which files are named, they stay unreferenced; a sweep over the
        `skills/` storage path can reclaim them if that ever matters."""
        known = {(r.sha256, r.content_type): r for r in (reuse or {}).values()}
        refs: dict[str, _ResourceRef] = {}
        stored: set[str] = set()
        try:
            for path, content in resources.items():
                data = resource_bytes(content)
                ctype = content_type_for(path, content)
                sha = hashlib.sha256(data).hexdigest()
                ref = known.get((sha, ctype))
                if ref is not None and verify and ref.document_id not in stored and not await self._still_holds(ref):
                    ref = None
                # A warning is per path: a blob reused from another path keeps its document, not that path's warning.
                own = (reuse or {}).get(path)
                if own is not None and own.sha256 == sha and not isinstance(data, AdmittedBytes):
                    warning = own.warning  # the same file, unchanged: checked when it was stored
                else:
                    # The route's verdict rides on admitted bytes (`AdmittedBytes`); other bytes are checked here.
                    warning = await asyncio.to_thread(file_warning, path, data) if isinstance(content, bytes) else ""
                if ref is None:
                    document_id = await skill_resource_blobs().put(self._org_id, self._key(name), path, data, ctype)
                    stored.add(document_id)
                    ref = known[(sha, ctype)] = _ResourceRef(document_id, len(data), sha, ctype, warning)
                refs[path] = ref if ref.warning == warning else replace(ref, warning=warning)
        except BaseException:
            # A later file failed: the ones this call already stored are named by nothing.
            await self._purge_unreferenced(stored)
            raise
        return refs

    async def _still_holds(self, ref: _ResourceRef) -> bool:
        """Whether ``ref``'s blob is there with the bytes it records. Storage being down is an error, not a no."""
        try:
            data = await skill_resource_blobs().get(self._org_id, ref.document_id)
        except SkillResourcesDamaged:
            return False
        return hashlib.sha256(data).hexdigest() == ref.sha256

    async def _reclaim(self, name: str, document_ids: set[str]) -> None:
        """Files a write stored before its commit failed. A failure can come after the commit landed (a lost reply),
        so the graph decides, not the error: only those no document of the skill names are purged, and none when the
        graph can't be asked (left unreferenced at worst, never purged under a version that names them)."""
        if not document_ids:
            return
        try:
            # A read that fails must not read as "no live skill": that would purge files a landed commit names.
            current = await self._graph.get_document(self._key(name), _SKILLS, raise_on_error=True)
            versions = await self._graph.get_nodes_by_filters(
                _VERSIONS, {"orgId": self._org_id, "name": name}, raise_on_error=True,
            )
        except Exception:
            logger.warning(
                "skill %s: %d stored file(s) kept: could not check which the skill names",
                self._key(name), len(document_ids), exc_info=True,
            )
            return
        await self._purge_unreferenced(document_ids - _document_ids([d for d in (current, *versions) if d]))

    async def _current_refs(self, doc: Mapping[str, Any], *, without: str | None = None) -> dict[str, _ResourceRef]:
        """The refs of ``doc``'s files, bar ``without``: a document from before blob storage has its inline files
        stored now (``without`` is not), so every write leaves only metadata in the graph."""
        if _is_blob_shaped(doc):
            refs = _refs_of(doc)
            refs.pop(without, None)
            return refs
        files = _inline_resources(doc)
        files.pop(without, None)
        return await self._store_files(str(doc["name"]), files)

    async def move_inline_files(self, name: str) -> InlineMove:
        """Moves the inline files of the skill ``name`` and its version log to blob storage
        (`skill_resources_blob_migration`): a file that several documents hold is stored once. Visibility is not
        applied: the store must read every skill (`SkillVisibility.everyone()`).

        Each document gets only its file columns written, bound to the token it was read at, so a field another
        writer set meanwhile (an author erasure, an audit entry) stays. A skill's `updatedAtTimestamp` moves on: a
        writer that read the skill before the move and writes the whole document back under that token misses
        instead of putting the inline files back. A document written meanwhile is read again and tried again, its
        files reused by hash, up to `_MOVE_ATTEMPTS` times; then it is left for the next pass. A document whose
        file columns cannot be paired up is skipped and logged: no pass can move it."""
        reuse: dict[str, _ResourceRef] = {}
        result = InlineMove(0, 0, 0)
        targets: list[tuple[str, dict]] = []
        skill_doc = await self._graph.get_document(self._key(name), _SKILLS, raise_on_error=True)
        if skill_doc is not None and org_of(skill_doc) == self._org_id:
            targets.append((_SKILLS, skill_doc))
        versions = await self._graph.get_nodes_by_filters(
            _VERSIONS, {"orgId": self._org_id, "name": name}, raise_on_error=True,
        )
        targets += [(_VERSIONS, v) for v in versions]
        for collection, doc in targets:
            outcome = await self._move_document(name, collection, doc, reuse)
            if outcome is not None:
                result = result._replace(**{outcome: getattr(result, outcome) + 1})
        return result

    async def _move_document(
        self, name: str, collection: str, doc: dict | None, reuse: dict[str, _ResourceRef],
    ) -> str | None:
        """One document of `move_inline_files`: ``"moved"``, ``"later"``, ``"skipped"``, or None (nothing inline,
        or gone). A version is never edited, but a snapshot written again under its id changes its
        `createdAtTimestamp`, so that is its token."""
        key = _doc_id(doc) if doc is not None else None
        token = "updatedAtTimestamp" if collection == _SKILLS else "createdAtTimestamp"
        fresh: set[str] = set()
        for _ in range(_MOVE_ATTEMPTS):
            if key is None or doc is None or org_of(doc) != self._org_id or not _holds_inline_files(doc):
                await self._purge_unreferenced(fresh)
                # Gone from storage now (or about to be): a later document of the skill holding the same file must
                # store it again, not name a purged document.
                for document_id in fresh:
                    reuse.pop(document_id, None)
                return None
            try:
                if _is_blob_shaped(doc):
                    refs = _refs_of(doc)  # only a leftover legacy map to clear
                else:
                    known = {r.document_id for r in reuse.values()}
                    refs = await self._store_files(name, _inline_resources(doc), reuse, verify=False)
                    fresh |= {r.document_id for r in refs.values()} - known
            except _MalformedFiles:
                logger.warning(
                    "skill files to blob storage: skipped %s %s (skill %s): its file columns cannot be paired up",
                    collection, key, self._key(name),
                )
                return "skipped"
            reuse.update({r.document_id: r for r in refs.values()})
            fields: dict[str, Any] = dict(_resource_fields(refs))
            if collection == _SKILLS:
                fields["updatedAtTimestamp"] = _next_updated_at(doc.get("updatedAtTimestamp"))
            # The generation too: a skill deleted and created again under the key could carry the same token. And that it
            # still names the stored files it named when read (none, or some beside inline ones): a move that stalled past
            # its lease must not write over another's, whose files the orphan janitor already counts on.
            expected = {token: doc.get(token), "generation": doc.get("generation"), "resourceDocIds": doc.get("resourceDocIds")}
            if await self._graph.update_node_fields_if_match(
                key, collection, fields, expected, unset=("resources",) if "resources" in doc else (),
            ):
                return "moved"
            doc = await self._graph.get_document(key, collection, raise_on_error=True)
        # Written on every try (a skill in constant use bumps its token with each activation): named, so a pass
        # that keeps leaving the same document behind can be traced to it.
        logger.info(
            "skill files to blob storage: %s %s (skill %s) changed on each of %d tries; left for the next pass",
            collection, key, self._key(name), _MOVE_ATTEMPTS,
        )
        # The next pass stores them again: what this one stored is named by nothing.
        await self._purge_unreferenced(fresh)
        for document_id in fresh:
            reuse.pop(document_id, None)
        return "later"

    async def _purge_unreferenced(self, document_ids: set[str]) -> None:
        """Files stored for a document that will not name them (it went meanwhile, a move is left for later, a later
        file of the same write failed): nothing names them, so they go now. A failed purge leaves them
        unreferenced, as any write whose graph update fails does."""
        if not document_ids:
            return
        try:
            await purge_many(self._org_id, document_ids)
        except SkillResourcesUnavailable:
            logger.warning("skill files to blob storage: %d stored file(s) left unreferenced", len(document_ids))

    async def ensure_name_available(self, name: str) -> None:
        """Refuses a name any skill of the org holds, whoever can see it: `create_skill`'s own check, also asked by a
        create that has files to read first, so a taken name is refused before any is read."""
        if not self._allow_builtin_writes and self._reserved_names is not None and name in self._reserved_names():
            raise SkillNameReservedError(name)
        # Visibility-filtered existence must not turn a hidden record into an upsert.
        if await self._graph.get_document(self._key(name), _SKILLS, raise_on_error=True) is not None:
            raise SkillAlreadyExistsError(name)

    async def create_skill(
        self, name: str, content: str, category: str | None = None, subcategory: str | None = None,
        resources: Mapping[str, str | bytes] | None = None, *, provenance: SkillProvenance | None = None,
        change_note: str | None = None, approved_by: str | None = None,
    ) -> SkillMetadata:
        if not self._org_id or not self._user_id:
            # A skill is held by its organization and owned by its creator: a store missing either cannot create one.
            raise RegistryError("A skill is created only by a known user of an organization")
        await self.ensure_name_available(name)
        skill = parse_skill_md(content, expected_name=name, validator=self._validator)
        self._validator.validate_skill(skill, expected_name=name)
        self._validate_source(skill)
        skill = self._without_seeder_fields(skill)
        skill = self._apply_category_defaults(skill, category, subcategory)
        resources = resources or {}
        skill, sessions = self._stamped(skill, None, provenance or self._write_provenance())
        self._validate_resources(resources, render_skill_md(skill))
        refs = await self._store_files(name, resources)

        now = get_epoch_timestamp_in_ms()
        doc = self._skill_to_doc(
            skill, resources=refs, created_by=self._user_id, created_at=now, updated_at=now,
            generation=uuid.uuid4().hex,
        )
        if sessions:
            doc["sourceSessionIds"] = sessions
        if change_note:
            doc["changeNote"] = change_note
        if approved_by:
            doc["approvedBy"] = approved_by
            doc["approvedAtTimestamp"] = now
        # One conditional insert: of two creators of a name, exactly one lands; the loser's files go.
        try:
            created = await self._graph.create_node_if_absent(self._key(name), _SKILLS, doc)
        except Exception:
            await self._discard_unsaved_files(name, refs)
            raise
        if not created:
            await self._discard_unsaved_files(name, refs)
            raise SkillAlreadyExistsError(name)
        try:
            if skill.metadata.source != SkillSource.BUILTIN:  # a seeded copy is owned by no user
                await self._create_owner_permission_edge(name, now)
            await self._sync_relation_edges(name, skill.metadata, now)
        except Exception:
            # A skill without its edges would hold the name with nothing to finish it: undo this creation (and any
            # edge it got) so the create can be retried. A failed undo must not hide why the create failed.
            undone = False
            with contextlib.suppress(Exception):
                undone = await self._graph.delete_node_if_match(self._key(name), _SKILLS, expected=self._bound_to(doc))
            if not undone:
                logger.error(
                    "Skill %r was stored without its edges and could not be removed; an admin delete frees the name"
                    " (a builtin gets its edges at the next builtin seeding instead)",
                    name,
                )
            else:
                await self._discard_unsaved_files(name, refs)
            raise
        # The run created it, so its reads see it (`_created_here`) and its label is told where it came from.
        if (creation := self._creation(doc)) is not None:
            self._created.add(creation)
        self._seen(doc)
        return skill.metadata

    async def finish_relations(self, metadata: SkillMetadata) -> None:
        """Rewrites the relation edges of the stored skill `metadata` describes. The builtin seeder calls it for a
        builtin it already holds: a create whose edge write failed and whose undo failed too left it without them."""
        await self._sync_relation_edges(metadata.name, metadata, get_epoch_timestamp_in_ms())

    async def _discard_unsaved_files(self, name: str, refs: Mapping[str, _ResourceRef]) -> None:
        """Files a create stored for a skill document it may not have written. The write can have landed with its
        reply lost, and the skill been deleted since, archiving a version that names them: `_reclaim` keeps every
        file the live skill or a version names, and all of them when the graph can't be read."""
        await self._reclaim(name, {r.document_id for r in refs.values()})

    async def update_skill(
        self,
        name: str,
        content: str,
        resources: Mapping[str, str | bytes] | None = None,
        expected_updated_at: int | None = None,
        status: SkillStatus | None = None,
        change_note: str | None = None,
    ) -> SkillMetadata:
        existing_doc = await self._get_writable_doc(name)
        if existing_doc is None:
            raise RegistryError(f"Skill {name!r} not found")
        if (
            expected_updated_at is not None
            and existing_doc.get("updatedAtTimestamp") != expected_updated_at
        ):
            raise SkillConflictError(
                name,
                current_updated_at=int(existing_doc.get("updatedAtTimestamp") or 0),
                current_version=existing_doc.get("version"),
            )
        skill = parse_skill_md(content, expected_name=name, validator=self._validator)
        self._validator.validate_skill(skill, expected_name=name)
        self._validate_source(skill)
        skill = self._without_seeder_fields(skill)
        for path in resources or {}:
            self._validator.validate_resource_path(path)
        files = _doc_signature(existing_doc) if resources is None else _signature(resources)
        skill, sessions = self._stamped(skill, existing_doc, self._write_provenance())
        if self._holds_content(existing_doc, skill, files) and sessions == list(
            existing_doc.get("sourceSessionIds") or []
        ):
            kept = await self._keep_content(name, existing_doc, status, expected_updated_at)
            # The delete guard reads these edges: a skill this one requires that was created (or created again)
            # since the last save gets its edge now, which no content change would otherwise write.
            await self._sync_relation_edges(name, kept, get_epoch_timestamp_in_ms())  # with the saved lifecycle
            return kept

        bumped_metadata = skill.metadata.model_copy(update={"version": _bump_patch(existing_doc.get("version"))})
        skill = skill.model_copy(update={"metadata": bumped_metadata})
        skill_md = render_skill_md(skill)
        if resources is None:
            self._validator.validate_resource_sizes(
                _resource_sizes(existing_doc), skill_md_bytes=len(skill_md.encode("utf-8")),
            )
            refs = await self._current_refs(existing_doc)
            # The snapshot names the documents just stored, rather than keeping the files inline as well.
            snapshot_refs: dict[str, _ResourceRef] | None = refs
        else:
            self._validate_resources(resources, skill_md)
            try:
                current = _refs_of(existing_doc) if _is_blob_shaped(existing_doc) else None
            except _MalformedFiles:
                current = None  # its files can't be read: the ones sent now replace them
            refs = await self._store_files(name, resources, current)
            snapshot_refs = None
        fresh = {r.document_id for r in refs.values()} - _document_ids([existing_doc])
        try:
            now, saved = await self._commit_update(
                name, skill, refs, snapshot_refs, existing_doc, expected_updated_at, status, change_note, sessions,
            )
        except BaseException:
            await self._reclaim(name, fresh)
            raise
        await self._sync_relation_edges(name, saved, now)
        return saved

    async def _commit_update(
        self, name: str, skill: Skill, refs: dict[str, _ResourceRef], snapshot_refs: dict[str, _ResourceRef] | None,
        existing_doc: dict, expected_updated_at: int | None, status: SkillStatus | None, change_note: str | None,
        sessions: list[str],
    ) -> tuple[int, SkillMetadata]:
        """`update_skill`'s archive and conditional commit; returns the time it wrote and the metadata as saved."""
        now = _next_updated_at(existing_doc.get("updatedAtTimestamp"))
        bound = await self._with_generation(existing_doc)
        doc = self._skill_to_doc(
            skill,
            resources=refs,
            created_by=existing_doc.get("createdBy", self._user_id),
            created_at=existing_doc.get("createdAtTimestamp", now),
            updated_at=now,
            updated_by=self._user_id,
            usage=_extract_usage(existing_doc),
            generation=bound["generation"],
        )
        doc.update(_kept_columns(existing_doc))
        doc.update(_label_columns(existing_doc, change_note))
        if sessions:
            doc["sourceSessionIds"] = sessions
        # Pack SKILL.md is always `active`; lifecycle (e.g. a builtin mute)
        # lives on the graph column, so overlay it on this same CAS write
        # rather than a follow-up `set_skill_status`.
        if status is not None:
            doc["status"] = status.value
        self._keep_lifecycle_for_editor(doc, existing_doc)
        # Archived before the commit, so a commit that lands never loses the state it superseded; the row of a
        # commit that does not land is the live version's, which no reader serves (`_version_docs`).
        await self._snapshot_revision(bound, now, refs=snapshot_refs)
        await self._commit_skill_update(name, doc, expected_updated_at, read=existing_doc)
        return now, _as_saved(skill.metadata, doc)

    async def patch_skill(
        self,
        name: str,
        old_string: str,
        new_string: str,
        expected_updated_at: int | None = None,
        change_note: str | None = None,
    ) -> bool:
        skill = await self.get_skill(name)
        if skill is None or skill.body.count(old_string) != 1:
            return False
        new_body = skill.body.replace(old_string, new_string, 1)
        self._validator.validate_body(new_body)
        await self.update_skill(
            name,
            render_skill_md(skill.model_copy(update={"body": new_body})),
            expected_updated_at=expected_updated_at,
            change_note=change_note,
        )
        return True

    async def deletion_binding(self, name: str) -> dict[str, Any]:
        """`_bound_to` of the org's skill under `name` (visibility is `delete_skill`'s to
        apply; the binding never leaves the store). With none, a binding no stored skill
        matches (every write stamps `updatedAtTimestamp`), so a name created after this
        read is never deleted by the delete that follows. A failed read raises."""
        doc = await self._get_unscoped_org_doc(name, raise_on_error=True)
        return self._bound_to(doc) if doc is not None else {"generation": None, "updatedAtTimestamp": None}

    async def delete_skill(self, name: str, *, expected: Mapping[str, Any] | None = None) -> bool:
        """With `expected` (from `deletion_binding`), only the skill that read saw is
        deleted: another one under the name by now is a conflict, whoever the caller is."""
        # Compared with the org's doc whoever created it: a name created again by
        # someone the caller cannot see is a conflict too (a create says as much).
        doc = await self._get_unscoped_org_doc(name, raise_on_error=True)
        if doc is None:
            return False
        if expected is not None and self._bound_to(doc) != dict(expected):
            raise await self._missed(name, expected)
        if not self._sees(doc):
            return False
        self._check_writable(name, doc, moderation=True)
        # Archived first, so the current files are named by a version: if the erase below fails part way, the
        # skill-orphans janitor task finds the versions left and purges their files.
        await self._snapshot_revision(doc, get_epoch_timestamp_in_ms())
        # The node goes with every edge touching it, agent assignments included.
        if not await self._graph.delete_node_if_match(self._key(name), _SKILLS, self._bound_to(doc)):
            raise await self._missed(name, doc)
        # Its versions and stored files go now; a purge that fails leaves the versions to the janitor. A run that pinned
        # its content is refused at its next read.
        try:
            live = await self._get_unscoped_org_doc(name, raise_on_error=True)  # one created again keeps its own
            await _erase_skill(self._graph, self._org_id, name, None, live=live, deleted=doc)
        except Exception:
            logger.warning("skill %s deleted; its versions or files are left for the orphan cleanup", self._key(name), exc_info=True)
        return True

    async def get_referential_usage(self, name: str) -> SkillReferentialUsage:
        """Usage as this caller may see it. A skill the caller cannot see has none, as a
        missing one. Agents the caller has no access to and skills it cannot see are only
        counted: the delete guard needs them, the caller may not learn who they are.

        The edges are read by name, so the result belongs to the skill that was checked
        only while the name still holds that creation after the read. A failed read raises."""
        doc = await self._get_org_doc(name, raise_on_error=True)
        if doc is None:
            return SkillReferentialUsage()
        usage = await collect_referential_usage(self._graph, self._org_id, name, skill=doc)
        current = await self._get_unscoped_org_doc(name, raise_on_error=True)
        if current is None or current.get("generation") != doc.get("generation"):
            return SkillReferentialUsage()
        agents = [agent for agent in usage.used_by_agents if await self._may_see_agent(agent["id"])]
        skills = [
            skill for skill in usage.required_by_skills if await self._get_org_doc(skill, raise_on_error=True) is not None
        ]
        return SkillReferentialUsage(
            used_by_agents=agents,
            required_by_skills=skills,
            other_agent_count=len(usage.used_by_agents) - len(agents),
            other_skill_count=len(usage.required_by_skills) - len(skills),
        )

    async def _may_see_agent(self, agent_id: str) -> bool:
        """Whether the caller can open the agent, by the agent's own access rule as the
        provider decides it for this org; it answers None when it cannot tell, so that is not shown."""
        return await self._graph.check_agent_permission(agent_id, self._user_id, self._org_id) is not None

    async def detach_from_agents(self, name: str) -> None:
        """Reads and writes nothing. The agent edges go with the skill in `delete_skill`,
        whose one read is checked and whose one conditional delete is bound to it. A read
        and a write here would be a second decision, on whatever skill holds the name by
        then: an admin may moderate a skill created again in between, too."""
        return

    async def write_resource(self, skill_name: str, path: str, content: str | bytes) -> bool:
        self._validator.validate_resource_path(path)
        doc = await self._get_writable_doc(skill_name)
        if doc is None:
            return False
        version = self._next_file_version(doc)
        self._validator.validate_resource_sizes(
            {**_resource_sizes(doc), path: len(resource_bytes(content))},
            skill_md_bytes=len(render_skill_md(version[0]).encode("utf-8")),
        )
        held = await self._current_refs(doc)
        stored: dict[str, _ResourceRef] = {}
        try:
            stored = await self._store_files(skill_name, {path: content}, held)
            note = f"{'Updated' if path in held else 'Added'} file {path}"
            await self._commit_files(skill_name, doc, held, {**held, path: stored[path]}, note, version)
        except BaseException:
            # A document from before blob storage had all its files stored just now (`_current_refs`).
            mine = {r.document_id for r in (*held.values(), *stored.values())}
            await self._reclaim(skill_name, mine - _document_ids([doc]))
            raise
        return True

    async def remove_resource(self, skill_name: str, path: str) -> bool:
        doc = await self._get_writable_doc(skill_name)
        if doc is None:
            return False
        if path not in _resource_paths(doc):
            return False
        version = self._next_file_version(doc)
        self._validator.validate_resource_sizes(
            {p: n for p, n in _resource_sizes(doc).items() if p != path},
            skill_md_bytes=len(render_skill_md(version[0]).encode("utf-8")),
        )
        # The file's document stays: the version saved now names it.
        held = await self._current_refs(doc)
        try:
            await self._commit_files(
                skill_name, doc, held, {p: r for p, r in held.items() if p != path}, f"Removed file {path}", version,
            )
        except BaseException:
            await self._reclaim(skill_name, {r.document_id for r in held.values()} - _document_ids([doc]))
            raise
        return True

    def _next_file_version(self, doc: dict) -> tuple[Skill, list[str]]:
        """The skill a change to ``doc``'s files saves: its text, stamped, at the next patch version."""
        skill, sessions = self._stamped(self._doc_to_skill(doc), doc, self._write_provenance())
        return skill.model_copy(update={"metadata": skill.metadata.model_copy(
            update={"version": _bump_patch(doc.get("version"))},
        )}), sessions

    async def _commit_files(
        self, name: str, doc: dict, held: dict[str, _ResourceRef], refs: dict[str, _ResourceRef], note: str,
        version: tuple[Skill, list[str]],
    ) -> None:
        """A change to a skill's files is a new version, as a body edit is: the version saved now keeps naming the
        files it had (``held``), so a rollback brings them back. Bound to the doc that was read: a write that
        happened meanwhile is a `SkillConflictError`, never a lost file. ``version``: `_next_file_version`, whose
        size the caller checked."""
        skill, sessions = version
        now = _next_updated_at(doc.get("updatedAtTimestamp"))
        bound = await self._with_generation(doc)
        new_doc = self._skill_to_doc(
            skill,
            resources=refs,
            created_by=doc.get("createdBy", self._user_id),
            created_at=doc.get("createdAtTimestamp", now),
            updated_at=now,
            updated_by=self._user_id,
            usage=_extract_usage(doc),
            generation=bound["generation"],
        )
        new_doc.update(_kept_columns(doc))
        new_doc.update(_label_columns(doc, note))
        if sessions:
            new_doc["sourceSessionIds"] = sessions
        await self._snapshot_revision(bound, now, refs=held)  # before the commit, as in `update_skill`
        await self._commit_skill_update(name, new_doc, None, read=doc)

    async def deprecate_skill(self, name: str, reason: str, replaced_by: str | None = None) -> bool:
        """Retires a skill for everyone who uses it, so it is its owner's alone, as disabling is."""
        doc = await self._get_writable_doc(name, moderation=True)
        skill = await self.get_skill(name) if doc is not None else None
        if doc is None or skill is None:
            return False
        updated_metadata = skill.metadata.model_copy(update={
            "status": SkillStatus.DEPRECATED, "deprecated_reason": reason, "replaced_by": replaced_by,
        })
        updated_skill = skill.model_copy(update={"metadata": updated_metadata})
        # Bound to the document the owner check read: a skill changed since is a conflict.
        await self.update_skill(
            name, render_skill_md(updated_skill), expected_updated_at=doc.get("updatedAtTimestamp"),
        )
        return True

    async def set_skill_status(
        self,
        name: str,
        status: SkillStatus,
        from_status: SkillStatus | None = None,
    ) -> bool:
        """Enable/disable primitive — writes only the `status` graph column
        (+ `updatedAtTimestamp`), unlike `deprecate_skill`'s `update_skill`
        round-trip: `_doc_to_skill` already overlays this column onto
        metadata regardless of what's parsed from `content` (see that
        method's docstring), so there is nothing in the stored SKILL.md text
        that needs to change and no revision/semver bump to make.

        `from_status` is compare-and-swap: the write lands only if the
        stored status still matches, and returns False when it does not.
        Either way the write is bound to the doc the check read (its
        generation and `updatedAtTimestamp`), so a concurrent content edit
        is not clobbered by a mute and a skill created again under the name
        is never touched; without `from_status` a miss raises a conflict."""
        doc = await self._get_writable_doc(name, moderation=True)
        if doc is None:
            return False
        updates = {"status": status.value, "updatedAtTimestamp": _next_updated_at(doc.get("updatedAtTimestamp"))}
        if from_status is None:
            await self._update_fields(name, doc, updates)
            return True
        if doc.get("status") != from_status.value:
            return False
        expected = self._bound_to(doc)
        expected["status"] = from_status.value
        return await self._graph.update_node_fields_if_match(self._key(name), _SKILLS, updates, expected)

    # ---- SkillHistoryReader ----------------------------------------------

    async def list_versions(self, name: str) -> list[SkillVersionInfo]:
        current = await self._get_org_doc(name)
        if current is None:
            return []
        docs = await self._version_docs(name, current)
        versions = [
            SkillVersionInfo(
                version=d.get("version") or "0.0.0",
                updated_by=d.get("updatedBy"),
                # When this version was saved; the row itself is written later, as the next version replaces it.
                created_at=str(d.get("stateUpdatedAtTimestamp") or d.get("createdAtTimestamp", "")),
                summary=d.get("summary") or "",
            )
            for d in {d.get("version"): d for d in reversed(docs)}.values()  # one per version: its latest state
        ]
        versions.sort(key=lambda v: v.created_at, reverse=True)
        return versions

    async def get_version(self, name: str, version: str) -> Skill | None:
        current = await self._get_org_doc(name)
        if current is None:
            return None
        archived = await self._get_version_doc(name, version, current)
        if archived is None:
            return None
        skill = parse_skill_md(archived["content"], expected_name=name, validator=self._validator)
        return skill.model_copy(update={"resources": _resource_listing(_resource_paths(archived))})

    async def rollback(self, name: str, version: str) -> SkillMetadata:
        current_doc = await self._get_writable_doc(name)
        if current_doc is None:
            raise RegistryError(f"Skill {name!r} not found")
        archived = await self._get_version_doc(name, version, current_doc)
        if archived is None:
            raise RegistryError(f"Version {version!r} of skill {name!r} not found")

        restored = parse_skill_md(archived["content"], expected_name=name, validator=self._validator)
        restored = self._without_seeder_fields(restored)
        # The archived text's own label too: a learned version from before labels is unknown, not unlabelled.
        restored = restored.model_copy(
            update={"metadata": restored.metadata.model_copy(update={"label": content_label(restored.metadata)})}
        )
        restored, sessions = self._stamped(restored, current_doc, self._write_provenance())
        if self._holds_content(current_doc, restored, _doc_signature(archived)) and sessions == list(
            current_doc.get("sourceSessionIds") or []
        ):
            # Same content is a no-op only while the current files can be read: the same bytes may sit in another
            # blob there, and a damaged one is repaired by restoring the archived version's own copies.
            try:
                if _is_blob_shaped(current_doc):
                    await self.document_file_bytes(current_doc)
                return self._doc_to_metadata(current_doc)
            except SkillResourcesDamaged:
                pass

        if _is_blob_shaped(archived):
            # A version whose files are gone must not replace a current one that works.
            await self.document_file_bytes(archived)
            restored_refs = _refs_of(archived)
        else:
            # The archived files the current skill already holds are not stored again.
            held = _refs_of(current_doc) if _is_blob_shaped(current_doc) else None
            restored_refs = await self._store_files(name, _inline_resources(archived), held)
        fresh = {r.document_id for r in restored_refs.values()} - _document_ids([current_doc, archived])
        try:
            return await self._commit_rollback(name, version, restored, sessions, restored_refs, current_doc)
        except BaseException:
            await self._reclaim(name, fresh)
            raise

    async def _commit_rollback(
        self, name: str, version: str, restored: Skill, sessions: list[str],
        restored_refs: dict[str, _ResourceRef], current_doc: dict,
    ) -> SkillMetadata:
        """`rollback`'s archive and conditional commit."""
        # Rollback creates a NEW revision on top of the current one (never
        # reuses the archived version number) — history stays monotonic and
        # a second rollback can always distinguish "restored copy" from
        # "the original".
        bumped_metadata = restored.metadata.model_copy(update={"version": _bump_patch(current_doc.get("version"))})
        restored = restored.model_copy(update={"metadata": bumped_metadata})
        # The bundle as it will be saved, before anything is written: the new version number can add bytes to an
        # archive that filled the budget.
        self._validator.validate_resource_sizes(
            {path: ref.size for path, ref in restored_refs.items()},
            skill_md_bytes=len(render_skill_md(restored).encode("utf-8")),
        )
        now = _next_updated_at(current_doc.get("updatedAtTimestamp"))
        bound = await self._with_generation(current_doc)
        doc = self._skill_to_doc(
            restored,
            resources=restored_refs,
            created_by=current_doc.get("createdBy", self._user_id),
            created_at=current_doc.get("createdAtTimestamp", now),
            updated_at=now,
            updated_by=self._user_id,
            usage=_extract_usage(current_doc),
            generation=bound["generation"],
        )
        doc.update(_kept_columns(current_doc))
        doc.update(_label_columns(current_doc, f"Restored version {version}"))
        if sessions:
            doc["sourceSessionIds"] = sessions
        self._keep_lifecycle_for_editor(doc, current_doc)
        await self._snapshot_revision(bound, now)  # before the commit, as in `update_skill`
        await self._commit_skill_update(name, doc, None, read=current_doc)
        saved = _as_saved(restored.metadata, doc)
        await self._sync_relation_edges(name, saved, now)
        return saved

    def _keep_lifecycle_for_editor(self, doc: dict[str, Any], current: Mapping[str, Any]) -> None:
        if self._role(current) == SkillRole.EDITOR:
            doc.update({f: current.get(f) for f in _LIFECYCLE_FIELDS})

    async def _commit_skill_update(
        self,
        name: str,
        doc: dict[str, Any],
        expected_updated_at: int | None,
        *,
        read: dict,
    ) -> None:
        """The write lands only on the doc the ownership check ran on (`read`): its
        generation, and its token, or `expected_updated_at` when the caller sent one.
        A doc deleted and re-created in between has another generation, so the stale
        write is refused even when the new doc carries the same token.
        The written token always advances past the matched value so a same-millisecond
        clock cannot reuse If-Match."""
        match = int(read.get("updatedAtTimestamp") or 0) if expected_updated_at is None else expected_updated_at
        doc["updatedAtTimestamp"] = max(int(doc.get("updatedAtTimestamp") or 0), match + 1)
        if not await self._graph.update_node_if_match(
            self._key(name), _SKILLS, doc, "updatedAtTimestamp", match,
            expected={"generation": self._bound_to(read)["generation"]},
        ):
            raise await self._missed(name, read)

    def _holds_content(self, doc: dict, skill: Skill, files: Mapping[str, tuple[str, str]]) -> bool:
        """Whether ``doc`` already stores ``skill``'s text and the files ``files`` names (`_signature`): a version
        names content, so the same content is never a new one (EV3 FW-7). The version and timestamps written into
        the text are the store's own bookkeeping, not content."""
        try:
            if _doc_signature(doc) != files:
                return False
        except _MalformedFiles:
            return False  # its files cannot be read, so new ones replace them (a repair)
        try:
            stored = parse_skill_md(doc["content"], expected_name=skill.metadata.name, validator=self._validator)
        except Exception:
            return False
        return _content_text(stored) == _content_text(skill)

    async def _keep_content(
        self, name: str, doc: dict, status: SkillStatus | None, expected_updated_at: int | None,
    ) -> SkillMetadata:
        """An update that changes no content: only a different lifecycle status is written, under the same
        If-Match as a content write."""
        if status is not None and doc.get("status") != status.value:
            read = doc
            doc = {**doc, "status": status.value, "updatedAtTimestamp": _next_updated_at(doc.get("updatedAtTimestamp"))}
            await self._commit_skill_update(name, doc, expected_updated_at, read=read)
        return self._doc_to_metadata(doc)

    def _belongs_to(self, version_doc: dict, current: dict) -> bool:
        """An archived revision belongs to the live skill only if it carries the live
        skill's generation: a random id drawn when the skill was created. A name created
        again after a delete draws a new one, so the previous owner's revisions are kept
        for audit but never served; no clock takes part in the decision.

        A skill stored before generations existed has none until its first write, which
        assigns one (`_with_generation`). Until then it is served the revisions it wrote
        itself (`_is_legacy_revision`) and those already stamped with the generation it will get."""
        generation = current.get("generation")
        if generation:
            return version_doc.get("generation") == generation
        # No generation yet: a first write that did not land, or stamped only some rows, has
        # already given its rows the generation the skill will carry.
        return version_doc.get("generation") == self._derived_generation(current) or self._is_legacy_revision(
            version_doc, current,
        )

    def _derived_generation(self, current_doc: dict) -> str:
        """The generation a generation-less skill gets at its first write. It is derived from
        the creation, so a write that did not land is retried with the same one."""
        skill_key = _doc_id(current_doc) or self._key(current_doc["name"])
        return uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{skill_key}/{current_doc.get('createdBy')}/{current_doc.get('createdAtTimestamp')}",
        ).hex

    @staticmethod
    def _is_legacy_revision(version_doc: dict, current: dict) -> bool:
        """A revision archived before generations existed that its live skill wrote: no
        generation, not older than the skill (a revision is written while its skill exists,
        so one that predates the creation is a predecessor's), and written by the skill's
        creator. A shared skill is also edited by its editors, so there the writer is
        not compared."""
        if version_doc.get("generation") is not None:
            return False
        if int(version_doc.get("createdAtTimestamp") or 0) < int(current.get("createdAtTimestamp") or 0):
            return False
        creator = current.get("createdBy")
        return SkillSharing.of(current).shared or (bool(creator) and version_doc.get("updatedBy") == creator)

    async def _with_generation(self, current_doc: dict) -> dict:
        """`current_doc` carrying a generation. A skill stored before generations existed
        is given one at its first write, and the revisions it wrote itself
        (`_is_legacy_revision`) are stamped with it, so from then on every reader matches
        on the generation alone. The history is read with `raise_on_error`: a failed read
        must fail the edit, not commit a generation that no unstamped row can match."""
        if current_doc.get("generation"):
            return current_doc
        generation = self._derived_generation(current_doc)
        archived = await self._graph.get_nodes_by_filters(
            _VERSIONS, {"orgId": self._org_id, "name": current_doc["name"]}, raise_on_error=True,
        )
        mine = [
            {**{k: v for k, v in d.items() if k not in ("_id", "_key", "_rev")}, "id": _doc_id(d), "generation": generation}
            for d in archived if self._is_legacy_revision(d, current_doc)
        ]
        if mine:
            await self._graph.batch_upsert_nodes(mine, _VERSIONS)
        return {**current_doc, "generation": generation}

    async def _version_docs(self, name: str, current: dict | None, version: str | None = None) -> list[dict]:
        """The archived revisions of the live skill (`_belongs_to`); of a deleted one, every revision under the
        name, newest first, which only a run pinned to their content reads."""
        filters = {"orgId": self._org_id, "name": name, **({"version": version} if version is not None else {})}
        try:
            docs = await self._graph.get_nodes_by_filters(_VERSIONS, filters, raise_on_error=True)
        except Exception as e:  # a failed read is not an empty history: a pinned run would lose its content
            raise SkillGraphUnreadable(f"The versions of skill {name!r} could not be read") from e
        if current is not None:
            # A row of the live version is not history: only a write whose commit did not land archives it.
            live = current.get("version") or "1.0.0"
            docs = [d for d in docs if self._belongs_to(d, current) and (d.get("version") or "1.0.0") != live]
        # Of several rows for one version, the latest state first: that is the one its successor superseded.
        return sorted(
            docs,
            key=lambda d: (int(d.get("stateUpdatedAtTimestamp") or 0), int(d.get("createdAtTimestamp") or 0)),
            reverse=True,
        )

    async def _get_version_doc(self, name: str, version: str, current: dict | None) -> dict | None:
        docs = await self._version_docs(name, current, version)
        return docs[0] if docs else None

    async def _snapshot_revision(
        self, current_doc: dict, now: int, *, refs: Mapping[str, _ResourceRef] | None = None,
    ) -> None:
        """Archives `current_doc` into `agentSkillVersions` just before the caller's
        `update_skill`/`rollback`/`delete_skill` replaces it, so a replacement that lands
        always has its prior state archived. A write that then loses its conditional
        commit leaves a row of the version still live, which `_version_docs` does not
        serve; once that version is superseded, its later state's row sorts ahead of it.
        The version names the same file documents (``refs``, when the caller has just stored an inline document's
        files); a document from before blob storage is kept inline, as it is, so no blob storage is needed. Who owns
        it goes along (`_OWNERSHIP_FIELDS`): once the skill is deleted, its versions are all an erasure has to decide by.

        The doc `id` is keyed on `(skill_key, generation, version, archived state)`, NOT
        `(skill_key, now)`; the generation keeps a re-created name's history apart
        from the previous owner's: `now` is an epoch-millisecond timestamp, and two snapshot
        calls landing in the same millisecond (trivially reproducible in a
        fast test, and not impossible under real concurrent/rapid edits)
        would collide and silently overwrite each other via
        `batch_upsert_nodes`'s id-based upsert — losing a whole revision.
        `version` is safe here specifically because it's monotonically
        bumped and never reused (see `rollback`'s docstring), so it's a
        stronger uniqueness key than a timestamp for this skill's history.
        """
        skill_key = _doc_id(current_doc) or self._key(current_doc["name"])
        version = current_doc.get("version") or "1.0.0"
        generation = current_doc.get("generation")
        state = int(current_doc.get("updatedAtTimestamp") or 0)
        version_doc = {
            # One row per archived state of a version: a resource write keeps the version, so a version can be
            # superseded in more than one state, and each keeps its own row.
            "id": f"{skill_key}_{generation}_v{version}_s{state}" if generation else f"{skill_key}_v{version}_s{state}",
            "stateUpdatedAtTimestamp": state,
            "orgId": self._org_id,
            "skillKey": skill_key,
            "name": current_doc["name"],
            "version": version,
            "content": current_doc.get("content", ""),
            **(
                _resource_fields(refs) if refs is not None
                else _blob_fields_as_stored(current_doc) if _is_blob_shaped(current_doc)
                else _snapshot_inline_fields(current_doc)
            ),
            # The note its author gave this version as it was saved (UI-B4).
            "summary": current_doc.get("changeNote") or "",
            "updatedBy": current_doc.get("updatedBy") or current_doc.get("createdBy"),
            "createdAtTimestamp": now,
            # Neo4j holds no null property: an erased author or an unset scope is left out.
            **{f: current_doc[f] for f in _OWNERSHIP_FIELDS if current_doc.get(f)},
        }
        if generation:
            version_doc["generation"] = generation
        # Whose skill it was, and how shared, so an erased author's revisions are found once the skill is gone.
        version_doc["scope"] = SkillSharing.of(current_doc).scope
        if current_doc.get("createdBy"):
            version_doc["createdBy"] = current_doc["createdBy"]
        await self._graph.batch_upsert_nodes([version_doc], _VERSIONS)

    # ---- Graph edges: permissions + skill-to-skill connectedness --------

    async def _create_owner_permission_edge(self, name: str, now: int) -> None:
        edge = {
            "from_id": self._user_id,
            "from_collection": _USERS,
            "to_id": self._key(name),
            "to_collection": _SKILLS,
            "type": "USER",
            "role": "OWNER",
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
        await self._graph.batch_create_edges([edge], _PERMISSION)

    async def _sync_relation_edges(self, name: str, metadata: SkillMetadata, now: int) -> None:
        """Re-derives every `agentSkillRelation` edge from `metadata`'s
        `related`/`requires`/`replaced_by` — called on every create/update
        so the graph never drifts from the frontmatter that's supposed to
        describe it. Edges already as derived are left alone; otherwise the
        derived ones are written first (one edge per pair, so a write replaces
        its pair's edge in place) and only then are edges to other targets
        removed: with no transaction, a failure in between never leaves a
        required skill without its `requires` edge."""
        from_key = self._key(name)
        required_docs: dict[str, dict] = {}
        edges: list[dict[str, Any]] = []
        for related_name in metadata.related:
            edges.append({
                "from_id": from_key, "from_collection": _SKILLS,
                "to_id": self._key(related_name), "to_collection": _SKILLS,
                "type": "related", "createdAtTimestamp": now,
            })
        for required_name in metadata.requires:
            # Bound to the creation that holds the name now, and none while nobody holds it
            # (as Neo4j, which links only to an existing node): see `_requires_bound_to`.
            # Raises: a failed read taken as "nobody holds it" would delete the `requires` edge below.
            required = await self._get_unscoped_org_doc(required_name, raise_on_error=True)
            if required is None:
                continue
            edge = {
                "from_id": from_key, "from_collection": _SKILLS,
                "to_id": self._key(required_name), "to_collection": _SKILLS,
                "type": "requires", "createdAtTimestamp": now,
            }
            required_docs[edge["to_id"]] = required
            if required.get("generation") is not None:
                edge["toGeneration"] = required["generation"]
            else:
                # Bound by time (`_requires_bound_to`): never older than the target, whatever the writer's clock says.
                edge["createdAtTimestamp"] = max(now, int(required.get("createdAtTimestamp") or 0))
            edges.append(edge)
        if metadata.replaced_by:
            edges.append({
                "from_id": from_key, "from_collection": _SKILLS,
                "to_id": self._key(metadata.replaced_by), "to_collection": _SKILLS,
                "type": "replaced_by", "createdAtTimestamp": now,
            })
        wanted = {e["to_id"]: e for e in edges}  # one edge per pair: the last one written for a target holds
        held = {
            str(e.get("to_id") or (e.get("_to") or "").split("/", 1)[-1]): e
            for e in await self._graph.get_edges_from_node(f"{_SKILLS}/{from_key}", _RELATION, raise_on_error=True)
        }
        if held.keys() == wanted.keys() and all(
            held[k].get("type") == e["type"] and (e["type"] != "requires" or _requires_bound_to(held[k], required_docs[k]))
            for k, e in wanted.items()
        ):
            return
        if edges:
            await self._graph.batch_create_edges(edges, _RELATION)
        stale = [k for k in held if k not in wanted]
        if stale:
            await self._graph.batch_delete_edges([
                {"from_id": from_key, "from_collection": _SKILLS, "to_id": k, "to_collection": _SKILLS} for k in stale
            ], _RELATION)

    # ---- SkillCandidateStore ----------------------------------------------

    async def queue_candidate(self, candidate: SkillCandidate) -> None:
        provenance = self._write_provenance()
        label = candidate.label
        session_id = candidate.source_session_id
        if provenance is not None:
            label = join_wire([label, provenance.label if provenance.label is not None else dict(UNKNOWN_LABEL)])
            session_id = session_id or provenance.session_id
        doc = {
            "id": candidate.candidate_id,
            "orgId": self._org_id,
            "candidateId": candidate.candidate_id,
            "name": candidate.name,
            "description": candidate.description,
            "body": candidate.body,
            "category": candidate.category,
            "subcategory": candidate.subcategory,
            "tags": list(candidate.tags),
            "status": candidate.status,
            "sourceTrajectorySummary": candidate.source_trajectory_summary,
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
            # Neo4j stores no null properties: a candidate learned outside a conversation has no field.
            **({"sessionId": session_id} if session_id else {}),
            # JSON text: a Neo4j property holds no maps. Approval carries it onto the skill (FOLLOWUPS1-1).
            **({"label": json.dumps(label, sort_keys=True)} if label is not None else {}),
            **({"agentKey": candidate.source_agent_key} if candidate.source_agent_key else {}),
            **({"runId": candidate.source_run_id} if candidate.source_run_id else {}),
            # The person the learning run acted for: the candidate's owner-to-be, who may decide it.
            "proposedBy": candidate.proposed_by or self._user_id,
        }
        # Insert-only: the key is the bare candidate id, so a plain upsert would let one org overwrite (and take over)
        # another org's candidate that has the same id.
        fresh = {k: v for k, v in doc.items() if k != "id"}
        if await self._graph.create_node_if_absent(candidate.candidate_id, _CANDIDATES, fresh):
            return
        # Re-queueing a candidate of this org replaces it in one statement that holds only while this org still owns it, so
        # there is no point between a delete and an insert where a cancelled or failed write loses the candidate, and a
        # candidate another org holds under the id is neither replaced nor removed.
        if await self._graph.update_node_if_match(candidate.candidate_id, _CANDIDATES, doc, "orgId", self._org_id):
            return
        # The candidate went away meanwhile (this org removed it): queue it again; the insert still never overwrites.
        if not await self._graph.create_node_if_absent(candidate.candidate_id, _CANDIDATES, fresh):
            raise RegistryError(f"Candidate {candidate.candidate_id!r} already exists")

    async def get_pending_candidates(self) -> list[SkillCandidate]:
        docs = await self._graph.get_nodes_by_filters(_CANDIDATES, {"orgId": self._org_id}, raise_on_error=True)
        return [
            SkillCandidate(
                candidate_id=d.get("candidateId") or _doc_id(d),
                name=d["name"],
                description=d.get("description", ""),
                body=d.get("body", ""),
                category=d.get("category"),
                subcategory=d.get("subcategory"),
                tags=list(d.get("tags") or []),
                source_trajectory_summary=d.get("sourceTrajectorySummary") or "",
                created_at=str(d.get("createdAtTimestamp", "")),
                status=d.get("status") or "pending",
                source_session_id=d.get("sessionId"),
                label=_candidate_label(d),
                source_agent_key=d.get("agentKey") or None,
                source_run_id=d.get("runId") or None,
                proposed_by=d.get("proposedBy") or None,
            )
            for d in docs
        ]

    async def remove_candidate(self, candidate_id: str) -> None:
        """Deletes the candidate only while it belongs to this org: one conditional statement, so an id of
        another org is a no-op and there is no read-then-delete gap."""
        await self._graph.delete_node_if_match(candidate_id, _CANDIDATES, {"orgId": self._org_id})


SESSION_CANDIDATES_PAGE = 50


async def erase_session_skill_candidates(
    graph: IGraphDBProvider, org_id: str, session_id: str, *, page: int = SESSION_CANDIDATES_PAGE,
) -> tuple[int, bool]:
    """Up to one page of the skill candidates learned from a conversation, erased with it (CLEANUP-G7): their body and
    trajectory summary are drawn from its content. Returns ``(erased, remaining)``. Idempotent."""
    docs = await graph.get_documents_paginated(
        _CANDIDATES,
        skip=0,
        limit=page + 1,
        filters={"orgId": org_id, "sessionId": session_id},
        sort_field="_key",
        raise_on_error=True,
    )
    keys = [_doc_id(d) for d in docs[:page]]
    keys = [k for k in keys if k]
    if keys:
        await graph.delete_nodes(keys, _CANDIDATES)
    return len(keys), len(docs) > page


def _of_creation(org_id: str, version: Mapping[str, Any], skill_doc: Mapping[str, Any]) -> bool:
    """Whether ``version`` was archived by the skill ``skill_doc`` rather than by another creation of its name
    (`GraphSkillStore._belongs_to`)."""
    return GraphSkillStore(None, org_id, "")._belongs_to(dict(version), dict(skill_doc))  # type: ignore[arg-type]


async def _erase_skill(
    graph: IGraphDBProvider, org_id: str, name: str, skill_doc: Mapping[str, Any] | None,
    *, live: Mapping[str, Any] | None = None, deleted: Mapping[str, Any] | None = None,
) -> set[str]:
    """A skill and the versions it archived (``skill_doc``); or, of a skill just deleted (``deleted``, its node as
    read before the delete), the versions it archived and those of earlier creations no live skill owns; or a
    deleted skill's version log (``skill_doc`` and ``deleted`` None; when the name was created again since,
    ``live``, only the versions archived before that). Then the files only they name: a skill of the same name
    before or after keeps its own history and files. The skill node goes first, then the files, and the versions
    last: a failed purge raises and leaves the versions naming the files, for the skill-orphans janitor task to
    purge and remove. Returns the keys of the versions erased."""
    versions = await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org_id, "name": name}, raise_on_error=True)
    if skill_doc is not None:
        erased = [v for v in versions if _of_creation(org_id, v, skill_doc)]
    elif deleted is not None:
        # Not every version under the name: one created again since (even after `live` was read) keeps its own.
        erased = [v for v in versions if _of_creation(org_id, v, deleted) or _predecessor(org_id, v, deleted, live)]
    elif live is not None:
        erased = [v for v in versions if not _of_creation(org_id, v, live)]
    else:
        erased = versions
    kept = [v for v in versions if not any(v is e for e in erased)]
    if skill_doc is None and live is not None:
        kept.append(live)
    # A rollback across the two can name one file from both: it stays while a kept document names it.
    document_ids = _document_ids([*([skill_doc] if skill_doc is not None else []), *erased]) - _document_ids(kept)
    version_keys = [k for k in (_doc_id(v) for v in erased) if k]
    key = _doc_id(dict(skill_doc)) if skill_doc is not None else None
    # Only the creation listed (`skill_doc`): one deleted and created again under the name since keeps its node,
    # its versions and its files.
    if key is not None and not await graph.delete_node_if_match(
        key, _SKILLS, {"generation": skill_doc.get("generation")},
    ):
        return set()
    await purge_many(org_id, document_ids)
    if version_keys:
        await graph.delete_nodes(version_keys, _VERSIONS)
    return set(version_keys)


def _predecessor(
    org_id: str, version: Mapping[str, Any], deleted: Mapping[str, Any], live: Mapping[str, Any] | None,
) -> bool:
    """A version an earlier creation of ``deleted``'s name archived: no live skill's, and archived before ``deleted``
    was created, which a creation made after the delete cannot have done."""
    if live is not None and _of_creation(org_id, version, live):
        return False
    return int(version.get("createdAtTimestamp") or 0) < int(deleted.get("createdAtTimestamp") or 0)


# A version's owner columns (`_OWNERSHIP_FIELDS`), read without its content.
_VERSION_OWNER_FIELDS = ["_key", "name", "createdAtTimestamp", "updatedBy", "generation", *_OWNERSHIP_FIELDS]


async def _deleted_skills(
    graph: IGraphDBProvider, org_id: str, live: Iterable[Mapping[str, Any]],
) -> tuple[list[dict], dict[str, dict]]:
    """Every version's owner columns, and for each deleted skill (versions left that no live skill archived: none
    of the name is live, or the live one was created after them) its latest version: the snapshot taken as it was
    deleted, which an erasure decides by as it would by the skill."""
    rows = await graph.get_nodes_by_filters(
        _VERSIONS, {"orgId": org_id}, return_fields=_VERSION_OWNER_FIELDS, raise_on_error=True,
    )
    live_by_name = {d.get("name"): d for d in live}
    latest: dict[str, dict] = {}
    for row in rows:
        name = row.get("name")
        if not name or (name in live_by_name and _of_creation(org_id, row, live_by_name[name])):
            continue
        if name not in latest or int(row.get("createdAtTimestamp") or 0) > int(latest[name].get("createdAtTimestamp") or 0):
            latest[name] = row
    return rows, latest


async def erase_session_learned_skills(
    graph: IGraphDBProvider, org_id: str, session_id: str, *, page: int = SESSION_CANDIDATES_PAGE,
) -> tuple[int, bool]:
    """Up to one page of the skills a conversation's runs wrote (FOLLOWUPS1-1), erased with it with their version
    log, whatever their scope and whoever edited them since: their text derives from it, as a memory derived from a
    session goes with the session (P7.3). A deleted skill's version log goes too when its last version names the
    conversation. Returns ``(erased, remaining)``. Idempotent."""
    live = await graph.get_nodes_by_filters(_SKILLS, {"orgId": org_id}, raise_on_error=True)
    _rows, deleted = await _deleted_skills(graph, org_id, live)
    targets: list[tuple[str, dict | None, dict | None]] = [
        (str(d["name"]), d, None) for d in live if session_id in (d.get("sourceSessionIds") or []) and _doc_id(d)
    ]
    targets += [
        (name, None, last) for name, last in sorted(deleted.items())
        if session_id in (last.get("sourceSessionIds") or [])
    ]
    for name, doc, last in targets[:page]:
        if doc is not None:
            # As the skill is now, if it is still the creation listed: its files and versions as they stand.
            now = await graph.get_document(_doc_id(doc), _SKILLS, raise_on_error=True)
            if now is not None and now.get("generation") == doc.get("generation"):
                await _erase_skill(graph, org_id, name, now)
            continue
        # Against the name as it is now, and bound to the deleted creation (its last version's generation) as a
        # skill delete is: a skill created again during the sweep keeps its own versions and files. A version log
        # from before generations has none to bind to; it is told from the live skill alone.
        now = await graph.get_nodes_by_filters(_SKILLS, {"orgId": org_id, "name": name}, raise_on_error=True)
        bound = last if last and last.get("generation") else None
        await _erase_skill(graph, org_id, name, None, live=now[0] if now else None, deleted=bound)
    return min(len(targets), page), len(targets) > page


async def erase_org_skill_candidates(
    graph: IGraphDBProvider, org_id: str, *, page: int = SESSION_CANDIDATES_PAGE,
) -> tuple[int, bool]:
    """Up to one page of every skill candidate of an erased org (CLEANUP-G1), named or not. ``(erased, remaining)``."""
    docs = await graph.get_documents_paginated(
        _CANDIDATES, skip=0, limit=page + 1, filters={"orgId": org_id}, sort_field="_key", raise_on_error=True,
    )
    keys = [k for k in (_doc_id(d) for d in docs[:page]) if k]
    if keys:
        await graph.delete_nodes(keys, _CANDIDATES)
    return len(keys), len(docs) > page


async def erase_skill_author(
    graph: IGraphDBProvider, org_id: str, author_ids: Iterable[str | None],
) -> tuple[int, int]:
    """A deleted user's skills (SLASH1 D4, O3): those shared with no one are erased with their version log; shared
    ones pass to the org, their author shown as a former member. Their id is also cleared from every ``updatedBy``.
    Revisions are matched to a creation by generation, not by name: those of a personal skill of theirs that is
    already deleted are erased too, and those of someone else's skill created under the same name are kept.
    Idempotent, so a redelivered deletion event is harmless. Returns ``(erased, reassigned)``."""
    ids = {i for i in author_ids if i}
    if not ids:
        return 0, 0
    # raise_on_error: a failed read must fail the event (it is redelivered), never read as "nothing there" and be acted on.
    skills = [
        d for d in await graph.get_nodes_by_filters(_SKILLS, {"orgId": org_id}, raise_on_error=True)
        if _doc_id(d) is not None
    ]
    versions = await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org_id}, raise_on_error=True)
    reader = GraphSkillStore(graph, org_id, "")  # only to match revisions to a live skill (`_belongs_to`)
    live = {d["name"]: d for d in skills}

    def owner(version: dict) -> dict | None:
        doc = live.get(version["name"])
        return doc if doc is not None and reader._belongs_to(version, doc) else None

    def erasable(doc: Mapping[str, Any]) -> bool:
        return not SkillSharing.of(doc).shared and doc.get("createdBy") in ids

    # A deleted skill's revisions: its last archived state (the one its delete wrote) says whose it was.
    last_of_gone: dict[str, dict] = {}
    for v in versions:
        if v.get("generation") and owner(v) is None:
            last = last_of_gone.get(v["generation"])
            if last is None or int(v.get("createdAtTimestamp") or 0) > int(last.get("createdAtTimestamp") or 0):
                last_of_gone[v["generation"]] = v
    gone_erased = {g for g, last in last_of_gone.items() if erasable(last)}
    # Each skill node goes first, and only while it is the creation listed: one deleted and created again under its
    # name since is not theirs to erase, nor to pass to the org; its versions stay with it.
    erased_keys: set[str | None] = set()
    missed: set[str | None] = set()
    for doc in (d for d in skills if not is_seeded_builtin(d) and erasable(d)):
        key = _doc_id(doc)
        bound = await graph.delete_node_if_match(key, _SKILLS, {"generation": doc.get("generation")})
        (erased_keys if bound else missed).add(key)
    to_erase = [d for d in skills if _doc_id(d) in erased_keys]
    # A name created again since: none of its versions is judged here, the new creation's may be among them.
    taken_again = {d["name"] for d in skills if _doc_id(d) in missed}

    kept: list[dict] = []
    doomed: list[str] = []
    for v in versions:
        doc = owner(v)
        gone = v["name"] not in taken_again and (
            v.get("generation") in gone_erased if doc is None else _doc_id(doc) in erased_keys
        )
        key = _doc_id(v)
        if key is None:
            continue
        if gone:
            doomed.append(key)
        else:
            kept.append(v)
    if doomed:
        await graph.delete_nodes(doomed, _VERSIONS)
    # Then the files only the erased documents name (a rollback can name one file from two creations). The graph
    # goes first: a failed purge leaves files nothing names, never a document naming purged files.
    doomed_keys = set(doomed)
    erased_docs = [*to_erase, *(v for v in versions if _doc_id(v) in doomed_keys)]
    kept_docs = [*(d for d in skills if _doc_id(d) not in erased_keys), *kept]
    await purge_many(org_id, _document_ids(erased_docs) - _document_ids(kept_docs))

    erased = len(to_erase)
    reassigned = 0
    for doc in skills:
        key = _doc_id(doc)
        if is_seeded_builtin(doc) or key in erased_keys or key in missed:
            continue
        if doc.get("createdBy") not in ids or doc.get("authorFormer") is True:
            if doc.get("updatedBy") in ids:
                await graph.update_node(key, _SKILLS, {"updatedBy": None})
            continue
        await graph.batch_delete_edges(
            [{"from_id": a, "from_collection": _USERS, "to_id": key, "to_collection": _SKILLS} for a in ids],
            _PERMISSION,
        )
        # `createdBy` stays, owning nothing (`skill_author`), so an admin can still transfer the skill (`move_skills`).
        await graph.update_node(key, _SKILLS, {
            "authorFormer": True,
            **({"updatedBy": None} if doc.get("updatedBy") in ids else {}),
        })
        reassigned += 1
    for version in kept:
        key = _doc_id(version)
        cleared = {f: None for f in ("updatedBy", "createdBy") if version.get(f) in ids}
        if cleared:
            await graph.update_node(key, _VERSIONS, cleared)
    return erased, reassigned


async def move_skills(
    graph: IGraphDBProvider, org_id: str, author_ids: Iterable[str | None], heir_key: str,
    record: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    actor: str | None = None,
) -> int:
    """Every skill ``author_ids`` own moves to ``heir_key`` with its OWNER edge, its shares unchanged (an admin's
    transfer, or a deleted user's work passing to an heir). Idempotent. Returns how many moved. ``record`` gets them
    before any moves, as ``transfer_user_ownership``'s does. ``actor``: who moved them (an admin's transfer), kept in
    each skill's audit trail as ``transferred`` with the previous and the new owner. A removed author's skills
    (`authorFormer`, see ``erase_skill_author``) move too. The heir's own share of a skill goes: they own it now.
    Each move is a new save (``updatedAtTimestamp``), so an edit read before it is refused rather than writing the
    previous owner back. Each move is bound to the revision it read: a skill saved in between (its shares changed,
    say) is read again and moved from what it holds now, so a move never writes back what it read; one deleted or
    given to someone else meanwhile is not counted."""
    from app.edition_services import skill_store

    ids = {i for i in author_ids if i}
    if not ids:
        return 0
    moved = 0
    docs = [
        (key, doc) for doc in await graph.get_nodes_by_filters(_SKILLS, {"orgId": org_id}, raise_on_error=True)
        if (key := _doc_id(doc)) is not None and doc.get("source") != SkillSource.BUILTIN.value
    ]
    personal = [(key, doc) for key, doc in docs if doc.get("createdBy") in ids]
    # A move that stopped between the author write and the edge writes: the heir is the author, and a previous
    # author still holds its OWNER edge. Running the move again finishes those edges.
    held = set()
    for a in ids:
        for edge in await graph.get_edges_from_node(f"{_USERS}/{a}", _PERMISSION, raise_on_error=True):
            target = str(edge.get("_to") or "")
            if target.startswith(f"{_SKILLS}/") and edge.get("role") == "OWNER":
                held.add(target.split("/", 1)[1])
    unfinished = [(key, doc) for key, doc in docs if doc.get("createdBy") == heir_key and key in held]
    now = get_epoch_timestamp_in_ms()

    async def move_edges(key: str, generation: object) -> None:
        """The OWNER edges follow the author, only while the skill is still the creation that moved to the heir: one
        the heir deleted and someone created again under the name keeps its own."""
        current = await graph.get_document(key, _SKILLS, raise_on_error=True)
        if current is None or current.get("createdBy") != heir_key or current.get("generation") != generation:
            return
        # shortcut: checked just before, not bound to the edge writes: a delete-and-recreate landing between this read
        # and the writes still gets its edges changed. Upgrade to a conditional edge write if the graph gets one.
        await graph.batch_create_edges([{
            "from_id": heir_key, "from_collection": _USERS, "to_id": key, "to_collection": _SKILLS,
            "type": "USER", "role": "OWNER", "createdAtTimestamp": now, "updatedAtTimestamp": now,
        }], _PERMISSION)
        await graph.batch_delete_edges(
            [{"from_id": a, "from_collection": _USERS, "to_id": key, "to_collection": _SKILLS} for a in ids if a != heir_key],
            _PERMISSION,
        )

    for key, doc in unfinished:
        await move_edges(key, doc.get("generation"))

    def heirs_share(doc: Mapping[str, Any]) -> dict[str, Any]:
        shares = _shares_of(doc)
        kept = [s for s in shares if not (s.target == ShareTarget.USER and s.id == heir_key)]
        return {"shares": [s.stored() for s in kept]} if len(kept) < len(shares) else {}

    def journal(key: str, doc: Mapping[str, Any]) -> dict[str, Any]:
        return {"c": _SKILLS, "id": key, "at": _next_updated_at(doc.get("updatedAtTimestamp"), now),
                "set": {"createdBy": doc.get("createdBy"),
                        **({"authorFormer": True} if doc.get("authorFormer") is True else {}),
                        **({"shares": list(doc.get("shares") or [])} if heirs_share(doc) else {}),
                        **({"updatedBy": doc.get("updatedBy")} if doc.get("updatedBy") in ids else {})}}

    if record is not None and personal:
        await record([journal(key, doc) for key, doc in personal])
    for key, read in personal:
        # A skill from before generations has its history stamped first (the edition's store stamps it as its own
        # writes do): its generation derives from the author.
        generation = read.get("generation") or (
            await skill_store(graph, org_id, "")._with_generation(dict(read))
        )["generation"]
        creation = {read.get("generation"), generation}
        doc: Mapping[str, Any] | None = read
        for attempt in range(_MOVE_ATTEMPTS):
            if attempt:
                doc = await graph.get_document(key, _SKILLS, raise_on_error=True)
                # Bound to the creation read first: a delete-and-recreate by the same owner is not theirs to move.
                if doc is None or doc.get("createdBy") not in ids or doc.get("generation") not in creation:
                    break
                if record is not None:
                    await record([journal(key, doc)])
            # The author last: it is what a retry selects on.
            if await graph.update_node_fields_if_match(key, _SKILLS, {
                "createdBy": heir_key,
                "generation": generation,
                "updatedAtTimestamp": _next_updated_at(doc.get("updatedAtTimestamp"), now),
                **({"authorFormer": False} if doc.get("authorFormer") is True else {}),
                **heirs_share(doc),
                **({"updatedBy": heir_key} if doc.get("updatedBy") in ids else {}),
                **(audit_columns(doc, "transferred", actor, f"from:{doc.get('createdBy')},to:{heir_key}") if actor else {}),
            }, {"generation": doc.get("generation"), "updatedAtTimestamp": doc.get("updatedAtTimestamp")}):
                moved += 1
                break
        else:
            # Nothing changed hands: the edges stay as they were, and a retry of the whole move selects it again.
            raise RuntimeError(f"Skill {key} kept changing while it was transferred; try again")
        if doc is None or doc.get("createdBy") not in ids or doc.get("generation") not in creation:
            continue  # deleted, recreated or given to someone else meanwhile: its edges are not this move's
        # The edges follow the author only once it moved. A stop before they do is finished by the next run.
        await move_edges(key, generation)
    return moved


async def transfer_skill_author(
    graph: IGraphDBProvider, org_id: str, author_ids: Iterable[str | None], heir_key: str,
    record: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
) -> tuple[int, int]:
    """A deleted user's skills when their work passes to an heir: all of them move to the heir (`move_skills`); the
    rest of what ``erase_skill_author`` clears is cleared. Idempotent. Returns ``(moved, reassigned)``."""
    ids = {i for i in author_ids if i}
    if not ids:
        return 0, 0
    moved = await move_skills(graph, org_id, ids, heir_key, record)
    _, reassigned = await erase_skill_author(graph, org_id, ids)
    return moved, reassigned
