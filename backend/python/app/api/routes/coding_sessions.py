"""Upload of a person's own coding sessions (the Claude Code plugin in ``integrations/claude-code``).

The caller's org and user come from the token, and the session goes to that person's private collection: no request names
a collection or another person. See docs/coding-sessions.md.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect

from app.api.connection_limit import refuse_new_source_with_connection_limit
from app.api.middlewares.auth import require_scopes
from app.config.constants.service import OAuthScopes
from app.connectors.services.kafka_service import KafkaService  # noqa: TC001 (FastAPI reads the annotation)
from app.connectors.sources.localKB.api import kb_router
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService  # noqa: TC001
from app.connectors.sources.localKB.push import api as push_api
from app.connectors.sources.localKB.push.contract import PushRefusal
from app.modules.coding_sessions import service
from app.modules.coding_sessions.redact import redact_text
from app.modules.coding_sessions.render import Document, Origin, Place, place, render
from app.modules.coding_sessions.transcript import attach_file, read_session
from app.services.featureflag.platform_settings import is_coding_sessions_enabled
from app.utils.error_class import log_failure
from app.utils.user_messages import action_failed

logger = logging.getLogger(__name__)

SESSION_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$"


class SessionFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=4096)
    content: str


class SessionUpload(BaseModel):
    """Unknown fields are ignored, not refused: a newer plugin may talk to an older server."""

    transcript: str
    project: str = Field(default="", max_length=300)
    repo: str = Field(default="", max_length=500)
    agentId: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    agentName: str = Field(default="", max_length=300)
    files: list[SessionFile] = Field(default_factory=list, max_length=200)


async def require_enabled(request: Request) -> None:
    if not await is_coding_sessions_enabled(request.app.container.config_service()):
        raise HTTPException(status_code=404, detail="Coding session search is not turned on for this server.")


router = APIRouter(prefix="/api/v1/coding-sessions", tags=["Coding sessions"])


def build_documents(body: bytes, session_id: str) -> tuple[list[Document], Place]:
    try:
        upload = SessionUpload.model_validate_json(body)
    except ValidationError as e:
        where = ".".join(str(x) for x in e.errors()[0]["loc"])
        raise PushRefusal(400, "UPLOAD_INVALID", "The session upload is invalid.", where or None) from None
    # split("\n"), not splitlines(): JSON strings may hold U+2028, which splitlines() cuts at.
    session = read_session(upload.transcript.split("\n"))
    for file in upload.files:
        attach_file(session, file.path, file.content)
    origin = Origin(session_id, redact_text(upload.project), redact_text(upload.repo), upload.agentId, redact_text(upload.agentName))
    return render(session, origin), place(session, origin)


def _refusal(r: PushRefusal) -> JSONResponse:
    return JSONResponse(
        status_code=r.status, headers=push_api.error_headers(r),
        content={"detail": {"reasonCode": r.reason, "message": r.message}},
    )


@router.put(
    "/{session_id}",
    dependencies=[
        Depends(require_scopes(OAuthScopes.KB_UPLOAD)), Depends(require_enabled), Depends(refuse_new_source_with_connection_limit),
    ],
)
async def upload_session(
    session_id: Annotated[str, Path(pattern=SESSION_ID)],
    request: Request,
    kb_service: Annotated[KnowledgeBaseService, Depends(kb_router.get_kb_service)],
    kafka_service: Annotated[KafkaService, Depends(kb_router.get_kafka_service)],
) -> JSONResponse:
    """Store a session, or one subagent of it. The body is the whole transcript so far; parts already stored are left alone."""
    try:
        user_id = request.state.user.get("userId")
        org_id = kb_router._require_bound_org()
        if not user_id:
            raise PushRefusal(400, "UPLOAD_INVALID", "userId is required.")
        config = request.app.container.config_service()
        kb_id = await service.private_collection(config, request.app.state.graph_provider, kb_service, org_id, user_id)
        push = kb_router._push_service(request, kb_service, kafka_service)
        user_key = await push.authorize(kb_id, user_id)
        push.precheck(org_id, user_id)
        admission = push_api.runtime_for(request.app).admission
        admission.claim(user_key)
        try:
            body = await admission.read_body(request.headers, request.stream())
            docs, where = await asyncio.to_thread(build_documents, body, session_id)
            stored = service.Stored()
            if docs:  # no folder for a session that has nothing in it yet
                graph = request.app.state.graph_provider
                folder_id = await service.session_folder(config, graph, kb_service, where, kb_id=kb_id, org_id=org_id, user_id=user_id)
                if folder_id is None:
                    stored.deleted = True
                else:
                    stored = await service.store_documents(push, docs, kb_id=kb_id, folder_id=folder_id, org_id=org_id, user_id=user_id)
        finally:
            admission.release(user_key)
        answer: dict[str, Any] = {
            "sessionId": session_id, "kbId": kb_id, "recordId": stored.record_id, "deleted": stored.deleted,
            "created": stored.counts["created"], "updated": stored.counts["updated"], "unchanged": stored.counts["unchanged"],
        }
        return JSONResponse(status_code=200, content=answer)
    except PushRefusal as r:
        return _refusal(r)
    except ClientDisconnect:
        return _refusal(PushRefusal(400, "CLIENT_DISCONNECTED", "The connection closed before the session arrived."))
    except Exception as e:
        log_failure(logger, "coding_session.upload_failed", e, include_error_text=False, session_id=session_id)
        raise HTTPException(status_code=500, detail=action_failed("store this session")) from e
