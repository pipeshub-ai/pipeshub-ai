"""BoxDataSource: identity views, Box's own thread pool, and failures that keep Box's status.

The SDK client below the data source is a stand-in that answers each call with the identity the call was made
as; ``test_box_identity_isolation.py`` covers the same rules with the real SDK over a fake Box API.
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import inspect
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from box_sdk_gen.box.errors import BoxAPIError, RequestInfo, ResponseInfo
from box_sdk_gen.schemas.collaborations import Collaborations
from box_sdk_gen.schemas.events import Events
from box_sdk_gen.serialization.json import deserialize

from app.connectors.sources.box import governor
from app.connectors.sources.box.connector import BoxConnector
from app.connectors.sources.box.events import classify
from app.sources.client.box.box import (
    BoxResponse,
    IdentityUnusable,
    SignInRefused,
    seconds,
)
from app.sources.external.box.box import MAX_ATTEMPTS, BoxDataSource

SERVICE_ACCOUNT = "svc-1"


class Sdk:
    """A Box SDK client: each call answers with the As-User it was made with (None for the app)."""

    def __init__(self, as_user: str | None = None, me: Any = SimpleNamespace(id=SERVICE_ACCOUNT)) -> None:  # noqa: ANN401
        self.as_user = as_user
        self.views: list[str] = []
        self._me = me
        self.files = SimpleNamespace(get_file_by_id=lambda file_id, fields=None: {"id": file_id, "as_user": self.as_user})
        self.folders = SimpleNamespace(get_folder_items=lambda folder_id, **_: {"id": folder_id, "as_user": self.as_user})
        self.users = SimpleNamespace(get_user_me=self._get_me)

    def _get_me(self, **_: Any) -> Any:  # noqa: ANN401
        if isinstance(self._me, Exception):
            raise self._me
        return self._me

    def with_as_user_header(self, user_id: str) -> Sdk:
        self.views.append(user_id)
        return Sdk(user_id, self._me)


def holder(sdk: Sdk) -> Any:  # noqa: ANN401
    """What the client builder hands the data source: it gives back the SDK client it built."""
    return SimpleNamespace(get_client=lambda: SimpleNamespace(get_box_client=lambda: sdk))


class CountingPool(ThreadPoolExecutor):
    def __init__(self, max_workers: int = 4) -> None:
        super().__init__(max_workers=max_workers)
        self.given = 0

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self.given += 1
        return super().submit(fn, *args, **kwargs)


class RefusingPool(ThreadPoolExecutor):
    """Stands in for the event loop's default pool: Box work must never land there."""

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        raise AssertionError("a Box call ran on the event loop's default thread pool")


@pytest.fixture
def pool() -> Any:  # noqa: ANN401
    executor = CountingPool()
    yield executor
    executor.shutdown(wait=False)


class TestViews:
    async def test_for_user_returns_a_new_view_and_leaves_the_base_alone(self, pool) -> None:
        sdk = Sdk()
        base = BoxDataSource(holder(sdk), pool)

        view = base.for_user("u-1")

        assert view is not base and view.as_user == "u-1" and base.as_user is None
        assert (await view.files_get_file_by_id("f1")).data["as_user"] == "u-1"
        assert (await base.files_get_file_by_id("f1")).data["as_user"] is None
        # A view of a view is still the user it names; the base never changes.
        assert (await view.for_user("u-2").files_get_file_by_id("f1")).data["as_user"] == "u-2"
        assert (await base.files_get_file_by_id("f1")).data["as_user"] is None

    async def test_none_is_the_service_account(self, pool) -> None:
        sdk = Sdk()
        view = BoxDataSource(holder(sdk), pool).for_user(None)

        assert view.as_user is None
        assert (await view.folders_get_folder_items("0")).data["as_user"] is None
        assert sdk.views == []

    @pytest.mark.parametrize("bad", ["", "   ", 123])
    def test_an_empty_or_odd_id_is_refused(self, pool, bad) -> None:
        with pytest.raises(ValueError):
            BoxDataSource(holder(Sdk()), pool).for_user(bad)

    async def test_views_used_at_once_keep_their_identities(self, pool) -> None:
        base = BoxDataSource(holder(Sdk()), pool)
        views = [base, *(base.for_user(f"u-{n}") for n in range(4))]

        answers = await asyncio.gather(*(views[n % 5].files_get_file_by_id(f"f{n}") for n in range(200)))

        assert [a.data["as_user"] for a in answers] == [views[n % 5].as_user for n in range(200)]
        # Every call, as whichever identity, ran on the one pool the data source was given.
        assert pool.given >= 200

    async def test_own_id_uses_base_client(self, pool) -> None:
        sdk = Sdk()
        base = BoxDataSource(holder(sdk), pool)

        answer = await base.for_user(SERVICE_ACCOUNT).files_get_file_by_id("f1")

        # Box answers 403 to As-User with the caller's own id, so a view of the service account sends none.
        assert answer.data["as_user"] is None
        assert sdk.views == []
        assert (await base.for_user("u-1").files_get_file_by_id("f1")).data["as_user"] == "u-1"

    async def test_an_unknown_own_id_still_sends_as_user(self, pool) -> None:
        sdk = Sdk(me=RuntimeError("users/me failed"))
        base = BoxDataSource(holder(sdk), pool)

        answer = await base.for_user(SERVICE_ACCOUNT).files_get_file_by_id("f1")

        # Without its own id the view keeps the header: Box may refuse the call, but it never reads as the app.
        assert answer.data["as_user"] == SERVICE_ACCOUNT
        assert await base.service_account_id() is None


def box_error(status: int, headers: dict[str, str] | None = None) -> BoxAPIError:
    return BoxAPIError(
        request_info=RequestInfo("GET", "https://api.box.com/2.0/files/f1", {}, {"Authorization": "Bearer secret-token"}),
        response_info=ResponseInfo(status_code=status, headers=headers or {}, body={"code": "x", "message": "m"}),
        message=f"{status} m; Request ID: r1",
    )


def failing(error: Exception, calls: list[int]) -> Sdk:
    sdk = Sdk()

    def get_file_by_id(file_id: str, fields: Any = None) -> Any:  # noqa: ANN401
        calls.append(1)
        raise error

    sdk.files = SimpleNamespace(get_file_by_id=get_file_by_id)
    return sdk


class InstantClock(governor.SystemClock):
    """The governor's clock: a wait moves time on at once."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


@pytest.fixture(autouse=True)
def instant_governor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The governor every data source here builds paces on a clock that moves at once: these tests are about the
    calls, not their timing (test_box_governor.py times them)."""
    monkeypatch.setattr(governor, "default_clock", InstantClock)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The governor's pauses and backoffs, recorded and not slept; no jitter, so they are Box's numbers."""
    slept: list[float] = []

    async def wait(clock: Any, seconds: float, why: str) -> None:  # noqa: ANN401
        if why != "pace":
            slept.append(round(seconds, 6))
        await clock.sleep(seconds)

    monkeypatch.setattr(governor, "_sleep", wait)
    monkeypatch.setattr(governor, "default_clock", InstantClock)
    monkeypatch.setattr(governor, "PAUSE_JITTER", 0.0)
    monkeypatch.setattr(governor, "BACKOFF_JITTER", 0.0)
    return slept


@pytest.mark.parametrize(("value", "wait"), [
    ("7", 7.0), ("0", 0.0), (" 7 ", 7.0), (60, 60.0), ("1e9", 1e9),
    ("nan", None), ("NaN", None), ("inf", None), ("-inf", None), ("1e400", None), ("-1", None), ("-0.5", None),
    ("soon", None), ("Wed, 21 Oct 2015 07:28:00 GMT", None), ("", None), (None, None),
])
def test_a_retry_after_is_a_finite_non_negative_number_of_seconds(value: Any, wait: float | None) -> None:  # noqa: ANN401
    assert seconds(value) == wait


class TestErrorStatus:
    @pytest.mark.parametrize("status", [403, 404])
    async def test_error_status(self, pool, waits, status) -> None:
        calls: list[int] = []
        answer = await BoxDataSource(holder(failing(box_error(status), calls)), pool).files_get_file_by_id("f1")

        assert (answer.success, answer.status, answer.retry_after, answer.identity_unusable) == (False, status, None, False)
        assert "secret-token" not in (answer.error or "")
        assert BoxConnector._is_final_answer(answer) is True
        assert calls == [1] and waits == []

    async def test_a_429_is_waited_out_on_the_event_loop_with_box_s_retry_after(self, pool, waits) -> None:
        """The governor pauses the identity for Box's Retry-After and tries again, five times in all (Box's advice)."""
        calls: list[int] = []
        # Box's header, in the case Box sends: v10 reads response headers without regard to case.
        error = box_error(429, {"retry-after": "30"})
        answer = await BoxDataSource(holder(failing(error, calls)), pool).files_get_file_by_id("f1")

        assert (answer.status, answer.retry_after) == (429, 30.0)
        assert len(calls) == MAX_ATTEMPTS and waits == [30.0] * (MAX_ATTEMPTS - 1)
        assert BoxConnector._is_final_answer(answer) is False

    async def test_a_server_error_is_retried_with_a_backoff(self, pool, waits) -> None:
        """The governor's backoffs: 1, 4 and 16 s, then Box's answer goes back."""
        calls: list[int] = []
        answer = await BoxDataSource(holder(failing(box_error(503), calls)), pool).files_get_file_by_id("f1")

        assert answer.status == 503 and len(calls) == len(governor.SERVER_BACKOFF) + 1
        assert waits == list(governor.SERVER_BACKOFF)

    @pytest.mark.parametrize("status", [429, 503])
    async def test_a_box_failure_reaches_the_governor_on_its_first_attempt(self, pool, status) -> None:
        """One Box call per admission. Each attempt the governor makes is one SDK call, and the 429 or 5xx goes
        back to the governor at once, so nothing below it retries again."""
        calls: list[int] = []
        seen: list[tuple[int, str]] = []

        class Spy:
            async def run(self, identity: Any, cls: Any, fn: Any, **_: Any) -> Any:  # noqa: ANN401
                try:
                    return await fn()
                except Exception as e:
                    seen.append((len(calls), type(e).__name__))
                    raise

        answer = await BoxDataSource(holder(failing(box_error(status), calls)), pool, governor=Spy()).files_get_file_by_id("f1")

        assert answer.status == status
        assert calls == [1] and seen == [(1, "BoxAPIError")]

    async def test_identity_and_sign_in_refusals_are_told_apart(self, pool, waits) -> None:
        unusable = await BoxDataSource(holder(failing(IdentityUnusable("u-gone"), [])), pool).files_get_file_by_id("f1")
        refused = await BoxDataSource(holder(failing(SignInRefused(), [])), pool).files_get_file_by_id("f1")

        assert (unusable.status, unusable.identity_unusable) == (401, True)
        assert (refused.status, refused.identity_unusable) == (401, False)
        assert not BoxConnector._is_final_answer(unusable) and not BoxConnector._is_final_answer(refused)
        assert waits == []

    def test_the_error_text_no_longer_decides(self) -> None:
        assert BoxConnector._is_final_answer("404 not found; Request ID: r1") is False
        assert BoxConnector._is_final_answer(BoxResponse(success=False, error="503", status=404)) is True

    @pytest.mark.parametrize(("status", "final"), [
        (403, True), (404, True), (401, False), (409, False), (429, False), (500, False), (503, False), (None, False),
    ])
    def test_the_status_decides(self, status, final) -> None:
        for text in ("404 Not Found", "500"):
            assert BoxConnector._is_final_answer(BoxResponse(success=False, error=text, status=status)) is final
        assert BoxConnector._is_final_answer(RuntimeError("404 Not Found")) is False
        assert BoxConnector._is_final_answer("403 Forbidden") is False

    async def test_a_client_that_cannot_be_built_answers_a_failure(self, pool) -> None:
        broken = SimpleNamespace(get_client=lambda: SimpleNamespace(get_box_client=MagicMock(side_effect=OSError("down"))))

        answer = await BoxDataSource(broken, pool).files_get_file_by_id("f1")

        assert answer.success is False and answer.status is None


class TestSdkV10Shapes:
    """What boxsdk 10 changed in the responses the connector reads, deserialised by the SDK itself."""

    async def test_a_collaborations_item_still_tells_inherited_entries_apart(self, pool) -> None:
        listing = deserialize({"limit": 1000, "next_marker": None, "entries": [
            {"type": "collaboration", "id": "c1", "role": "editor", "status": "accepted",
             "item": {"type": "file", "id": "f1", "etag": "0", "name": "a.txt", "sequence_id": "0"},
             "accessible_by": {"type": "user", "id": "u-1", "login": "u1@acme.test", "name": "U1"}},
            {"type": "collaboration", "id": "c2", "role": "viewer", "status": "accepted",
             "item": {"type": "folder", "id": "d9", "etag": "0", "name": "Top", "sequence_id": "0"},
             "accessible_by": {"type": "user", "id": "u-2", "login": "u2@acme.test", "name": "U2"}},
        ]}, Collaborations)
        # 10.17 made a collaboration's item a FileMini or FolderMini, where 1.x had CollaborationItem.
        assert [type(e.item).__name__ for e in listing.entries] == ["FileMini", "FolderMini"]
        sdk = Sdk()
        sdk.list_collaborations = SimpleNamespace(get_file_collaborations=lambda file_id, **_: listing)
        processor = SimpleNamespace(org_id="org-1", skips_permission_writes=AsyncMock(return_value=False))  # licensed
        connector = BoxConnector(logging.getLogger("test.box"), processor, SimpleNamespace(),
                                 SimpleNamespace(), "box-1", "team", "u-1")

        permissions = await connector._get_permissions("f1", "file", ds=BoxDataSource(holder(sdk), pool))

        # The entry inherited from folder d9 is the folder's, so only the file's own collaborator is read here.
        assert [(p.external_id, p.type.name) for p in permissions or []] == [("u-1", "WRITE")]

    @pytest.mark.parametrize("details", [
        {"collab_id": "c7", "role": "Viewer"}, {"collab_id": "c7"}, {"role": "Uploader", "collab_id": "c7", "extra": [1]},
    ])
    def test_an_events_additional_details_is_a_plain_mapping(self, details) -> None:
        page = deserialize({"chunk_size": 1, "next_stream_position": "5", "entries": [
            {"type": "event", "event_id": "e1", "event_type": "COLLABORATION_INVITE",
             "source": {"folder_id": "d1", "folder_name": "Top", "user_id": "u-2", "user_name": "U2"},
             "additional_details": details},
        ]}, Events)

        assert isinstance(page.entries[0].additional_details, dict)
        event = BoxConnector._to_dict(None, page)["entries"][0]  # type: ignore[arg-type]

        mark = classify(event, live=True).marks[0]
        assert (mark.id, mark.item_type, mark.acl) == ("d1", "folder", True)
        # The role is read from the plain mapping: an uploader is not linked to the grantee's "Shared with Me".
        assert mark.shared_with == ([] if details.get("role") == "Uploader" else ["u-2"])


def public_calls() -> list[str]:
    """Every public coroutine of BoxDataSource that calls Box (service_account_id asks once, then remembers)."""
    return sorted(
        name for name, member in inspect.getmembers(BoxDataSource, inspect.iscoroutinefunction)
        if not name.startswith("_") and name not in ("get_client", "service_account_id")
    )


def arguments(method: Any) -> dict[str, Any]:  # noqa: ANN401
    params = list(inspect.signature(method).parameters.values())[1:]
    return {p.name: "x" for p in params if p.default is inspect.Parameter.empty
            and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}


async def test_every_method_uses_box_executor() -> None:
    names = public_calls()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(RefusingPool(max_workers=1))
    pool = CountingPool()
    client = MagicMock()
    client.users.get_user_me.return_value = SimpleNamespace(id=SERVICE_ACCOUNT)
    source = BoxDataSource(holder(client), pool).for_user("u-1")
    missed = []
    try:
        for name in names:
            before = pool.given
            method = getattr(source, name)
            try:
                answer = await method(**arguments(getattr(BoxDataSource, name)))
            except Exception as error:  # the download URL call raises by design; the pool count decides
                answer = error
            if pool.given == before or (isinstance(answer, BoxResponse) and "default thread pool" in (answer.error or "")):
                missed.append(name)
        fresh = BoxDataSource(holder(client), pool)
        before = pool.given
        assert await fresh.service_account_id() == SERVICE_ACCOUNT
        assert pool.given == before + 1
    finally:
        pool.shutdown(wait=False)
    assert len(names) >= 130
    assert missed == []


TRACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("box_call_trace", default=None)


class TracingSdk:
    """An SDK client whose every manager call records the caller's context variable and the thread it ran on."""

    def __init__(self, seen: list[tuple[str, str | None, str]]) -> None:
        self._seen = seen

    def __getattr__(self, manager: str) -> Any:  # noqa: ANN401
        if manager.startswith("__"):
            raise AttributeError(manager)
        return _TracingManager(self._seen)


class _TracingManager:
    def __init__(self, seen: list[tuple[str, str | None, str]]) -> None:
        self._seen = seen

    def __getattr__(self, method: str) -> Any:  # noqa: ANN401
        def call(*_args: Any, **_kwargs: Any) -> dict[str, str]:  # noqa: ANN401
            self._seen.append((method, TRACE.get(), threading.current_thread().name))
            return {"id": "x"}
        return call


async def test_every_method_runs_in_the_callers_context_on_box_threads() -> None:
    """Request ids and send trackers live in context variables; each Box call carries the caller's into the SDK."""
    seen: list[tuple[str, str | None, str]] = []
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="box-trace")
    source = BoxDataSource(holder(TracingSdk(seen)), pool)  # type: ignore[arg-type]
    names = public_calls()
    missing = []
    try:
        for name in names:
            token = TRACE.set(name)
            before = len(seen)
            try:
                await getattr(source, name)(**arguments(getattr(BoxDataSource, name)))
            except Exception:  # the download URL call raises by design; what it recorded decides
                pass
            finally:
                TRACE.reset(token)
            mine = seen[before:]
            if not mine or any(trace != name or not thread.startswith("box-trace") for _, trace, thread in mine):
                missing.append(name)
    finally:
        pool.shutdown(wait=False)
    assert len(names) >= 130 and missing == []


DATA_SOURCE = Path(__file__).resolve().parents[4] / "app" / "sources" / "external" / "box" / "box.py"


def test_every_method_calls_box_through_run_inside_its_try() -> None:
    """Read from the source: each public call resolves its client and calls Box inside one ``try`` whose handler
    keeps Box's status (``_failure``), and nothing reaches ``run_in_executor`` but ``_run``."""
    text = DATA_SOURCE.read_text()
    cls = next(n for n in ast.parse(text).body if isinstance(n, ast.ClassDef) and n.name == "BoxDataSource")
    problems = []
    for fn in cls.body:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.name.startswith("_") or fn.name in ("get_client", "service_account_id"):
            continue
        calls = [ast.unparse(c.func) for c in ast.walk(fn) if isinstance(c, ast.Call)]
        tries = [t for t in ast.walk(fn) if isinstance(t, ast.Try)]
        if calls.count("self._run") != 1:
            problems.append((fn.name, "self._run calls", calls.count("self._run")))
        if not any("self._get_client" in ast.unparse(t) and "self._run" in ast.unparse(t) for t in tries):
            problems.append((fn.name, "client or call outside try"))
        handlers = [ast.unparse(h) for t in tries for h in t.handlers]
        if fn.name != "downloads_get_download_file_url" and not all("_failure(" in h for h in handlers):
            problems.append((fn.name, "a handler without _failure"))
        if "run_in_executor" in (ast.get_source_segment(text, fn) or ""):
            problems.append((fn.name, "run_in_executor"))
    assert problems == []
    assert text.count("run_in_executor(") == 1


def test_the_shared_as_user_context_is_gone() -> None:
    """Acting as a user is a view (for_user); no code may set one identity on the shared data source again."""
    gone = ["set_as_user" + "_context", "clear_as_user" + "_context"]
    assert [name for name in gone if hasattr(BoxDataSource, name)] == []
    backend = DATA_SOURCE.parents[4]
    mentions = [str(path.relative_to(backend)) for folder in ("app", "tests") for path in (backend / folder).rglob("*.py")
                if any(name in path.read_text(errors="ignore") for name in gone)]
    assert mentions == []
