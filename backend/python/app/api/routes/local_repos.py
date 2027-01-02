"""Local repositories: a client pushes a working tree, the server mirrors it and indexes it like any code repository.

The caller's org and user come from the token. A repository is named only by an opaque key the client chooses; the server derives
the storage directory from (org, user, key), so no request ever names a server path and no user can address another user's
repository. The mirror is read by the Local Repository connector (a Folder connector whose root is that directory), so records,
code indexing, symbols, edges and permissions are the connector framework's. See ``app/connectors/sources/local_repo``.
"""
from __future__ import annotations  # noqa: I001

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import unicodedata
import weakref
from typing import Any, TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.connection_limit import (
    connection_apps,
    connector_outside_connection,
    refuse_new_source_with_connection_limit,
)
from app.api.middlewares.auth import connection_limit, require_scopes
from app.config.constants.service import OAuthScopes
from app.connectors.api.router import (
    create_connector_instance,
    delete_connector_instance,
    get_graph_provider,
    toggle_connector_instance,
    update_connector_instance_name,
)
from app.connectors.core.constants import ConnectorRequestKeys as K
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.code_graph.enabled import CODE_GRAPH_ENABLED
from app.services.graph_db.conditions import NOT_TRUE, Cond
from app.connectors.core.sync.sync_dispatcher import (
    SubmitResult,
    SyncSpec,
    get_dispatcher,
    submit_or_owe,
)
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import store
from app.connectors.sources.local_repo.connector import (
    LOCAL_REPO_CONNECTOR_NAME,
    REPO_KEY,
)
from app.core.org_context import MissingOrgContext, SystemContextNotAllowed, current_org_id
from app.utils.error_class import log_failure
from app.utils.request_deadline import code_graph_deadline_seconds
from app.utils.store_deadline import bounded
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import read_or_503

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

logger = logging.getLogger(__name__)

# The same ceiling as the Node API's JSON body limit. Enforced on the bytes that actually arrive, before FastAPI buffers or parses the body
# (a dependency runs after that), so a client that talks to this service directly cannot make it hold more than this per request.
MAX_BODY_BYTES = store.MAX_BODY_BYTES


class BodyLimit:
    """ASGI middleware: a request to /api/v1/local-repos whose body is over ``MAX_BODY_BYTES`` (declared, or counted as it streams) is a 413.

    The body is read here, at most ``MAX_BODY_BYTES`` of it, and handed on whole: the limit holds before the framework buffers or parses anything,
    with or without a Content-Length, and the most one request can make this service hold is the limit itself."""

    def __init__(self, app: Any) -> None:  # noqa: ANN401
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:  # noqa: ANN401
        if scope["type"] != "http" or not scope["path"].startswith("/api/v1/local-repos") or scope["method"] not in ("POST", "PUT"):
            await self.app(scope, receive, send)
            return
        scope.setdefault("state", {})["received_at"] = time.monotonic()  # a call's time budget runs from here, not from when its handler got a thread
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            await self._refuse(send)
            return
        chunks: list[bytes] = []
        seen = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            seen += len(message.get("body", b""))
            if seen > MAX_BODY_BYTES:
                await self._refuse(send)
                return
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()  # after the body: what the server says next (a disconnect)

        await self.app(scope, replay, send)

    @staticmethod
    async def _refuse(send: Any) -> None:  # noqa: ANN401
        body = json.dumps({"detail": {"reasonCode": "body_too_large", "message": f"A request body is at most {MAX_BODY_BYTES} bytes", "maxBodyBytes": MAX_BODY_BYTES}}).encode()
        await send({"type": "http.response.start", "status": 413, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


# How long a commit call waits for its build before it answers 202 (a quarter of the call budget below).
COMMIT_WAIT_SECONDS = float(os.environ.get("PIPESHUB_LOCAL_REPO_COMMIT_WAIT_SECONDS") or 15)
# How long a resumable manifest page may work before it returns what it has judged: half the gateway's 120 s timeout (local_repos.controller.ts).
CALL_BUDGET_SECONDS = float(os.environ.get("PIPESHUB_LOCAL_REPO_CALL_BUDGET_SECONDS") or 60)

UNREADABLE = {
    "reasonCode": "state_unreadable",
    "message": "This repository's stored state is damaged, so it was not read or changed. Delete it and push it again.",
}
NEWER_RELEASE = {
    "reasonCode": "state_newer_release",
    "message": "This repository was written by a newer release of the server (a rolling upgrade is probably under way), so it was not read or changed. Try again shortly.",
}


BUSY = {"reasonCode": "repository_busy", "message": "This repository is busy (another request is changing it); try again in a moment"}


def _graph_unavailable() -> HTTPException:
    """The one refusal for a graph read (the repository's connector, its failed files) that could not be answered just now: the same shape as the
    other refusals (``detail.reasonCode``), with ``Retry-After``, because a retry helps."""
    return HTTPException(status_code=503, headers={"Retry-After": "5"}, detail={
        "reasonCode": "graph_unavailable",
        "message": "The repository's connector or its failed files could not be read just now; try again in a moment"})


def _refusal(exc: store.StoreError) -> JSONResponse | None:
    """The answer for a repository whose stored state cannot be used, or that another request holds; None for any other store error."""
    if exc.reason == "repository_busy":
        return JSONResponse(status_code=503, headers={"Retry-After": "5"}, content={"detail": BUSY})  # the body ``_guarded`` gives
    if exc.reason == "state_unreadable":
        return JSONResponse(status_code=409, content={"detail": UNREADABLE, "error": {"reasonCode": UNREADABLE["reasonCode"], "message": UNREADABLE["message"]}})
    if exc.reason == "removal_incomplete":
        detail = {"reasonCode": "repository_deleting", "message": "This repository is being deleted"}
        return JSONResponse(status_code=409, content={"detail": detail, "error": detail})
    if exc.reason == "state_newer_release":
        return JSONResponse(status_code=503, headers={"Retry-After": "30"}, content={"detail": NEWER_RELEASE, "error": {"reasonCode": NEWER_RELEASE["reasonCode"], "message": NEWER_RELEASE["message"]}})
    return None


class _Refusing(APIRoute):
    """Every route of this router answers a repository whose stored state cannot be read with one refusal (409 ``state_unreadable``), whichever call
    found it, not a 500."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Any:  # noqa: ANN401
            try:
                return await handler(request)
            except store.StoreError as exc:
                answer = _refusal(exc)
                if answer is None:
                    raise
                return answer
            except sqlite3.DatabaseError as exc:  # a file that is not a database reached a read the store did not map: the same refusal, not a 500
                if type(exc) is not sqlite3.DatabaseError:  # IntegrityError, ProgrammingError, OperationalError: a defect or a busy store, not a damaged file
                    raise
                log_failure(logger, "local_repo.database_unreadable", exc, include_error_text=False, method=request.method, error_class="state_unreadable")
                return _refusal(store.StoreError("state_unreadable"))

        return guarded


router = APIRouter(prefix="/api/v1/local-repos", tags=["Local repositories"], route_class=_Refusing)
WRITE = Depends(require_scopes(OAuthScopes.CODE_WRITE))
READ = Depends(require_scopes(OAuthScopes.CODE_READ, OAuthScopes.CODE_WRITE))

# A coalesced sync is started again by a status poll, but not more often than this.
REKICK_AFTER_MS = 20_000
# A commit that is still not synced this long after it was made, with no sync running, is reported as stuck instead of syncing for ever.
STUCK_AFTER_MS = 120_000
# At most this many failed files are named in a status; ``indexing.failed`` still counts them all.
FAILED_FILES_SHOWN = 50
# Registrations of one user queue here, in order, and then take store.registration_lock, which holds across processes: the repository count is
# checked, then spent, and a registration under way is not removed.
# Weak: a queue goes when its last holder or waiter has, so none outlives the event loop it was waited on, and users do not pile up.
_user_register_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()


class _Turn:
    """A registration's turn: what is left of its wait, and the removal of what stood under its key."""

    def __init__(self, repo: store.Repo) -> None:
        self.repo, self.deadline, self.removed = repo, time.monotonic() + store.REGISTRATION_LOCK_WAIT_SECONDS, False

    async def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """A store call of this turn. A repository lock it needs is waited for, as a writer waits, only as long as the turn's own wait has left: the
        user's other registrations wait behind this one."""
        return await store.finish_in_thread(store.waiting_until, self.deadline, fn, *args, **kwargs)

    async def remove(self, fn: Callable[..., bool], *args: Any) -> None:  # noqa: ANN401
        """Run ``fn``, a removal of the repository. Its lock is waited for only as long as the turn's own wait has left: the user's other
        registrations wait behind this one."""

        def removal(*given: Any) -> bool:  # noqa: ANN401
            out = fn(*given)
            self.removed = self.removed or out  # noted in the thread that did it: a cancelled registration never sees the answer
            return out

        while await store.finish_in_thread(store.remove_if_free, self.repo, removal, *args) is None:
            if time.monotonic() >= self.deadline:
                raise store.StoreError("repository_busy")
            await asyncio.sleep(0.05)


@contextlib.asynccontextmanager
async def _registering(org_id: str, user_id: str, repo: store.Repo) -> AsyncIterator[_Turn]:
    """The user's turn to register; ``StoreError('repository_busy')`` when it does not come within one wait, both locks together."""
    turn = _Turn(repo)
    queue = _user_register_locks.setdefault((org_id, user_id), asyncio.Lock())
    try:
        async with asyncio.timeout(store.REGISTRATION_LOCK_WAIT_SECONDS):
            await queue.acquire()
    except TimeoutError:
        raise store.StoreError("repository_busy") from None
    try:
        async with store.registration_lock(repo.dir.parent, turn.deadline - time.monotonic()):
            yield turn
    finally:
        queue.release()
        if turn.removed:  # its bytes, when the removal found the store's lock busy: waited for with the user's locks released
            await store.finish_in_thread(repo.forget_removed)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a field this contract does not name (a path, say) is refused, not ignored


class RegisterBody(_Body):
    name: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^[^<>]*$")

    @field_validator("name")
    @classmethod
    def _no_format_characters(cls, value: str | None) -> str | None:
        # Bidi overrides and other format characters (category Cf) make a name read as another one in a list.
        if value is not None and any(unicodedata.category(c) == "Cf" or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("a name has no control or format characters")
        return value


class ManifestFile(_Body):
    path: str
    sha256: str
    size: int


class ManifestBody(_Body):
    files: list[ManifestFile] = Field(default_factory=list)
    complete: bool = False
    # A client that sends only part of what it has, and can send the rest again (see ``processed`` in the reply), lets the server stop at its time
    # budget instead of working past the gateway's timeout. Without it a page is always judged whole, as before.
    resumable: bool = False
    deleted: list[str] = Field(default_factory=list, max_length=store.MAX_BODY_BYTES // store.ENTRY_BYTES)  # the exact cap is the repository's maxManifestEntries, checked in the route


class CommitBody(_Body):
    # What the client left out before sending, by reason (a count per reason, nothing about the files).
    excluded: dict[str, int] = Field(default_factory=dict, max_length=20)


class UploadFile(_Body):
    path: str
    sha256: str
    content: str


class UploadBody(_Body):
    files: list[UploadFile]


def _caller(request: Request) -> tuple[str, str]:
    """The org and user of the authenticated request. The org is the one the auth layer bound for this request (from the verified token,
    never from anything the client sent), read from the ambient context like every other route."""
    try:
        org_id = current_org_id()
    except (MissingOrgContext, SystemContextNotAllowed) as exc:
        raise HTTPException(status_code=401, detail="User not authenticated") from exc
    user_id = (getattr(request.state, "user", None) or {}).get("userId")
    if not user_id:
        raise HTTPException(status_code=401, detail="User not authenticated")
    return org_id, user_id


def _repo(request: Request, key: str) -> store.Repo:
    org_id, user_id = _caller(request)
    try:
        return store.Repo(org_id, user_id, key)
    except store.StoreError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid repository key ({exc.reason}): use 8-64 letters, digits, - or _") from exc


async def _existing(request: Request, key: str) -> store.Repo:
    """The caller's repository, or 404: one a connected app's limit leaves out answers as one that does not exist."""
    repo = _repo(request, key)
    if not repo.exists() or await _outside_limit(repo, await _connectors_in_limit(request)):
        raise HTTPException(status_code=404, detail="Repository not found")
    return repo


def _as_json_request(request: Request, payload: dict[str, Any]) -> Request:
    """The same authenticated request, carrying ``payload`` as its JSON body, for the connector routes this module drives."""
    body, sent = json.dumps(payload).encode(), False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(request.scope, receive)


async def _instance(request: Request, connector_id: str | None) -> dict[str, Any] | None:
    """The caller's connector instance, or None when it is confirmed not to exist (never made, or already deleted).

    The registry answers None for a read error as well as for a missing connector, and acting on that would re-create or skip deleting a
    connector that is there. So a None is checked against the graph: a lookup that fails, or a connector that exists but was not returned, is a
    503, never "absent"."""
    if not connector_id:
        return None
    org_id, user_id = _caller(request)
    unavailable = _graph_unavailable()
    try:
        found = await request.app.state.connector_registry.get_connector_instance(
            connector_id=connector_id, user_id=user_id, org_id=org_id, is_admin=False)
        if found is not None:
            return found
        stored = await request.app.state.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
    except Exception as exc:
        log_failure(logger, "local_repo.connector_unreadable", exc, include_error_text=False, level=logging.WARNING, connector_id=connector_id)
        raise unavailable from exc
    if stored is None:
        return None
    logger.warning("local repo: connector %s exists but the registry did not return it", connector_id)
    raise unavailable


async def _guarded(fn: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
    """Run a store call in a thread; a repository that another process holds is a 503 the client retries, not a 500."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except store.StoreError as exc:
        if exc.reason == "repository_busy":
            raise HTTPException(status_code=503, headers={"Retry-After": "5"}, detail=BUSY) from exc
        raise
    except FileNotFoundError as exc:  # the repository was removed while the call ran
        raise HTTPException(status_code=404, detail="Repository not found") from exc
    except OSError as exc:
        if exc.errno == errno.ENOSPC:  # the volume filled: a refusal the client can show, not a 500
            raise HTTPException(status_code=507, detail={"reasonCode": "disk_full", "message": "The server's disk is full; the repository was not changed"}) from exc
        raise
    except sqlite3.OperationalError as exc:
        if "full" in str(exc).lower():
            raise HTTPException(status_code=507, detail={"reasonCode": "disk_full", "message": "The server's disk is full; the repository was not changed"}) from exc
        raise


async def _kick(request: Request, repo: store.Repo, connector_id: str, incarnation: str | None = None) -> None:
    await _kick_org(_caller(request)[0], request.app.state.graph_provider, repo, connector_id, incarnation)


async def _kick_org(org_id: str, graph: Any, repo: store.Repo, connector_id: str, incarnation: str | None = None) -> None:  # noqa: ANN401
    """Start a sync of ``connector_id``, or have the one running followed by another, and stamp the kick. The stamp lands only on that
    connector's repository and, with ``incarnation``, only on that one, never on one registered again under the key."""
    dispatcher = get_dispatcher()
    if dispatcher is None:
        return  # a status poll starts it once there is one
    try:
        result = await submit_or_owe(dispatcher, graph, SyncSpec(connector_id=connector_id, connector_name=LOCAL_REPO_CONNECTOR_NAME, org_id=org_id))
    except Exception as exc:
        # The files are published, so the push is not reported as failed. Without a stamp the next status poll starts the sync.
        log_failure(logger, "local_repo.kick_failed", exc, include_error_text=False, level=logging.WARNING, connector_id=connector_id)
        return
    if result is SubmitResult.FAILED:
        return  # not queued (the dispatcher logged why): unstamped, for the next status poll to start it
    # The sync is started whatever happens to the stamp, which only spaces out the status poll's restarts: a stamp that fails costs at most an
    # early restart, and must not report the started sync as refused.
    try:
        # not save_meta: a repository deleted meanwhile stays deleted
        await asyncio.to_thread(repo.update_meta, incarnation=incarnation, only_connector_id=connector_id, kickedAt=get_epoch_timestamp_in_ms())
    except Exception as exc:
        log_failure(logger, "local_repo.kick_stamp_failed", exc, include_error_text=False, level=logging.WARNING, connector_id=connector_id)


class _Kick:
    """One sync start for one commit request: whichever of the request (the build was done in time) and the build's thread (it was not) gets there
    first starts it, so the connector is not asked twice."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed = False

    def claim(self) -> bool:
        with self._lock:
            taken, self._claimed = self._claimed, True
            return not taken


def _kick_when_published(org_id: str, graph: Any, repo: store.Repo, loop: asyncio.AbstractEventLoop, once: _Kick,  # noqa: ANN401
                         incarnation: str | None = None) -> Callable[[], None]:
    """What the build's thread runs once it has published: the sync is started from here, so a push that was answered before its build finished (a large
    repository) does not wait for a status poll or the schedule. The thread hands the work to the service's own loop."""
    def kick() -> None:
        # The connector of the repository that published: one registered under the key since then is not kicked by this push.
        connector_id = (repo.meta_of(incarnation) or {}).get("connectorId")
        if not connector_id or loop.is_closed() or not once.claim():
            return
        asyncio.run_coroutine_threadsafe(_kick_org(org_id, graph, repo, connector_id, incarnation), loop).result(timeout=60)

    return kick


async def _status(request: Request, repo: store.Repo, *, with_limits: bool = False, failed_files: bool = False,
                  incarnation: str | None = None) -> dict[str, Any]:
    """The repository's status; with ``incarnation``, of that repository only (404 once another stands under the key, which is not kicked). ``commit`` is the state of the build that publishes the pushed files; while one is pending or has failed the
    legacy ``state`` says so (``syncing``, ``failed``), never ``ready`` or ``stuck``, so a client that polls ``state`` keeps polling."""
    # The build's progress is read first: a build that publishes while the sync's state is being computed leaves the commit still pending here,
    # so the answer is never "ready" for the generation before the one just published.
    commit = await _guarded(repo.commit_status) if incarnation is None else await _guarded(repo.commit_status_of, incarnation)
    out = await _status_of_sync(request, repo, with_limits=with_limits, failed_files=failed_files, incarnation=incarnation)
    out["commit"] = commit
    if commit["epoch"] > commit["committedEpoch"]:
        if commit["state"] == "failed":
            out["state"], out["error"] = "failed", f"publishing the pushed files failed ({commit['reason']}); commit again"
        else:
            out["state"] = "syncing"
            out.pop("error", None)
    # A connector id is never used twice: still inside the limit here means that everything above was read from the repository the caller may see.
    limit = connection_limit(request.state.user)
    if limit is not None and await _outside_limit(repo, frozenset(limit.get("apps") or ())):
        raise HTTPException(status_code=404, detail="Repository not found")
    return out


async def _status_of_sync(request: Request, repo: store.Repo, *, with_limits: bool = False, failed_files: bool = False,
                          incarnation: str | None = None) -> dict[str, Any]:
    org_id, user_id = _caller(request)
    meta = await _guarded(repo.meta) if incarnation is None else await _guarded(repo.meta_of, incarnation)
    if meta is None or connector_outside_connection(request, str(meta.get("connectorId") or "")):  # the key may be another repository's by now
        raise HTTPException(status_code=404, detail="Repository not found")
    file_count = await _guarded(repo.file_count)
    generation, committed_at = int(meta.get("generation", 0)), int(meta.get("committedAt", 0))
    out: dict[str, Any] = {
        "repoKey": repo.key, "name": meta.get("name"), "connectorId": meta.get("connectorId"), "generation": generation,
        "files": file_count, "lastCommitAt": committed_at or None,
    }
    if with_limits:
        out["limits"] = {**repo.limits, **await _guarded(repo.transport_limits, CALL_BUDGET_SECONDS)}
        out["budget"] = (await _guarded(repo.budget)).to_json()
    instance = await _instance(request, meta.get("connectorId"))
    if instance is None:
        out.update(state="empty" if generation == 0 else "syncing", syncedGeneration=0)
        return out
    started = int(instance.get("lastSyncStartedAtTimestamp") or 0)
    outcome = instance.get("lastSyncOutcome")
    finished = int(instance.get("lastSyncFinishedAtTimestamp") or 0)
    # lastSyncOutcome is the last run that *ended*: while this commit's run is going, it is still the previous run's.
    # So the run counts only once it has both started after the commit and finished after it started.
    covers_commit = committed_at > 0 and started >= committed_at and finished >= started
    synced = covers_commit and outcome in ("succeeded", "partial")
    out["syncedGeneration"] = generation if synced else int(meta.get("syncedGeneration", 0))
    if generation == 0:
        out["state"] = "empty"
    elif covers_commit and outcome == "failed":
        out["state"] = "failed"
        out["error"] = "the last sync of this repository failed"
    elif not synced:
        out["state"] = "syncing"
        dispatcher = get_dispatcher()
        running = dispatcher is not None and await dispatcher.is_running(meta["connectorId"])
        now = get_epoch_timestamp_in_ms()
        if now - int(meta.get("kickedAt", 0)) > REKICK_AFTER_MS and not running:
            await _kick(request, repo, meta["connectorId"], incarnation)
        if not running and now - committed_at > STUCK_AFTER_MS:
            out["state"] = "stuck"
            out["error"] = "the sync of this repository did not start; the files are stored. Check that the connectors service is running, then commit again."
    else:
        # Files the sync left out on purpose (a generator's header, say) never get a record: they are not "pushed and not yet visible".
        left_out = meta.get("excludedFiles") or {}
        awaiting = await _guarded(lambda: sum(1 for path in repo.iter_paths() if scan.safe_name(path) not in left_out))
        out.update(await _indexing(request, org_id, user_id, meta["connectorId"], int(meta.get("codeChangedAt", 0)), awaiting,
                                   failed_files=failed_files))
        excluded: dict[str, int] = dict(meta.get("clientExcluded") or {})
        for why in (meta.get("excludedFiles") or {}).values():
            excluded[why] = excluded.get(why, 0) + 1
        if excluded:
            out["indexing"]["excluded"] = excluded  # files that were left out altogether (stored nowhere), by reason
    return out


async def _indexing(request: Request, org_id: str, user_id: str, connector_id: str, code_changed_at: int = 0, files_pushed: int = 0,
                    *, failed_files: bool = False) -> dict[str, Any]:
    graph = request.app.state.graph_provider
    result = await graph.get_connector_stats(org_id, connector_id)
    if not result.get("success"):  # the providers answer a failed read with success False (logged there): an outage, never zero records
        raise _graph_unavailable()
    stats = result.get("data") or {}
    by = (stats.get("stats") or {}).get("indexingStatus") or {}
    total = int((stats.get("stats") or {}).get("total") or 0)
    counts = {"total": total, "notStarted": by.get("NOT_STARTED", 0), "queued": by.get("QUEUED", 0),
              "inProgress": by.get("IN_PROGRESS", 0), "completed": by.get("COMPLETED", 0), "failed": by.get("FAILED", 0)}
    counts["skipped"] = max(0, total - sum(counts[k] for k in ("notStarted", "queued", "inProgress", "completed", "failed")))
    # One file that cannot be processed (a corrupt image, say) must not fail the repository (it is failed only when nothing was indexed).
    state = ("failed" if counts["failed"] and not counts["completed"] and not (counts["notStarted"] + counts["queued"] + counts["inProgress"])
             else "indexing" if counts["notStarted"] + counts["queued"] + counts["inProgress"] else "ready")
    out: dict[str, Any] = {"indexing": counts}
    if state == "ready" and counts["completed"] and CODE_GRAPH_ENABLED:  # with the kill switch off no graph is built, so none is waited for
        graph_state, built_at = await _graph_status(graph, org_id, user_id, connector_id)
        out["codeGraph"] = graph_state
        if graph_state in ("never_built", "building", "waiting_on_indexing", "retrying", "stale", "unknown",
                           "waiting_on_memory", "deferred_disk"):
            state = "indexing"
        elif graph_state in ("failed", "too_large"):
            state = "failed"
        elif graph_state == "partial":
            # Built except for some files, which a later build covers: ready, as a repository with failed files is, and the note says so
            # (waiting would never end for a file no build can read).
            out["note"] = "Part of the code graph is not built yet; links through some files may be missing until it is."
            if code_changed_at > (built_at or 0):
                await _ask_for_owed_build(graph, org_id, user_id, connector_id)  # as below; the repository stays ready
        elif graph_state == "ready" and code_changed_at > (built_at or 0):
            # built_at is when the last build STARTED (the code graph's lastEdgeBuildAt): a build that began before the last upload cannot have
            # seen it, however late it finished.
            # Every record is done, but the last build predates the files pushed since. A build is asked for only when a record of the repository
            # finishes indexing, so a commit that changed code the sync then wrote no record for (bytes it already held) is owed one nobody asks
            # for: ask here. The mark makes the graph pending, so the next poll does not ask again, and the reconciler starts the build.
            await _ask_for_owed_build(graph, org_id, user_id, connector_id)
            out["codeGraph"], state = "stale", "indexing"
    if state == "ready" and files_pushed and not total:
        state = "indexing"  # records of the synced files are not visible yet: never "ready" with nothing to read
    if state == "ready" and counts["failed"]:
        # FAILED is an outcome (retries happen before it; only "Reindex failed" reopens it), so it cannot hold the
        # repository short of ready: the note says what is missing.
        out["note"] = ((out["note"] + " " if out.get("note") else "") + f"{counts['failed']} file(s) could not be indexed: one never indexed cannot be searched, one indexed before "
                       "may still serve its earlier copy. "
                       f"GET /local-repos/{{repoKey}} lists up to {FAILED_FILES_SHOWN} in failedFiles with the reason.")
    if failed_files and counts["failed"]:
        # Only on the one repo's GET: the read is not served by an index on every store, so the list and the PUT answers,
        # which clients poll, do not pay for it. raise_on_error and read_or_503: an unreadable graph is a 503, never "no
        # failed files". ``reason`` is the record's stored reason, which some stages fill with the error's own text.
        try:
            rows = await read_or_503(graph.get_documents_paginated(
                CollectionNames.RECORDS.value, limit=FAILED_FILES_SHOWN, sort_field="externalRecordId", raise_on_error=True,
                filters={"orgId": org_id, "connectorId": connector_id, "indexingStatus": ProgressStatus.FAILED.value},
                conditions=[Cond("isDeleted", NOT_TRUE)],  # as indexing.failed: a soft-deleted failure is not counted, so not listed
                return_fields=["externalRecordId", "reason"]))
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            raise _graph_unavailable() from exc  # the shared helper's string detail becomes this API's one refusal shape
        out["failedFiles"] = [{"path": _repo_path(r.get("externalRecordId")), "reason": r.get("reason")} for r in rows]
    out["state"] = state
    return out


def _repo_path(external_id: str | None) -> str | None:
    """The file's path as the client pushed it: a stored id is ``scan.safe_name``-encoded (``%`` is ``%25``). A name that
    is not valid UTF-8 cannot come back as JSON text, so it keeps its stored form."""
    if external_id is None:
        return None
    path = scan.decode_name(external_id)
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return external_id
    return path


async def _graph_status(graph: Any, org_id: str, user_id: str, connector_id: str) -> tuple[str, int | None]:  # noqa: ANN401
    """The code graph's status for this connector's repository, and when it was last built."""
    from app.agents.actions.code_graph.repos import list_code_repos
    from app.modules.code_graph.build_state import BuildStateStore, graph_status

    try:
        repos = [r for r in await list_code_repos(graph, org_id, user_id) if r.connector_id == connector_id]  # the list holds only repos with a readable code file
        if not repos:
            return "no_code", None  # no readable code file: nothing for a graph to be built from
        state = await BuildStateStore(graph).read(org_id, repos[0].group_id)
        # A build that found nothing new keeps the watermark (last_build) but has still seen the code pushed before it began.
        seen = max((t for t in (state.last_build, state.last_check) if t is not None), default=None) if state else None
        return graph_status(state).value, seen
    except Exception as exc:
        log_failure(logger, "local_repo.graph_status_unreadable", exc, include_error_text=False, level=logging.WARNING, connector_id=connector_id)
        return "unknown", None


async def _ask_for_owed_build(graph: Any, org_id: str, user_id: str, connector_id: str) -> None:  # noqa: ANN401
    """Mark this connector's code graph as owed a build. A failure is logged and left to the next status read."""
    from app.agents.actions.code_graph.repos import list_code_repos
    from app.modules.code_graph.build_state import BuildStateStore

    try:
        for code_repo in await list_code_repos(graph, org_id, user_id):
            if code_repo.connector_id == connector_id:
                store, now_ms = BuildStateStore(graph), get_epoch_timestamp_in_ms()
                state = await store.read(org_id, code_repo.group_id)
                # A partial graph reads the same while owed, so every poll gets here: refreshing a mark, even a stale one, would keep the
                # reconciler (which starts a request only once it is past the in-flight window) from ever claiming it.
                if state is None or not state.pending:
                    await store.mark_requested(org_id, connector_id, code_repo.group_id, now_ms)
                return
    except Exception as exc:
        log_failure(logger, "local_repo.graph_build_request_failed", exc, include_error_text=False, level=logging.WARNING, connector_id=connector_id)


async def _discard_connector(connector_id: str, request: Request, graph: Any) -> None:  # noqa: ANN401
    """Delete a connector a registration made and could not keep. A failure to delete it does not replace the registration's own answer."""
    try:
        await delete_connector_instance(connector_id, request, graph)
    except Exception as exc:
        log_failure(logger, "local_repo.connector_not_discarded", exc, include_error_text=False, level=logging.WARNING, connector_id=connector_id)


# --------------------------------------------------------------------------------------------- calls
@router.put("/{repo_key}", dependencies=[WRITE])
async def register(request: Request, repo_key: str, body: RegisterBody | None = None) -> JSONResponse:
    repo = _repo(request, repo_key)
    org_id, user_id = _caller(request)
    visible = await _connectors_in_limit(request)
    if await _outside_limit(repo, visible):  # a new repository, or one the limit leaves out: one answer for both
        await refuse_new_source_with_connection_limit(request)
    name = (body.name if body and body.name else None) or "local-repository"
    # Connector names are unique per user; two clones with one folder name must both register.
    instance_name = f"{name} [{hashlib.sha256(repo_key.encode()).hexdigest()[:10]}]"  # of the whole key: keys may share a prefix
    async with _registering(org_id, user_id, repo) as turn:
        try:
            meta = await asyncio.to_thread(repo.meta)
        except FileNotFoundError:
            meta = {}  # what a removal left: no marker, and its database is not read (the connector it named is in ``.removing``)
        if visible is not None and meta.get("connectorId") not in visible:  # removed, or registered again, while this call waited for the locks
            await refuse_new_source_with_connection_limit(request)
        if repo.exists():
            await _guarded(store.waiting_until, turn.deadline, repo.file_count)  # a repository whose state cannot be used is refused before anything is created or turned on
        graph = await get_graph_provider(request)
        try:
            leftover = await asyncio.to_thread(repo.leftover)  # the folder a removal that failed after taking its marker left
        except OSError as exc:  # a folder that cannot be listed: what is in it is not adopted
            raise HTTPException(status_code=500, detail="The repository's folder on the server could not be read") from exc
        instance = await _instance(request, meta.get("connectorId") or (await asyncio.to_thread(repo.removal_connector_id) if leftover else None))
        if instance is not None and (instance.get("status") == "DELETING" or leftover):
            raise HTTPException(status_code=409, detail={"reasonCode": "repository_deleting", "message": "This repository is being deleted"})
        if leftover:
            try:
                await turn.remove(repo.clear_leftover)  # no connector is removing it: known garbage, taken under the repository lock before the new one is made
            except store.StoreError as exc:
                if exc.reason != "remove_failed":
                    raise
                raise HTTPException(status_code=500, detail="The files of an earlier removal of this repository could not be removed from the server") from exc
        created = instance is None
        if created:  # a repository the limit names whose connector is gone: the connector made for it would be a new one
            await refuse_new_source_with_connection_limit(request)
        if created and meta.get("connectorId"):
            # Its connector was deleted and the clean-up has not removed the files yet. They are that connector's: the new one starts empty.
            try:
                await turn.remove(repo.destroy, meta["connectorId"])
            except store.StoreError as exc:
                if exc.reason != "remove_failed":
                    raise
                raise HTTPException(status_code=500, detail="The files of an earlier registration of this repository could not be removed from the server") from exc
        if created and not repo.exists() and await asyncio.to_thread(repo.user_repos) >= repo.limits["maxReposPerUser"]:
            raise HTTPException(status_code=409, detail={"reasonCode": "repository_limit", "limit": repo.limits["maxReposPerUser"],
                                                         "message": f"You already have {repo.limits['maxReposPerUser']} repositories on this server, the most one person may keep. Remove one first."})
        if created:
            await turn.run(repo.save_meta, name=name, connectorId=None)
            made = await create_connector_instance(_as_json_request(request, {
                K.CONNECTOR_TYPE: LOCAL_REPO_CONNECTOR_NAME, K.INSTANCE_NAME: instance_name, K.SCOPE: "personal",
                K.CONFIG: {"auth": {}, "sync": {"selectedStrategy": "SCHEDULED", "customValues": {REPO_KEY: repo_key}}},
            }), graph)
            connector_id = made["connector"]["connectorId"]
            try:
                recorded = await store.finish_in_thread(repo.update_meta, connectorId=connector_id)
            except Exception:  # no marker names the connector just made: left in place, its name would refuse the retry
                await _discard_connector(connector_id, request, graph)
                raise
            if not recorded:  # deleted while it was being registered: the connector just made has no repository, so it goes too
                await _discard_connector(connector_id, request, graph)
                raise HTTPException(status_code=404, detail="Repository not found")
            await toggle_connector_instance(connector_id, _as_json_request(request, {"type": "sync"}), graph)
        elif not instance.get("isActive"):  # an earlier register created it but could not turn it on
            await toggle_connector_instance(meta["connectorId"], _as_json_request(request, {"type": "sync"}), graph)
        if not created and meta.get("name") != name and body and body.name:
            # The repository first: one registered again under the key meanwhile refuses it, and then the connector is not renamed either.
            if not await turn.run(repo.update_meta, only_connector_id=meta["connectorId"], name=name):
                raise HTTPException(status_code=404, detail="Repository not found")
            try:
                await update_connector_instance_name(meta["connectorId"], _as_json_request(request, {"instanceName": instance_name}), graph)
            except BaseException:  # the old name again, so the next register sees a change and repeats the rename
                await store.finish_in_thread(repo.update_meta, only_connector_id=meta["connectorId"], name=meta.get("name"))
                raise
    return JSONResponse(status_code=201 if created else 200, content={**await _status(request, repo, with_limits=True), "created": created})


@router.post("/{repo_key}/manifest", dependencies=[WRITE])
async def manifest(request: Request, repo_key: str, body: ManifestBody) -> dict[str, Any]:
    repo = await _existing(request, repo_key)
    if len(body.files) > repo.limits["maxManifestEntries"]:
        raise HTTPException(status_code=413, detail={"reasonCode": "too_many_entries", "limit": repo.limits["maxManifestEntries"],
                                                     "message": f"At most {repo.limits['maxManifestEntries']} manifest entries per call"})
    if len(body.deleted) > repo.limits["maxManifestEntries"]:
        raise HTTPException(status_code=413, detail={"reasonCode": "too_many_entries", "limit": repo.limits["maxManifestEntries"],
                                                     "message": f"At most {repo.limits['maxManifestEntries']} deleted paths per call"})
    started = getattr(request.state, "received_at", None) or time.monotonic()  # when the request arrived: the body read and any queueing count
    deadline = started + CALL_BUDGET_SECONDS if body.resumable and not body.complete else None
    diff = await _guarded(repo.diff, [f.model_dump() for f in body.files], body.complete, body.deleted, deadline=deadline)
    return {"upload": diff.upload, "deleted": diff.deleted, "unchanged": diff.unchanged, "rejected": diff.rejected,
            "processed": diff.processed, "deletedProcessed": diff.deleted_processed}


@router.put("/{repo_key}/files", dependencies=[WRITE])
async def upload(request: Request, repo_key: str, body: UploadBody) -> dict[str, Any]:
    repo = await _existing(request, repo_key)
    lim = repo.limits
    size = sum(len(f.content.encode("utf-8", "replace")) for f in body.files)
    # One file may be as large as the body allows (a data file that no parser limits); a batch of several is held to the batching advice.
    if len(body.files) > lim["maxBatchFiles"] or (len(body.files) > 1 and size > lim["maxBatchBytes"]):
        raise HTTPException(status_code=413, detail={"reasonCode": "batch_too_large", "maxBatchFiles": lim["maxBatchFiles"], "maxBatchBytes": lim["maxBatchBytes"],
                                                     "message": f"At most {lim['maxBatchFiles']} files and {lim['maxBatchBytes']} bytes per call (one file may be larger)"})
    stored, rejected = await _guarded(repo.store, [f.model_dump() for f in body.files])
    if any(r["reason"] == "user_quota" for r in rejected):
        # What was within the quota is stored; the rest is refused with a code the client can show.
        return JSONResponse(status_code=413, content={
            "detail": f"This would take your repositories past {lim['maxUserBytes']} bytes on this server, the most one person may keep. Remove a repository first.",
            "stored": stored, "rejected": rejected})
    return {"stored": stored, "rejected": rejected}


@router.post("/{repo_key}/commit", dependencies=[WRITE])
async def commit(request: Request, repo_key: str, body: CommitBody | None = None) -> JSONResponse:
    repo = await _existing(request, repo_key)
    org_id, _ = _caller(request)
    once = _Kick()
    # The repository this call commits: one removed and registered again under the key meanwhile is another, and this call answers 404 rather
    # than queue a commit on it, write its counts on it, take its epochs for this push's publication, kick its connector or report its status.
    incarnation = await _guarded(repo.ensure_incarnation)
    status = await _guarded(repo.request_commit, _kick_when_published(org_id, request.app.state.graph_provider, repo, asyncio.get_running_loop(), once, incarnation),
                            incarnation=incarnation)
    # A small repository is published before this call returns; a large one is not waited for (the proxy times out at 120 s): the reply carries
    # the epoch and the client polls ``commit`` in the status until ``committedEpoch`` reaches it.
    try:
        await asyncio.to_thread(repo.wait_commit, status["requestedEpoch"], COMMIT_WAIT_SECONDS, incarnation)  # this call's own epoch, not a later one another commit queued
    except Exception:  # the failure is in the status; this reply says the commit was accepted (the build has logged it once, with its trace)
        logger.info("local repo: the commit of %s did not finish while this call waited; the status says why", repo.key)
    reasons = {k[:40]: min(v, 10_000_000) for k, v in (body.excluded if body else {}).items() if v > 0}
    # not save_meta: a repository deleted while the commit waited stays deleted
    # Every store call from here goes through _guarded: a repository another process holds is the retryable 503 and one removed meanwhile the 404,
    # never a 500 for a commit whose build was already queued.
    if not await _guarded(repo.update_meta, incarnation=incarnation, only_connector_id=repo.only_connector_id, clientExcluded=reasons):
        raise HTTPException(status_code=404, detail="Repository not found")
    meta = await _guarded(repo.meta_of, incarnation)
    if meta is None or connector_outside_connection(request, str(meta.get("connectorId") or "")):
        raise HTTPException(status_code=404, detail="Repository not found")
    published = (await _guarded(repo.commit_status_of, incarnation))["committedEpoch"] >= status["requestedEpoch"]
    if meta.get("connectorId") and published and once.claim():
        await _kick(request, repo, meta["connectorId"], incarnation)  # a build still running is picked up by the status poll once it has published
    reply = await _status(request, repo, incarnation=incarnation)
    if not await _guarded(repo.is_incarnation, incarnation):  # read after the status: a status read before a replacement is this repository's
        raise HTTPException(status_code=404, detail="Repository not found")
    return JSONResponse(status_code=202, content=reply)


async def _connectors_in_limit(request: Request) -> frozenset[str] | None:
    """The connectors a connected app's limit names whole, or None without a limit."""
    if connection_limit(request.state.user) is None:
        return None
    org_id, user_id = _caller(request)
    try:
        whole, _ = await connection_apps(request, request.app.state.graph_provider, org_id, user_id)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        raise _graph_unavailable() from exc  # the shared helper's string detail becomes this API's one refusal shape
    return whole


async def _outside_limit(repo: store.Repo, visible: frozenset[str] | None) -> bool:
    """Whether a limit hides the repository. Its status counts its whole connector, so only a limit that names that
    connector whole shows it. One inside the limit is bound to the connector checked: ``repo`` then changes nothing of a repository that
    another process or request registers under the key later (``store.Repo.only_connector_id``)."""
    if visible is None:
        return False
    # the connector is named by repo.json: no database is opened, so a damaged manifest cannot hide a repository from the limit's list
    try:
        connector_id = (await asyncio.to_thread(store.read_json_object, repo.dir / "repo.json")).get("connectorId")
    except store.StoreError:
        return True  # no connector can be named, so no limit names it
    if connector_id not in visible:
        return True
    repo.only_connector_id = connector_id
    return False


async def _within_deadline(work: Any) -> Any:  # noqa: ANN401
    """``work``'s answer, or the graph's 503 once it has run ``code_graph_deadline_seconds``: a hung store never raises.
    Only the reads: a register, push or commit is never cut part way."""
    seconds = code_graph_deadline_seconds()
    try:
        async with bounded(seconds) as guard:
            return await work
    except TimeoutError as exc:
        if not guard.expired():
            raise  # a step's own timeout, not the deadline
        log_failure(logger, "local_repo.graph_deadline_exceeded", exc, include_error_text=False, level=logging.WARNING,
                    deadline_s=seconds)
        raise _graph_unavailable() from None


@router.get("/{repo_key}", dependencies=[READ])
async def status(request: Request, repo_key: str) -> dict[str, Any]:
    return await _within_deadline(_status_read(request, repo_key))


async def _status_read(request: Request, repo_key: str) -> dict[str, Any]:
    repo = await _existing(request, repo_key)
    return await _status(request, repo, failed_files=True)


@router.get("", dependencies=[READ])
async def list_repos(request: Request) -> dict[str, Any]:
    return await _within_deadline(_list_repos(request))


async def _list_repos(request: Request) -> dict[str, Any]:
    org_id, user_id = _caller(request)
    root = store.store_base() / store._segment(org_id) / store._segment(user_id)

    def key_of(d: Any) -> str | None:  # noqa: ANN401
        try:
            return json.loads((d / "repo.json").read_text("utf-8")).get("repoKey") if (d / "repo.json").is_file() else None
        except (OSError, ValueError, AttributeError) as exc:
            log_failure(logger, "local_repo.repo_json_unreadable", exc, include_error_text=False, level=logging.WARNING)  # a folder not listed here: DELETE by key removes it; its path names the org and the user, so it is not logged
            return None

    keys = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            key = await asyncio.to_thread(key_of, d)
            if key:
                keys.append(key)
    visible = await _connectors_in_limit(request)
    checked = [repo for repo in (store.Repo(org_id, user_id, k) for k in keys) if not await _outside_limit(repo, visible)]
    repos = []
    for repo in checked:  # the checked object itself: it is bound to the connector the limit names
        k = repo.key
        try:
            repos.append(await _status(request, repo))
        except store.StoreError as exc:  # one repository that cannot be read does not hide the others
            if exc.reason == "state_unreadable":
                repos.append({"repoKey": k, "state": "unreadable", "error": UNREADABLE["message"], "reasonCode": UNREADABLE["reasonCode"]})
            elif exc.reason == "state_newer_release":
                repos.append({"repoKey": k, "state": "unreadable", "error": NEWER_RELEASE["message"], "reasonCode": NEWER_RELEASE["reasonCode"]})
            else:
                raise
        except HTTPException as exc:
            if exc.status_code == 503:  # busy (or the graph unreadable): this repository is marked with the code the single read would have given, the others are listed
                code = exc.detail.get("reasonCode", "repository_busy") if isinstance(exc.detail, dict) else "repository_busy"
                message = exc.detail.get("message") if isinstance(exc.detail, dict) else None
                repos.append({"repoKey": k, "state": "unavailable", "reasonCode": code,
                              "error": message or "This repository is busy (another request is changing it); try again in a moment"})
            elif exc.status_code != 404:  # removed while the list was read: gone from the list
                raise
    return {"repos": repos}


async def _remove_unclaimed(repo: store.Repo, repo_key: str) -> JSONResponse:
    """The DELETE of a key whose repository names no connector: decided under the repository lock, so a repository registered since is left."""
    try:
        await store.remove_under_registration_lock(repo, repo.remove_unclaimed)
    except store.StoreError as exc:
        if exc.reason == "repository_busy":
            raise  # nothing was changed: retry
        raise HTTPException(status_code=500, detail="The repository's files could not be removed from the server") from exc
    return JSONResponse(status_code=202, content={"repoKey": repo_key, "state": "deleting"})


@router.delete("/{repo_key}", dependencies=[Depends(require_scopes(OAuthScopes.CODE_WRITE))])
async def remove(request: Request, repo_key: str) -> JSONResponse:
    repo = _repo(request, repo_key)
    visible = await _connectors_in_limit(request)
    if await _outside_limit(repo, visible):
        raise HTTPException(status_code=404, detail="Repository not found")
    if not repo.exists():
        if visible is not None or not await asyncio.to_thread(repo.dir.exists):  # a leftover names no connector, so no limit names it
            raise HTTPException(status_code=404, detail="Repository not found")
        # a leftover with no repo.json (a removal or a creation that was cut off): there is nothing to name a connector, and the folder goes
        return await _remove_unclaimed(repo, repo_key)
    try:
        meta = await asyncio.to_thread(repo.meta)
    except FileNotFoundError:
        meta = {}  # removed since the look above: the folder goes, and no connector is named
    except store.StoreError as exc:
        if exc.reason not in ("state_unreadable", "state_newer_release"):
            raise
        try:  # a damaged repository can still be deleted: its connector from repo.json, no database read
            meta = await asyncio.to_thread(store.read_json_object, repo.dir / "repo.json")
        except store.StoreError:
            meta = {}  # repo.json itself cannot be read: the directory goes, and no connector can be named
    # From here on the call deletes this connector and its files only: the key may be registered again at any moment.
    connector_id = meta.get("connectorId")
    if visible is not None and connector_id not in visible:
        raise HTTPException(status_code=404, detail="Repository not found")
    if not connector_id:  # no marker by now, or one that names none: what is there goes only if no connector claims it when the lock is held
        return await _remove_unclaimed(repo, repo_key)
    accepted = JSONResponse(status_code=202, content={"repoKey": repo_key, "state": "deleting"})
    instance = await _instance(request, connector_id)
    deleting = instance is not None
    if deleting:
        # DELETING set by another request is not yet a deletion: it is cleared when that deletion is refused or cannot be recorded, and the
        # connector is kept. So its files are not touched here; the deletion removes them. The repeated DELETE is answered as the first was.
        if instance.get("status") == "DELETING":
            return accepted
        try:
            await delete_connector_instance(connector_id, request, await get_graph_provider(request))
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            current = await _instance(request, connector_id)  # another DELETE may have started it since the read above
            if current is None:
                deleting = False  # deleted meanwhile: the files go below, if the deletion left any
            elif current.get("status") != "DELETING":
                raise
            else:
                return accepted
    try:
        await store.remove_under_registration_lock(repo, repo.destroy, connector_id)
    except store.StoreError as exc:
        if exc.reason == "repository_busy":
            if not deleting:
                raise  # no connector's deletion will remove the files: retry
            return accepted  # the connector's deletion, started above, removes them
        raise HTTPException(status_code=500, detail="The repository was removed from the index, but its files could not be removed from the server") from exc
    return accepted
