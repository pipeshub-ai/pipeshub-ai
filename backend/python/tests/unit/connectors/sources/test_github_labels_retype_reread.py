"""GitHub label keys renumbered (a catalog rebuilt after its history was lost): before the save, each retyped
repository is marked owed in its issues checkpoint; the next sweep of a run that reads the labels drops its watermark
and saved place and lists every issue. A run whose label pass waited leaves the mark, and the keys are indexed once
every repository was listed whole, in one run or over several."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.github import label_attributes as la
from app.connectors.sources.github.label_attributes import LabelAttributes
from app.connectors.sources.github_teams.issues import IssuesSync
from app.modules.attributes import catalog_store as cs
from app.modules.attributes import coverage as cov
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from tests.unit.connectors.sources.test_github_issue_labels import (
    CONNECTOR,
    KIND,
    _connector,
    _label,
    _labels_by_repo,
    _listed_issue,
    _sweep,
    _SyncPoints,
    claims_on,  # noqa: F401
)
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_repo,
    ok_response,
)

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
        assert store.data[key] == {**LISTED, la.REREAD_OWED: True, la.LISTED_WHOLE: None}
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
    assert store.data[API][la.REREAD_OWED] and store.data[WEB][la.REREAD_OWED]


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


def _owing_sweep(c: Any, checkpoint: dict[str, Any]) -> tuple[Any, Any, _SyncPoints]:  # noqa: ANN401
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")])], ok_response([_label(12, "P1")]))
    c.record_sync_point = store = _SyncPoints()
    store.data[API] = dict(checkpoint)
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    return repo, sync, store


def _wait_for_budget(c: Any) -> None:  # noqa: ANN401
    async def waits(_repos: object) -> bool:
        c.label_attributes._defer(repos=1, calls=1, spare=0)
        return False

    c.label_attributes.affordable = waits


@pytest.mark.usefixtures("claims_on")
async def test_a_run_whose_label_pass_waited_keeps_the_owe_and_its_watermark() -> None:
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": 1_700_000_000_000, la.REREAD_OWED: True})
    _wait_for_budget(c)

    assert await sync.fetch_issues_batched(repo) is True

    assert c.label_attributes.deferred and c.label_attributes.found is None
    assert store.data[API][la.REREAD_OWED] is True
    assert store.data[API]["last_sync_time"] is not None and "901" not in c.label_attributes.listed_whole


@pytest.mark.usefixtures("claims_on")
async def test_a_sweep_from_the_first_issue_whose_label_pass_waited_owes_the_listing_itself() -> None:
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": None, "listing_resume_page": 3})
    _wait_for_budget(c)

    assert await sync.fetch_issues_batched(repo) is True

    assert store.data[API][la.REREAD_OWED] is True and not store.data[API].get(la.LISTED_WHOLE)


@pytest.mark.usefixtures("claims_on")
async def test_a_run_that_reads_the_labels_meets_the_owe_from_the_first_issue() -> None:
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": 1_700_000_000_000, "listing_resume_page": 3,
                                         "listing_resume_since": 1_700_000_000_000, la.REREAD_OWED: True})

    assert await sync.fetch_issues_batched(repo) is True

    since = [call.kwargs.get("since") for call in c.runtime.ds_call.await_args_list
             if call.args[0] is c.data_source.list_issues]
    assert since == [None]
    assert "901" in c.label_attributes.listed_whole
    assert store.data[API][la.REREAD_OWED] is None and store.data[API][la.LISTED_WHOLE] is True
    assert store.data[API]["last_sync_time"] is not None


@pytest.mark.usefixtures("claims_on")
async def test_a_sweep_reading_on_from_a_place_saved_with_no_watermark_lists_every_issue() -> None:
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": None, "listing_resume_page": 3})

    assert await sync.fetch_issues_batched(repo) is True

    assert "901" in c.label_attributes.listed_whole and store.data[API][la.LISTED_WHOLE] is True


@pytest.mark.usefixtures("claims_on")
async def test_a_repository_listed_whole_in_an_earlier_run_counts_toward_coverage() -> None:
    c = _connector()
    repo, sync, _store = _owing_sweep(c, {"last_sync_time": 1_700_000_000_000, la.LISTED_WHOLE: True})

    assert await sync.fetch_issues_batched(repo) is True

    labels = c.label_attributes
    assert "901" not in labels.listed_whole and "901" in labels.covered
    await labels.record_coverage()
    stored = await cov.CoverageStore(c.config_service).load(ORG, CONNECTOR)
    assert set(stored.values()) == {cov.INDEXED}


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("checkpoint", [
    # An ordinary run after a full-history sync: it reads on from the watermark, past the window.
    {"last_sync_time": 1_700_000_000_000, la.LISTED_WHOLE: True},
    # A full sync deleted the checkpoint: the listing starts at the window.
    {},
], ids=["watermark_listed_whole", "full_sync"])
async def test_a_window_set_after_the_keys_were_indexed_takes_indexed_away_until_listed_whole_again(
    monkeypatch: pytest.MonkeyPatch, checkpoint: dict,
) -> None:
    """Issues last updated before a window (set, narrowed, or relative and moved on) are never read again, so a sweep
    under it counts for nothing, drops the listed-whole mark, and a key already ``indexed`` goes back to ``building``."""
    from datetime import datetime, timezone

    from app.connectors.sources.github import connector as gh

    window = datetime(2024, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(gh, "sync_window_start", lambda _filters: window)
    monkeypatch.setattr(la, "sync_window_start", lambda _filters: window)
    c = _connector()
    key = f"{CONNECTOR}/{KIND}:901"
    await cov.CoverageStore(c.config_service).update(ORG, CONNECTOR, lambda _current: {key: cov.INDEXED})
    repo, sync, store = _owing_sweep(c, checkpoint)

    assert await sync.fetch_issues_batched(repo) is True

    labels = c.label_attributes
    assert "901" not in labels.covered and "901" not in labels.listed_whole
    assert not store.data[API].get(la.LISTED_WHOLE)
    await labels.record_coverage()
    assert (await cov.CoverageStore(c.config_service).load(ORG, CONNECTOR))[key] == cov.BUILDING


@pytest.mark.usefixtures("claims_on")
async def test_another_repository_s_failed_claim_write_does_not_keep_this_one_from_being_listed_whole() -> None:
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": None})
    labels = c.label_attributes
    labels.claims_unwritten, labels.claim_write_failures = True, 1  # an earlier repository's write failed this run

    assert await sync.fetch_issues_batched(repo) is True

    assert store.data[API][la.LISTED_WHOLE] is True


@pytest.mark.usefixtures("claims_on")
async def test_a_sweep_whose_own_claim_write_failed_is_not_marked_listed_whole() -> None:
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": None})
    write = c.label_attributes.write_claims

    async def failing(records: Any) -> bool:  # noqa: ANN401
        await write(records)
        c.label_attributes.claims_unwritten = True
        c.label_attributes.claim_write_failures += 1
        return True  # the sweep goes on, as when only part of a batch's claims failed

    c.label_attributes.write_claims = failing
    await sync.fetch_issues_batched(repo)

    assert not store.data[API].get(la.LISTED_WHOLE)


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("windowed", [True, False])
async def test_a_retype_sweep_under_a_modified_window_stays_out_of_coverage(
    monkeypatch: pytest.MonkeyPatch, windowed: bool,
) -> None:
    from datetime import datetime, timezone

    from app.connectors.sources.github import connector as gh

    window = datetime(2024, 1, 1, tzinfo=timezone.utc) if windowed else None
    monkeypatch.setattr(gh, "sync_window_start", lambda _filters: window)
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": 1_700_000_000_000, la.REREAD_OWED: True})

    assert await sync.fetch_issues_batched(repo) is True

    assert ("901" in c.label_attributes.listed_whole) is not windowed
    assert bool(store.data[API].get(la.LISTED_WHOLE)) is not windowed
    assert store.data[API][la.REREAD_OWED] is None


@pytest.mark.usefixtures("claims_on", "floor")
async def test_a_label_deleted_from_a_repository_owes_its_issues_a_reread_and_its_key_loses_indexed() -> None:
    """GitHub removes a deleted label from every issue (docs.github.com, "Managing labels", read 2027-01-01), and its
    docs do not say the issues' ``updated_at`` moves, so a listing from a watermark may never reach them: each would
    keep the deleted option as a value it no longer holds, and an exact total would count it. So the repository is
    owed a listing from its first issue, and its key is not ``indexed`` until that listing wrote every issue again."""
    c = _connector()
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug"), _label(12, "P1")]),
                                         "web": ok_response([_label(21, "docs")])})
    c.record_sync_point = store = _SyncPoints()
    store.data[API], store.data[WEB] = dict(LISTED), dict(LISTED)
    labels = LabelAttributes(c)
    await labels.load(_repos(), complete=True)
    assert labels.found is not None
    keys = {d.key.rsplit(":", 1)[-1]: d.key for d in labels.found.definitions}
    await cov.CoverageStore(c.config_service).update(ORG, CONNECTOR, lambda _c: dict.fromkeys(keys.values(), cov.INDEXED))

    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(12, "P1")]),
                                         "web": ok_response([_label(21, "docs"), _label(22, "new")])})
    labels.reset()
    await labels.load(_repos(), complete=True)

    assert labels.found is not None
    assert store.data[API] == {**LISTED, la.REREAD_OWED: True, la.LISTED_WHOLE: None}
    assert store.data[WEB] == LISTED, "a label added holds on no issue a listing from the watermark would miss"
    coverage = await cov.CoverageStore(c.config_service).load(ORG, CONNECTOR)
    assert coverage == {keys["901"]: cov.BUILDING, keys["902"]: cov.INDEXED}


async def _loaded(c: Any, data: dict[str, dict[str, Any]]) -> tuple[LabelAttributes, _SyncPoints]:  # noqa: ANN401
    c.sync_filters = None
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")]), "web": ok_response([])})
    c.record_sync_point = store = _SyncPoints()
    store.data.update({k: dict(v) for k, v in data.items()})
    labels = LabelAttributes(c)
    await labels.load(_repos(), complete=True)
    assert labels.found is not None
    return labels, store


def _from_first(checkpoint: dict[str, Any]) -> bool:
    return checkpoint.get("last_sync_time") is None and checkpoint.get("listing_resume_page") is None


@pytest.mark.usefixtures("claims_on")
async def test_an_install_that_synced_before_values_were_written_lists_its_repositories_whole_paced() -> None:
    """A repository swept from a watermark and never listed whole would keep its key from ever reading ``indexed``
    without a full sync. A run that read the labels starts listing such repositories from their first issue, until
    ``PACED_REREAD_PAGES`` issue pages are started; the rest keep their watermark for a later run."""
    c = _connector()
    big = {**LISTED, "issue_total": la.PACED_REREAD_PAGES * la.ISSUE_PAGE_SIZE}
    labels, store = await _loaded(c, {API: big, WEB: LISTED})

    api = await labels.sweep_checkpoint("901-work-items", await store.read_sync_point(API))
    web = await labels.sweep_checkpoint("902-work-items", await store.read_sync_point(WEB))

    assert _from_first(api) and _from_first(store.data[API]) and "901-work-items" in labels.owe_met
    assert web == LISTED and store.data[WEB] == LISTED, "past this run's pages: its watermark stays"

    labels.reset()
    await labels.load(_repos(), complete=True)
    assert _from_first(await labels.sweep_checkpoint("902-work-items", await store.read_sync_point(WEB)))


@pytest.mark.usefixtures("claims_on")
async def test_a_repository_that_fills_the_run_s_pages_exactly_still_starts() -> None:
    """The budget is inclusive: after a repository of one page fewer than ``PACED_REREAD_PAGES``, a one-page
    repository brings the run to exactly its pages and starts too."""
    c = _connector()
    labels, store = await _loaded(c, {API: {**LISTED, "issue_total": (la.PACED_REREAD_PAGES - 1) * la.ISSUE_PAGE_SIZE},
                                      WEB: LISTED})
    assert _from_first(await labels.sweep_checkpoint("901-work-items", await store.read_sync_point(API)))
    assert _from_first(await labels.sweep_checkpoint("902-work-items", await store.read_sync_point(WEB)))


@pytest.mark.usefixtures("claims_on")
async def test_one_repository_a_run_starts_however_many_issues_it_has() -> None:
    c = _connector()
    labels, store = await _loaded(c, {API: {**LISTED, "issue_total": 1_000_000}})
    assert _from_first(await labels.sweep_checkpoint("901-work-items", await store.read_sync_point(API)))


@pytest.mark.parametrize("why", ["listed whole", "sync window", "no labels this run", "never swept"])
@pytest.mark.usefixtures("claims_on")
async def test_no_paced_reread_where_it_is_not_owed_or_would_never_finish(
        why: str, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _connector()
    checkpoint = {**LISTED, la.LISTED_WHOLE: True} if why == "listed whole" else dict(LISTED)
    if why == "never swept":
        checkpoint = {}
    labels, store = await _loaded(c, {API: checkpoint})
    if why == "sync window":
        c.sync_filters = MagicMock()
        monkeypatch.setattr(la, "sync_window_start", lambda filters: filters)
    if why == "no labels this run":
        labels.found = None
        labels.deferred = True
    got = await labels.sweep_checkpoint("901-work-items", await store.read_sync_point(API))
    assert got == checkpoint, why
    assert "901-work-items" not in labels.owe_met


@pytest.mark.usefixtures("claims_on")
async def test_a_repository_s_pull_requests_count_toward_the_run_s_paced_pages() -> None:
    """The listing a re-read pages through holds pull requests too, and the stored total counts issues only: a
    repository of few issues and many pull requests spends the run's pages by its highest number."""
    c = _connector()
    busy = {**LISTED, "issue_total": 1, "issue_top_number": la.PACED_REREAD_PAGES * la.ISSUE_PAGE_SIZE}
    labels, store = await _loaded(c, {API: busy, WEB: LISTED})

    assert _from_first(await labels.sweep_checkpoint("901-work-items", await store.read_sync_point(API)))
    assert await labels.sweep_checkpoint("902-work-items", await store.read_sync_point(WEB)) == LISTED


@pytest.mark.usefixtures("claims_on")
async def test_a_windowed_sweep_drops_the_listed_whole_mark_before_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dropped before the sweep: one that fails never reaches ``sweep_done``, and a mark it left would count the
    repository as listed whole once the window is lifted."""
    c = _connector()
    labels, store = await _loaded(c, {API: {**LISTED, la.LISTED_WHOLE: True}})
    c.sync_filters = MagicMock()
    monkeypatch.setattr(la, "sync_window_start", lambda filters: filters)

    got = await labels.sweep_checkpoint("901-work-items", await store.read_sync_point(API))

    assert not got.get(la.LISTED_WHOLE) and not store.data[API].get(la.LISTED_WHOLE)
    assert store.data[API]["last_sync_time"] == LISTED["last_sync_time"]


@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("windowed", [True, False])
async def test_a_run_with_no_definitions_under_a_window_takes_indexed_away(
    monkeypatch: pytest.MonkeyPatch, windowed: bool,
) -> None:
    """The pass waited, failed or saw an incomplete scope: there is nothing to record coverage against, but under a
    window a key already ``indexed`` must not keep it."""
    c = _connector()
    c.sync_filters = MagicMock() if windowed else None
    monkeypatch.setattr(la, "sync_window_start", lambda filters: filters)
    key = f"{CONNECTOR}/{KIND}:901"
    await cov.CoverageStore(c.config_service).update(ORG, CONNECTOR, lambda _current: {key: cov.INDEXED})
    labels = LabelAttributes(c)
    assert labels.found is None

    await labels.record_coverage()

    want = cov.BUILDING if windowed else cov.INDEXED
    assert (await cov.CoverageStore(c.config_service).load(ORG, CONNECTOR))[key] == want


@pytest.mark.usefixtures("claims_on")
async def test_a_sweep_that_stored_issues_without_their_values_drops_the_listed_whole_mark() -> None:
    """The pass waited for budget, so the changed issues were stored without values and read as unknown. The mark goes
    (the watermark stays), so a later run's paced re-read lists the repository whole and writes them."""
    c = _connector()
    repo, sync, store = _owing_sweep(c, {"last_sync_time": 1_700_000_000_000, la.LISTED_WHOLE: True})
    _wait_for_budget(c)

    assert await sync.fetch_issues_batched(repo) is True

    assert c.label_attributes.found is None and c.label_attributes.unvalued_stored == 1
    assert not store.data[API].get(la.LISTED_WHOLE)
    assert store.data[API]["last_sync_time"] is not None
