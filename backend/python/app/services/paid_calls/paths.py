"""The per-record path decision: remote (core makes the record's paid calls) or legacy (this process does).

Decided **once per record, at ``open_run``**, never mid-record (a run's keys are never split between a local and a
remote manifest):

* ``podMode=remoteLegacy`` (the default): every record is legacy and nothing changes.
* ``podMode=remotePaidCore``: **every** record whose grant carries a valid ``caps`` is remote, whatever its format and
  whether or not it will make a paid call (a text file can hold a table), when the endpoint accepts the run. Three
  reasons keep a record legacy (``InProcessPaidCalls`` semantics, the tripwire lifted for the record, the route's own
  charge on), and each is counted: the grant has no usable ``caps`` (an old issuer), the plan's OCR route is one core
  does not serve yet (``azure_di``, ``gpu_local``: any record, since a text PDF can hold a textless page), or the route declares itself legacy
  (``legacy_only``).

A record that opened remote retries the endpoint and then fails transient (``PaidCallsUnavailable``); it does not fall
back.
"""

from __future__ import annotations

import collections
import contextlib
import ipaddress
import logging
import os
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import httpx

from app.services.paid_calls.caps import OcrRoute
from app.services.paid_calls.context import RemoteRecord
from app.services.paid_calls.grant import GrantRejected, read_claims
from app.services.paid_calls.interface import (
    GrantContext,
    PaidCallsUnavailable,
    PathKind,
)
from app.services.paid_calls.pod_mode import PodMode, pod_mode
from app.services.paid_calls.remote import NoEndpoints, RemotePaidCalls, dns_resolver

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

logger = logging.getLogger(__name__)

PAID_CALLS_URL_ENV = "PAID_CALLS_URL"
DEFAULT_PAID_CALLS_URL = "http://localhost:8094"

#: The OCR routes core serves. ``azure_di`` waits for the rebase on the OCR resolver; ``gpu_local`` stays legacy.
_CORE_OCR_ROUTES = frozenset({OcrRoute.VLM, OcrRoute.CPU_LOCAL, OcrRoute.REFUSED, OcrRoute.NONE})

_legacy_only: ContextVar[bool] = ContextVar("paid_calls_legacy_only", default=False)


@contextlib.contextmanager
def legacy_only() -> Iterator[None]:
    """A route whose parser makes its own paid calls (not yet behind ``PaidCalls``) opens every record on the legacy path
    for as long as this is held, whatever the record's plan says."""
    token = _legacy_only.set(True)
    try:
        yield
    finally:
        _legacy_only.reset(token)


#: Records by path and reason since start (for the health endpoint and the fallback metric).
_paths: collections.Counter[tuple[str, str]] = collections.Counter()


def path_stats() -> dict[str, int]:
    return {f"{path}:{reason}": n for (path, reason), n in _paths.items()}


def _note(path: PathKind, reason: str) -> None:
    _paths[(path.value, reason)] += 1


def _endpoint_resolver(url: str) -> Callable[[], Any]:
    parsed = httpx.URL(url)
    host, port, scheme = parsed.host, parsed.port or (443 if parsed.scheme == "https" else 80), parsed.scheme

    async def addresses() -> list[str]:
        # A literal IP or localhost stays as written; a name is resolved on every request, so a pod that left the
        # Service (a roll) disappears and one that joined appears.
        try:
            found = await dns_resolver(host, port)
        except OSError:
            return []
        return [f"{scheme}://{ip}:{port}" if ":" not in ip else f"{scheme}://[{ip}]:{port}" for ip in found]

    return addresses


def new_remote_client() -> RemotePaidCalls:
    url = os.environ.get(PAID_CALLS_URL_ENV, DEFAULT_PAID_CALLS_URL)
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(300.0, connect=3.0),
        # No kept-alive connection: each call is balanced again, so a pod that stopped serving is not pinned.
        limits=httpx.Limits(max_keepalive_connections=0),
    )
    return RemotePaidCalls(base_urls=_endpoint_resolver(url), client=client, tls_server_name=tls_server_name(url))


def tls_server_name(url: str) -> str | None:
    """The name an HTTPS endpoint's certificate is checked against when its resolved addresses are dialled; None for
    plain HTTP and for a literal IP (dialled as written)."""
    parsed = httpx.URL(url)
    if parsed.scheme != "https":
        return None
    try:
        ipaddress.ip_address(parsed.host)
    except ValueError:
        return parsed.host
    return None


async def open_remote_record(
    claims: Mapping[str, Any], bearer_token: str, *, refresh: bool,
    refresh_token: str | None, stage_deadline_s: float | None, orphan: Mapping[str, Any],
    factory: Callable[[], RemotePaidCalls] = new_remote_client,
) -> RemoteRecord | None:
    """The record's remote run, or ``None`` when the record is legacy (the reason is counted)."""
    if pod_mode() is not PodMode.REMOTE_PAID_CORE:
        return None
    if _legacy_only.get():
        _note(PathKind.LEGACY, "route")
        return None
    try:
        grant = read_claims(claims)
    except GrantRejected as exc:
        # An old issuer (no caps), or a grant this pod cannot use: the record runs as it always has.
        _note(PathKind.LEGACY, f"grant:{exc.reason}")
        return None
    if grant.caps.ocr.route not in _CORE_OCR_ROUTES:
        _note(PathKind.LEGACY, f"plan:{grant.caps.ocr.route.value}")
        return None
    paid = factory()
    context = GrantContext(
        token=bearer_token, org_id=grant.org_id, record_id=grant.record_id, content_rev=grant.content_rev,
        jti=grant.jti, caps=grant.caps, refresh=refresh, refresh_token=refresh_token, stage_deadline_s=stage_deadline_s,
    )
    try:
        run = await paid.open_run(context, orphan=dict(orphan))
    except (NoEndpoints, PaidCallsUnavailable) as exc:
        # Nothing was opened: the whole record is legacy, none of it split.
        await paid.aclose()
        _note(PathKind.LEGACY, "no_endpoints" if isinstance(exc, NoEndpoints) else "endpoint_unavailable")
        logger.warning("paid_calls.fallback", extra={"reason": type(exc).__name__})
        return None
    _note(PathKind.REMOTE, "ok")
    return RemoteRecord(paid, run)
