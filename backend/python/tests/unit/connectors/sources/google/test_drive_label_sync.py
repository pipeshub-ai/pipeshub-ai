"""One Drive sync's labels: read only when the credential holds a labels scope, includeLabels merged with any other
wrapper's and capped, each file's values, coverage, and both connectors' scopes."""

from __future__ import annotations

import copy
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from app.config.constants.arangodb import Connectors
from app.connectors.sources.google.common import drive_label_sync as dls
from app.models import entities
from app.modules.attributes.claims import is_unreadable
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes import drive_labels_world as world

ORG = "org-drive-labels"
CONN = "drive-1"


class _Request:
    def __init__(self, answer: Any) -> None:  # noqa: ANN401
        self._answer = answer

    def execute(self) -> Any:  # noqa: ANN401
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


class _Service:
    """A Labels API client: ``labels().list(...)`` answers the pages it is given, in order."""

    def __init__(self, *answers: Any) -> None:  # noqa: ANN401
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def labels(self) -> _Service:
        return self

    def list(self, **kwargs: Any) -> _Request:  # noqa: ANN401
        self.calls.append(kwargs)
        return _Request(self.answers.pop(0))


def _http_403(reason: str) -> HttpError:
    resp = SimpleNamespace(status=403, reason="Forbidden")
    content = ('{"error": {"code": 403, "errors": [{"reason": "%s"}], "message": "m"}}' % reason).encode()
    return HttpError(resp, content)


def _connector(config: InMemoryConfigService | None = None) -> SimpleNamespace:
    return SimpleNamespace(connector_name=Connectors.GOOGLE_DRIVE_WORKSPACE, connector_id=CONN,
                           logger=logging.getLogger("drive-labels-test"), config_service=config or InMemoryConfigService(),
                           data_entities_processor=SimpleNamespace(org_id=ORG))


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS",
                        frozenset({Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE}))


def _sync(connector: SimpleNamespace, services: dict[str | None, Any], granted: frozenset[str] | None = None) -> dls.DriveLabelSync:
    built: list[str | None] = []

    async def build(reader: str | None) -> Any:  # noqa: ANN401
        built.append(reader)
        answer = services[reader]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def scopes() -> frozenset[str] | None:
        return granted

    sync = dls.DriveLabelSync(connector, build, scopes if granted is not None else None)
    sync.built = built  # type: ignore[attr-defined]
    return sync


def _labels_page() -> dict[str, Any]:
    return {"labels": copy.deepcopy(world.LABELS)}


def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == event]


# -- no scope


@pytest.mark.usefixtures("writes")
async def test_a_consent_without_a_labels_scope_reads_no_labels_and_says_so_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    sync = _sync(_connector(), {None: _Service()}, granted=frozenset({"https://www.googleapis.com/auth/drive.readonly"}))
    await sync.load()
    assert sync.state == "scope_missing" and sync.built == [] and sync.include == []
    assert sync.values({"id": "f", "labelInfo": {"labels": []}}, frozenset()) is None
    (line,) = _events(caplog, "drive_labels.scope_missing")
    assert line.levelno == logging.INFO


@pytest.mark.usefixtures("writes")
@pytest.mark.parametrize(("error", "reason"), [
    (_http_403("insufficientPermissions"), "not_granted"),
    (_http_403("accessNotConfigured"), "api_disabled"),
    (RefreshError("unauthorized_client"), "not_delegated"),
])
async def test_a_labels_call_the_credential_may_not_make_is_a_missing_scope(error: Exception, reason: str,
                                                                            caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    sync = _sync(_connector(), {None: _Service(error)})
    await sync.load()
    assert sync.state == "scope_missing" and sync.found is None and sync.include == []
    (line,) = _events(caplog, "drive_labels.scope_missing")
    assert line.reason == reason


async def test_nothing_is_read_while_records_store_no_values() -> None:
    service = _Service(_labels_page())
    sync = _sync(_connector(), {None: service})
    await sync.load()
    assert sync.state == "off" and service.calls == [] and sync.include == []


@pytest.mark.usefixtures("writes")
async def test_a_failed_labels_read_is_no_sync_failure_and_writes_nothing() -> None:
    sync = _sync(_connector(), {None: _Service(_http_403x(500))})
    await sync.load()
    assert sync.state == "unread" and sync.values({"id": "f"}, frozenset()) is None


def _http_403x(status: int) -> HttpError:
    return HttpError(SimpleNamespace(status=status, reason="x"), b"{}")


# -- scope present


@pytest.mark.usefixtures("writes")
async def test_with_the_scope_the_labels_are_registered_named_in_include_labels_and_valued() -> None:
    config = InMemoryConfigService()
    service = _Service(_labels_page())
    sync = _sync(_connector(config), {None: service},
                 granted=frozenset({"https://www.googleapis.com/auth/drive.readonly", dls.DRIVE_LABELS_SCOPE}))
    await sync.load()
    assert sync.state == "read"
    assert service.calls[0]["view"] == "LABEL_VIEW_FULL" and service.calls[0]["publishedOnly"] is True
    assert sync.include == [world.CONTRACT, world.REVIEW]
    raw = {k: v for k, v in world.FILES[2].items() if not k.startswith("_pipeshub")}
    values = sync.values(raw, await sync.readable_for(None))
    # The file holds no label: every field its reader may read is no value.
    assert values == {}
    await sync.finish(complete=True)
    coverage = await CoverageStore(config).load(ORG, CONN)
    assert coverage and set(coverage.values()) == {INDEXED}


@pytest.mark.usefixtures("writes")
async def test_labels_past_the_cap_are_not_fetched_and_the_run_says_how_many(monkeypatch: pytest.MonkeyPatch,
                                                                            caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(dls, "MAX_INCLUDED_LABELS", 1)
    config = InMemoryConfigService()
    sync = _sync(_connector(config), {None: _Service(_labels_page())})
    await sync.load()
    assert sync.include == [world.CONTRACT]
    assert all(ref.startswith(world.CONTRACT) for ref in sync.found.fetched)
    assert _events(caplog, "drive_labels.over_cap")
    await sync.finish(complete=True)
    coverage = await CoverageStore(config).load(ORG, CONN)
    review = {k: v for k, v in coverage.items() if world.REVIEW in k}
    assert review and set(review.values()) == {BUILDING}


@pytest.mark.usefixtures("writes")
async def test_a_reader_whose_labels_cannot_be_read_leaves_the_fields_it_does_not_show_unknown() -> None:
    sync = _sync(_connector(), {None: _Service(_labels_page()), "reader@example.com": _http_403("insufficientPermissions")})
    await sync.load()
    readable = await sync.readable_for("reader@example.com")
    assert readable == frozenset()
    raw = {k: v for k, v in world.FILES[2].items() if not k.startswith("_pipeshub")}
    values = sync.values(raw, readable)
    assert values and all(is_unreadable(v) for v in values.values())
    # Read once a run.
    assert await sync.readable_for("reader@example.com") == frozenset() and sync.built.count("reader@example.com") == 1


@pytest.mark.usefixtures("writes")
async def test_a_run_without_labels_after_one_with_them_demotes_the_stored_keys() -> None:
    config = InMemoryConfigService()
    sync = _sync(_connector(config), {None: _Service(_labels_page())})
    await sync.load()
    await sync.finish(complete=True)
    assert set((await CoverageStore(config).load(ORG, CONN)).values()) == {INDEXED}
    later = _sync(_connector(config), {None: _Service(_http_403("insufficientPermissions"))})
    await later.load()
    await later.finish(complete=True)
    assert set((await CoverageStore(config).load(ORG, CONN)).values()) == {BUILDING}


# -- includeLabels on the Drive calls


class _Drive:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        def call(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            self.calls.append((name, kwargs))
            return {}
        return call


class _EditionWrapper:
    """An outer wrapper that names its own label id, as an edition's source metadata reader may."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self.inner = inner

    def files_list(self, **kwargs: Any) -> Any:  # noqa: ANN401
        return self.inner.files_list(**{**kwargs, "includeLabels": "edition-label"})


def test_include_labels_is_merged_with_an_outer_wrappers_never_replaced() -> None:
    drive = _Drive()
    wrapped = _EditionWrapper(dls.with_label_ids(drive, lambda: [world.CONTRACT, "edition-label"]))
    wrapped.files_list(q="x")
    assert drive.calls == [("files_list", {"q": "x", "includeLabels": f"edition-label,{world.CONTRACT}"})]


def test_only_file_calls_name_labels_and_none_are_named_without_ids() -> None:
    drive = _Drive()
    source = dls.with_label_ids(drive, lambda: [world.CONTRACT])
    source.changes_list(pageToken="1")
    source.files_get(fileId="f")
    source.permissions_list(fileId="f")
    assert [c[1].get("includeLabels") for c in drive.calls] == [world.CONTRACT, world.CONTRACT, None]
    drive.calls.clear()
    dls.with_label_ids(drive, lambda: []).files_list(q="x")
    assert drive.calls == [("files_list", {"q": "x"})]


def test_a_files_values_are_written_when_they_differ_or_were_never_stored() -> None:
    record = SimpleNamespace(source_attributes=None)
    assert dls.apply_label_values(record, SimpleNamespace(source_attributes=None), {}) is True
    assert dls.apply_label_values(record, SimpleNamespace(source_attributes={}), {}) is False
    assert dls.apply_label_values(record, SimpleNamespace(source_attributes={"k": 1}), {"k": 2}) is True
    held = SimpleNamespace(source_attributes={"k": 1})
    assert dls.apply_label_values(held, None, None) is False and held.source_attributes == {"k": 1}


# -- scopes


def test_the_personal_connector_asks_for_the_labels_scope() -> None:
    import app.connectors.sources.google.drive.individual.connector  # noqa: F401 - registers the Drive OAuth config
    from app.connectors.core.registry.oauth_config_registry import (
        get_oauth_config_registry,
    )

    scopes = get_oauth_config_registry().get_config("Drive").scopes.personal_sync
    assert dls.DRIVE_LABELS_SCOPE in scopes and "https://www.googleapis.com/auth/drive.readonly" in scopes


def test_the_workspace_drive_tokens_do_not_ask_for_the_labels_scope() -> None:
    """A delegation grant lacking a scope a token asks for refuses the whole token: the Drive tokens must keep working
    for a Workspace whose admin has not added the labels scope. Only the labels client asks for it."""
    from app.connectors.sources.google.drive.team import connector as team

    assert dls.DRIVE_LABELS_SCOPE not in team._delegated_scopes()
