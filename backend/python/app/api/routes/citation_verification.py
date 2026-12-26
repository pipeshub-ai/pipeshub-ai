"""The citation verifier for Node (MEM-V2-CIT-3b): Node sends citations, gets their results and records them on the
verification rows it owns. Internal: a service token scoped ``citation:verify`` whose org is the citations' org.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping  # noqa: TC003 - FastAPI resolves route annotations at runtime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.middlewares.auth import require_service_token, service_token_org
from app.api.routes.search import get_graph_provider, get_retrieval_service
from app.config.constants.service import TokenScopes
from app.modules.artifacts.reader import record_artifact_reader
from app.modules.citation_verifier.backfill import locate_blocks
from app.modules.citation_verifier.record_source import GraphRecordSource
from app.modules.citation_verifier.verifier import verify_citations
from app.modules.retrieval.retrieval_service import RetrievalService  # noqa: TC001 - as above
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider  # noqa: TC001 - as above
from app.utils import error_class

#: Citations one request checks at most; Node sends larger sets in batches.
MAX_CITATIONS_PER_REQUEST = 100

router = APIRouter()
logger = logging.getLogger(__name__)


class VerifyRequest(BaseModel):
    # Each entry's shape is the verifier's own check (`malformed`): one bad entry, even one that is not an object, costs
    # only its own result, never the request's.
    citations: list[Any] = Field(max_length=MAX_CITATIONS_PER_REQUEST)


@router.post("/citations/internal/verify")
async def verify(
    body: VerifyRequest,
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CITATION_VERIFY)),
    graph: IGraphDBProvider = Depends(get_graph_provider),
    retrieval: RetrievalService = Depends(get_retrieval_service),
) -> dict[str, list[dict[str, Any]]]:
    """One result per checked citation of the token's org. A source that cannot be read is an `unreachable` result,
    never a failed request; a fault of ours is a 503, never a partial answer."""
    org_id = service_token_org(claims)
    source = GraphRecordSource(graph, record_artifact_reader(retrieval.blob_store), org_id)
    try:
        results = await verify_citations(body.citations, source)
    except Exception as exc:
        error_class.log_failure(logger, "citation_verify.request_failed", exc, include_error_text=False, org_id=org_id)
        raise HTTPException(status_code=503, detail="The citations could not be checked") from exc
    return {"results": [r.as_result() for r in results]}


@router.post("/citations/internal/locate-blocks")
async def locate(
    body: VerifyRequest,
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CITATION_VERIFY)),
    graph: IGraphDBProvider = Depends(get_graph_provider),
    retrieval: RetrievalService = Depends(get_retrieval_service),
) -> dict[str, list[dict[str, str]]]:
    """The block references of answer citations stored before they were emitted (MEM-V2-CIT-5): one entry per citation
    whose block is still found at its position with its text. A read that fails is a 503, never a partial answer, so
    Node keeps its place and asks again."""
    org_id = service_token_org(claims)
    source = GraphRecordSource(graph, record_artifact_reader(retrieval.blob_store), org_id)
    try:
        found = await locate_blocks(body.citations, source)
    except Exception as exc:
        error_class.log_failure(logger, "citation_backfill.request_failed", exc, include_error_text=False, org_id=org_id)
        raise HTTPException(status_code=503, detail="The citations' blocks could not be read") from exc
    return {"found": found}
