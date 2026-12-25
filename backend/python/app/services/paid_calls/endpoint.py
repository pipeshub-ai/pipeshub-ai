# ruff: noqa: ANN401
# Payloads, wrapped callables and untyped container objects of other modules pass through here unchanged.
"""The trusted core's paid-call endpoint (``paid_calls_main``, port 8094).

Routes (all authenticated by the grant in ``X-PipesHub-Parse-Grant``; org and record come only from the verified
grant, never from the request):

* ``POST /paid/v1/runs``: ``open_run`` (``claim_refresh``, the run's Redis state, the orphan markers).
* ``POST /paid/v1/runs/close``: ``close_run`` (the final manifest from the run's key set).
* ``POST /paid/v1/ocr/page``: one page through the VLM route, admitted by bytes in flight.

Core recomputes the record's plan on every call and refuses a grant that allows more than its own plan.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, File, Form, Header, Request, UploadFile
from fastapi.responses import JSONResponse
from langchain_core.exceptions import OutputParserException
from redis.exceptions import RedisError

from app import edition_services
from app.config.constants.service import config_node_constants
from app.core.org_context import spawn_in_request
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    MultimodalModelNotConfiguredError,
)
from app.exceptions.non_retryable import NonRetryableError
from app.services.model_identity.propagation import (
    PCP_CLAIM,
    PCP_VERSION,
    scope_from_claims,
)
from app.services.model_identity.workload import Workload
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache.access import (
    abandon_run,
    bound_miss_hook,
    claim_refresh,
    complete_run,
)
from app.services.paid_cache.orphan import (
    RecordGone,
    bind_guard,
    guard_from_request,
    orphan_check_enabled,
)
from app.services.paid_cache.run import _run as _ambient_run
from app.services.paid_calls import run_state
from app.services.paid_calls.admission import RETRY_AFTER_SECONDS, BytesAdmission
from app.services.paid_calls.caps import Caps, OcrRoute, TablesPlan, violation
from app.services.paid_calls.grant import (
    GRANT_HEADER,
    GrantClaims,
    GrantRejected,
    decode_grant,
    read_claims,
)
from app.services.paid_calls.interface import (
    PageRef,
    PaidCallRefused,
    PaidCeilingExceeded,
    RunOutcome,
    TablePurpose,
)
from app.services.paid_calls.run_ref import (
    RUN_REF_HEADER,
    new_run_id,
    sign_run_ref,
    verify_run_ref,
)
from app.services.paid_calls.run_state import RedisRunScope, RunState, RunStore
from app.services.paid_calls.table_sites import check_variables
from app.services.paid_calls.vlm_page import read_vlm_page
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError
from harness_core.contracts.canonical_json import CanonicalJsonError, canonical_digest

if TYPE_CHECKING:
    from app.services.paid_calls.ceilings import SpendCeilings

logger = logging.getLogger(__name__)

API_PREFIX = "/paid/v1"
#: Retryable answers (503): the run's store could not be read or written, or an identical request is still being served.
#: The caller waits and asks again; at its deadline the record is requeued, never given up on.
STORE_UNAVAILABLE = "store_unavailable"
IN_FLIGHT = "in_flight"
OCR_PAGE_PATH = f"{API_PREFIX}/ocr/page"


async def acquire_table_model(config_service: Any, org_id: str) -> Any:
    """``accessors.indexing_table_model`` run in core: the model, as the site acquired it (held briefly per org)."""
    import time

    from app.utils.aimodels import INDEXING_SDK_RETRIES
    from app.utils.llm import get_llm_for_role

    held = _MODELS.get((id(config_service), org_id))
    if held is not None and time.monotonic() - held[0] < MODEL_HOLD_SECONDS:
        _MODELS.move_to_end((id(config_service), org_id))      # a hit refreshes the order: the least recently used leaves
        return held[1]
    model, _config = await get_llm_for_role(
        config_service, "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
    )
    _MODELS[(id(config_service), org_id)] = (time.monotonic(), model)
    _MODELS.move_to_end((id(config_service), org_id))
    while len(_MODELS) > MAX_HELD_MODELS:
        _MODELS.popitem(last=False)      # the least recently used org's model: one object per org never grows without bound
    return model


_MODELS: OrderedDict[tuple[int, str], tuple[float, Any]] = OrderedDict()
MODEL_HOLD_SECONDS = 30.0
MAX_HELD_MODELS = 256


@dataclass
class EndpointDeps:
    """What the routes need. Built once at start; tests build their own."""

    config_service: Any
    run_store: RunStore
    ceilings: SpendCeilings
    admission: BytesAdmission
    #: ``async (org_id) -> Caps``: core's own plan (``plan.compute_caps``).
    plan_for_org: Callable[[str], Awaitable[Caps]]
    #: ``async () -> secret``: the scoped JWT secret (the grant's key).
    secret: Callable[[], Awaitable[str]]
    page_reader: Callable[..., Awaitable[Any]] = read_vlm_page
    #: ``async (config_service, org_id) -> model``: the indexing model as the sites acquire it.
    table_model: Callable[..., Awaitable[Any]] = acquire_table_model
    log: logging.Logger = logger


def error(status: int, code: str, message: str, *, headers: Mapping[str, str] | None = None, **details: Any) -> JSONResponse:
    return JSONResponse(
        status_code=status, headers=dict(headers or {}),
        content={"success": False, "error": {"code": code, "message": message, "details": details}},
    )


async def scoped_secret(config_service: Any) -> str:
    secrets_doc = await config_service.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True)
    secret = (secrets_doc or {}).get("scopedJwtSecret")
    if not secret:
        raise GrantRejected("verifier_unavailable", 503)
    return str(secret)


def _deps(request: Request) -> EndpointDeps:
    return request.app.state.paid_calls_deps  # type: ignore[no-any-return]


async def require_grant(
    request: Request, grant_header: str | None = Header(default=None, alias=GRANT_HEADER),
) -> GrantClaims:
    deps = _deps(request)
    if not grant_header:
        raise GrantRejected("missing_grant", 401)
    claims = decode_grant(grant_header, await deps.secret())
    grant = read_claims(claims)
    # The plan is recomputed here on every call: a grant may allow less than core does, never more.
    core = await deps.plan_for_org(grant.org_id)
    why = violation(grant.caps, core)
    if why is not None:
        raise GrantRejected(f"plan_stricter:{why}", 403)
    return grant


def _scope_claims(grant: GrantClaims) -> dict[str, Any]:
    """Claims for ``scope_from_claims``: the grant's, with the context pinned to the grant's own org and record."""
    pcp = grant.raw.get(PCP_CLAIM)
    base = dict(pcp) if isinstance(pcp, Mapping) else {
        "v": PCP_VERSION, "kind": "service", "sub": "parsing", "org": grant.org_id, "wl": Workload.PARSING.value,
    }
    return {**grant.raw, "orgId": grant.org_id, PCP_CLAIM: {**base, "rec": grant.record_id}}


async def _open_scope(deps: EndpointDeps, grant: GrantClaims, run_token: str) -> tuple[RunState, str, RedisRunScope]:
    run_id = verify_run_ref(await deps.secret(), run_token, grant)
    state = await deps.run_store.load(run_id)
    if state is None or (state.org_id, state.record_id, state.content_rev, state.jti) != (
        grant.org_id, grant.record_id, grant.content_rev, grant.jti,
    ):
        raise GrantRejected("run_not_found", 410)
    return state, run_id, RedisRunScope(state, run_id, deps.run_store)


def _bind_orphan_guard(deps: EndpointDeps, grant: GrantClaims, state: RunState) -> None:
    if not (state.orphan and orphan_check_enabled()):
        return
    guard = guard_from_request(
        grant.org_id, grant.record_id, present=bool(state.orphan.get("present")),
        record_marker=str(state.orphan.get("record_marker") or ""), org_marker=str(state.orphan.get("org_marker") or ""),
        stop_disabled=bool(state.orphan.get("stop_disabled")),
    )
    if guard is not None:
        cache = paid_cache_access.paid_cache_for(deps.config_service, deps.log)
        guard.backend_of = getattr(cache, "_backend", None)
        bind_guard(guard)


def _in_flight() -> JSONResponse:
    return error(503, IN_FLIGHT, "An identical request is still being served", headers={"Retry-After": "1"})


def _failure(exc: BaseException) -> JSONResponse:
    """Core's answer for an error of a paid call. The caller rebuilds the same exception from the code."""
    if isinstance(exc, GrantRejected):
        return error(exc.status, exc.reason, "The grant was refused", reason=exc.reason)
    if isinstance(exc, PaidCeilingExceeded):
        return error(429, "paid_ceiling", "The record's paid-call ceiling was reached", scope=exc.scope)
    if isinstance(exc, PaidCallRefused):
        return error(403, "paid_refused", "The call is not allowed for this record", reason=exc.reason)
    if isinstance(exc, RecordGone):
        return error(410, "record_gone", exc.message, record_id=getattr(exc, "record_id", ""))
    if isinstance(exc, LLMUnavailableError):
        return error(
            424, "llm_unavailable", "The model provider could not serve", sent=exc.sent, retry_after=exc.retry_after,
        )
    if isinstance(exc, MultimodalModelNotConfiguredError):
        return error(422, "no_multimodal_model", str(exc))
    if isinstance(exc, RedisError):
        # The run state, the reply memo and the ceilings live in Redis: an outage there says nothing about the model call,
        # so it is a wait (the record is deferred), never ``paid_call_failed`` (which lets a table or page give up).
        return error(503, STORE_UNAVAILABLE, "The run's store could not be reached", headers={"Retry-After": "2"})
    if isinstance(exc, AISettingsUnavailableError):
        return error(503, "ai_settings_unavailable", "The AI settings could not be read", headers={"Retry-After": "5"})
    if isinstance(exc, LLMNotConfiguredError):
        return error(422, "llm_not_configured", str(exc))
    if isinstance(exc, OutputParserException):
        return error(422, "model_answer", "The model's answer could not be used", error_type=type(exc).__name__)
    if isinstance(exc, NonRetryableError):
        return error(422, "non_retryable", str(exc), error_type=type(exc).__name__)
    return error(500, "paid_call_failed", "The paid call failed", error_type=type(exc).__name__)


async def _release(deps: EndpointDeps, run_id: str, digest: str, token: str) -> None:
    """Frees the digest once the memo holds the answer (or the call failed, so a retry does the work again). A release
    that fails is left to the claim's expiry: it must not replace the call's own answer."""
    try:
        await deps.run_store.release_inflight(run_id, digest, token)
    except RedisError:
        deps.log.warning("paid_calls.inflight_release_failed", exc_info=True)


async def _keep_claim(deps: EndpointDeps, run_id: str, digest: str, token: str) -> None:
    while True:
        await asyncio.sleep(run_state.INFLIGHT_RENEW_S)
        try:
            if not await deps.run_store.extend_inflight(run_id, digest, token):
                deps.log.warning("paid_calls.inflight_claim_lost")
                return
        except RedisError:
            # One missed renewal is not a lost claim: the next tick is still inside the claim's expiry.
            deps.log.warning("paid_calls.inflight_extend_failed", exc_info=True)


@asynccontextmanager
async def _holding(deps: EndpointDeps, run_id: str, digest: str, token: str) -> AsyncIterator[None]:
    """Keeps the claim alive while the call runs and its memo is written, then frees it."""
    keeper = spawn_in_request(_keep_claim(deps, run_id, digest, token), name="paid_calls.keep_claim")
    try:
        yield
    finally:
        keeper.cancel()
        await asyncio.gather(keeper, return_exceptions=True)
        await _release(deps, run_id, digest, token)


async def _memo_or_claim(deps: EndpointDeps, run_id: str, digest: str) -> tuple[str | None, str | None]:
    """The memo's answer for ``digest``, or the claim to compute it: ``(memo, None)``, ``(None, token)`` (claimed: the
    caller must hold it with ``_holding``), or ``(None, None)`` (another request holds it). The memo is read again once
    the claim is held: a request that finished between the first read and the claim has freed the digest, and without
    the second read this one would pay the provider again for an answer the memo already holds."""
    memo = await deps.run_store.memo_get(run_id, digest)
    if memo is not None:
        return memo, None
    token = await deps.run_store.claim_inflight(run_id, digest)
    if token is None:
        return None, None
    try:
        memo = await deps.run_store.memo_get(run_id, digest)
    except BaseException:
        await _release(deps, run_id, digest, token)
        raise
    if memo is not None:
        await _release(deps, run_id, digest, token)
        return memo, None
    return None, token


router = APIRouter(prefix=API_PREFIX)



@router.post("/runs")
async def open_run(
    request: Request, body: dict[str, Any], grant: GrantClaims = Depends(require_grant),
) -> JSONResponse:
    deps = _deps(request)
    try:
        async with scope_from_claims(
            _scope_claims(grant), Workload.PARSING, fallback_service="parsing", config_service=deps.config_service,
        ):
            refresh = body.get("refresh") is True
            token = str(body.get("refresh_token") or "")[:128]
            first = not refresh or await claim_refresh(deps.config_service, token, deps.log)
            orphan = body.get("orphan")
            deadline = body.get("stage_deadline_s")
            state = RunState(
                org_id=grant.org_id, record_id=grant.record_id, content_rev=grant.content_rev, jti=grant.jti,
                writer=str(body.get("writer") or "parse")[:32], refresh=refresh, refresh_token=token or None,
                reuse_prior_attempt=refresh and not first,
                stage_deadline_s=float(deadline) if isinstance(deadline, int | float) else None,
                orphan=dict(orphan) if isinstance(orphan, Mapping) else {},
            )
            run_id = new_run_id()
            await deps.run_store.create(run_id, state)
    except Exception as exc:
        return _failure(exc)
    return JSONResponse({"success": True, "run_ref": sign_run_ref(await deps.secret(), run_id, grant)})

@router.post("/runs/close")
async def close_run(
    request: Request, body: dict[str, Any], grant: GrantClaims = Depends(require_grant),
    run_ref: str | None = Header(default=None, alias=RUN_REF_HEADER),
) -> JSONResponse:
    deps = _deps(request)
    try:
        outcome = RunOutcome(str(body.get("outcome")))
        state, run_id, scope = await _open_scope(deps, grant, run_ref or "")
        async with scope_from_claims(
            _scope_claims(grant), Workload.PARSING, fallback_service="parsing", config_service=deps.config_service,
        ):
            if outcome is RunOutcome.COMPLETED:
                await complete_run(scope, deps.config_service, deps.log)
            else:
                await abandon_run(scope, deps.config_service, deps.log)
        await deps.run_store.close(run_id)
    except ValueError:
        return error(422, "bad_outcome", "outcome must be completed or abandoned")
    except Exception as exc:
        return _failure(exc)
    return JSONResponse({"success": True})

@router.post("/ocr/page")
async def ocr_page(
    request: Request,
    image: UploadFile = File(...),
    media_type: str = Form(...),
    page_number: int = Form(...),
    attempt: int = Form(0),
    grant: GrantClaims = Depends(require_grant),
    run_ref: str | None = Header(default=None, alias=RUN_REF_HEADER),
    content_length: int | None = Header(default=None),
) -> JSONResponse:
    deps = _deps(request)
    if content_length is None:
        return error(411, "length_required", "Content-Length is required")
    if not deps.admission.try_acquire(content_length):
        return error(
            429, "admission", "The endpoint is at capacity", headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            held=deps.admission.held,
        )
    try:
        if grant.caps.ocr.route is not OcrRoute.VLM:
            raise PaidCallRefused("route_not_vlm")
        if not 0 <= attempt <= 1 or page_number < 1:
            raise PaidCallRefused("bad_page")
        state, _run_id, scope = await _open_scope(deps, grant, run_ref or "")
        data = await image.read()

        async def charge(page: int) -> None:
            await deps.ceilings.charge_ocr_page(grant.jti, page)

        digest = hashlib.sha256(
            f"ocr:{page_number}:{attempt}:{media_type}:".encode() + hashlib.sha256(data).digest(),
        ).hexdigest()
        memo, token = await _memo_or_claim(deps, _run_id, digest)
        if memo is not None:
            return JSONResponse(json.loads(memo))
        if token is None:
            return _in_flight()
        async with _holding(deps, _run_id, digest, token):
            async with scope_from_claims(
                _scope_claims(grant), Workload.PARSING, fallback_service="parsing", config_service=deps.config_service,
            ), edition_services.paid_call_scope(grant.raw):
                _ambient_run.set(scope)
                _bind_orphan_guard(deps, grant, state)
                result = await deps.page_reader(
                    deps.config_service, deps.log, org_id=grant.org_id, image=data, media_type=media_type,
                    page=PageRef(page_number, attempt), charge=charge,
                )
            answer = {
                "success": True, "kind": "vlm", "page_number": result.page_number, "markdown": result.markdown,
                "truncated": result.truncated, "resend_possible": result.resend_possible, "sent": result.sent,
            }
            await deps.run_store.memo_set(_run_id, digest, json.dumps(answer))
    except Exception as exc:
        return _failure(exc)
    finally:
        deps.admission.release(content_length)
    return JSONResponse(answer)

@router.post("/table/model")
async def table_model(
    request: Request, grant: GrantClaims = Depends(require_grant),
    run_ref: str | None = Header(default=None, alias=RUN_REF_HEADER),
) -> JSONResponse:
    deps = _deps(request)
    try:
        if grant.caps.tables is not TablesPlan.ALLOWED:
            raise PaidCallRefused("tables_plain")
        await _open_scope(deps, grant, run_ref or "")
        async with scope_from_claims(
            _scope_claims(grant), Workload.PARSING, fallback_service="parsing", config_service=deps.config_service,
        ):
            await deps.table_model(deps.config_service, grant.org_id)
    except Exception as exc:
        return _failure(exc)
    return JSONResponse({"success": True})

@router.post("/table/call")
async def table_call(
    request: Request, body: dict[str, Any], grant: GrantClaims = Depends(require_grant),
    run_ref: str | None = Header(default=None, alias=RUN_REF_HEADER),
) -> JSONResponse:
    deps = _deps(request)
    try:
        if grant.caps.tables is not TablesPlan.ALLOWED:
            raise PaidCallRefused("tables_plain")
        try:
            purpose = TablePurpose(str(body.get("purpose")))
        except ValueError:
            return error(400, "unsupported_purpose", "Core does not know this purpose")
        if set(body) - {"purpose", "variables"}:
            raise PaidCallRefused("bad_variables")
        variables = body.get("variables")
        site = check_variables(purpose, variables)
        _state, run_id, scope = await _open_scope(deps, grant, run_ref or "")
        try:
            digest = canonical_digest([purpose.value, variables]).removeprefix("sha256:")
        except CanonicalJsonError:
            raise PaidCallRefused("bad_variables") from None
        rows = len(variables["keys"]) if purpose is TablePurpose.TABLE_ROWS else 0

        async def charge(_kind: str) -> None:
            await deps.ceilings.charge_table(grant.jti, purpose, rows=rows)

        memo, token = await _memo_or_claim(deps, run_id, digest)
        if memo is not None:
            return JSONResponse({"success": True, "answer": json.loads(memo)})
        if token is None:
            return _in_flight()
        async with _holding(deps, run_id, digest, token):
            async with scope_from_claims(
                _scope_claims(grant), Workload.PARSING, fallback_service="parsing", config_service=deps.config_service,
            ), edition_services.paid_call_scope(grant.raw):
                _ambient_run.set(scope)
                _bind_orphan_guard(deps, grant, _state)
                llm = await deps.table_model(deps.config_service, grant.org_id)
                with bound_miss_hook(charge):
                    answer = await site.run(llm, variables, deps.config_service)
            encoded = None if answer is None else site.encode(answer)
            await deps.run_store.memo_set(run_id, digest, json.dumps(encoded))
    except Exception as exc:
        return _failure(exc)
    return JSONResponse({"success": True, "answer": encoded})


def build_router() -> APIRouter:
    """The endpoint's routes. Module-level functions, so the scan of the service's routes can follow each one."""
    return router

