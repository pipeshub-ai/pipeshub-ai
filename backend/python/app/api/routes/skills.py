"""
Skills Management API Routes (Custom Skills Builder — Phase 2 of the plan)

REST surface over `SkillManager` (see `agents/agent_loop/skills/manager_factory.py`
for how the manager is composed) for the Personal Settings > Skills UI:
CRUD, versioning/rollback, resources, learning-loop candidate review,
search, and the three-source package importer (npm / URL / upload).

Every route uses `build_management_skill_manager` (see that factory's
docstring): a user sees their own custom skills, those shared with them (by
person, team or the whole org) and the org-wide `builtin` ones. Access to a
custom skill comes only from a share: its owner (author) does everything, an
editor changes its content and files, a viewer reads and uses it; only the
owner shares, disables, enables or deletes it. Someone else's skill that is
not shared with the caller is invisible (404). Content mutations of a builtin
403; enable/disable of a builtin is for org admins only (`fetch_caller_role`).
An organization admin has no other access to members' skills; they may
transfer every skill of one user to another (`POST /_transfer`).

Authorization: `SKILL_READ`/`SKILL_WRITE` OAuth scopes (mirrors every other
resource in this service — see `AGENT_READ`/`AGENT_WRITE` in `agent.py`).
Safe-delete additionally checks REFERENTIAL integrity against
`AGENT_HAS_SKILL` (agents using this skill) and `agentSkillRelation`
`requires` edges (other skills depending on this one) — see
`SkillManager.delete` / `GraphSkillStore.get_referential_usage`. Every
read, usage included, decides visibility as `GET /{name}` does
(`GraphSkillStore._sees`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from enum import Enum
from logging import Logger
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar
from urllib.parse import quote

import yaml
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, BeforeValidator, Field, ValidationError

from app.agent_loop_lib.commands.render import (
    COMMAND_ARGUMENTS_RULE,
    EXPANDED_MAX_UNITS,
    CommandError,
    is_reserved,
    parse_arguments,
    render_command,
)
from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    CandidateEdits,
    Skill,
    SkillCandidate,
    SkillConflictError,
    SkillFilter,
    SkillInUseError,
    SkillMetadata,
    SkillPermissionError,
    SkillSource,
    SkillStatus,
)
from app.agent_loop_lib.modules.providers.skills.loader import (
    render_shared_skill_md,
    render_skill_md,
)
from app.agent_loop_lib.modules.providers.skills.manager import SkillManager
from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_RESOURCE_FILE_BYTES,
    MAX_RESOURCE_FILES,
    SkillFormatError,
    SkillValidator,
    resource_bytes,
)
from app.agents.agent_loop.skills.bundle_source import (
    CHECKED_BUNDLES,
    SKILL_READER_IDENTITY,
    GraphSkillSource,
    keep_bundle,
    manifest_digest,
)
from app.agents.agent_loop.skills.graph_store import (
    MAX_DISPLAY_NAME,
    GraphSkillStore,
    ShareTarget,
    SkillGraphUnreadable,
    SkillLabels,
    SkillRole,
    SkillScope,
    SkillShare,
    SkillSharing,
    SkillVisibility,
    move_skills,
)
from app.agents.agent_loop.skills.manager_factory import (
    build_management_skill_manager,
    get_builtin_seeder,
    sync_builtin_skills,
)
from app.agents.agent_loop.skills.provenance import content_label, is_source_free
from app.agents.agent_loop.skills.resource_blobs import (
    SkillResourcesDamaged,
    SkillResourcesUnavailable,
)
from app.api.middlewares.auth import confirmed_role, connection_limit, require_scopes
from app.api.middlewares.caller_role import fetch_caller_role
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import OAuthScopes
from app.core.org_context import bound_org_id, current_org_id, org_of
from app.harness.supply_chain.skills import (
    SkillTrust,
    SkillUntrusted,
    with_imported_source,
)
from app.services.featureflag.platform_settings import is_skills_enabled
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.skills.binary_resources import CheckedFile, check_file, too_large
from app.services.skills.npm_command_parser import (
    CatalogSpec,
    NpmCommandParseError,
    UrlSpec,
    parse_npm_command,
)
from app.services.skills.package_importer import (
    MAX_UPLOAD_BYTES,
    ImportPreview,
    PackageImportError,
    SkillPackageImporter,
)
from app.utils.email_domain import domain_from_email
from app.utils.error_class import error_text
from app.utils.user_lookup import get_document_or_503, get_user_or_503, is_live_identity
from app.utils.user_messages import DATABASE_UNREACHABLE
from harness_core.logs import HarnessLog
from harness_core.skills import SkillBundleUnavailable, SkillRef
from harness_core.supply_chain.skill_scan import scan_skill

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

_SUPPLY_LOG = HarnessLog.named("app.harness.supply_chain")

# The web app shows this word for word.
_IMPORT_FRONTMATTER_UNREADABLE = (
    "Could not read the imported SKILL.md: it needs YAML frontmatter of key: value pairs between --- lines."
)


async def _require_skills_enabled(request: Request) -> None:
    """FastAPI dependency — rejects the request with 403 when the
    ``ENABLE_SKILLS`` platform feature flag is disabled for the calling org.
    Applied to every Skills endpoint (router-level) so UI visibility, REST,
    and agent-runtime wiring (`factory.py`) are gated consistently. Mirrors
    `mcp_servers.py`'s `_require_mcp_enabled`; `request.app.container` is how
    `agent.py`'s `get_services` obtains `config_service` in this same
    service."""
    config_service = request.app.container.config_service()
    if not await is_skills_enabled(config_service):
        raise HTTPException(status_code=403, detail="Skills are disabled for this organization.")


# Shown when skill files can't be stored or read right now (storage unreachable or not configured).
SKILL_FILES_UNAVAILABLE = "Skill files are unavailable right now. Try again shortly."
# Shown when a skill file is gone from storage or no longer matches its hash: retrying cannot help.
SKILL_FILES_DAMAGED = "A file of this skill is missing or damaged in storage. Upload it again."


class _SkillRoute(APIRoute):
    """Every route of this router answers 503, not 500, when skill files, or the skill itself, can't be stored or
    read: the request was fine and can be retried."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Any]]:
        handler = super().get_route_handler()

        async def files_unavailable_is_503(request: Request) -> Any:  # noqa: ANN401
            try:
                return await handler(request)
            except SkillResourcesDamaged as e:
                raise HTTPException(status_code=409, detail=SKILL_FILES_DAMAGED) from e
            except SkillResourcesUnavailable as e:
                raise HTTPException(status_code=503, detail=SKILL_FILES_UNAVAILABLE) from e
            except SkillGraphUnreadable as e:
                raise HTTPException(status_code=503, detail=DATABASE_UNREACHABLE, headers={"Retry-After": "5"}) from e

        return files_unavailable_is_503


router = APIRouter(route_class=_SkillRoute, dependencies=[Depends(_require_skills_enabled)])

# UI-B4: a version's change note, at most a line or two.
MAX_CHANGE_NOTE = 500


# ============================================================================
# Request/response models
# ============================================================================

class SkillWriteRequest(BaseModel):
    """Structured create/update payload — the frontend's metadata form +
    Tiptap markdown body, never a hand-assembled SKILL.md string. The
    backend is the single place YAML frontmatter gets rendered
    (`_build_content`), so the client never needs to know the on-disk
    format at all."""

    name: str | None = None  # required for create; ignored for update (path param is authoritative)
    description: str = Field(..., min_length=1)
    body: str = Field(..., min_length=1)
    category: str | None = None
    subcategory: str | None = None
    tags: list[str] = Field(default_factory=list)
    license: str | None = None
    compatibility: str | None = None
    allowed_tools: list[str] | None = None
    related: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    concepts: list[str] = Field(default_factory=list)
    # A /command (SLASH1). Absent on an update: the skill keeps what it had.
    invocation: InvocationRequest | None = None
    arguments: list[dict[str, Any]] | None = None
    # UI-B4: what this save changed, in the author's words; shown beside the version in its history.
    change_note: str | None = Field(default=None, alias="changeNote", max_length=MAX_CHANGE_NOTE)

    model_config = {"populate_by_name": True}


class InvocationRequest(BaseModel):
    user: bool = False
    model: bool = True


class ShareEntry(BaseModel):
    """One share: a person (their user id), a team (its id) or the whole org (no id), as an editor or a viewer."""

    target: Literal["user", "team", "org"]
    id: str | None = Field(default=None, min_length=1, max_length=128)
    role: Literal["editor", "viewer"] = "viewer"


class PublishRequest(BaseModel):
    """Who a skill is shared with, replacing its shares. The older body, ``scope`` and ``teamId``, is read as one
    viewer share (``personal``: none)."""

    shares: list[ShareEntry] | None = Field(default=None, max_length=200)
    scope: Literal["personal", "team", "org"] | None = None
    team_id: str | None = Field(default=None, alias="teamId", min_length=1, max_length=128)

    model_config = {"populate_by_name": True}

    def entries(self) -> list[ShareEntry]:
        if self.shares is not None:
            return self.shares
        if self.scope == SkillScope.ORG:
            return [ShareEntry(target="org")]
        if self.scope == SkillScope.TEAM:
            return [ShareEntry(target="team", id=self.team_id)]
        return []


class TransferRequest(BaseModel):
    """An admin's transfer of every skill one user owns to another (both user ids of the caller's org)."""

    from_user_id: str = Field(alias="fromUserId", min_length=1, max_length=128)
    to_user_id: str = Field(alias="toUserId", min_length=1, max_length=128)

    model_config = {"populate_by_name": True}


class ExpandRequest(BaseModel):
    """What the user typed after `/name`."""

    args: str = Field(default="", max_length=EXPANDED_MAX_UNITS)


class DeprecateRequest(BaseModel):
    reason: str = Field(..., min_length=1)
    replaced_by: str | None = None


class RollbackRequest(BaseModel):
    version: str = Field(..., min_length=1)


class PatchBodyRequest(BaseModel):
    old_string: str
    new_string: str
    change_note: str | None = Field(default=None, alias="changeNote", max_length=MAX_CHANGE_NOTE)

    model_config = {"populate_by_name": True}


class RenameRequest(BaseModel):
    """The name people see (UI-B4); null or blank goes back to the skill's id. The id itself never changes."""

    display_name: str | None = Field(default=None, alias="displayName", max_length=MAX_DISPLAY_NAME)

    model_config = {"populate_by_name": True, "extra": "forbid"}


class ApproveCandidateRequest(BaseModel):
    """A proposal approved as the reviewer edited it (UI-B4): every field optional, absent keeps the proposal's.
    The skill is created once with these, so the approval is one version."""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, min_length=1)
    body: str | None = Field(default=None, min_length=1)
    category: str | None = None
    subcategory: str | None = None
    tags: list[str] | None = None
    change_note: str | None = Field(default=None, alias="changeNote", max_length=MAX_CHANGE_NOTE)

    model_config = {"populate_by_name": True, "extra": "forbid"}

    def edits(self) -> CandidateEdits:
        return CandidateEdits(**self.model_dump(exclude={"change_note"}))


class ResourceWriteRequest(BaseModel):
    path: str = Field(..., min_length=1)
    content: str


class NpmImportRequest(BaseModel):
    command_or_name: str = Field(..., min_length=1)


class UrlImportRequest(BaseModel):
    url: str = Field(..., min_length=1)


class FinalizeImportRequest(BaseModel):
    """Persists exactly what a prior `preview_*` call returned — see
    `package_importer.py`'s module docstring for why this is stateless
    (the client round-trips `content`/`resources` verbatim)."""

    content: str = Field(..., min_length=1)
    resources: dict[str, str] = Field(default_factory=dict)
    category: str | None = None
    subcategory: str | None = None
    name: str | None = Field(
        default=None,
        description=(
            "Optional kebab-case name to persist as. Rewrites SKILL.md "
            "frontmatter `name` so an import can avoid a reserved builtin "
            "(e.g. anthropics/skills pptx → pptx-anthropic)."
        ),
    )
    attestation: dict[str, Any] | None = Field(
        default=None,
        description=(
            "A publisher's signed attestation of the bundle (ADR-SEC-01), handed to the skill admission policy "
            "with the import."
        ),
    )


_E = TypeVar("_E", bound=Enum)


def _filter_value(enum_cls: type[_E], value: str | None, field: str) -> _E | None:
    """A list filter's value as its enum; one it does not name is the caller's mistake (400), not a server error."""
    if not value:
        return None
    try:
        return enum_cls(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Unknown {field}: use one of {', '.join(e.value for e in enum_cls)}.") from None


# An empty `?status=` or `?source=` means no filter (FastAPI would 422 it); an unknown value stays 422.
_BLANK_IS_ABSENT = BeforeValidator(lambda value: value or None)


def _metadata_to_dict(m: SkillMetadata) -> dict[str, Any]:
    return {
        "name": m.name,
        "description": m.description,
        "version": m.version,
        "category": m.category,
        "subcategory": m.subcategory,
        "tags": m.tags,
        "status": m.status.value,
        "source": m.source.value,
        "license": m.license,
        "compatibility": m.compatibility,
        "allowedTools": m.allowed_tools,
        "related": m.related,
        "requires": m.requires,
        "concepts": m.concepts,
        "deprecatedReason": m.deprecated_reason,
        "replacedBy": m.replaced_by,
        "createdAt": m.created_at,
        "updatedAt": m.updated_at,
        "packName": m.pack_name,
        "packVersion": m.pack_version,
        "invocation": {"user": m.invocation_user is True, "model": m.invocation_model is not False},
        "arguments": [a.wire() for a in m.arguments],
    }


def _command_owner(m: SkillMetadata, sharing: SkillSharing | None) -> str:
    """Whose text a /command sends, as the menu's badge shows it (SLASH1 D4): shared with the org, shared with a
    team or people (the menu's team group), or only its author's."""
    if m.source == SkillSource.BUILTIN:
        return "pipeshub"
    if sharing is not None and sharing.shared:
        return SkillScope.ORG if sharing.scope == SkillScope.ORG else SkillScope.TEAM
    return "you"


def _person_name(user: dict[str, Any] | None, org_id: str) -> str | None:
    """A live member's name; None for a user who is gone, deleted or of another org (shown as a former member)."""
    if not isinstance(user, dict) or org_of(user) not in (None, org_id) or not is_live_identity(user):
        return None
    full = user.get("fullName") or " ".join(p for p in (user.get("firstName"), user.get("lastName")) if p)
    return (full.strip() or None) if isinstance(full, str) else None


def _team_name(team: dict[str, Any] | None, org_id: str) -> str | None:
    if not isinstance(team, dict) or org_of(team) != org_id or team.get("isDeleted") is True:
        return None
    return team.get("name") or None


async def _author_user(
    graph: IGraphDBProvider, author_id: str, org_id: str, *, strict: bool = False,
) -> dict[str, Any] | None:
    """An author is stamped under the graph key (REST) or the user id (run time); the user id is looked up in ``org_id``.
    ``strict`` answers a failed read with 503 instead of None, for a route that turns None into 404."""
    try:
        user = await graph.get_document(author_id, CollectionNames.USERS.value, raise_on_error=strict)
        return user if user is not None else await graph.get_user_by_user_id(
            author_id, org_id=org_id, raise_on_error=strict,
        )
    except Exception as e:
        if not strict:
            raise
        raise HTTPException(status_code=503, detail="The user directory could not be read. Try again.") from e


async def _sharing_names(
    graph: IGraphDBProvider, org_id: str, sharings: list[SkillSharing],
) -> tuple[dict[str, dict[str, Any] | None], dict[str, str | None]]:
    """The authors (their user document, None when gone) and team names of shared skills, each read once."""
    authors: dict[str, dict[str, Any] | None] = {}
    teams: dict[str, str | None] = {}
    for sharing in sharings:
        if not sharing.shared:
            continue
        author = sharing.author_id
        if author and author not in authors:
            user = await _author_user(graph, author, org_id)
            authors[author] = user if _person_name(user, org_id) is not None else None
        if sharing.team_id and sharing.team_id not in teams:
            teams[sharing.team_id] = _team_name(
                await graph.get_document(sharing.team_id, CollectionNames.TEAMS.value), org_id,
            )
    return authors, teams


def _sharing_to_dict(
    sharing: SkillSharing | None,
    authors: dict[str, dict[str, Any] | None],
    teams: dict[str, str | None],
    org_id: str,
    role: str | None = None,
) -> dict[str, Any]:
    """Names for display, read now (S4), and the caller's ``role`` (null for a builtin). ``authorId`` is the
    author's user id, which a sent message keeps instead of their name, so an erased author shows as a former member
    everywhere."""
    if sharing is None or not sharing.shared:
        return {
            "scope": SkillScope.PERSONAL, "teamId": None, "team": None,
            "author": None, "authorId": None, "authorFormer": False, "role": role,
        }
    user = authors.get(sharing.author_id) if sharing.author_id else None
    return {
        "scope": sharing.scope,
        "teamId": sharing.team_id,
        "team": teams.get(sharing.team_id) if sharing.team_id else None,
        "author": _person_name(user, org_id),
        "authorId": user.get("userId") if user else None,
        "authorFormer": user is None,
        "role": role,
    }


async def _share_entries(graph: IGraphDBProvider, org_id: str, sharing: SkillSharing) -> list[dict[str, Any]]:
    """A skill's shares for its owner's sharing panel, each named now: a person by their user id (the id the web app
    shares with), a team by its id. A person who is gone and a team that was deleted are left out: their share no
    longer applies."""
    entries: list[dict[str, Any]] = []
    for share in sharing.shares:
        entry: dict[str, Any] = {"target": share.target, "id": share.id, "role": share.role, "name": None}
        if share.target == ShareTarget.USER and share.id:
            # Strict: this list is written back whole, so a failed read must not drop a live share from it.
            user = await _author_user(graph, share.id, org_id, strict=True)
            entry["name"] = _person_name(user, org_id)
            if entry["name"] is None:
                continue
            entry["id"] = user.get("userId") or share.id  # type: ignore[union-attr]
        elif share.target == ShareTarget.TEAM and share.id:
            entry["name"] = _team_name(await get_document_or_503(graph, share.id, CollectionNames.TEAMS.value), org_id)
            if entry["name"] is None:
                continue
        entries.append(entry)
    return entries


def _labels_to_dict(labels: SkillLabels | None) -> dict[str, Any]:
    """UI-B4: the name people see (null: show the id) and the current version's change note."""
    return {
        "displayName": labels.display_name if labels is not None else None,
        "changeNote": labels.change_note if labels is not None else None,
        "approvedBy": labels.approved_by if labels is not None else None,
    }


def _skill_to_dict(skill: Skill) -> dict[str, Any]:
    return {**_metadata_to_dict(skill.metadata), "body": skill.body, "resources": skill.resources}


def _preview_to_dict(preview: ImportPreview) -> dict[str, Any]:
    return {
        "name": preview.name,
        "description": preview.description,
        "version": preview.version,
        "content": preview.content,
        # Text files, as `finalize` takes them back; `files` lists every file, binary ones too.
        "resources": {p: r for p, r in preview.resources.items() if isinstance(r, str)},
        "files": [
            {
                "path": p, "size": len(resource_bytes(r)), "binary": isinstance(r, bytes),
                "warning": preview.file_warnings.get(p) or None,
            }
            for p, r in sorted(preview.resources.items())
        ],
        # Files the import leaves out, each with why: a save stores nothing while any is listed, unless
        # `acceptRefusals` confirms the import without them.
        "refused": [{"path": p, "reason": r} for p, r in preview.refused.items()],
        # Pass back to the `/import/{npm,url,upload}/save` route so the save stores this content and no other.
        "digest": preview.digest,
        "warnings": preview.warnings,
        "skippedBinaryResources": preview.skipped_binary_resources,
        "sourceLabel": preview.source_label,
        # SEC-SC-04: what the content scanner finds, shown before the import.
        "findings": [
            f.as_json()
            for f in scan_skill(
                {"SKILL.md": preview.content.encode(), **{p: resource_bytes(r) for p, r in preview.resources.items()}}
            )
        ],
    }


def _build_content(payload: SkillWriteRequest, *, name: str, existing: SkillMetadata | None = None) -> str:
    """Structured form fields -> a full, spec-compliant SKILL.md string.
    The one place a `SkillWriteRequest` becomes YAML frontmatter — mirrors
    `SkillMetadata.to_frontmatter_dict`'s shape exactly so validation
    (`SkillValidator`, invoked by the store on every create/update) sees
    the same document a hand-authored SKILL.md would produce.

    `existing`, when given (every `update_skill` call — never `create_skill`,
    which has no prior state), carries the current `source`/`status`/
    `deprecated_reason`/`replaced_by` forward into the rendered SKILL.md so
    a plain content/metadata edit through this structured form can never
    silently re-activate a disabled or deprecated skill: `GraphSkillStore.
    _skill_to_doc` writes the graph `status`/`source` columns straight from
    whatever metadata this function's caller passes to `manager.update`."""
    metadata = SkillMetadata(
        name=name,
        description=payload.description,
        license=payload.license,
        compatibility=payload.compatibility,
        allowed_tools=payload.allowed_tools,
        category=payload.category,
        subcategory=payload.subcategory,
        tags=payload.tags,
        related=payload.related,
        requires=payload.requires,
        concepts=payload.concepts,
        source=existing.source if existing is not None else SkillSource.MANUAL,
        status=existing.status if existing is not None else SkillStatus.ACTIVE,
        deprecated_reason=existing.deprecated_reason if existing is not None else None,
        replaced_by=existing.replaced_by if existing is not None else None,
        **_command_fields(payload, existing),
    )
    skill = Skill(metadata=metadata, body=payload.body)
    return render_skill_md(skill)


def _command_fields(payload: SkillWriteRequest, existing: SkillMetadata | None) -> dict[str, Any]:
    if payload.invocation is not None:
        invocation = {"invocation_user": payload.invocation.user, "invocation_model": payload.invocation.model}
    elif existing is not None:
        invocation = {"invocation_user": existing.invocation_user, "invocation_model": existing.invocation_model}
    else:
        invocation = {}
    if payload.arguments is None:
        return {**invocation, "arguments": list(existing.arguments) if existing is not None else []}
    try:
        return {**invocation, "arguments": parse_arguments(payload.arguments)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=COMMAND_ARGUMENTS_RULE) from e


# A store miss quotes the name or path the client sent, which matched nothing: the detail says what was missing instead.
_NOT_FOUND_DETAILS = (("Version ", "Skill version not found."), ("Resource ", "Resource not found for this skill."),
                      ("Candidate ", "Candidate not found."))


def _handle_registry_error(e: RegistryError) -> HTTPException:
    message = str(e)
    if isinstance(e, SkillPermissionError):
        return HTTPException(status_code=403, detail="You cannot change this skill.")
    if "not found" not in message.lower():
        return HTTPException(status_code=409, detail=message)
    detail = next((d for prefix, d in _NOT_FOUND_DETAILS if message.startswith(prefix)), "Skill not found.")
    return HTTPException(status_code=404, detail=detail)


def _handle_conflict_error(e: SkillConflictError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "message": str(e),
            "currentUpdatedAt": e.current_updated_at,
            "currentVersion": e.current_version,
        },
    )


def _handle_in_use_error(e: SkillInUseError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "message": str(e),
            "usedByAgents": e.used_by_agents,
            "requiredBySkills": e.required_by_skills,
            "otherAgentCount": e.other_agent_count,
            "otherSkillCount": e.other_skill_count,
        },
    )


def _parse_if_match(raw: str | None) -> int | None:
    """Parse an HTTP If-Match token into the skill's `updatedAtTimestamp`.
    Absence, empty, or `*` means last-write-wins. Quoted / weak ETags
    (`W/"123"`) are accepted. Non-integer tokens are 400."""
    if raw is None or not isinstance(raw, str):
        return None
    token = raw.strip()
    if not token or token == "*":
        return None
    if token.startswith("W/"):
        token = token[2:].strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        token = token[1:-1]
    try:
        return int(token)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="If-Match must be the skill's updatedAt timestamp",
        ) from None


def _handle_format_error(e: SkillFormatError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


def _reject_if_builtin_name(name: str) -> None:
    """Blocks a custom skill from being created under a name reserved for a
    builtin pack — a policy decision (which names are protected), so it
    lives in the router, not `GraphSkillStore`. Without this, a user could
    create a custom skill named e.g. `pdf` before `sync_builtin_skills` ever
    runs for their org; the seeder's `_is_unmodified` check would then treat
    the real builtin as "has org edits" and never seed it (see
    `builtin_seeder.py`)."""
    seeder = get_builtin_seeder()
    if seeder is not None and name in seeder.pack_versions:
        raise HTTPException(status_code=409, detail=f"{name!r} is a built-in skill name.")


def _annotate_reserved_import_name(preview: ImportPreview) -> ImportPreview:
    seeder = get_builtin_seeder()
    if seeder is None or preview.name not in seeder.pack_versions:
        return preview
    warning = (
        f"{preview.name!r} is a built-in skill name. Choose a different name before importing."
    )
    warnings = list(preview.warnings or [])
    if warning not in warnings:
        warnings.append(warning)
    preview.warnings = warnings
    return preview


def _apply_import_name(content: str, name_override: str | None) -> tuple[str, str]:
    """Resolve the persisted skill name and keep SKILL.md frontmatter in sync."""
    try:
        frontmatter: dict[str, Any] = {}
        body: str | None = None
        if content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) >= 3:
                loaded = yaml.safe_load(parts[1]) or {}
                if not isinstance(loaded, dict):
                    raise ValueError("YAML frontmatter must be a mapping of key: value pairs")
                frontmatter = loaded
                body = parts[2]
        original = frontmatter.get("name")
    except Exception as e:
        _SUPPLY_LOG.info("supply_chain.skill_import_unreadable", error=type(e).__name__)
        raise HTTPException(status_code=400, detail=_IMPORT_FRONTMATTER_UNREADABLE) from e

    override = name_override.strip() if name_override else None
    name = override or original
    if isinstance(name, str):
        name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Imported SKILL.md is missing a 'name' field.")
    try:
        SkillValidator().validate_name(name)
    except SkillFormatError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if override and body is not None and name != original:
        frontmatter["name"] = name
        dumped = yaml.safe_dump(frontmatter, sort_keys=False)
        content = f"---\n{dumped}---{body}"
    return name, content


async def _load_skill_metadata(manager: SkillManager, name: str) -> SkillMetadata:
    """Load-or-404 used by write routes. Honors the management store's
    creator `SkillVisibility`, so a co-worker's custom skill is
    indistinguishable from a missing one (404), while org-wide builtins
    remain loadable by every member. Uses `get_skill` (not
    `activate_skill`) so a disabled skill can still be inspected,
    updated, or re-enabled."""
    try:
        skill = await manager.get_skill(name)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    return skill.metadata


def _role(ctx: dict[str, Any], sharing: SkillSharing | None) -> str | None:
    """The caller's role on a skill (`SkillRole`): owner, editor or viewer; None for a builtin or one they cannot
    see. Only a share gives anyone but its owner access: an organization admin has none of their own."""
    return sharing.role_for((ctx["userKey"], ctx["userId"]), ctx["teams"]) if sharing is not None else None


def _edits(ctx: dict[str, Any], sharing: SkillSharing | None) -> bool:
    """Whether the caller works on the skill rather than only uses it: anyone but a viewer. Only they read its
    earlier versions: those may hold text its owner has since removed."""
    return _role(ctx, sharing) != SkillRole.VIEWER


def _require_manager_of(ctx: dict[str, Any], sharing: SkillSharing | None) -> None:
    """A viewer reads and uses a skill shared with them; its owner and its editors change it."""
    if _role(ctx, sharing) == SkillRole.VIEWER:
        raise HTTPException(
            status_code=403,
            detail="This skill is shared with you to use; only its owner or an editor can change it.",
        )


def _require_owner_of(ctx: dict[str, Any], sharing: SkillSharing | None, action: str) -> None:
    """Sharing, availability and deletion are its owner's alone. A skill with no doc is left to the store, which
    refuses it too."""
    if sharing is not None and _role(ctx, sharing) != SkillRole.OWNER:
        raise HTTPException(status_code=403, detail=f"Only the skill's owner can {action} it.")


async def _reject_if_builtin_skill(manager: SkillManager, name: str, ctx: dict[str, Any]) -> SkillMetadata:
    """Blocks a content `SKILL_WRITE` mutation (update/patch/rollback/
    deprecate, or resource write/delete) against an EXISTING
    builtin-sourced skill — the counterpart to `_reject_if_builtin_name`
    above, which only blocks *creating* a new skill under a reserved
    name. Enable/disable is the exception: those routes go through
    `_moderation_manager`, so an org admin can mute a builtin without
    being able to edit its SKILL.md.
    Returns the fetched metadata so callers that also need it (e.g.
    `update_skill`, to preserve lifecycle fields — see `_build_content`)
    don't have to load the skill twice. Raises 404/409 (via
    `_handle_registry_error`) if the skill doesn't exist, or 403 if it's
    a builtin."""
    metadata = await _load_skill_metadata(manager, name)
    if metadata.source == SkillSource.BUILTIN:
        raise HTTPException(status_code=403, detail=f"{name!r} is a built-in skill and cannot be modified.")
    _require_manager_of(ctx, await ctx["store"].sharing(name))
    return metadata


async def _moderation_manager(request: Request, name: str) -> tuple[SkillManager, SkillMetadata]:
    """Manager and metadata for a route that changes a skill's availability or
    deletes it. A custom skill: its owner alone; whoever it is shared with gets 403,
    anyone else 404. A builtin: an organization admin, whose role is checked here,
    never taken from the request; members get 403."""
    manager, ctx = await _build_manager(request)
    metadata = await _load_skill_metadata(manager, name)
    if metadata.source != SkillSource.BUILTIN:
        _require_owner_of(ctx, await ctx["store"].sharing(name), "disable, enable or delete")
        return manager, metadata
    if not await _is_admin(request):
        raise HTTPException(
            status_code=403,
            detail=f"{name!r} is a built-in skill; only an organization admin can change its availability.",
        )
    manager, _ctx = await _build_manager(request, is_admin=True)
    return manager, metadata


# ============================================================================
# Service/context helpers (self-contained — see toolsets.py for the same
# per-router pattern; deliberately not importing agent.py's module-private
# helpers, to keep this router loosely coupled from the agent routes)
# ============================================================================

async def _get_services(request: Request) -> dict[str, Any]:
    container = request.app.container
    return {
        "retrieval_service": await container.retrieval_service(),
        "graph_provider": await container.graph_provider(),
        "logger": container.logger(),
    }


def _get_user_context(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", {})
    user_id = user.get("userId")
    # The org the auth middleware bound from the verified token, never a request field.
    org_id = bound_org_id()
    if not user_id or not org_id:
        raise HTTPException(status_code=401, detail="Authentication required. Please provide valid credentials.")
    return {"userId": user_id, "orgId": org_id, "email": user.get("email"), "domain": domain_from_email(user.get("email"))}


def _caller_org(request: Request) -> str:
    """The authenticated caller's org (401 without one), as the context binds it."""
    _ = _get_user_context(request)
    return current_org_id()


async def _get_user_key(user_id: str, graph_provider: IGraphDBProvider, logger: Logger) -> str:
    try:
        user = await get_user_or_503(graph_provider, user_id)
        if not user or not isinstance(user, dict):
            raise HTTPException(status_code=404, detail="User not found")
        return user["_key"]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"skills: failed to resolve user {user_id}: {error_text(e)}")
        raise HTTPException(status_code=500, detail="Failed to retrieve user information") from e


async def _team_roles(graph_provider: IGraphDBProvider, user_key: str, org_id: str, logger: Logger) -> dict[str, str]:
    """The caller's teams in their org with their role there; an unreadable membership is 503, never none."""
    try:
        rows = await graph_provider.get_user_team_roles(user_key, org_id)
    except Exception as e:
        logger.error(f"skills: team membership could not be read: {type(e).__name__}")
        raise HTTPException(status_code=503, detail="Team membership could not be read.") from e
    return {str(r["teamId"]): str(r.get("role") or "").upper() for r in rows or []}


async def _is_admin(request: Request) -> bool:
    return confirmed_role(await fetch_caller_role(request, request.app.container.config_service())).is_admin


async def _build_manager(request: Request, *, is_admin: bool = False) -> tuple[SkillManager, dict[str, Any]]:
    """The caller's skills manager. It reads their own skills, the builtins and the skills shared with them (by
    person, by one of their teams or with the org); what it may change follows their role on each (`SkillRole`).
    ``is_admin``: the route has checked that the caller is an org admin; the manager may then change a builtin's
    availability, and nothing more."""
    services = await _get_services(request)
    user_context = _get_user_context(request)
    graph = services["graph_provider"]
    org_id = current_org_id()
    user_key = await _get_user_key(user_context["userId"], graph, services["logger"])
    teams = await _team_roles(graph, user_key, org_id, services["logger"])
    visibility = SkillVisibility.of([user_key], teams=teams)
    manager = await build_management_skill_manager(
        graph, org_id, user_key, services["retrieval_service"], visibility=visibility,
        is_admin=is_admin,
    )
    from app.edition_services import skill_store

    store = skill_store(graph, org_id, user_key, visibility=visibility)
    return manager, {**services, **user_context, "userKey": user_key, "teams": teams, "store": store}


# ============================================================================
# Catalog / CRUD
# ============================================================================

@router.get("/", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def list_skills(
    request: Request,
    category: str | None = None,
    subcategory: str | None = None,
    status: Annotated[SkillStatus | None, _BLANK_IS_ABSENT] = None,
    source: Annotated[SkillSource | None, _BLANK_IS_ABSENT] = None,
    tag: str | None = None,
    q: str | None = None,
    invocation: Literal["user"] | None = None,
) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    # Only the read/list route seeds builtins (write routes stay pure): a
    # fresh org otherwise sees no builtin skills until its first chat, since
    # seeding is normally a runtime (agent-turn) side effect — see
    # `manager_factory.build_runtime_skill_manager`. Version-gated and
    # idempotent, so this is a no-op once the org's catalog is current.
    await sync_builtin_skills(ctx["graph_provider"], current_org_id(), manager)
    filt = SkillFilter(
        query=q,
        category=category,
        subcategory=subcategory,
        tags=[tag] if tag else None,
        status=_filter_value(SkillStatus, status, "status"),
        source=_filter_value(SkillSource, source, "source"),
    )
    metadatas = await manager.list_skills(filt)
    sharings = await ctx["store"].sharings()
    labels = await ctx["store"].labels()
    if invocation == "user":
        # The composer's / menu (SLASH1 D6): what this caller may send as a command, with whose it is.
        metadatas = [m for m in metadatas if m.invocation_user and m.status == SkillStatus.ACTIVE]
    # The skills page lists the caller's own and those shared with them, each with the caller's role.
    authors, teams = await _sharing_names(ctx["graph_provider"], current_org_id(), [s for m in metadatas if (s := sharings.get(m.name))])
    reviews = await _review_standings(request, ctx, [m.name for m in metadatas if m.source == SkillSource.IMPORTED])
    return JSONResponse(status_code=200, content={"skills": [
        {
            **_metadata_to_dict(m),
            **_sharing_to_dict(sharings.get(m.name), authors, teams, current_org_id(), _role(ctx, sharings.get(m.name))),
            "owner": _command_owner(m, sharings.get(m.name)),
            **_labels_to_dict(labels.get(m.name)),
            **({"review": reviews[m.name]} if m.name in reviews else {}),
        }
        for m in metadatas
    ]})


async def _review_standings(request: Request, ctx: dict[str, Any], names: list[str]) -> dict[str, Any]:
    """Whether agents may use each imported skill, and why not (ADR-SEC-01), for the skills page."""
    if not names:
        return {}
    trust = SkillTrust(request.app.container.config_service())
    org_id = current_org_id()
    out: dict[str, Any] = {}
    gate = asyncio.Semaphore(_REVIEW_READS)

    async def review(name: str) -> None:
        async with gate:
            digest, files = await _listed_bundle(ctx["graph_provider"], org_id, name)
            if digest is not None:
                try:
                    out[name] = await trust.standing(org_id, name, digest, files)
                except Exception:
                    out[name] = {"state": "untrusted", "reasonCode": "review_unreadable", "digest": digest, "findings": []}

    await asyncio.gather(*(review(name) for name in names))
    return out


_LISTED_BUNDLES = CHECKED_BUNDLES
_REVIEW_READS = 8


async def _listed_bundle(graph: IGraphDBProvider, org_id: str, name: str) -> tuple[str | None, Mapping[str, bytes]]:
    """`_current_bundle`, with the files of a digest already read taken from memory: the digest comes from the
    stored metadata, and only bundles whose files were read and hashed to that digest are kept."""
    digest = await GraphSkillSource(graph).content_digest(org_id, SkillRef(name=name, version=None))
    if digest is not None and (files := _LISTED_BUNDLES.get(digest)) is not None:
        _LISTED_BUNDLES.move_to_end(digest)
        return digest, files
    digest, files = await _current_bundle(graph, org_id, name)
    keep_bundle(_LISTED_BUNDLES, digest, files)
    return digest, files


@router.get("/_categories", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def get_categories(request: Request) -> JSONResponse:
    manager, _ctx = await _build_manager(request)
    categories = await manager.get_categories()
    tags = await manager.get_tags()
    return JSONResponse(status_code=200, content={"categories": categories, "tags": tags})


@router.get("/_search", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def search_skills(
    request: Request, q: str = "", category: str | None = None, limit: int = Query(10, ge=1, le=100),
) -> JSONResponse:
    manager, _ctx = await _build_manager(request)
    matches = await manager.search(q, category=category, limit=limit)
    return JSONResponse(
        status_code=200,
        content={
            "results": [
                {"skill": _metadata_to_dict(m.skill), "relevance": m.relevance, "matchReason": m.match_reason}
                for m in matches
            ]
        },
    )


@router.get("/{name}", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def get_skill(request: Request, name: str) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    try:
        skill = await manager.get_skill(name)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    sharing = await ctx["store"].sharing(name)
    authors, teams = await _sharing_names(ctx["graph_provider"], current_org_id(), [sharing] if sharing else [])
    role = _role(ctx, sharing)
    return JSONResponse(
        status_code=200,
        content={
            **_skill_to_dict(skill),
            **_sharing_to_dict(sharing, authors, teams, current_org_id(), role),
            # Who else it is shared with is its owner's to see and change.
            "shares": await _share_entries(ctx["graph_provider"], current_org_id(), sharing)
            if sharing is not None and role == SkillRole.OWNER else [],
            "owner": _command_owner(skill.metadata, sharing),
            **_labels_to_dict(await ctx["store"].label(name)),
            # `{path: warning}` of the files stored with one (a macro, an external link, ...).
            "fileWarnings": await ctx["store"].file_warnings(name),
        },
    )


@router.post("/{name}/expand", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def expand_command(request: Request, name: str, payload: ExpandRequest) -> JSONResponse:
    """The text `/name args` sends (SLASH1 D2): Node calls this before a turn reaches any executor
    and makes the result the turn's input. Read as the caller, so only their commands resolve."""
    manager, ctx = await _build_manager(request)
    try:
        skill = await manager.get_skill(name)
    except RegistryError:
        skill = None
    m = skill.metadata if skill is not None else None
    if skill is None or m is None or not m.invocation_user or m.status != SkillStatus.ACTIVE or is_reserved(name):
        raise HTTPException(
            status_code=404,
            detail={"code": "command_not_found", "message": "That is not one of your commands."},
        )
    if not is_source_free(content_label(m)):
        # A command's text becomes the question, which names no sources. Loaded by the agent, its answer names them.
        ask = '"Use the skill", then its name and your details.'
        raise HTTPException(
            status_code=422,
            detail={
                "code": "command_saved_by_agent",
                "message": "This command holds text the agent saved or whose sources aren't known, so it can't be run as a command. " + (
                    f"Type this as a message instead: {ask}" if m.invocation_model else
                    'On the Skills page, turn on "The agent may also use it on its own" for this skill. '
                    f"Then type this as a message: {ask}"
                ),
                "names": [],
            },
        )
    try:
        rendered = render_command(skill.body, m.arguments, payload.args)
    except CommandError as e:
        raise HTTPException(
            status_code=422, detail={"code": e.code, "message": e.user_message, "names": e.names},
        ) from e
    # The digest a skill pin names (SKP1): the run's command is the content it was admitted with, which
    # `PinnedSkills` resolves from history whatever the command became since (D4).
    try:
        digest = await GraphSkillSource(ctx["graph_provider"]).trusted_digest(
            current_org_id(), SkillRef(name, m.version), SkillTrust(request.app.container.config_service())
        )
    except SkillUntrusted as e:
        if e.undecided:
            raise HTTPException(status_code=503, detail="This command can't be checked right now. Try again shortly.") from e
        raise HTTPException(
            status_code=422,
            detail={
                "code": "command_not_approved",
                "message": "This command can't be used: the safety check held it back. Its owner can see why on the Skills page.",
                "names": [],
            },
        ) from e
    except SkillBundleUnavailable:
        digest = None
    if digest is None:
        raise HTTPException(status_code=503, detail="This command cannot be pinned right now.")
    sharing = await ctx["store"].sharing(name)
    authors, teams = await _sharing_names(ctx["graph_provider"], current_org_id(), [sharing] if sharing else [])
    shown = _sharing_to_dict(sharing, authors, teams, current_org_id())
    return JSONResponse(
        status_code=200,
        content={
            "name": name,
            "version": m.version,
            "contentDigest": digest,
            "owner": _command_owner(m, sharing),
            "args": rendered.values,
            "expanded": rendered.text,
            # Ids, never names: the sent message keeps them and names are read when shown (S4, erasure).
            "authorId": shown["authorId"],
            "authorFormer": shown["authorFormer"],
            "teamId": shown["teamId"],
        },
    )


@router.get("/commands/provenance", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def command_provenance(
    request: Request,
    author_id: Annotated[str | None, Query(alias="authorId", max_length=128)] = None,
    team_id: Annotated[str | None, Query(alias="teamId", max_length=128)] = None,
) -> JSONResponse:
    """The names a sent team or org command shows in "What was sent", read now (SLASH1 S4): a message keeps only
    ids. A user who is gone, deleted or of another org reads as a former member; a team of another org has no
    name. Only the caller's org is ever read."""
    services = await _get_services(request)
    org_id = _caller_org(request)
    graph = services["graph_provider"]
    author = _person_name(await graph.get_user_by_user_id(author_id, org_id=org_id), org_id) if author_id else None
    team = _team_name(await graph.get_document(team_id, CollectionNames.TEAMS.value), org_id) if team_id else None
    return JSONResponse(status_code=200, content={"author": author, "authorFormer": author is None, "team": team})


@router.post("/{name}/publish", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def publish_command(
    request: Request,
    name: str,
    payload: PublishRequest,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JSONResponse:
    """Share a skill (any skill, not only a /command) with people, teams and the whole org, each as an editor or a
    viewer, replacing its shares; an empty list takes it back to its owner alone. Only its owner shares it. A
    person must be a member of the caller's org and a team one of its teams: their ids come from the body, so they
    are checked here. ``If-Match``: the skill's ``updatedAt`` the list was read at; a skill saved since is a 409,
    so a list read before another change never replaces it."""
    if payload.shares is None and payload.scope is None:
        raise HTTPException(status_code=400, detail="Say who to share the skill with: shares.")
    expected_updated_at = _parse_if_match(if_match)
    manager, ctx = await _build_manager(request)
    # A skill the caller cannot see is a 404; a builtin is no one's to share; any other is its owner's alone.
    if (await _load_skill_metadata(manager, name)).source == SkillSource.BUILTIN:
        raise HTTPException(status_code=403, detail="A built-in skill cannot be shared.")
    _require_owner_of(ctx, await ctx["store"].sharing(name), "share")
    graph: IGraphDBProvider = ctx["graph_provider"]
    org_id = current_org_id()
    shares: list[SkillShare] = []
    for entry in payload.entries():
        if entry.target == ShareTarget.ORG:
            shares.append(SkillShare(ShareTarget.ORG, None, entry.role))
            continue
        if not entry.id:
            raise HTTPException(status_code=400, detail=f"A {entry.target} share needs an id.")
        if entry.target == ShareTarget.TEAM:
            if _team_name(await get_document_or_503(graph, entry.id, CollectionNames.TEAMS.value), org_id) is None:
                raise HTTPException(status_code=404, detail="Team not found.")
            shares.append(SkillShare(ShareTarget.TEAM, entry.id, entry.role))
            continue
        user = await _author_user(graph, entry.id, org_id, strict=True)
        if _person_name(user, org_id) is None or not user.get("_key"):  # type: ignore[union-attr]
            raise HTTPException(status_code=404, detail="User not found.")
        if user["_key"] != ctx["userKey"]:  # type: ignore[index]
            shares.append(SkillShare(ShareTarget.USER, user["_key"], entry.role))  # type: ignore[index]
    try:
        sharing = await ctx["store"].share(name, shares, expected_updated_at=expected_updated_at)
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    authors, teams = await _sharing_names(graph, org_id, [sharing])
    return JSONResponse(status_code=200, content={
        "name": name,
        **_sharing_to_dict(sharing, authors, teams, org_id, SkillRole.OWNER),
        "shares": await _share_entries(graph, org_id, sharing),
    })


@router.post("/_transfer", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def transfer_skills(request: Request, payload: TransferRequest) -> JSONResponse:
    """An organization admin moves every skill one user owns (a removed or deactivated user's, or anyone's) to
    another member, who then owns them with their shares as they were. The role is read live from Node, never from
    the request; anyone else gets 403. Both are users of the caller's org; the new owner must be a live member."""
    if not await _is_admin(request):
        raise HTTPException(status_code=403, detail="Only an organization admin can transfer skills.")
    services = await _get_services(request)
    org_id = _caller_org(request)
    graph: IGraphDBProvider = services["graph_provider"]
    source = await _author_user(graph, payload.from_user_id, org_id, strict=True)
    if not isinstance(source, dict) or org_of(source) != org_id or not source.get("_key"):
        raise HTTPException(status_code=404, detail="The user whose skills to transfer was not found.")
    heir = await _author_user(graph, payload.to_user_id, org_id, strict=True)
    if _person_name(heir, org_id) is None or not heir.get("_key"):  # type: ignore[union-attr]
        raise HTTPException(status_code=404, detail="The new owner was not found.")
    if heir["_key"] == source["_key"]:  # type: ignore[index]
        raise HTTPException(status_code=400, detail="The new owner is the same user.")
    actor = await _get_user_key(_get_user_context(request)["userId"], graph, services["logger"])
    if heir["_key"] == actor:  # type: ignore[index]
        # An admin has no access of their own to members' skills; a transfer must not give them one.
        raise HTTPException(
            status_code=400, detail="You cannot transfer skills to yourself. Choose another member as the new owner.",
        )
    moved = await move_skills(
        graph, org_id, [source["_key"], source.get("userId")], heir["_key"], actor=actor,  # type: ignore[index]
    )
    services["logger"].info(
        "skills: transferred %d skill(s) from %s to %s", moved, source["_key"], heir["_key"],  # type: ignore[index]
    )
    return JSONResponse(status_code=200, content={"transferred": moved})


@router.get("/{name}/export", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def export_skill(request: Request, name: str) -> PlainTextResponse:
    manager, _ctx = await _build_manager(request)
    try:
        skill = await manager.get_skill(name)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    return PlainTextResponse(
        content=render_shared_skill_md(skill), media_type="text/markdown",
        # A download like any skill file (`get_resource`): never sniffed into a page, never kept in a shared cache.
        headers={
            "Content-Disposition": f'attachment; filename="{name}.SKILL.md"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


async def _create_new_skill(
    request: Request,
    payload: SkillWriteRequest,
    read_resources: Callable[[], Awaitable[dict[str, str | bytes]]] | None = None,
) -> JSONResponse:
    """`POST /` and `POST /with-files`: the name checked, the caller's guards passed and SKILL.md built before
    ``read_resources`` reads any file, then one `manager.create` with everything, so a refusal stores nothing."""
    if not payload.name or not payload.name.strip():
        raise HTTPException(status_code=400, detail="'name' is required to create a skill.")
    name = payload.name.strip()
    _reject_if_builtin_name(name)
    manager, ctx = await _build_manager(request)
    content = _build_content(payload, name=name)
    files: dict[str, Any] = {}
    # Passed only when there are files: a plain create calls the manager as it always has.
    if read_resources is not None:
        # A taken name is refused before any file is read; the store checks again as it creates.
        try:
            await ctx["store"].ensure_name_available(name)
        except RegistryError as e:
            raise _handle_registry_error(e) from e
        files["resources"] = await read_resources()
    try:
        metadata = await manager.create(
            name, content, payload.category, payload.subcategory, change_note=payload.change_note, **files,
        )
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    return JSONResponse(status_code=201, content=_metadata_to_dict(metadata))


@router.post("/", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def create_skill(request: Request, payload: SkillWriteRequest) -> JSONResponse:
    return await _create_new_skill(request, payload)


def _file_refusal(status_code: int, message: str, path: str) -> HTTPException:
    """A refusal that names the file it is about, so the form can mark it."""
    return HTTPException(status_code=status_code, detail={"message": message, "path": path})


def _staged_paths(raw: str, count: int) -> list[str]:
    """``paths`` of `POST /with-files`: a JSON array of strings, one per file part, each a valid and distinct
    resource path. Checked before any file is read."""
    try:
        paths = json.loads(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="'paths' must be a JSON array of file paths.") from e
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise HTTPException(status_code=400, detail="'paths' must be a JSON array of file paths.")
    if len(paths) != count:
        raise HTTPException(status_code=400, detail="'paths' must name one path for each file sent.")
    if len(paths) > MAX_RESOURCE_FILES:
        raise HTTPException(status_code=400, detail=f"A skill bundles at most {MAX_RESOURCE_FILES} files.")
    validator, seen = SkillValidator(), set()
    for path in paths:
        try:
            validator.validate_resource_path(path)
        except SkillFormatError as e:
            raise _file_refusal(400, str(e), path) from e
        if path in seen:
            raise _file_refusal(400, f"The file {path!r} is sent twice.", path)
        seen.add(path)
    return paths


def _upload_size(file: UploadFile, data: bytes) -> int:
    """The size the upload declares, else what was read of it (only one byte past the cap is ever read)."""
    return file.size if isinstance(file.size, int) else len(data)


async def _read_staged_files(paths: list[str], files: list[UploadFile]) -> dict[str, str | bytes]:
    """Each part read bounded (one byte past the cap is enough to refuse) and admitted as `PUT /{name}/resource/file`
    admits one file. The first refusal ends the read; nothing has been stored."""
    resources: dict[str, str | bytes] = {}
    for path, file in zip(paths, files, strict=True):
        data = await file.read(MAX_RESOURCE_FILE_BYTES + 1)
        if len(data) > MAX_RESOURCE_FILE_BYTES:
            raise _file_refusal(413, too_large(path, _upload_size(file, data), MAX_RESOURCE_FILE_BYTES), path)
        resources[path] = (await _admitted(path, data)).content
    return resources


@router.post("/with-files", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def create_skill_with_files(
    request: Request,
    payload: Annotated[str, Form()],
    paths: Annotated[str, Form()] = "[]",
    files: Annotated[list[UploadFile] | None, File()] = None,
) -> JSONResponse:
    """Creates a skill and its files in one save (the "New skill" form). ``payload`` is the `SkillWriteRequest`
    JSON of `POST /`, ``paths`` a JSON array naming the path of each ``files`` part, in order. A file that is too
    large (413), may not be added (415) or has a bad path (400) is named in ``detail.path``; no skill is created."""
    try:
        body = SkillWriteRequest.model_validate_json(payload)
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", ()))
        raise HTTPException(
            status_code=400, detail=f"Invalid skill payload: {where + ': ' if where else ''}{first.get('msg', e)}",
        ) from e
    parts = files or []
    staged = _staged_paths(paths, len(parts))
    return await _create_new_skill(request, body, lambda: _read_staged_files(staged, parts))


@router.put("/{name}", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def update_skill(
    request: Request,
    name: str,
    payload: SkillWriteRequest,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    existing_metadata = await _reject_if_builtin_skill(manager, name, ctx)
    content = _build_content(payload, name=name, existing=existing_metadata)
    try:
        metadata = await manager.update(
            name, content, expected_updated_at=_parse_if_match(if_match), change_note=payload.change_note,
        )
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    return JSONResponse(status_code=200, content=_metadata_to_dict(metadata))


@router.patch("/{name}/body", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def patch_skill_body(
    request: Request,
    name: str,
    payload: PatchBodyRequest,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    try:
        ok = await manager.patch(
            name, payload.old_string, payload.new_string,
            expected_updated_at=_parse_if_match(if_match), change_note=payload.change_note,
        )
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    if not ok:
        raise HTTPException(
            status_code=400,
            detail="Patch failed — the skill doesn't exist, or 'old_string' wasn't found exactly once in its body.",
        )
    return JSONResponse(status_code=200, content={"status": "success"})


@router.post("/{name}/rename", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def rename_skill(
    request: Request,
    name: str,
    payload: RenameRequest,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JSONResponse:
    """UI-B4: the name people see. The skill's id (``name``) stays, so agents that use it, its installation, its
    /command and its history keep reaching it; a name another skill of the org shows is refused (409)."""
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    store: GraphSkillStore = ctx["store"]
    try:
        labels = await store.rename(name, payload.display_name, expected_updated_at=_parse_if_match(if_match))
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    shown = _labels_to_dict(labels)
    return JSONResponse(status_code=200, content={"name": name, "displayName": shown["displayName"], "changeNote": shown["changeNote"]})


@router.post("/{name}/deprecate", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def deprecate_skill(request: Request, name: str, payload: DeprecateRequest) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    # Deprecating retires the skill for everyone who uses it: its owner's alone, as disabling is.
    _require_owner_of(ctx, await ctx["store"].sharing(name), "deprecate")
    try:
        ok = await manager.deprecate(name, payload.reason, payload.replaced_by)
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Skill not found.")
    return JSONResponse(status_code=200, content={"status": "success"})


@router.post("/{name}/disable", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def disable_skill(request: Request, name: str) -> JSONResponse:
    """Reversible mute — see `SkillManager.disable`. Custom skills: the
    owner only. Builtin skills: org admin only. An
    illegal transition (already disabled, or deprecated) surfaces as 409
    via `_handle_registry_error`."""
    manager, _metadata = await _moderation_manager(request, name)
    try:
        metadata = await manager.disable(name)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    return JSONResponse(status_code=200, content=_metadata_to_dict(metadata))


@router.post("/{name}/enable", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def enable_skill(request: Request, name: str) -> JSONResponse:
    """Reverses `disable`. Never undeprecates — see `SkillManager.enable`.
    Same authorization as `disable_skill`."""
    manager, _metadata = await _moderation_manager(request, name)
    try:
        metadata = await manager.enable(name)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    return JSONResponse(status_code=200, content=_metadata_to_dict(metadata))


# ============================================================================
# Safe delete
# ============================================================================

@router.get("/{name}/usage", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def get_skill_usage(request: Request, name: str) -> JSONResponse:
    """What a safe delete would affect. A skill the caller cannot see is a 404, the same
    answer and the same one read as `GET /{name}`. Agents the caller has no access to,
    and skills it cannot see, are counted, never named (see
    `GraphSkillStore.get_referential_usage`). The delete guard lives on
    `SkillManager.delete` so every caller (REST, tools) gets it."""
    manager, _ctx = await _build_manager(request)
    await _load_skill_metadata(manager, name)
    usage = await manager.get_referential_usage(name)
    return JSONResponse(status_code=200, content={
        "usedByAgents": usage.used_by_agents,
        "requiredBySkills": usage.required_by_skills,
        "otherAgentCount": usage.other_agent_count,
        "otherSkillCount": usage.other_skill_count,
    })


@router.delete("/{name}", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def delete_skill(request: Request, name: str, detach: Annotated[bool, Query()] = False) -> JSONResponse:
    """Refuses to delete a skill that's in use (409, with structured
    `usedByAgents`/`requiredBySkills`) unless `detach=true` — and even
    then, a skill another skill `requires` can NEVER be force-deleted
    (only deprecated: `requires` is a content dependency, detaching it
    would leave the dependent skill's instructions pointing at nothing).
    The guard lives on `SkillManager.delete` so the `skill_manage` tool
    cannot bypass it."""
    manager, metadata = await _moderation_manager(request, name)
    if metadata.source == SkillSource.BUILTIN:
        raise HTTPException(status_code=403, detail="A built-in skill cannot be deleted.")
    try:
        ok = await manager.delete(name, detach=detach)
    except SkillInUseError as e:
        raise _handle_in_use_error(e) from e
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Skill not found.")
    return JSONResponse(status_code=200, content={"status": "success"})


# ============================================================================
# Version history
# ============================================================================

@router.get("/{name}/versions", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def list_versions(request: Request, name: str) -> JSONResponse:
    """The current version first, then the archived ones newest first, each author named as people see them.
    The current version is listed because its save's note lives on the skill, not in the archive, and authors are
    named here because the stored ``updatedBy`` is a graph key no screen can show (UIADOPT2-FU-1). Who only uses a
    shared skill gets its current version alone: earlier ones may hold text its owner has since removed."""
    manager, ctx = await _build_manager(request)
    store: GraphSkillStore = ctx["store"]
    await _load_skill_metadata(manager, name)  # 404 for a skill the caller cannot see or one deleted
    try:
        versions = await manager.list_versions(name) if _edits(ctx, await store.sharing(name)) else []
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    entries: list[dict[str, Any]] = [
        {"version": v.version, "updatedBy": v.updated_by, "createdAt": v.created_at, "summary": v.summary, "current": False}
        for v in versions
    ]
    current = await _current_version_entry(manager, store, name)
    if current is not None:
        entries = [current, *(e for e in entries if e["version"] != current["version"])]
    org_id = current_org_id()
    graph = ctx["graph_provider"]
    names: dict[str, str | None] = {}
    for author in {e["updatedBy"] for e in entries if e["updatedBy"]}:
        names[author] = _person_name(await _author_user(graph, author, org_id), org_id)
    for e in entries:
        by = e["updatedBy"]
        e["updatedByName"] = names.get(by) if by else None
        e["updatedByFormer"] = bool(by) and names.get(by) is None
    return JSONResponse(status_code=200, content={"versions": entries})


async def _current_version_entry(manager: Any, store: GraphSkillStore, name: str) -> dict[str, Any] | None:  # noqa: ANN401
    """The live version as a history entry, or None when the caller cannot see the skill."""
    try:
        skill = await manager.get_skill(name)
    except RegistryError:
        return None
    if skill is None:
        return None
    provenance = await store.get_provenance(name) or {}
    labels = await store.label(name)
    return {
        "version": skill.metadata.version,
        "updatedBy": provenance.get("updated_by") or provenance.get("created_by"),
        "createdAt": skill.metadata.updated_at or "",
        "summary": (labels.change_note if labels is not None else None) or "",
        "current": True,
    }


@router.get("/{name}/versions/{version}", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def get_version(request: Request, name: str, version: str) -> JSONResponse:
    """A version of the skill. Who only uses a shared skill reads its current version alone; any other is
    answered as one that does not exist."""
    manager, ctx = await _build_manager(request)
    await _load_skill_metadata(manager, name)  # 404 for a skill the caller cannot see or one deleted
    try:
        if _edits(ctx, await ctx["store"].sharing(name)):
            skill = await manager.get_version(name, version)
        else:
            current = await manager.get_skill(name)
            skill = current if current is not None and current.metadata.version == version else None
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    if skill is None:
        raise HTTPException(status_code=404, detail="Skill version not found.")
    return JSONResponse(status_code=200, content=_skill_to_dict(skill))


@router.post("/{name}/rollback", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def rollback_skill(request: Request, name: str, payload: RollbackRequest) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    try:
        metadata = await manager.rollback(name, payload.version)
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    return JSONResponse(status_code=200, content=_metadata_to_dict(metadata))


# ============================================================================
# Bundled resources
# ============================================================================

@router.get("/{name}/resource", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ))])
async def get_resource(request: Request, name: str, path: str = Query(..., min_length=1)) -> Response:
    manager, _ctx = await _build_manager(request)
    try:
        content = await manager.load_resource(name, path)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    # A download, never rendered, text or not: the browser must not guess the type of what a skill author
    # uploaded, open an `.html` or `.svg` file inline, or keep a copy of a private file in a shared cache.
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": _attachment(path.rsplit("/", 1)[-1]),
        "Cache-Control": "private, no-store",
    }
    if isinstance(content, bytes):
        return Response(content=content, media_type="application/octet-stream", headers=headers)
    return PlainTextResponse(content=content, headers=headers)


def _attachment(filename: str) -> str:
    """`Content-Disposition` of a download named ``filename`` (RFC 6266). A header is Latin-1, so a name that is not
    plain ASCII goes as `filename*=UTF-8''...` with an ASCII `filename` for older clients; quotes, backslashes and
    control characters never reach the header."""
    fallback = "".join(c if " " <= c <= "~" and c not in '"\\' else "_" for c in filename) or "download"
    if fallback == filename:
        return f'attachment; filename="{filename}"'
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


async def _write_resource(manager: SkillManager, name: str, path: str, content: str | bytes) -> None:
    """One file written the way every resource write route answers: 400 bad file, 403 not yours, 404 no skill,
    409 conflict."""
    try:
        ok = await manager.write_resource(name, path, content)
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Skill not found.")


@router.put("/{name}/resource", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def write_resource(request: Request, name: str, payload: ResourceWriteRequest) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    # Text, but a file of a binary kind (a `.pdf` written as text) still goes past the binary policy.
    checked = await _admitted(payload.path, payload.content.encode("utf-8"))
    await _write_resource(manager, name, payload.path, checked.content)
    return JSONResponse(status_code=200, content={"status": "success"})


async def _admitted(path: str, data: bytes) -> CheckedFile:
    """`check_file`, or a 415 that names the file and says why (``detail.path``). The check may read the whole file
    (an Office file's parts): off the event loop."""
    checked = await asyncio.to_thread(check_file, path, data)
    if checked.content is None:
        raise _file_refusal(415, checked.refusal, path)
    return checked


@router.put("/{name}/resource/file", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def upload_resource(
    request: Request, name: str, path: str = Query(..., min_length=1), file: UploadFile = File(...),
) -> JSONResponse:
    """Adds or replaces a file from an upload. A UTF-8 file is stored as text; any other file only when the
    edition admits it (`binary_resources.py`)."""
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    # One byte past the cap is enough to refuse: an upload is never read whole before it is bounded.
    data = await file.read(MAX_RESOURCE_FILE_BYTES + 1)
    if len(data) > MAX_RESOURCE_FILE_BYTES:
        raise _file_refusal(413, too_large(path, _upload_size(file, data), MAX_RESOURCE_FILE_BYTES), path)
    checked = await _admitted(path, data)
    await _write_resource(manager, name, path, checked.content)
    # The warning the file is stored with (a macro, an external link, ...), or null.
    return JSONResponse(status_code=200, content={"status": "success", "warning": checked.warning or None})


@router.delete("/{name}/resource", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def remove_resource(request: Request, name: str, path: str = Query(..., min_length=1)) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    await _reject_if_builtin_skill(manager, name, ctx)
    try:
        ok = await manager.remove_resource(name, path)
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Resource not found for this skill.")
    return JSONResponse(status_code=200, content={"status": "success"})


# ============================================================================
# Learning-loop candidates (governance review queue)
# ============================================================================

async def _decides_any_candidate(request: Request) -> bool:
    """An org admin by the edition's own answer, the check the admin-only candidate routes made before UI-B4."""
    from app.edition_config import check_user_is_admin

    user = getattr(request.state, "user", None) or {}
    return bool(await check_user_is_admin(
        user.get("userId", ""), user.get("orgId"), request, request.app.container.config_service(),
    ))


def _proposes_to(candidate: SkillCandidate, ctx: dict[str, Any]) -> bool:
    """The candidate was learned from a run of the caller's: once approved it is their skill (UI-B4)."""
    return candidate.proposed_by is not None and candidate.proposed_by in {ctx["userKey"], ctx["userId"]}


def _knowledge_limited(request: Request) -> bool:
    return connection_limit(getattr(request.state, "user", None)) is not None


# Node also reads this for the inbox (conversation:read) and before approving or rejecting a candidate (skill:write).
@router.get("/candidates/pending", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_READ, OAuthScopes.SKILL_WRITE, OAuthScopes.CONVERSATION_READ))])
async def get_pending_candidates(request: Request) -> JSONResponse:
    """The proposals the caller may decide: those learned from their own runs, or, for an org admin, every one.
    Each names the agent that learned it (``source_agent_key``, null for the assistant) and its run.
    A token limited to certain knowledge gets none, and can't decide one: a proposal is drawn from a run."""
    if _knowledge_limited(request):
        return JSONResponse(status_code=200, content={"candidates": []})
    manager, ctx = await _build_manager(request)
    candidates = await manager.get_pending_candidates()
    admin = any(not _proposes_to(c, ctx) for c in candidates) and await _decides_any_candidate(request)
    return JSONResponse(status_code=200, content={"candidates": [
        {**c.model_dump(mode="json"), "mine": _proposes_to(c, ctx)}
        for c in candidates
        if admin or _proposes_to(c, ctx)
    ]})


async def _require_decider(request: Request, manager: SkillManager, ctx: dict[str, Any], candidate_id: str) -> None:
    """A proposal is decided by its owner-to-be (the person whose run learned it) or an org admin (UI-B4). Another
    member gets 403, as before; an admin check Node cannot answer is the sign-in 503. An id that matches no
    pending candidate of the org is a 404 whoever asks (#6372): the lookup is the org's, so it names nothing outside it."""
    candidate = None if _knowledge_limited(request) else await manager.find_candidate(candidate_id)
    if candidate is None:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    if _proposes_to(candidate, ctx):
        return
    if not await _decides_any_candidate(request):
        raise HTTPException(status_code=403, detail="Only the person it was learned for or an admin can decide this.")


async def _learners_manager(ctx: dict[str, Any], learner_key: str) -> SkillManager:
    """A skills manager acting as ``learner_key``: what it creates is theirs (``createdBy`` and the OWNER edge),
    with their own visibility, so an admin deciding a proposal never becomes its owner."""
    graph = ctx["graph_provider"]
    org_id = current_org_id()
    teams = await _team_roles(graph, learner_key, org_id, ctx["logger"])
    return await build_management_skill_manager(
        graph, org_id, learner_key, ctx["retrieval_service"],
        visibility=SkillVisibility.of([learner_key], teams=teams),
    )


_CANDIDATE_DECISION = [Depends(require_scopes(OAuthScopes.SKILL_WRITE))]


@router.post("/candidates/{candidate_id}/approve", dependencies=_CANDIDATE_DECISION)
async def approve_candidate(
    request: Request, candidate_id: str, payload: ApproveCandidateRequest | None = None,
) -> JSONResponse:
    """Approve a proposal, as it is or with the reviewer's edits (UI-B4): one create, so one version. The skill is
    the learner's (the person whose run learned it) whoever approves it; the approver is recorded apart
    (``approvedBy``, UI-ADOPT2). A proposal with no recorded learner is the approver's."""
    manager, ctx = await _build_manager(request)
    await _require_decider(request, manager, ctx, candidate_id)
    edits = payload.edits() if payload is not None else None
    if edits is not None and edits.name is not None:
        _reject_if_builtin_name(edits.name)
    candidate = await manager.find_candidate(candidate_id)
    if candidate is not None and candidate.proposed_by is not None and not _proposes_to(candidate, ctx):
        manager = await _learners_manager(ctx, candidate.proposed_by)
    try:
        metadata = await manager.approve_candidate(
            candidate_id, edits, change_note=payload.change_note if payload is not None else None,
            approved_by=ctx["userId"],
        )
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    return JSONResponse(status_code=200, content=_metadata_to_dict(metadata))


@router.post("/candidates/{candidate_id}/reject", dependencies=_CANDIDATE_DECISION)
async def reject_candidate(request: Request, candidate_id: str) -> JSONResponse:
    manager, ctx = await _build_manager(request)
    await _require_decider(request, manager, ctx, candidate_id)
    try:
        await manager.reject_candidate(candidate_id)
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    return JSONResponse(status_code=200, content={"status": "success"})


# ============================================================================
# Package import (npm / URL / upload) — stateless preview, then save
# ============================================================================

class ImportSaveParams(BaseModel):
    """Query parameters of the save routes. A save repeats its preview request: the source is fetched and parsed
    again, and ``digest`` (from the preview) must still match, so the user saves what they saw."""

    digest: str = Field(..., min_length=1)
    name: str | None = None
    category: str | None = None
    subcategory: str | None = None
    # Import without the files the preview listed as refused. Without it, a source with any refused file is not
    # imported at all (422): never half of a package the user did not agree to.
    accept_refusals: bool = Field(False, alias="acceptRefusals")


def _preview_response(preview: ImportPreview) -> JSONResponse:
    return JSONResponse(status_code=200, content=_preview_to_dict(_annotate_reserved_import_name(preview)))


def _save_params(request: Request) -> ImportSaveParams:
    """The save's query, checked before its source is fetched: a save without a digest costs no download."""
    try:
        return ImportSaveParams.model_validate(dict(request.query_params))
    except ValidationError as e:
        raise HTTPException(status_code=400, detail="Invalid import parameters.") from e


async def _save_preview(request: Request, preview: ImportPreview, params: ImportSaveParams | None = None) -> JSONResponse:
    params = params if params is not None else _save_params(request)
    if params.digest != preview.digest:
        raise HTTPException(
            status_code=409, detail="The skill changed since it was previewed. Preview it again before saving.",
        )
    if preview.refused and not params.accept_refusals:
        raise HTTPException(status_code=422, detail={
            "message": f"{len(preview.refused)} file(s) can't be imported, so nothing was imported: "
            + "; ".join(preview.refused.values()),
            "refused": [{"path": p, "reason": r} for p, r in preview.refused.items()],
        })
    return await _persist_import(
        request, preview.content, preview.resources, params.name, params.category, params.subcategory, None,
    )


async def _persist_import(
    request: Request,
    content: str,
    resources: Mapping[str, str | bytes],
    name_override: str | None,
    category: str | None,
    subcategory: str | None,
    attestation: dict[str, Any] | None,
) -> JSONResponse:
    """The skill is recorded as imported whatever the package claims, so the skill admission policy decides
    whether agents use its exact content (ADR-SEC-01, SEC-SC-04)."""
    manager, ctx = await _build_manager(request)
    name, content = _apply_import_name(content, name_override)
    _reject_if_builtin_name(name)
    try:
        content = with_imported_source(content)
    except (ValueError, yaml.YAMLError) as e:
        _SUPPLY_LOG.info("supply_chain.skill_import_unreadable", skill=name, error=type(e).__name__)
        raise HTTPException(status_code=400, detail=_IMPORT_FRONTMATTER_UNREADABLE) from e

    try:
        # One write: the skill exists with all its files or not at all, so a failed import can be retried.
        metadata = await manager.create(name, content, category, subcategory, dict(resources))
    except SkillConflictError as e:
        raise _handle_conflict_error(e) from e
    except RegistryError as e:
        raise _handle_registry_error(e) from e
    except SkillFormatError as e:
        raise _handle_format_error(e) from e
    try:
        review = await _import_review(request, ctx, name, attestation, resources)
    except HTTPException:
        raise
    except Exception as e:
        # The skill is stored: answering an error now would make a retry fail with "already exists". Its standing
        # is decided again whenever an agent loads it, so the answer only lacks the review.
        _SUPPLY_LOG.warning("supply_chain.skill_import_review_failed", skill=name, error=type(e).__name__)
        review = None
    return JSONResponse(status_code=201, content={**_metadata_to_dict(metadata), "review": review})


async def _npm_preview(payload: NpmImportRequest) -> ImportPreview:
    try:
        spec = parse_npm_command(payload.command_or_name)
    except NpmCommandParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        importer = SkillPackageImporter()
        if isinstance(spec, UrlSpec):
            return await importer.preview_url(spec.url, skill_filter=spec.skill_filter)
        if isinstance(spec, CatalogSpec):
            return await importer.preview_catalog_slug(spec.slug, skill_filter=spec.skill_filter)
        return await importer.preview_npm(spec)
    except PackageImportError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


async def _url_preview(payload: UrlImportRequest) -> ImportPreview:
    try:
        return await SkillPackageImporter().preview_url(payload.url)
    except PackageImportError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


async def _upload_preview(file: UploadFile) -> ImportPreview:
    # One byte past the cap is enough to refuse: an upload is never read whole before it is bounded.
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    try:
        return await asyncio.to_thread(SkillPackageImporter().preview_upload, file.filename or "upload.zip", data)
    except PackageImportError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/import/npm/preview", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def preview_npm_import(request: Request, payload: NpmImportRequest) -> JSONResponse:
    _manager, _ctx = await _build_manager(request)  # auth/scope check only — nothing persisted yet
    return _preview_response(await _npm_preview(payload))


@router.post("/import/url/preview", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def preview_url_import(request: Request, payload: UrlImportRequest) -> JSONResponse:
    _manager, _ctx = await _build_manager(request)
    return _preview_response(await _url_preview(payload))


@router.post("/import/upload/preview", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def preview_upload_import(request: Request, file: UploadFile = File(...)) -> JSONResponse:
    _manager, _ctx = await _build_manager(request)
    return _preview_response(await _upload_preview(file))


@router.post("/import/npm/save", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def save_npm_import(request: Request, payload: NpmImportRequest) -> JSONResponse:
    _manager, _ctx = await _build_manager(request)
    params = _save_params(request)
    return await _save_preview(request, await _npm_preview(payload), params)


@router.post("/import/url/save", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def save_url_import(request: Request, payload: UrlImportRequest) -> JSONResponse:
    _manager, _ctx = await _build_manager(request)
    params = _save_params(request)
    return await _save_preview(request, await _url_preview(payload), params)


@router.post("/import/upload/save", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def save_upload_import(request: Request, file: UploadFile = File(...)) -> JSONResponse:
    _manager, _ctx = await _build_manager(request)
    params = _save_params(request)
    return await _save_preview(request, await _upload_preview(file), params)


@router.post("/import/finalize", dependencies=[Depends(require_scopes(OAuthScopes.SKILL_WRITE))])
async def finalize_import(request: Request, payload: FinalizeImportRequest) -> JSONResponse:
    """Persists a preview from ANY of the three sources — source-agnostic
    by design (DRY): the preview step already normalized npm/URL/upload
    into the same `content`/`resources` shape. Text files only; the `save`
    routes store binary files too."""
    resources = {path: (await _admitted(path, text.encode("utf-8"))).content for path, text in payload.resources.items()}
    return await _persist_import(
        request, payload.content, resources, payload.name, payload.category, payload.subcategory,
        payload.attestation,
    )


# ============================================================================
# Trust of imported skills (ADR-SEC-01: C3.57, C6.34, AD-05)
# ============================================================================


async def _current_bundle(graph: IGraphDBProvider, org_id: str, name: str) -> tuple[str | None, dict[str, bytes]]:
    """The skill's current content and the digest of exactly those bytes, from one read: an edit made meanwhile
    can't pair the digest with other files."""
    read = await GraphSkillSource(graph).content_with_digest(org_id, SkillRef(name=name, version=None))
    if read is None:
        return None, {}
    digest, files = read
    return digest, dict(files)


async def _imported_bundle(
    graph: IGraphDBProvider, org_id: str, name: str, resources: Mapping[str, str | bytes],
) -> tuple[str | None, dict[str, bytes]]:
    """`_current_bundle` of a skill just created from ``resources``, without downloading the files it stored:
    the files in hand are used when they are what the stored metadata names, else the stored ones are read."""
    # One read of the document: its file list and its SKILL.md (in the graph, not storage) are of the same write.
    doc = await GraphSkillStore(graph, org_id, SKILL_READER_IDENTITY).content_document(name)
    if doc is None:
        return await _current_bundle(graph, org_id, name)
    files = {path: resource_bytes(r) for path, r in resources.items()}
    # The store renders SKILL.md again on create, so the stored text is read back.
    files["SKILL.md"] = str(doc.get("content") or "").encode("utf-8")
    in_hand = {path: (hashlib.sha256(data).hexdigest(), len(data)) for path, data in files.items()}
    if in_hand != GraphSkillStore.document_manifest(doc):
        return await _current_bundle(graph, org_id, name)
    # The digest of the files in hand: the stored document names exactly these bytes.
    return manifest_digest(in_hand), files


async def _import_review(
    request: Request,
    ctx: dict[str, Any],
    name: str,
    attestation: dict[str, Any] | None,
    resources: Mapping[str, str | bytes],
) -> dict[str, Any] | None:
    """A new import's standing, once the admission policy has seen what the importer sent with it."""
    config_service = request.app.container.config_service()
    digest, files = await _imported_bundle(ctx["graph_provider"], current_org_id(), name, resources)
    if digest is None:
        return None
    trust = SkillTrust(config_service)
    await trust.imported(current_org_id(), name, digest, attestation=attestation, by=ctx["userKey"])
    return await trust.standing(current_org_id(), name, digest, files)
