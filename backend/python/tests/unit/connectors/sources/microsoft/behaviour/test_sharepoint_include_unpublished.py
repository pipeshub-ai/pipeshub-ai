"""Files and pages that are not published in SharePoint: counted when they are left out, and synced when the connector's
admin asks for them ("Include unpublished files").

The worlds, the harness and the oracle are those of ``test_sharepoint_draft_sync_worlds``: with the setting on, whoever can
open an item is shown its current version."""

from __future__ import annotations

import contextlib

import pytest
from fastapi import HTTPException
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    GRAPH,
    SITE_ID,
    delta_path,
    rest_results,
    site_payload,
)
from test_sharepoint_draft_sync_worlds import (
    APPROVER,
    AUTHOR,
    READER,
    SEED,
    WEB_REST,
    Harness,
    _fix_library,
    _generated_worlds,
    _readers_have,
    _settle,
    _world_of_one,
    digest_key,
    include_unpublished,
    make_world,
)

from app.connectors.core.registry.filters import FilterSettingsUnavailableError
from app.connectors.core.sync.sync_progress import (
    SyncProgress,
    reset_current_sync_progress,
    set_current_sync_progress,
)
from app.connectors.sources.microsoft.sharepoint_online import connector as sharepoint

__all__ = ["make_world"]
KINDS = pytest.mark.parametrize("kind", ["file", "page"])


async def _library(make_world, *, published: int, never: int, pages: int = 0) -> Harness:
    h = await make_world(SEED, n_files=published + never, n_pages=pages)
    _fix_library(h, True, False, AUTHOR)
    _fix_library(h, True, False, AUTHOR, pages=True)
    for n, item in enumerate([*h.world.files.values(), *h.world.pages.values()]):
        item.restart()
        item.save(h.world.rng)
        if n < published:
            item.publish()
        h.world.touch(item)
    return h


def _whole_run(h: Harness) -> None:
    """What run_sync asks for before it comes to the site."""
    rest = rest_results()
    for path, answer in {
        "/v1.0/users": page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True}], count=1),
        "/v1.0/groups/delta": page([], delta_link=f"{GRAPH}/groups/delta?token=g1"), "/v1.0/groups": page([]),
        "/v1.0/sites": page([site_payload()]), f"{WEB_REST}/sitegroups": rest, f"{WEB_REST}/roleassignments": rest,
    }.items():
        h.world.on("GET", path, answer)


async def _counted(h: Harness) -> tuple[dict[str, int], int]:
    """A run's own count, and what its card says."""
    _whole_run(h)
    progress = SyncProgress(connector_id=h.connector.connector_id, run_id="r", full=False)
    token = set_current_sync_progress(progress)
    try:
        await h.connector.run_sync()
    finally:
        reset_current_sync_progress(token)
    assert h.connector._health.complete
    return progress.filtered_by_reason, h.connector.last_sync_summary["unpublished"]


async def test_what_is_left_out_is_counted(make_world) -> None:
    h = await _library(make_world, published=3, never=7, pages=2)
    assert await _counted(h) == ({"unpublished": 9}, 9)
    assert len(h.db.records) == 3

    assert await _counted(h) == ({"unpublished": 2}, 9), "no file changed: the library's count stands, the pages are read anew"


async def test_what_a_date_leaves_out_is_counted_pages_too(make_world) -> None:
    h = await _library(make_world, published=5, never=0, pages=2)
    later = 4102444800000  # 2100-01-01
    h.connector.config_service.config["filters"] = {"sync": {"values": {
        "modified": {"operator": "is_after", "type": "datetime", "value": {"start": later, "end": None}},
    }}}
    assert await _counted(h) == ({"date": 7}, 0)
    assert not h.db.records


async def test_a_run_that_leaves_them_out_ends_well_and_its_card_says_so(make_world) -> None:
    """Everything was read, so the run is a success: without the count nobody learns why the files are missing."""
    h = await _library(make_world, published=3, never=7, pages=2)
    _whole_run(h)
    for _ in range(2):  # nothing changes before the second
        await h.connector.run_sync()
        assert not h.connector.full_sync_coverage().read_failed
        assert h.connector.last_sync_summary["unpublished"] == 9

    include_unpublished(h, True)
    await h.connector.run_sync()
    assert h.connector.last_sync_summary["unpublished"] == 0 and len(h.db.records) == 12


@pytest.mark.parametrize("unread", ["_list_site_pages", "_list_site_drives"])
async def test_what_a_run_cannot_list_keeps_its_count(make_world, monkeypatch, unread) -> None:
    """The files are left out as before: SharePoint did not answer, nobody published them."""
    h = await _library(make_world, published=3, never=7, pages=2)
    _whole_run(h)
    await h.connector.run_sync()

    async def no_answer(*_: object) -> None:
        return None

    with monkeypatch.context() as away:
        away.setattr(h.connector, unread, no_answer)
        await h.connector.run_sync()
    assert h.connector.full_sync_coverage().read_failed
    assert h.connector.last_sync_summary["unpublished"] == 9

    for item in h.world.pages.values():
        item.publish()
        h.world.touch(item)
    await h.connector.run_sync()
    assert h.connector.last_sync_summary["unpublished"] == 7, "once it is listed, what was published since is off the count"


async def test_a_full_read_that_is_cut_keeps_the_count(make_world, monkeypatch) -> None:
    """A full sync forgets how far the library was read, not how much of it is left out."""
    h = await _library(make_world, published=3, never=7)
    _whole_run(h)
    await h.connector.run_sync()

    async def cut(*_: object, **__: object) -> None:
        raise ConnectionError("no answer")

    with monkeypatch.context() as away:
        away.setattr(h.connector.msgraph_client, "get_delta_response_sharepoint", cut)
        _forget_checkpoints(h)
        await h.connector.run_sync()
    assert h.connector.full_sync_coverage().read_failed
    assert h.connector.last_sync_summary["unpublished"] == 7


async def test_a_file_published_while_its_library_is_read_is_not_counted(make_world, monkeypatch) -> None:
    """Graph names it again on a later page of the same read: how it is listed last counts."""
    h = await _library(make_world, published=3, never=7)
    draft, client = list(h.world.files.values())[3], h.connector.msgraph_client
    listed = client.get_delta_response_sharepoint

    async def published_before_the_last_page(url: str) -> dict:
        answer = await listed(url)
        if answer["next_link"] is None and draft.publish():
            h.world.touch(draft)
            answer["drive_items"] += (await listed(url.replace("_8", "_2")))["drive_items"]  # the page that named it
        return answer

    monkeypatch.setattr(client, "get_delta_response_sharepoint", published_before_the_last_page)
    assert await _counted(h) == ({"unpublished": 7}, 6), "the run came across it, and it is not left out"
    assert len(h.db.records) == 4


async def test_a_draft_named_again_that_cannot_be_read_stays_counted(make_world, monkeypatch) -> None:
    """The first run counted it on an earlier page: a failed read does not say it was published."""
    h = await _library(make_world, published=3, never=7)
    draft, client = list(h.world.files.values())[3], h.connector.msgraph_client
    listed = client.get_delta_response_sharepoint

    async def refused_before_the_last_page(url: str) -> dict:
        answer = await listed(url)
        if answer["next_link"] is None:
            h.world.fail_item_state = {draft.key}
            answer["drive_items"] += [i for i in (await listed(url.replace("_8", "_2")))["drive_items"] if i.id == draft.key]
        return answer

    monkeypatch.setattr(client, "get_delta_response_sharepoint", refused_before_the_last_page)
    _whole_run(h)
    await h.connector.run_sync()
    assert h.connector.full_sync_coverage().read_failed
    assert h.connector.last_sync_summary["unpublished"] == 7


async def test_a_draft_deleted_before_the_library_is_listed_again_leaves_the_count(make_world, monkeypatch) -> None:
    """Changed draft settings have the whole library listed after its changes, in the same run."""
    h = await _library(make_world, published=3, never=7)
    await _counted(h)
    draft, client = list(h.world.files.values())[3], h.connector.msgraph_client
    draft.save(h.world.rng)
    h.world.touch(draft)
    _fix_library(h, True, False, APPROVER)
    listed, calls = client.get_delta_response_sharepoint, []

    async def deleted_before_the_listing(url: str) -> dict:
        calls.append("token" in url)
        if calls == [True, False]:
            del h.world.files[draft.key]
        return await listed(url)

    monkeypatch.setattr(client, "get_delta_response_sharepoint", deleted_before_the_listing)
    assert (await _counted(h))[1] == 6
    assert calls[:2] == [True, False]


def _forget_checkpoints(h: Harness) -> None:
    """What a full sync does first."""
    for key in [k for k, v in h.checkpoints.sync_points.items() if not v.get("keepOnFullSync")]:
        del h.checkpoints.sync_points[key]


async def test_an_item_that_cannot_be_checked_is_not_taken_for_published(make_world, monkeypatch) -> None:
    """SharePoint does not say which version of an item readers see, though Graph lists it."""
    h = await _library(make_world, published=3, never=7, pages=2)
    _whole_run(h)
    await h.connector.run_sync()

    async def no_answer(*_: object, **__: object) -> None:
        raise ConnectionError("no answer")

    with monkeypatch.context() as away:
        away.setattr(sharepoint, "published_as_listed", lambda _state: None)
        away.setattr(h.connector, "_shown_page_version", no_answer)
        away.setattr(h.connector, "_shown_file_version", no_answer)
        _forget_checkpoints(h)
        await h.connector.run_sync()
    assert h.connector.full_sync_coverage().read_failed
    assert h.connector.last_sync_summary["unpublished"] == 9


@pytest.mark.parametrize(("refused", "count"), [("the permissions of a published file", 0), ("the version of a file and of a page", 2)])
async def test_what_is_refused_in_every_run_does_not_hold_the_count(make_world, monkeypatch, refused, count) -> None:
    """The others were published. Of what cannot be checked, no more is counted than there is of it."""
    h = await _library(make_world, published=3, never=7, pages=2)
    _whole_run(h)
    await h.connector.run_sync()

    first_file, first_page = next(iter(h.world.files.values())), next(iter(h.world.pages.values()))
    for item in [*h.world.files.values(), *h.world.pages.values()]:
        item.publish()
        h.world.touch(item)
    if count:
        checked_file, checked_page = h.connector._process_drive_item, h.connector._shown_page_version

        async def file_refused(item: object, *args: object, **kwargs: object) -> object:
            if item.id == first_file.key:
                raise ConnectionError("no answer")
            return await checked_file(item, *args, **kwargs)

        async def page_refused(web: str, page_id: str, **kwargs: object) -> object:
            if page_id == first_page.uid:
                raise ConnectionError("no answer")
            return await checked_page(web, page_id, **kwargs)

        monkeypatch.setattr(sharepoint, "published_as_listed", lambda _state: None)
        monkeypatch.setattr(h.connector, "_process_drive_item", file_refused)
        monkeypatch.setattr(h.connector, "_shown_page_version", page_refused)
    else:
        async def unreadable(*_: object, **__: object) -> None:
            return None

        monkeypatch.setattr(h.connector, "_drive_item_access", unreadable)
    for _ in range(2):
        _forget_checkpoints(h)
        await h.connector.run_sync()
        assert h.connector.full_sync_coverage().read_failed
        assert h.connector.last_sync_summary["unpublished"] == count


async def test_a_library_that_is_filtered_out_leaves_the_count(make_world, monkeypatch) -> None:
    """Also in a run that cannot read another part of its site."""
    h = await _library(make_world, published=3, never=7, pages=2)
    _whole_run(h)
    await h.connector.run_sync()

    async def no_answer(*_: object) -> None:
        return None

    monkeypatch.setattr(h.connector, "_pass_drive_key_filters", lambda _url: False)
    monkeypatch.setattr(h.connector, "_list_site_pages", no_answer)
    await h.connector.run_sync()
    assert h.connector.last_sync_summary["unpublished"] == 2


@pytest.mark.parametrize(("answer", "count"), [(503, 9), (404, 0)])
async def test_a_site_leaves_the_count_only_when_it_is_gone(make_world, answer, count) -> None:
    h = await _library(make_world, published=3, never=7, pages=2)
    _whole_run(h)
    await h.connector.run_sync()

    root = site_payload("root-site", "https://contoso.sharepoint.com", "root")
    h.world.on("GET", "/v1.0/sites/root", root).on("GET", "/v1.0/sites", page([])).on("GET", f"/v1.0/sites/{SITE_ID}", graph_error(answer, "error"))
    await h.connector.run_sync()
    assert h.connector.last_sync_summary["unpublished"] == count


async def test_a_file_that_is_gone_is_not_counted(make_world, monkeypatch) -> None:
    """SharePoint answers "not found" for it, and Graph too: it is no draft."""
    h = await _library(make_world, published=1, never=1)
    gone = next(i for i in h.world.files.values() if not i.live)
    original = type(h.world).by_uid
    monkeypatch.setattr(h.world, "by_uid", lambda uid: None if uid.lower() == gone.uid else original(h.world, uid))
    graph_item = h.world.graph_item
    monkeypatch.setattr(h.world, "graph_item", lambda item, rest, request: graph_item(item, ["none"] if item is gone else rest, request))
    assert await _counted(h) == ({}, 0)


@KINDS
async def test_the_setting_brings_drafts_in_and_takes_them_out_again(make_world, kind) -> None:
    h, item, ext = await _world_of_one(make_world, kind, 5)
    await _settle(h)
    assert _readers_have(h, ext) is None

    include_unpublished(h, True)
    await h.run()
    assert _readers_have(h, ext) == item.current.text, "the next run finds it, though no change names it"

    include_unpublished(h, False)
    await h.run()
    assert _readers_have(h, ext) is None, "switched off, it leaves again"


@KINDS
async def test_a_newer_draft_of_a_published_item_follows_the_setting(make_world, kind) -> None:
    h, item, ext = await _world_of_one(make_world, kind, 6)
    item.publish()
    item.save(h.world.rng)
    h.world.touch(item)
    await _settle(h)
    published, draft = item.live.text, item.current.text
    assert _readers_have(h, ext) == published

    include_unpublished(h, True)
    await h.run()
    assert _readers_have(h, ext) == draft
    include_unpublished(h, False)
    await h.run()
    assert _readers_have(h, ext) == published


async def _run_without_the_setting(h: Harness) -> None:
    """The run says that a library was not read, or the site: run_sync then reports the site and keeps it as it is."""
    try:
        await h.run()
    except FilterSettingsUnavailableError:
        return
    assert not h.connector._health.complete


@KINDS
@pytest.mark.parametrize("saved", [None, False, "yes"], ids=["never saved", "off", "no yes or no"])
async def test_without_a_yes_no_draft_comes_in(make_world, kind, saved) -> None:
    h, _, ext = await _world_of_one(make_world, kind, 5)
    include_unpublished(h, saved)
    if saved == "yes":
        await _run_without_the_setting(h)
    else:
        await _settle(h)
    assert ext not in h.db.records


@KINDS
async def test_a_fetch_reads_no_draft_that_no_sync_let_in(make_world, kind) -> None:
    """The setting is on, and the next sync has not run: everybody still finds the published version."""
    h, item, ext = await _world_of_one(make_world, kind, 6)
    item.publish()
    item.save(h.world.rng)
    h.world.touch(item)
    await _settle(h)
    record = h.db.records[ext]

    include_unpublished(h, True)
    with pytest.raises(HTTPException) as early:
        await h.fetch(record)
    assert early.value.status_code == 429, "it waits for the sync"
    await h.run()
    assert await h.fetch(h.db.records[ext]) == item.current.text

    include_unpublished(h, False)
    with pytest.raises(HTTPException) as late:
        await h.fetch(h.db.records[ext])
    assert late.value.status_code == 429, "switched off: at once no draft is read"


async def _published_with_a_newer_draft(make_world, kind: str) -> tuple[Harness, str, str, str]:
    """Synced with the setting on: its readers have the draft."""
    h, item, ext = await _world_of_one(make_world, kind, 6)
    item.publish()
    item.save(h.world.rng)
    h.world.touch(item)
    include_unpublished(h, True)
    await _settle(h)
    assert _readers_have(h, ext) == item.current.text != item.live.text
    return h, ext, item.live.text, item.current.text


def _new_instance(h: Harness) -> None:
    """What a restart, or saving the settings, leaves of what the connector had in memory."""
    h.connector._run_drafts, h.connector._drafts_changed = {}, {}
    h.connector._library_drafts, h.connector._drafts_unsettled = {}, set()


async def _run_cut(h: Harness, monkeypatch: pytest.MonkeyPatch, *, before_the_records: bool = False) -> None:
    """A run that ended before it was through with the library: having written the records, or having seen its settings only."""
    step = "_note_draft_settings" if before_the_records else "_keep_draft_settings"
    taken = getattr(h.connector, step)

    async def cut(*args: object) -> None:
        if before_the_records:
            await taken(*args)
        raise RuntimeError("the connector is switched off")

    with monkeypatch.context() as stopped:
        stopped.setattr(h.connector, step, cut)
        with contextlib.suppress(RuntimeError):
            await h.run()


@KINDS
@pytest.mark.parametrize("ends", ["on", "off"])
async def test_switched_during_the_first_sync(make_world, monkeypatch, kind, ends) -> None:
    """No sync was ever through with the library, so nothing says yet under which settings its records were written."""
    h, item, ext = await _world_of_one(make_world, kind, 6)
    item.publish()
    item.save(h.world.rng)
    h.world.touch(item)
    await _run_cut(h, monkeypatch)

    include_unpublished(h, True)
    _new_instance(h)
    await _run_cut(h, monkeypatch, before_the_records=True)
    h.retry.add(ext)
    await h.index_one(ext)

    include_unpublished(h, ends == "on")
    _new_instance(h)
    await _settle(h)
    assert _readers_have(h, ext) == (item.current.text if ends == "on" else item.live.text)


@KINDS
async def test_no_draft_is_read_for_a_record_that_names_the_published_version(make_world, kind) -> None:
    """Such a record is one the last sync could not write again. Whatever led there, the draft would be indexed as that version."""
    h, ext, _, draft = await _published_with_a_newer_draft(make_world, kind)
    record = h.db.records[ext]
    assert await h.fetch(record) == draft
    record.external_revision_id += " 1.0"
    with pytest.raises(HTTPException) as early:
        await h.fetch(record)
    assert early.value.status_code == 429, "it waits for the sync that writes the record again"


@KINDS
async def test_a_record_that_named_the_published_version_is_indexed_when_it_is_written_again(make_world, kind) -> None:
    """Its bytes are those of the last time, and the library hides nothing by now: only the version it named has changed."""
    h, ext, published, draft = await _published_with_a_newer_draft(make_world, kind)
    record = h.db.records[ext]
    record.external_revision_id += " 1.0"
    h.indexed[ext], h.indexed_revision[ext] = published, record.external_revision_id
    h.world.touch(next(i for i in [*h.world.files.values(), *h.world.pages.values()] if ext in (i.key, i.uid)))
    await h.run()
    assert _readers_have(h, ext) == draft


@KINDS
@pytest.mark.parametrize("off_seen_by", ["a run that is cut", "a reindex"])
async def test_switched_off_on_and_off_again_leaves_no_draft_behind(make_world, monkeypatch, kind, off_seen_by) -> None:
    """The record already names the published version when the draft may be read again: were the draft indexed under that
    name, no later run would find anything to index."""
    h, ext, published, draft = await _published_with_a_newer_draft(make_world, kind)

    include_unpublished(h, False)
    _new_instance(h)
    if off_seen_by == "a reindex":
        await h.connector.reindex_records([h.db.records[ext]])
    else:
        await _run_cut(h, monkeypatch)

    include_unpublished(h, True)
    _new_instance(h)
    h.retry.add(ext)
    await h.index_one(ext)
    await h.run()
    assert _readers_have(h, ext) == draft

    include_unpublished(h, False)
    _new_instance(h)
    await h.run()
    assert _readers_have(h, ext) == published


@KINDS
async def test_a_rule_that_says_is_not_lets_no_draft_in(make_world, kind) -> None:
    h, _, ext = await _world_of_one(make_world, kind, 5)
    include_unpublished(h, True)
    h.world.lib.included = h.world.pages_lib.included = False
    h.connector.config_service.config["filters"]["sync"]["values"]["include_unpublished"]["operator"] = "is_not"
    await _settle(h)
    assert ext not in h.db.records


@KINDS
async def test_a_setting_that_cannot_be_read_changes_nothing(make_world, kind) -> None:
    h, item, ext = await _world_of_one(make_world, kind, 5)
    include_unpublished(h, True)
    await _settle(h)
    record, digest = h.db.records[ext], digest_key(h.checkpoints, "library/" if kind == "file" else "pages/")
    saved = h.connector.config_service.config

    async def refused(path: str, *_: object, **__: object) -> object:
        if path.endswith("/config"):
            raise ConnectionError("the settings store is away")
        return None

    get_config = h.connector.config_service.get_config
    h.connector.config_service.get_config = refused
    item.save(h.world.rng)
    h.world.touch(item)
    await _run_without_the_setting(h)
    assert ext in h.db.records, "nothing is taken out for it"
    assert digest_key(h.checkpoints, "library/" if kind == "file" else "pages/") == digest
    with pytest.raises(HTTPException) as away:
        await h.fetch(record)
    assert away.value.status_code == 503, "our own outage, not a fault of the person or of SharePoint"

    h.connector.config_service.get_config = get_config
    assert h.connector.config_service.config is saved
    await _settle(h)
    assert _readers_have(h, ext) == item.current.text


async def test_a_library_that_hides_nothing_is_not_read_again(make_world, monkeypatch) -> None:
    h = await _library(make_world, published=2, never=2)
    _fix_library(h, True, False, READER)
    await _settle(h)
    asked = len(h.world.requests)

    async def not_asked(*_: object, **__: object) -> object:
        raise FilterSettingsUnavailableError("not needed here")

    include_unpublished(h, True)
    monkeypatch.setattr("app.connectors.sources.microsoft.sharepoint_online.connector.read_saved_filters", not_asked)
    await h.run()
    listings = [r for r in h.world.requests[asked:] if r.url.path == delta_path() and "token=" not in str(r.url)]
    assert listings == [] and h.connector._health.complete


@pytest.mark.timeout(900)
@pytest.mark.parametrize("eager", [False, True], ids=["indexed after the run", "indexed while it lists"])
async def test_generated_worlds_with_the_setting_switched_on_and_off(make_world, eager) -> None:
    totals, overs = await _generated_worlds(make_world, eager=eager, switched=True)
    print(f"seed={SEED} eager={eager}: {dict(totals)}")
    assert not overs, overs[:10]


@pytest.mark.timeout(600)
async def test_the_setting_switched_while_a_run_reads(make_world) -> None:
    for seed in range(SEED + 10, SEED + 22):
        h = await make_world(seed, n_files=4, n_pages=2)
        await _settle(h)
        item_state, reads = h.world.item_state, []

        def switched(*args: object, h: Harness = h, item_state: object = item_state, reads: list = reads, **kw: object) -> dict:
            reads.append(1)
            if len(reads) % 3 == 1:
                include_unpublished(h, not h.world.lib.included)
            return item_state(*args, **kw)

        h.world.item_state = switched
        for _ in range(3):
            h.world.act()
            await h.run()
        h.world.item_state = item_state
        await _settle(h)
        assert [v for v in h.verdicts() if v[1] == "OVER"] == [], seed
