# pyright: ignore-file

"""
Drupal Wiki on the simulator – incremental and full syncs
=========================================================

Each test changes pages, attachments and spaces in the simulated wiki, syncs, and checks the records and who opens
them against the simulator's oracle (sim_world.py). The incremental sync lists each space's pages with
``modifiedAfter`` its own checkpoint, so a change counts only when the wiki moves the page's ``lastModified`` (the
simulator's ``bumps_last_modified``: an edit and an attachment by default, help.drupal-wiki.com/node/605).

  TC-DWSIM-SYNC-001  New pages (one under a parent), edited body, renamed page, new and replaced attachment: one
                     incremental sync makes the records, names and revisions right
  TC-DWSIM-SYNC-002  A page moved from an open space into a protected one, on a wiki whose move stamps lastModified:
                     the incremental sync moves its access with it
  TC-DWSIM-SYNC-003  A page moved, a page deleted, a space deleted: the full sync makes access right again
  TC-DWSIM-SYNC-004  Full resync: the same record ids, nothing lost, a page the incremental sync could not see (stamped
                     before its checkpoint) picked up
  TC-DWSIM-SYNC-005  A page moved to the trash (the trash extension on; a trashed page hidden, or listed in the trash
                     space) and restored: gone after a full sync, back after the next full sync
  TC-DWSIM-SYNC-K01  [strict xfail] A move that leaves lastModified alone: the incremental sync moves the access
  TC-DWSIM-SYNC-K02  [strict xfail] A page and an attachment deleted: gone after the incremental sync
  TC-DWSIM-SYNC-K03  [strict xfail] A page restored from the trash after a full sync removed it: back after the
                     incremental sync
"""

from __future__ import annotations

import pytest

from connectors.drupal_wiki.sim_world import (
    CONNECTOR,
    DrupalWikiWorld,
    of_type,
    op,
    succeeded,
)

PROTECTED, OPEN_SPACE = "Platform", "Payments"
MOVE_NOT_RELISTED = (f"{CONNECTOR}:1236: the incremental sync lists a space's pages with modifiedAfter its own "
                     "checkpoint; a move that does not stamp lastModified (H605: lastModified is the last revision) is "
                     "never listed again, so the page keeps its old space's access until a full sync")
DELETES_ON_FULL_SYNC_ONLY = (f"{CONNECTOR}:739: deletions are found only by a full sync (full_sync_deletes_unseen); "
                             "the incremental sync lists changed pages only, so a deleted page or attachment stays "
                             "readable until then")

RESTORE_NOT_RELISTED = (f"{CONNECTOR}:1243: a page restored from the trash keeps the lastModified it had (the wiki "
                        "stamps a revision, not a restore), so the incremental sync never lists it again and its "
                        "record, unlinked by the full sync that saw it gone, stays unreadable until the next full sync")


def space_id(w: DrupalWikiWorld, name: str) -> int:
    return next(int(s) for s, sp in w.x["spaces"].items() if sp["name"] == name)


async def two_spaces(w: DrupalWikiWorld, **start: object) -> tuple[int, int]:
    """A connector on the protected and the open space only: (protected, open)."""
    await w.start(enable=False, **start)
    sid, open_sid = space_id(w, PROTECTED), space_id(w, OPEN_SPACE)
    w.include = {sid, open_sid}
    w.set_filters()
    w.oracle()
    assert succeeded(await w.enable())
    return sid, open_sid


@pytest.mark.integration
@pytest.mark.drupal_wiki_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDrupalWikiSimSync:

    async def test_tc_dwsim_sync_001_content_changes(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        sid, open_sid = await two_spaces(w)
        pages = w.pages_in(open_sid)
        edited, renamed, host = pages[0], pages[1], pages[2]
        before = {r["externalRecordId"]: r for r in await w.records()}
        added = w.mutate(op("page_create", space=open_sid, title="it-drupal-wiki new page", body="<p>Fresh.</p>"),
                         op("page_create", space=sid, title="it-drupal-wiki new protected page", parent=w.pages_in(sid)[0]),
                         op("page_edit", id=edited, body_extra="An added paragraph."),
                         op("page_rename", id=renamed, title="Renamed by it-drupal-wiki"),
                         op("attachment_add", page=host, file_name="it-notes.txt", content="hello"),
                         op("attachment_update", id=int(next(a for a, att in w.x["attachments"].items()
                                                             if att["page"] in pages))))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after new, edited and renamed pages and attachments")
        after = {r["externalRecordId"]: r for r in await w.records()}
        assert after[f"page:{renamed}"]["recordName"] == "Renamed by it-drupal-wiki"
        assert after[f"page:{edited}"]["externalRevisionId"] != before[f"page:{edited}"]["externalRevisionId"], (
            "an edited page kept its revision")
        assert after[f"page:{edited}"]["id"] == before[f"page:{edited}"]["id"], "an edited page got a new record"
        assert f"page:{added[0]['page']}" in after and f"page:{added[1]['page']}" in after

    async def test_tc_dwsim_sync_002_move_that_stamps_last_modified(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        sid, open_sid = await two_spaces(w, knobs={"bumps_last_modified": ["edit", "attach", "move"]})
        w.mutate(op("page_move", id=w.pages_in(open_sid)[-1], space=sid))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an open page moved into a protected space (move stamps lastModified)")

    async def test_tc_dwsim_sync_003_full_sync_after_moves_and_deletes(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid, open_sid = space_id(w, PROTECTED), space_id(w, OPEN_SPACE)
        gone = space_id(w, "Identity")
        w.include = {sid, open_sid, gone}
        w.set_filters()
        assert succeeded(await w.enable())
        w.mutate(op("page_move", id=w.pages_in(open_sid)[-1], space=sid),
                 op("page_delete", id=w.pages_in(sid)[0]),
                 op("space_delete", id=gone))
        assert succeeded(await w.sync(full=True))
        found = await w.assert_matches_source("full sync after a move, a page deleted and a space deleted")
        assert not of_type(found, "STALE")

    async def test_tc_dwsim_sync_004_full_resync(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        _sid, open_sid = await two_spaces(w)
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        # Stamped a day before the checkpoint: no incremental sync lists it.
        unseen = w.mutate(op("page_create", space=open_sid, title="it-drupal-wiki backdated page",
                             at=min(w.x["pages"][str(p)]["lastModified"] for p in w.pages_in(open_sid)) - 86400)
                        )[0]["page"]
        assert succeeded(await w.sync())
        assert f"page:{unseen}" not in {r["externalRecordId"] for r in await w.records()}, (
            "the backdated page was listed by the incremental sync, so this test proves nothing about the full one")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full resync")
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        assert {k: v for k, v in after.items() if k in before} == before, "a full resync changed record ids"
        assert f"page:{unseen}" in after

    # hidden: a trashed page is in no listing and answers 404; trash_space: it is listed in the TRASH space, which only
    # two system roles read (help.drupal-wiki.com/node/460). The vendor does not document which.
    @pytest.mark.parametrize("visibility", ["hidden", "trash_space"])
    async def test_tc_dwsim_sync_005_trash_and_restore(self, drupal_wiki_world: DrupalWikiWorld,
                                                       visibility: str) -> None:
        w = drupal_wiki_world
        _sid, open_sid = await two_spaces(w, knobs={"trash_extension": True, "trashed_visibility": visibility})
        page = w.pages_in(open_sid)[0]
        w.mutate(op("page_delete", id=page, mode="ui"))
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("full sync after a page went to the trash")
        w.mutate(op("page_restore", id=page))
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("full sync after the page was restored")

    @pytest.mark.xfail(strict=True, reason=RESTORE_NOT_RELISTED)
    async def test_tc_dwsim_sync_k03_restore_incremental(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        _sid, open_sid = await two_spaces(w, knobs={"trash_extension": True})
        page = w.pages_in(open_sid)[0]
        w.mutate(op("page_delete", id=page, mode="ui"))
        assert succeeded(await w.sync(full=True))
        w.mutate(op("page_restore", id=page))
        assert succeeded(await w.sync())
        await w.assert_matches_source("incremental sync after the page was restored")

    @pytest.mark.xfail(strict=True, reason=MOVE_NOT_RELISTED)
    async def test_tc_dwsim_sync_k01_move_incremental(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        sid, open_sid = await two_spaces(w)
        w.mutate(op("page_move", id=w.pages_in(open_sid)[-1], space=sid),
                 op("page_move", id=w.pages_in(sid)[-1], space=open_sid))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after pages moved between an open and a protected space")

    @pytest.mark.xfail(strict=True, reason=DELETES_ON_FULL_SYNC_ONLY)
    async def test_tc_dwsim_sync_k02_delete_incremental(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        sid, open_sid = await two_spaces(w)
        attachment = next(a for a, att in w.x["attachments"].items() if att["page"] in w.pages_in(open_sid))
        w.mutate(op("page_delete", id=w.pages_in(sid)[0]), op("attachment_delete", id=int(attachment)))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a page and an attachment were deleted")
