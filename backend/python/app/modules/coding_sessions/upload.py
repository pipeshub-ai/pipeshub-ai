"""The body of a session upload, read into the documents to store.

``build_documents`` runs in the push's worker process (``localKB/push/worker.py``), so a body that takes too long costs
that process and not the connectors service.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.connectors.sources.localKB.push.contract import PushRefusal

from .redact import redact_text
from .render import Document, Origin, Place, place, render
from .transcript import attach_file, read_session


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
