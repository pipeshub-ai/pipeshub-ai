"""ArtifactManager toolset — direct save/update/list/download-link access to
the versioned artifact registry (``app/services/artifact_registry/``), for
content the MODEL composes directly (a report, a data table, JSON/CSV/
markdown text it wrote itself) rather than a file another tool already
produced on disk. Files `run_code` writes and images `generate_image`
creates are captured automatically by their own pipelines
(`app/agents/agent_loop/sandbox_bridge.py`, `image_generator.py`) — this
toolset exists for everything else that still deserves to be a durable,
versioned, downloadable artifact instead of dead prose in the chat
transcript.

Internal, always-on toolset (like Calculator/ImageGenerator, no
authentication required) — every operation still goes through
`ArtifactRegistryService`'s permission checks regardless of how the tool
itself is exposed, so there is no privilege gap versus the sandbox path.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

from app.agent_loop_lib.tools.base import ParameterType, Tag, ToolOutput, ToolParameter
from app.agent_loop_lib.tools.decorators import tool
from app.agent_loop_lib.tools.tags import TAG_OUTPUT_DERIVED, TAG_SINK_NONE
from app.agents.agent_loop.protocol.formatter import AGUI_FORMATTER, LEGACY_FORMATTER, ArtifactSSEPayload
from app.connectors.core.registry.auth_builder import AuthBuilder
from app.connectors.core.registry.tool_builder import (
    ToolProvider,
    ToolsetBuilder,
    ToolsetCategory,
)
from app.config.constants.arangodb import FOLDER_MIME_TYPES, CollectionNames
from app.config.constants.service import config_node_constants
from app.models.entities import RecordType, answered_link, keeps_source_link, learn_app_types, link_source_of, resolve_weburl
from app.modules.agents.context.told_files import own_files_only, told_files_in
from app.modules.agents.qna.chat_state import ChatState
from app.sandbox.artifact_upload import infer_artifact_type
from app.services.artifact_registry import (
    Actor,
    ArtifactMetadata,
    ArtifactVisibility,
    VersionConflictError,
    artifact_owner,
)
from app.services.artifact_registry.access import AccessDeniedError, ArtifactNotFoundError
from app.services.graph_db.common.app_visibility import is_app_served
from app.utils.conversation_tasks import register_task
from app.utils.error_class import classify_error, log_failure
from app.web.own_files import remember_download_link

logger = logging.getLogger(__name__)


def _result(success: bool, payload: dict[str, Any]) -> tuple[bool, str]:
    return success, json.dumps(payload, default=str)


def _answered(payload: dict[str, Any]) -> ToolOutput:
    return ToolOutput(success=True, data=json.dumps(payload, default=str))


def _refused(error: str, code: str, reason: str, error_class: str, **extra: Any) -> ToolOutput:  # noqa: ANN401
    """A refusal the model reads in full, the stored card shows by its code, and ``tool_call.end`` logs by its class."""
    return ToolOutput(
        success=False, error=json.dumps({"success": False, "error": error, **extra}, default=str), error_code=code,
        end_fields={"reason": reason, "error_class": error_class},
    )


def _refused_with_source(error: str, code: str, reason: str, error_class: str, source_url: str | None) -> ToolOutput:
    """``_refused`` that still gives the record's source link: it needs neither the connector nor a PipesHub download."""
    if not source_url:
        return _refused(error, code, reason, error_class)
    return _refused(
        f"{error} source_url opens it in its source system, for people with access there.",
        code, reason, error_class, source_url=source_url,
    )


async def _checked_download(
    record: Any, graph_provider: Any, source_url: str | None,  # noqa: ANN401
) -> tuple[ToolOutput | None, str | None]:
    """The one decision on a connector record's links: the refusal of its download (None when the signed-in link
    would download it) and the source link every later answer gives, a refusal, a failed page link or the link itself.
    The app is read fresh before either is decided: this read overrides the app type the link rule cached, so an app
    that is missing, unreadable or no longer served (its records hidden) gives no source link, whatever the answer."""
    failure: Exception | None = None
    try:
        app = await graph_provider.get_document(record.connector_id, CollectionNames.APPS.value, raise_on_error=True)
    except Exception as exc:
        log_failure(logger, "artifact.download_url.failed", exc, record_id=getattr(record, "id", None), step="connector", include_error_text=False)
        app, failure = None, exc
    if not app or not app.get("type") or not is_app_served(app):
        source_url = None
    return _not_downloadable(record, app, failure, source_url), source_url


def _not_downloadable(
    record: Any, app: dict[str, Any] | None, failure: Exception | None, source_url: str | None,  # noqa: ANN401
) -> ToolOutput | None:
    """Why the signed-in link would not download a connector record's file, as the stream route would refuse it; None
    when it would. Only a file of a present, enabled connector streams. The record's own refusals come first."""
    if getattr(record, "is_placeholder", False):
        return _refused_with_source(
            "This item is a placeholder and has no content to download.", "not_found", "placeholder", "not_found", source_url,
        )
    # A folder is a FILE record too, and the stream route refuses it.
    folder = getattr(record, "is_file", True) is False or getattr(record, "mime_type", None) in FOLDER_MIME_TYPES
    if folder or getattr(record, "record_type", None) != RecordType.FILE:
        kind = "folder" if folder else getattr(getattr(record, "record_type", None), "value", None) or "record"
        return _refused_with_source(
            f"This record is a {kind}, not a file, so there is no file to download.",
            "invalid_call", "not_a_file", "bad_request", source_url,
        )
    # The record page offers a download only for a record it can preview; a web crawl's placeholder page is not one.
    if getattr(record, "preview_renderable", True) is False:
        return _refused_with_source(
            "This item has no file PipesHub can open or download.", "invalid_call", "not_a_file", "bad_request", source_url,
        )
    if failure is not None:
        return _refused_with_source(
            "Failed to check this record's connector.", "unavailable", "connector_check_failed", classify_error(failure), None,
        )
    if not app or not app.get("type"):
        return _refused_with_source(
            "This record's connector was removed, so its file can no longer be downloaded.",
            "not_found", "connector_missing", "not_found", None,
        )
    if not app.get("isActive", False):
        return _refused_with_source(
            "This record's connector is disabled, so its file cannot be downloaded until an admin enables it again.",
            "unavailable", "connector_disabled", "conflict", source_url,
        )
    return None


async def _source_link(record: Any, graph_provider: Any, blob_store: Any) -> str | None:  # noqa: ANN401
    """The record's link in its source system, made absolute as the model's record context makes it; None when the
    record hides it, when its source's links may spell folders above the file (its reader may not know them), or when a
    relative link cannot be made absolute."""
    connector_id, source = getattr(record, "connector_id", None), link_source_of(record)
    await learn_app_types(graph_provider, [connector_id])
    if not keeps_source_link(source, connector_id):
        return None  # not the record's page in its place: ``download_url`` is that page
    weburl = answered_link(
        getattr(record, "weburl", None), getattr(record, "hide_weburl", False), source, getattr(record, "id", None),
        connector_id=connector_id,
    )
    if not weburl or weburl.startswith("http"):
        return weburl
    try:
        endpoints = await blob_store.config_service.get_config(config_node_constants.ENDPOINTS.value, default={})
    except Exception as exc:
        # The signed-in link still answers; only the optional source link is left out.
        log_failure(logger, "artifact.download_url.source_link_failed", exc, record_id=getattr(record, "id", None), include_error_text=False)
        return None
    frontend = endpoints.get("frontend", {}).get("publicEndpoint") if isinstance(endpoints, dict) else None
    return resolve_weburl(weburl, frontend)


def _is_artifact(record: Any) -> bool:  # noqa: ANN401
    record_type = getattr(record, "record_type", None)
    return getattr(record_type, "value", record_type) == RecordType.ARTIFACT.value


# Ceiling on artifact text returned to the model in one call. Generous enough
# for a whole generator program (the case this exists for) while keeping a
# single read from crowding out the rest of the turn's context; `offset` pages
# past it when a file really is larger.
_MAX_ARTIFACT_CONTENT_CHARS = 40_000

# Refuse to FETCH an artifact bigger than this. `registry.get_content()` pulls
# the whole blob into memory before anything is decoded or sliced, so
# `_MAX_ARTIFACT_CONTENT_CHARS` bounds the response but not the read — without
# this, returning 40 000 characters of a 500 MB file would still load 500 MB.
# Checked against `ArtifactMetadata.size_bytes`, which is known before the
# fetch. Deliberately far above the response cap so `offset` can still page
# through a legitimately long program.
_MAX_ARTIFACT_FETCH_BYTES = 5_000_000

# Binary document formats a model can name but cannot write as text: their
# files must start with these bytes, or the saved file will not open.
_ZIP_MAGIC = b"PK\x03\x04"
_BINARY_DOCUMENT_FORMATS: dict[str, tuple[str, bytes, str, str]] = {
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", _ZIP_MAGIC, "Word", "docx"),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", _ZIP_MAGIC, "Excel", "exceljs"),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", _ZIP_MAGIC, "PowerPoint", "pptxgenjs"),
    ".pdf": ("application/pdf", b"%PDF-", "PDF", "pdfkit"),
}


def _not_a_real_document(name: str | None, mime_type: str | None, raw: bytes) -> str | None:
    """The error for content that is not every binary document its name and MIME type claim."""
    lowered = (name or "").lower()
    media_type = (mime_type or "").split(";", 1)[0].strip().lower()
    for extension, (document_mime, magic, label, library) in _BINARY_DOCUMENT_FORMATS.items():
        if not (lowered.endswith(extension) or media_type == document_mime):
            continue
        if raw.startswith(magic):
            continue
        return (
            f"This content is not a real {label} file, so it would not open in {label}. "
            f"To make a {extension} file, generate it with run_code (language='typescript', "
            f"packages=['{library}']); the file it writes is attached automatically. To save "
            "the text itself, use a .md or .txt name with mime_type 'text/markdown' or 'text/plain'."
        )
    return None


@ToolsetBuilder("Artifact Manager", provider=ToolProvider.PLATFORM)\
    .in_group("Internal Tools")\
    .with_description("Save, update, list, and share versioned artifacts generated in this conversation - always available, no authentication required")\
    .with_category(ToolsetCategory.UTILITY)\
    .with_auth([
        AuthBuilder.type("NONE").fields([])
    ])\
    .as_internal()\
    .as_essential()\
    .configure(lambda builder: builder.with_icon("/assets/icons/toolsets/artifact.svg"))\
    .build_decorator()
class ArtifactManager:
    """Direct artifact save/update/list/download-link tools, backed by
    `app.services.artifact_registry.ArtifactRegistryService`."""

    def __init__(self, state: ChatState) -> None:
        self.chat_state = state

    def _registry(self) -> Any:
        graph_provider = self.chat_state.get("graph_provider")
        blob_store = self.chat_state.get("blob_store")
        if graph_provider is None or blob_store is None:
            return None
        from app.services.artifact_registry import ArtifactRegistryService
        return ArtifactRegistryService(graph_provider, blob_store)

    def _actor(self) -> Actor:
        """Who this chat's artifacts are made and read as."""
        return artifact_owner(self.chat_state)

    def _record_actor(self) -> Actor:
        """Who knowledge records are read as: the run's user, whose access the agent has."""
        return Actor.from_state(self.chat_state)

    def _provenance(self, task_id: str) -> Any:  # noqa: ANN401 - ArtifactProvenance
        """What the content can carry: the records this request showed the model (SS0)."""
        from app.agents.agent_loop.artifact_provenance import request_provenance

        return request_provenance(self.chat_state, task_id=task_id)

    async def _refuse_untold(self, registry: Any, artifact_id: str) -> None:  # noqa: ANN401 - ArtifactRegistryService
        """Raises `ArtifactNotFoundError` for a file this turn may not be given (`own_files_only`)."""
        told = own_files_only(self.chat_state)
        if told is not None:
            await registry.resolve(actor=self._actor(), ref=artifact_id, told=told)

    def _note_named(self, *files: ArtifactMetadata) -> None:
        """The answer of the tool names `files`."""
        from app.agents.agent_loop.artifact_provenance import note_listed_files

        note_listed_files(self.chat_state, files)

    @staticmethod
    async def _record_provenance(registry: Any, artifact_id: str, version: int, provenance: Any) -> None:  # noqa: ANN401
        from app.agents.agent_loop.artifact_provenance import record_output_provenance

        await record_output_provenance(registry, artifact_id, version, provenance)

    def _decode(self, content: str, is_base64: bool) -> bytes | str:
        try:
            return base64.b64decode(content) if is_base64 else content.encode("utf-8")
        except Exception as e:
            return f"__error__:Invalid base64 content: {e}"

    @tool(
        path="/tools/artifacts/save_artifact",
        short_description="Save text/data content you composed as a new versioned artifact, or update an existing one with the same name",
        description=(
            "Save content YOU composed directly (a written report, a data table, generated "
            "JSON/CSV/markdown text) as a durable, versioned artifact the user can download. Use "
            "this for content you authored yourself in this turn — NOT for files run_code already "
            "wrote to disk (captured automatically) or images from generate_image (also automatic). "
            "If an artifact with this exact `name` already exists in this conversation, this call "
            "bumps its version instead of creating a duplicate — reuse the SAME name across turns "
            "to keep updating one artifact rather than creating a new one each time. Returns "
            "`artifact_id`; keep it to pass into run_code's `input_artifacts`, or into "
            "update_artifact/get_artifact_download_url later. Set visibility='STAGING' to save an "
            "intermediate artifact to blob storage without surfacing it to the user — call "
            "promote_artifact(artifact_id) later when the final result is ready to be shown."
        ),
        parameters=[
            ToolParameter(
                name="name", type=ParameterType.STRING, required=True,
                description="File name including extension, e.g. 'quarterly_report.md'. Stable across versions — reuse it to update the same artifact.",
            ),
            ToolParameter(
                name="content", type=ParameterType.STRING, required=True,
                description="The artifact's full content, as UTF-8 text (or base64 when is_base64=true).",
            ),
            ToolParameter(
                name="mime_type", type=ParameterType.STRING, required=False, default="text/plain",
                description="MIME type, e.g. 'text/markdown', 'application/json', 'text/csv'.",
            ),
            ToolParameter(
                name="description", type=ParameterType.STRING, required=False, default="",
                description="One-sentence description of what this artifact contains.",
            ),
            ToolParameter(
                name="is_base64", type=ParameterType.BOOLEAN, required=False, default=False,
                description="Set true when `content` is base64-encoded binary data.",
            ),
            ToolParameter(
                name="visibility", type=ParameterType.STRING, required=False, default="VISIBLE",
                description=(
                    "Controls whether the artifact is shown to the user. "
                    "'VISIBLE' (default) — artifact appears in the response as a download card. "
                    "'STAGING' — artifact is saved durably but hidden from the user; use for intermediate pipeline files. "
                    "Call promote_artifact(artifact_id) to make a STAGING artifact visible."
                ),
            ),
        ],
        # The answer is a receipt: the name the call gave, an id and a status.
        tags=[
            Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="write"), TAG_SINK_NONE,
            TAG_OUTPUT_DERIVED,
        ],
    )
    async def save_artifact(
        self,
        name: str,
        content: str,
        mime_type: str = "text/plain",
        description: str = "",
        is_base64: bool = False,
        visibility: str = "VISIBLE",
    ) -> tuple[bool, str]:
        registry = self._registry()
        conversation_id = self.chat_state.get("conversation_id")
        if registry is None or not conversation_id:
            return _result(False, {"success": False, "error": "Artifact storage is unavailable in this context"})

        raw = self._decode(content, is_base64)
        if isinstance(raw, str):
            return _result(False, {"success": False, "error": raw.removeprefix("__error__:")})

        refusal = _not_a_real_document(name, mime_type, raw)
        if refusal:
            return _result(False, {"success": False, "error": refusal})

        try:
            vis = ArtifactVisibility(visibility.upper())
        except ValueError:
            return _result(False, {"success": False, "error": f"Invalid visibility {visibility!r}; must be 'VISIBLE' or 'STAGING'"})

        provenance = self._provenance("artifacts.save_artifact")
        try:
            metadata, version = await registry.register_output(
                actor=self._actor(),
                name=name,
                artifact_type=infer_artifact_type(mime_type, name),
                mime_type=mime_type,
                content=raw,
                conversation_id=conversation_id,
                description=description,
                visibility=vis,
                source_tool="artifacts.save_artifact",
                told=own_files_only(self.chat_state),
            )
        except ValueError as e:
            return _result(False, {"success": False, "error": str(e)})
        except Exception:
            logger.exception("[save_artifact] failed for %s", name)
            return _result(False, {"success": False, "error": "Failed to save artifact"})

        await self._record_provenance(registry, metadata.artifact_id, metadata.version, provenance)
        self._schedule_marker(conversation_id, metadata)
        # Use metadata.visibility (the ACTUAL state in the registry) for
        # the response message, not the caller's `vis` parameter — when
        # bumping an existing artifact, the doc's visibility wins and the
        # message should reflect reality.
        actual_vis = metadata.visibility
        if actual_vis == ArtifactVisibility.STAGING:
            message = (
                f"Saved as staging artifact (artifact_id={metadata.artifact_id}). "
                "It is stored durably but NOT shown to the user. Call promote_artifact(artifact_id) "
                "when you are ready to surface it."
            )
        else:
            message = (
                "Saved. The file is attached to this response automatically as an artifact — "
                "do NOT include its raw content or a download link in your reply; just briefly "
                f"confirm it was saved (artifact_id={metadata.artifact_id})."
            )
        return _result(True, {
            "success": True,
            "artifact_id": metadata.artifact_id,
            "name": metadata.name,
            "version": metadata.version,
            "visibility": metadata.visibility.value,
            "deduplicated": bool(version and version.deduplicated),
            "message": message,
        })

    @tool(
        path="/tools/artifacts/update_artifact",
        short_description="Update an existing artifact (by artifact_id) with new content, creating a new version",
        description=(
            "Update an existing artifact's content, bumping its version. Use this when you have an "
            "`artifact_id` (from save_artifact, list_artifacts, or a run_code result's `artifacts` "
            "block) and want to REPLACE its content rather than create a new, disconnected file. "
            "Pass `expected_version` (from the artifact's last known version) to guard against "
            "clobbering a concurrent update — the call fails with a clear error instead of silently "
            "overwriting if the version has moved since you last read it."
        ),
        parameters=[
            ToolParameter(
                name="artifact_id", type=ParameterType.STRING, required=True,
                description="The artifact's ID to update.",
            ),
            ToolParameter(
                name="content", type=ParameterType.STRING, required=True,
                description="The artifact's new full content (replaces the previous version entirely), as UTF-8 text (or base64 when is_base64=true).",
            ),
            ToolParameter(
                name="mime_type", type=ParameterType.STRING, required=False, default=None,
                description="New MIME type, if it changed. Omit to keep the artifact's existing MIME type.",
            ),
            ToolParameter(
                name="is_base64", type=ParameterType.BOOLEAN, required=False, default=False,
                description="Set true when `content` is base64-encoded binary data.",
            ),
            ToolParameter(
                name="expected_version", type=ParameterType.INTEGER, required=False, default=None,
                description="The version you last saw for this artifact. If it no longer matches the current version, the update is rejected rather than silently overwritten.",
            ),
        ],
        tags=[Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="write"), TAG_SINK_NONE],
    )
    async def update_artifact(
        self,
        artifact_id: str,
        content: str,
        mime_type: str | None = None,
        is_base64: bool = False,
        expected_version: int | None = None,
    ) -> tuple[bool, str]:
        registry = self._registry()
        if registry is None:
            return _result(False, {"success": False, "error": "Artifact storage is unavailable in this context"})

        raw = self._decode(content, is_base64)
        if isinstance(raw, str):
            return _result(False, {"success": False, "error": raw.removeprefix("__error__:")})

        provenance = self._provenance("artifacts.update_artifact")
        try:
            current = await registry.resolve(actor=self._actor(), ref=artifact_id, told=own_files_only(self.chat_state))
            # Every answer below can name it. The new version's own sources are stored after it.
            self._note_named(current)
            refusal = _not_a_real_document(current.name, mime_type or current.mime_type, raw)
            if refusal:
                return _result(False, {"success": False, "error": refusal})
            version, metadata = await registry.add_version(
                actor=self._actor(),
                artifact_id=artifact_id,
                content=raw,
                mime_type=mime_type,
                expected_version=expected_version,
            )
        except ArtifactNotFoundError:
            return _result(False, {"success": False, "error": f"No artifact found with id {artifact_id!r}; it may have been deleted"})
        except AccessDeniedError:
            return _result(False, {"success": False, "error": "You do not have permission to update this artifact"})
        except VersionConflictError as e:
            return _result(False, {"success": False, "error": str(e)})
        except ValueError as e:
            return _result(False, {"success": False, "error": str(e)})
        except Exception:
            logger.exception("[update_artifact] failed for %s", artifact_id)
            return _result(False, {"success": False, "error": "Failed to update artifact"})

        # Each version is given by its own sources, so this one's are kept beside the earlier versions'.
        await self._record_provenance(registry, metadata.artifact_id, metadata.version, provenance)
        conversation_id = self.chat_state.get("conversation_id")
        if conversation_id:
            self._schedule_marker(conversation_id, metadata)
        if metadata.visibility == ArtifactVisibility.STAGING:
            message = (
                f"Updated staging artifact (artifact_id={metadata.artifact_id}, version={metadata.version}). "
                "It is stored durably but NOT shown to the user. Call promote_artifact(artifact_id) "
                "when you are ready to surface it."
            )
        else:
            message = (
                "Updated — the new version is attached to this response automatically as an "
                "artifact; do NOT include its raw content or a download link in your reply."
            )
        return _result(True, {
            "success": True,
            "artifact_id": metadata.artifact_id,
            "name": metadata.name,
            "version": metadata.version,
            "visibility": metadata.visibility.value,
            "deduplicated": version.deduplicated,
            "message": message,
        })

    @tool(
        path="/tools/artifacts/get_artifact_download_url",
        short_description="Get a short-lived, permission-checked download URL for an existing artifact",
        description=(
            "Get a link to the page of an artifact you (or another tool) already created, "
            "by its `artifact_id`; signed-in people with access download it from there. "
            "Rarely needed — run_code/save_artifact/update_artifact already "
            "attach their output as a downloadable artifact automatically. Use this only when the "
            "user explicitly asks for a direct link, or another agent tool needs the URL for its "
            "own purposes. Do NOT use this to feed content into run_code — pass the artifact's name "
            "in run_code's `input_artifacts` parameter instead; the URL returned here is for "
            "external use only and is not injected into any sandbox."
        ),
        parameters=[
            ToolParameter(
                name="artifact_id", type=ParameterType.STRING, required=True,
                description="The artifact's ID.",
            ),
        ],
        tags=[Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="read")],
    )
    async def get_artifact_download_url(self, artifact_id: str) -> tuple[bool, str]:
        registry = self._registry()
        if registry is None:
            return _result(False, {"success": False, "error": "Artifact storage is unavailable in this context"})
        try:
            await self._refuse_untold(registry, artifact_id)
            url = await registry.get_download_url(actor=self._actor(), artifact_id=artifact_id, page=True)
        except ArtifactNotFoundError:
            return _result(False, {"success": False, "error": f"No artifact found with id {artifact_id!r}; it may have been deleted"})
        except AccessDeniedError:
            return _result(False, {"success": False, "error": "You do not have permission to access this artifact"})
        except Exception:
            logger.exception("[get_artifact_download_url] failed for %s", artifact_id)
            return _result(False, {"success": False, "error": "Failed to get a download URL"})
        return _result(True, {
            "success": True,
            "artifact_id": artifact_id,
            "download_url": url,
            "note": (
                "Link to the file's page in PipesHub: it opens for signed-in users with access, who download the file from "
                "there. Fetching it yourself does not give the file: read it with get_artifact_content, or pass its name in "
                "run_code's `input_artifacts`."
            ),
        })

    @tool(
        path="/tools/artifacts/get_artifact_content",
        short_description="Read a text artifact's content back into your context so you can build on it",
        description=(
            "Read the TEXT content of an existing artifact — most often the source code that "
            "produced an earlier deliverable. Use this whenever the user asks to update, extend, "
            "restyle, or 'keep the same style as' something you produced in an earlier turn: read "
            "the previous program, modify it, and re-run it, instead of writing a new one from "
            "memory (which loses the original's layout, fonts, colours, and structure). "
            "To find the source of a deliverable, take its `derived_from_code_artifact_id` and "
            "pass that here. Accepts an artifact_id or a logical name. "
            "Text only — for PDFs, images, and other binary artifacts use get_artifact_download_url. "
            "Large files are truncated; the response reports `truncated` and `total_chars`, and you "
            "can page through the rest with `offset`. When the user wants something genuinely new "
            "rather than a variation, skip this and write fresh code."
        ),
        parameters=[
            ToolParameter(
                name="artifact_id", type=ParameterType.STRING, required=True,
                description=(
                    "The artifact's ID (e.g. a deliverable's derived_from_code_artifact_id), "
                    "or its logical name within this conversation."
                ),
            ),
            ToolParameter(
                name="max_chars", type=ParameterType.INTEGER, required=False,
                default=_MAX_ARTIFACT_CONTENT_CHARS,
                description="Maximum characters to return. Lower this when you only need a glance at the file.",
            ),
            ToolParameter(
                name="offset", type=ParameterType.INTEGER, required=False, default=0,
                description="Character offset to start reading from — use with max_chars to page through a long file.",
            ),
        ],
        tags=[Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="read")],
    )
    async def get_artifact_content(
        self,
        artifact_id: str,
        max_chars: int = _MAX_ARTIFACT_CONTENT_CHARS,
        offset: int = 0,
    ) -> tuple[bool, str]:
        registry = self._registry()
        if registry is None:
            return _result(False, {"success": False, "error": "Artifact storage is unavailable in this context"})

        actor = self._actor()
        try:
            # `resolve` takes an id OR a logical name, so the model can pass
            # a `derived_from_code_artifact_id` straight through without
            # first having to look up the code artifact's generated name.
            metadata = await registry.resolve(
                actor=actor, ref=artifact_id,
                conversation_id=self.chat_state.get("conversation_id"), told=told_files_in(self.chat_state),
            )
            # Size is known from metadata, so an oversized artifact is
            # rejected before the blob is read rather than after. A 0/absent
            # size means "not recorded" (artifacts predating the field), not
            # "empty" — refusing on that would make them unreadable forever.
            if metadata.size_bytes and metadata.size_bytes > _MAX_ARTIFACT_FETCH_BYTES:
                self._note_named(metadata)
                return _result(False, {
                    "success": False,
                    "artifact_id": metadata.artifact_id,
                    "name": metadata.name,
                    "size_bytes": metadata.size_bytes,
                    "error": (
                        f"{metadata.name!r} is too large to read into context "
                        f"({metadata.size_bytes} bytes, limit {_MAX_ARTIFACT_FETCH_BYTES}). "
                        "Use get_artifact_download_url for a link, or pass its name to "
                        "run_code's input_artifacts to process it inside the sandbox."
                    ),
                })
            # The version named below, whatever was written since: what the model makes next is judged by it.
            raw = await registry.get_content(
                actor=actor, artifact_id=metadata.artifact_id, version=metadata.version,
            )
        except ArtifactNotFoundError:
            return _result(False, {"success": False, "error": f"No artifact found for {artifact_id!r}; it may have been deleted"})
        except AccessDeniedError:
            return _result(False, {"success": False, "error": "You do not have permission to read this artifact"})
        except Exception:
            logger.exception("[get_artifact_content] failed for %s", artifact_id)
            return _result(False, {"success": False, "error": "Failed to read artifact content"})

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            # Binary in the context window is wasted tokens at best and can
            # wedge the turn at worst; the download URL is the right handle.
            self._note_named(metadata)
            return _result(False, {
                "success": False,
                "artifact_id": metadata.artifact_id,
                "name": metadata.name,
                "mime_type": metadata.mime_type,
                "error": (
                    f"{metadata.name!r} is binary ({metadata.mime_type}), not text. "
                    "Use get_artifact_download_url for a link, or pass its name to run_code's "
                    "input_artifacts to work on the bytes inside the sandbox."
                ),
            })

        from app.agents.agent_loop.artifact_provenance import note_artifact_inputs

        # What the model makes of this file next was made from the file's own sources too.
        await note_artifact_inputs(
            self.chat_state, registry, actor, [{"artifact_id": metadata.artifact_id, "version": metadata.version}],
            read_back=True,
        )
        total = len(text)
        start = max(0, offset)
        limit = max(1, min(max_chars, _MAX_ARTIFACT_CONTENT_CHARS))
        chunk = text[start:start + limit]
        truncated = start + len(chunk) < total

        return _result(True, {
            "success": True,
            "artifact_id": metadata.artifact_id,
            "name": metadata.name,
            "version": metadata.version,
            "mime_type": metadata.mime_type,
            "content": chunk,
            "total_chars": total,
            "offset": start,
            "truncated": truncated,
            **({"note": (
                f"Showing {len(chunk)} of {total} characters. Continue with "
                f"offset={start + len(chunk)} if you need the rest before editing."
            )} if truncated else {}),
        })

    @tool(
        path="/tools/artifacts/get_record_download_url",
        short_description="Get a download URL for a record (uploaded file or connector record)",
        description=(
            "Get a download URL for any PipesHub record by its record ID. "
            "For uploaded files (chat attachments, KB uploads), returns a short-lived signed "
            "download URL you can embed directly in artifacts. For a file synced by a connector "
            "(Google Drive, S3, etc.), returns a link to the file's page in PipesHub, where "
            "signed-in users with access to it can download it (not for an image or iframe src), plus "
            "`source_url`, the file's link in its source system, when the record shows one. "
            "Other connector records (tickets, messages, pages) have no file to download: the "
            "answer says so and gives `source_url` when the record shows one. "
            "Do NOT use this for "
            "artifacts you created — use get_artifact_download_url for those. Do NOT use it to "
            "read a file's content: read the record with the knowledge base tools, so the answer "
            "cites the file itself."
        ),
        parameters=[
            ToolParameter(
                name="record_id", type=ParameterType.STRING, required=True,
                description="The PipesHub record ID of the file.",
            ),
        ],
        tags=[Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="read")],
    )
    async def get_record_download_url(self, record_id: str) -> ToolOutput:
        graph_provider = self.chat_state.get("graph_provider")
        blob_store = self.chat_state.get("blob_store")
        org_id = self.chat_state.get("org_id", "")
        if graph_provider is None or blob_store is None:
            return _refused("Storage is unavailable in this context", "unavailable", "unavailable", "misconfigured")
        try:
            record = await graph_provider.get_record_by_id(record_id, raise_on_error=True)
        except Exception as exc:
            # No text: a client's own error (reconnect failed) is not hidden, but its driver cause names the server.
            log_failure(logger, "artifact.download_url.failed", exc, record_id=record_id, include_error_text=False)
            return _refused("Failed to look up record", "unavailable", "lookup_failed", classify_error(exc))
        # Missing, another org's and denied read the same: the id comes from the
        # model, and the answer must not say which ids exist.
        not_found = _refused(f"No record found with id {record_id!r}", "not_found", "not_found", "not_found")
        if record is None:
            return not_found

        from app.agents.actions.knowledge_graph.ops.scope import ids_outside_scope
        from app.config.constants.arangodb import OriginTypes
        from app.services.record_content import (
            RecordAccessDeniedError,
            RecordNotFoundError,
            TieredRecordAuthorizer,
        )

        # A signed URL needs no bearer token, so this is the only permission
        # check between the caller and the bytes.
        try:
            await TieredRecordAuthorizer(graph_provider).authorize(
                self._record_actor(), record,
                conversation_id=(self.chat_state or {}).get("conversation_id"),
            )
        except RecordNotFoundError:
            return _refused(f"Record {record_id!r} was deleted, so it can no longer be downloaded", "not_found", "deleted", "not_found")
        except RecordAccessDeniedError:
            return not_found
        except Exception as exc:
            log_failure(logger, "artifact.download_url.failed", exc, record_id=record_id, step="access", include_error_text=False)
            return _refused("Failed to check access to this record", "unavailable", "access_check_failed", classify_error(exc))
        try:
            outside = await ids_outside_scope(
                self.chat_state, graph_provider, self.chat_state.get("user_id", ""), org_id, [record_id],
                with_dates=True,
            )
        except Exception as exc:
            log_failure(logger, "artifact.download_url.failed", exc, record_id=record_id, step="scope", include_error_text=False)
            return _refused("Failed to check access to this record", "unavailable", "access_check_failed", classify_error(exc))
        if outside:
            return not_found
        from app.modules.agents.privacy.ledger import (
            note_named,
            note_shown,
            note_unnamed,
        )

        # The link and the file name both come from this record; a file of a chat says what it was made from.
        described = {"file_name": record.record_name, "mime_type": record.mime_type}
        if _is_artifact(record):
            try:
                await self._refuse_untold(self._registry(), record_id)
            except (ArtifactNotFoundError, AccessDeniedError):
                return not_found
            except Exception as exc:
                log_failure(logger, "artifact.download_url.failed", exc, record_id=record_id, step="told", include_error_text=False)
                return _refused("Failed to check access to this record", "unavailable", "access_check_failed", classify_error(exc))
            note_shown(records=[record_id])
            # The record has the newest version's name and type: the answer has those of the version this person opens.
            described = {}
            try:
                file = await self._registry().resolve(actor=self._record_actor(), ref=record_id)
                described = {"file_name": file.name, "mime_type": file.mime_type}
                self._note_named(file)
            except Exception as exc:
                log_failure(logger, "artifact.download_url.sources_unknown", exc, record_id=record_id, include_error_text=False)
                note_unnamed(self.chat_state)
        else:
            note_named(self.chat_state, records=[record_id])

        if record.origin == OriginTypes.UPLOAD:
            if not record.external_record_id:
                return _refused("This record has no downloadable content", "not_found", "no_content", "not_found")
            # A signed URL serves its object, unchecked, to whoever holds it. A chat file has versions, each with its own
            # readers, so it gets the link to its page, which checks each viewer when it is opened.
            try:
                url = None if _is_artifact(record) else await blob_store.get_download_url(org_id, record.external_record_id)
            except Exception as exc:
                log_failure(logger, "artifact.download_url.failed", exc, record_id=record_id, step="signed_url", include_error_text=False)
                return _refused("Failed to generate a download URL", "unavailable", "signed_url_failed", classify_error(exc))
            if url:
                remember_download_link(self.chat_state, url, record_id=record_id, file_name=record.record_name)
                return _answered({
                    "success": True,
                    "record_id": record_id,
                    "download_url": url,
                    "file_name": record.record_name,
                    "mime_type": record.mime_type,
                    "url_type": "direct_download",
                    "note": "Short-lived signed URL for an uploaded file. Can be embedded directly in artifacts.",
                })
        # A chat file, or a connector record: the record's page in the app, which reads it with the
        # viewer's own sign-in when opened. A connector record also carries its source link, unless the record hides it.
        source_url = None
        if record.origin != OriginTypes.UPLOAD:
            refusal, source_url = await _checked_download(record, graph_provider, await _source_link(record, graph_provider, blob_store))
            if refusal:
                return refusal
        try:
            page_url = await blob_store.get_record_page_url(record_id)
        except Exception as exc:
            log_failure(logger, "artifact.download_url.failed", exc, record_id=record_id, step="page_url", include_error_text=False)
            return _refused_with_source(
                "Failed to generate a download URL.", "unavailable", "page_url_failed", classify_error(exc), source_url,
            )
        remember_download_link(self.chat_state, page_url, record_id=record_id, file_name=described.get("file_name", "this file"))
        return _answered({
            "success": True,
            "record_id": record_id,
            "download_url": page_url,
            **described,
            "url_type": "record_page",
            **({"source_url": source_url} if source_url else {}),
            "note": (
                "Link to the file's page in PipesHub: it opens for signed-in users with access to this record, "
                "who download the file from there. Fine as a clickable link; do not use it as an image or iframe "
                "src inside an artifact, it will not render."
                + (" source_url opens the file in its source system, for people with access there; "
                   "it is fine as a clickable reference link." if source_url else "")
            ),
        })

    @tool(
        path="/tools/artifacts/list_artifacts",
        short_description="List every artifact generated so far in this conversation",
        description=(
            "List every artifact (chart, document, code, spreadsheet, ...) generated so far in this "
            "conversation, with its `artifact_id`, name, type, and current version. Call this before "
            "regenerating something from scratch, or before passing a name into run_code's "
            "`input_artifacts`, to confirm the exact name/ID and avoid creating a disconnected "
            "duplicate of an artifact that already exists. `derived_from_code_artifact_id` (when "
            "present) is the CODE artifact that produced this one — pass ITS id/name into "
            "run_code's input_artifacts and re-run to regenerate this output from updated code."
        ),
        parameters=[],
        tags=[Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="read")],
    )
    async def list_artifacts(self) -> tuple[bool, str]:
        registry = self._registry()
        conversation_id = self.chat_state.get("conversation_id")
        if registry is None or not conversation_id:
            return _result(False, {"success": False, "error": "Artifact storage is unavailable in this context"})
        try:
            artifacts: list[ArtifactMetadata] = await registry.list_for_conversation(
                actor=self._actor(), conversation_id=conversation_id, told=told_files_in(self.chat_state),
            )
        except Exception:
            logger.exception("[list_artifacts] failed for conversation=%s", conversation_id)
            return _result(False, {"success": False, "error": "The chat's files could not be read"})
        self._note_named(*artifacts)

        return _result(True, {
            "success": True,
            "count": len(artifacts),
            "artifacts": [self._serialize_artifact(a) for a in artifacts],
        })

    @staticmethod
    def _serialize_artifact(a: "ArtifactMetadata") -> dict:
        entry: dict = {
            "artifact_id": a.artifact_id,
            "name": a.name,
            "artifact_type": a.artifact_type.value,
            "version": a.version,
            "mime_type": a.mime_type,
            "source_tool": a.source_tool,
            "visibility": a.visibility.value,
        }
        if a.description:
            entry["description"] = a.description
        if a.derived_from_code_artifact_id:
            entry["derived_from_code_artifact_id"] = a.derived_from_code_artifact_id
            entry["derived_from_code_version"] = a.derived_from_code_version
        return entry

    @tool(
        path="/tools/artifacts/promote_artifact",
        short_description="Promote a staging artifact to visible, surfacing it to the user as a download card",
        description=(
            "Make a STAGING artifact visible to the user. STAGING artifacts are saved to blob storage "
            "and the registry but hidden from the chat UI — call this when an intermediate artifact is "
            "ready to be presented as a final deliverable. Idempotent: calling on an already-VISIBLE "
            "artifact is a no-op. Returns the artifact's current metadata so you can confirm its "
            "name, version, and type before referencing it in your reply."
        ),
        parameters=[
            ToolParameter(
                name="artifact_id", type=ParameterType.STRING, required=True,
                description="The artifact_id returned by save_artifact or a run_code result block.",
            ),
        ],
        tags=[Tag(key="category", value="utility"), Tag(key="type", value="action"), Tag(key="effect", value="write"), TAG_SINK_NONE],
    )
    async def promote_artifact(self, artifact_id: str) -> tuple[bool, str]:
        registry = self._registry()
        conversation_id = self.chat_state.get("conversation_id")
        if registry is None or not conversation_id:
            return _result(False, {"success": False, "error": "Artifact storage is unavailable in this context"})
        try:
            await self._refuse_untold(registry, artifact_id)
            metadata = await registry.promote_to_visible(actor=self._actor(), artifact_id=artifact_id)
        except ArtifactNotFoundError:
            return _result(False, {"success": False, "error": f"No artifact found with id {artifact_id!r}; it may have been deleted"})
        except AccessDeniedError:
            return _result(False, {"success": False, "error": "You do not have permission to promote this artifact"})
        except Exception:
            logger.exception("[promote_artifact] failed for %s", artifact_id)
            return _result(False, {"success": False, "error": "Failed to promote artifact"})

        self._note_named(metadata)
        # Emit a live SSE artifact event when an event_sink is available in
        # the chat state (stored there by stream_bridge / bridge at context
        # construction time).  Falls back gracefully to the ::artifact marker
        # only path when streaming is not active (e.g. background tasks).
        await self._emit_promotion_sse(metadata)

        self._schedule_marker(conversation_id, metadata)
        return _result(True, {
            "success": True,
            "artifact_id": metadata.artifact_id,
            "name": metadata.name,
            "version": metadata.version,
            "visibility": metadata.visibility.value,
            "message": (
                f"Artifact {metadata.name!r} is now visible to the user as a download card. "
                "Do NOT include its raw content or a separate download link in your reply."
            ),
        })

    async def _emit_promotion_sse(self, metadata: ArtifactMetadata) -> None:
        """Emit a live SSE artifact event for a just-promoted artifact.

        The `event_sink` is available in `chat_state` when streaming is active
        (stored by `stream_bridge.py` at context construction).
        """
        event_sink = self.chat_state.get("event_sink")
        if event_sink is None:
            return
        registry = self._registry()
        actor = self._actor()
        try:
            download_url = await registry.get_download_url(actor=actor, artifact_id=metadata.artifact_id)
        except Exception:
            logger.warning(
                "[promote_artifact] Failed to obtain download URL for live SSE: %s",
                metadata.artifact_id, exc_info=True,
            )
            return

        protocol = self.chat_state.get("sse_protocol", "legacy")
        formatter = AGUI_FORMATTER if protocol == "agui" else LEGACY_FORMATTER

        # Build a minimal AgentContext-like object with only the fields the
        # formatter needs (run_id and conversation_id).
        class _MinCtx:
            run_id = self.chat_state.get("conversation_id", "")
            conversation_id = self.chat_state.get("conversation_id", "")

        artifact_data = ArtifactSSEPayload(
            artifactId=metadata.artifact_id,
            fileName=metadata.name,
            mimeType=metadata.mime_type,
            sizeBytes=metadata.size_bytes,
            downloadUrl=download_url,
            artifactType=metadata.artifact_type.value,
            isTemporary=metadata.is_temporary,
            recordId=metadata.artifact_id,
            version=metadata.version,
            derivedFromCodeArtifactId=metadata.derived_from_code_artifact_id,
            visibility=metadata.visibility.value,
        )
        try:
            for evt in formatter.artifact(_MinCtx(), artifact_data=artifact_data):
                await event_sink.write(evt)
        except Exception:
            logger.warning(
                "[promote_artifact] Failed to emit live SSE for %s", metadata.artifact_id, exc_info=True,
            )

    # ------------------------------------------------------------------
    # Delivery — same `::artifact` marker mechanism image_generator.py's
    # `_schedule_artifact_upload` uses (no live SSE push from this
    # dict-`ChatState`-based action layer — that's only wired for the
    # agent_loop_lib-hook path, see `sandbox_bridge.py`).
    # ------------------------------------------------------------------

    def _schedule_marker(self, conversation_id: str, metadata: ArtifactMetadata) -> None:
        # STAGING artifacts are suppressed from user-visible delivery.
        if metadata.visibility == ArtifactVisibility.STAGING:
            logger.debug(
                "Staging artifact %s (%s) suppressed from ::artifact marker", metadata.artifact_id, metadata.name,
            )
            return
        # Deliver each (artifact_id, version) at most once per request — a
        # repeated save_artifact call with unchanged content dedupes to the
        # SAME version, and queuing a second marker for it would render a
        # duplicate download card in the UI.
        delivered: set = self.chat_state.setdefault("_delivered_artifact_versions", set())
        delivery_key = f"{metadata.artifact_id}:{metadata.version}"
        if delivery_key in delivered:
            return
        delivered.add(delivery_key)

        registry = self._registry()
        actor = self._actor()

        async def _resolve_and_mark() -> dict[str, Any] | None:
            try:
                download_url = await registry.get_download_url(actor=actor, artifact_id=metadata.artifact_id)
            except Exception:
                # Not fatal to delivery: the persisted marker keys on
                # `recordId` and carries `record:<id>` in the URL slot
                # (`streaming.py::_append_task_markers`), so the card still
                # downloads. Losing it here would drop the user's only
                # handle on a file the tool reports as saved.
                logger.warning(
                    "Failed to resolve download URL for artifact %s — delivering the "
                    "marker without one", metadata.artifact_id, exc_info=True,
                )
                # Authorizing the link is what notes the read of the version shown. A run that only re-shows
                # a file (a promote, or a save of bytes the file already holds) did not write that version, so
                # its answer must still name the run that did, or the marker is not delivered.
                try:
                    await registry.note_shown_version(metadata.artifact_id, metadata.version)
                except Exception as e:
                    # The marker is dropped: shown, it would pass for a file this answer wrote.
                    log_failure(
                        logger, "artifact.note_shown_version_failed", e, level=logging.WARNING,
                        include_error_text=False, artifact_id=metadata.artifact_id,
                    )
                    return None
                download_url = ""
            return {"type": "artifacts", "artifacts": [{
                "documentId": metadata.document_id,
                "fileName": metadata.name,
                "mimeType": metadata.mime_type,
                "sizeBytes": metadata.size_bytes,
                "recordId": metadata.artifact_id,
                "downloadUrl": download_url,
                "artifactType": metadata.artifact_type.value,
                "version": metadata.version,
            }]}

        task = asyncio.create_task(_resolve_and_mark())
        register_task(conversation_id, task)


__all__ = ["ArtifactManager"]
