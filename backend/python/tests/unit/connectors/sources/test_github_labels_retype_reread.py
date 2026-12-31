"""GitHub label keys renumbered (a catalog rebuilt after its history was lost): before the save, each retyped
repository loses its issues watermark and saved place, so its next sweep lists every issue; the sweep writes a
watermark again only once it completes."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.github import label_attributes as la
from app.connectors.sources.github.label_attributes import LabelAttributes
from app.connectors.sources.github_teams.issues import IssuesSync
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from tests.unit.connectors.sources.test_github_issue_labels import (
    CONNECTOR,
    _connector,
    _label,
    _labels_by_repo,
    _listed_issue,
    _SyncPoints,
    _sweep,
    claims_on,  # noqa: F401
)
from tests.unit.connectors.sources.test_github_teams.conftest import make_repo, ok_response

pytestmark = pytest.mark.anyio

ORG = "org-1"
API, WEB = f"{IssuesSync._checkpoint_key('901-work-items')}", f"{IssuesSync._checkpoint_key('902-work-items')}"
LISTED = {"last_sync_time": 1_700_000_000_000, "issue_total": 4, "listing_resume_page": 3}


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


class _Floor:
    def __init__(self) -> None:
        self.value: int | None = None

    async def read(self) -> int | None:
        return self.value

    async def raise_to(self, count: int) -> None:
        self.value = max(self.value or 0, count)


@pytest.fixture()
def floor(monkeypatch: pytest.MonkeyPatch) -> _Floor:
    held = _Floor()
    monkeypatch.setattr(la, "type_gen_floor", lambda *_a: held)
    return held


def _repos() -> list[Any]:
    return [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]


async def _registered(c: Any) -> tuple[LabelAttributes, _SyncPoints]:  # noqa: ANN401
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")]), "web": ok_response([])})
    c.record_sync_point = store = _SyncPoints()
    store.data[API], store.data[WEB] = dict(LISTED), dict(LISTED)
    labels = LabelAttributes(c)
    await labels.load(_repos(), complete=True)
    assert labels.found is not None and store.data[API] == LISTED, "a first registration owes nothing"
    # The pointer lost from the config store while the floor stays: every key is renumbered by the next save.
    await c.config_service.delete_config(f"{cs.V2_ROOT}/{ORG}/{CONNECTOR}/pointer")
    return labels, store


@pytest.mark.usefixtures("claims_on", "floor")
async def test_a_renumber_drops_each_retyped_repository_s_watermark_before_the_save() -> None:
    c = _connector()
    labels, store = await _registered(c)
    gens: list[int] = []
    write = store.update_sync_point

    async def noting(key: str, data: dict[str, Any]) -> None:
        gens.append(await GenerationalCatalogStore(c.config_service).type_gen(ORG, CONNECTOR))
        await write(key, data)

    store.update_sync_point = noting  # type: ignore[method-assign]
    labels.reset()
    await labels.load(_repos(), complete=True)

    assert labels.found is not None and labels.found.retyped
    for key in (API, WEB):
        assert store.data[key]["last_sync_time"] is None and store.data[key]["listing_resume_page"] is None
        assert store.data[key]["issue_total"] == 4
    assert gens == [0, 0], "owed before the save published a count"


@pytest.mark.usefixtures("claims_on", "floor")
async def test_a_failed_owe_saves_nothing() -> None:
    c = _connector()
    labels, store = await _registered(c)

    async def down(_key: str, _data: dict[str, Any]) -> None:
        raise ConnectionError("sync points down")

    store.update_sync_point = down  # type: ignore[method-assign]
    labels.reset()
    await labels.load(_repos(), complete=True)

    assert labels.found is None
    assert await GenerationalCatalogStore(c.config_service).generation(ORG, CONNECTOR) == cs.NO_GENERATION


@pytest.mark.usefixtures("claims_on", "floor")
async def test_the_owe_survives_a_run_cut_off_between_it_and_the_save(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _connector()
    labels, store = await _registered(c)

    async def cut_off(*_a: object, **_kw: object) -> None:
        raise ConnectionError("process stopped")

    monkeypatch.setattr(cs.GenerationalCatalogStore, "save_scope", cut_off)
    labels.reset()
    await labels.load(_repos(), complete=True)

    assert labels.found is None
    assert store.data[API]["last_sync_time"] is None and store.data[WEB]["last_sync_time"] is None


@pytest.mark.usefixtures("claims_on")
async def test_the_next_sweep_lists_an_owed_repository_whole_and_only_then_writes_a_watermark() -> None:
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")])], ok_response([_label(12, "P1")]))
    c.record_sync_point = store = _SyncPoints()
    store.data[API] = {"last_sync_time": None, "issue_total": 1, "listing_resume_page": None}
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    assert await sync.fetch_issues_batched(repo) is True

    assert "901" in c.label_attributes.listed_whole
    assert store.data[API]["last_sync_time"] is not None
