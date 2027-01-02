# pyright: ignore-file

"""
Drupal Wiki on the simulator – what is gone at the source, and a full sync
===========================================================================

A page, attachment or space deleted in the wiki must stop being readable in PipesHub, after an incremental sync as after
a full one; a sync keeps what it could not read.

  TC-DWSIM-DEL-001  Pages and an attachment deleted while the connector is disabled: the sync after enabling it
                    removes them
  TC-DWSIM-DEL-002  A full sync whose page listing of one space fails persistently removes nothing and does not report
                    success; the next clean full sync matches the wiki
  TC-DWSIM-DEL-003  A space deleted with its pages: the incremental sync removes pages and space
  TC-DWSIM-DEL-004  A page sent to the trash from the UI (the trash extension on; hidden, or listed in the trash
                    space), then restored with lastModified unchanged: the next incremental sync removes them, then has the
                    restored one back
  TC-DWSIM-DEL-005  An attachment deleted while its page's lastModified stays: removed by an incremental sync
  TC-DWSIM-DEL-006  A page deleted whose sub-pages stay (they move one level up)
  TC-DWSIM-DEL-007  A page with a sub-page and an attachment sent to a trash space the wiki reports as open: page and
                    attachment move there and nobody reads them; the sub-page moves one level up and keeps its readers
"""

import pytest
from connectors.drupal_wiki.sim_instances import HANDBOOK_SPACE, ROOT_PAGE, TRASH_SPACE
from connectors.drupal_wiki.sim_world import DrupalWorld, succeeded

PAGE_LIST = r"^/api/rest/scope/api/page$"


@pytest.mark.integration
@pytest.mark.drupal_wiki_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDrupalWikiSimDeletion:

    async def test_tc_dwsim_del_001_gone_while_the_connector_was_disabled(self, drupal_world: DrupalWorld) -> None:
        w = drupal_world
        assert succeeded(await w.start())
        w.client.toggle_sync(w.connector_id, enable=False)
        await w._wait_idle()
        w.mutate(("page_delete", {"id": 109}), ("page_delete", {"id": 303}))
        assert succeeded(await w.enable())
        await w.assert_matches_source("after enabling the connector with pages deleted meanwhile")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")

    async def test_tc_dwsim_del_002_full_sync_that_could_not_read_a_space_keeps_it(self, drupal_world: DrupalWorld) -> None:
        w = drupal_world
        assert succeeded(await w.start())
        before = await w.holdings()
        w.mutate(("page_delete", {"id": 109}))
        w.faults({"match": {"path_regex": PAGE_LIST}, "effect": {"type": "status", "code": 503},
                  "trigger": {"max_times": 500}})
        outcome = await w.sync(full=True)
        w.clear_faults()
        assert not succeeded(outcome), "a full sync that could not list any page reported success"
        await w.assert_kept_not_overshared(before, "after a full sync that could not list the pages")
        held = await w.holdings()
        assert held["records"] >= before["records"], f"a full sync that read nothing removed {before['records'] - held['records']}"
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after the clean full sync")

    async def test_tc_dwsim_del_003_space_deleted(self, drupal_world: DrupalWorld) -> None:
        w = drupal_world
        assert succeeded(await w.start())
        w.mutate(("space_delete", {"id": HANDBOOK_SPACE}))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a space was deleted")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")

    @pytest.mark.parametrize("visibility", ["hidden", "trash_space"])
    async def test_tc_dwsim_del_004_page_in_the_trash_and_restored(self, drupal_world: DrupalWorld,
                                                                   visibility: str) -> None:
        w = drupal_world
        assert succeeded(await w.start(knobs={"trash_extension": True, "trashed_visibility": visibility}))
        w.mutate(("page_delete", {"id": 402, "mode": "ui"}), ("page_delete", {"id": 202, "mode": "ui"}))
        in_trash = w.sim.other_spaces[TRASH_SPACE].pages
        if visibility == "trash_space":
            in_trash.update({402: {}, 202: {}})
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after pages went to the trash ({visibility})")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")
        w.mutate(("page_restore", {"id": 202}))
        in_trash.pop(202, None)
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the page was restored (its lastModified did not change)")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync with the page restored")

    async def test_tc_dwsim_del_005_attachment_deleted_under_an_unchanged_page(self, drupal_world: DrupalWorld) -> None:
        w = drupal_world
        assert succeeded(await w.start(knobs={"bumps_last_modified": ["edit"]}))
        w.mutate(("attachment_delete", {"id": 5000}))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an attachment was deleted under a page whose lastModified stayed")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")

    async def test_tc_dwsim_del_006_page_deleted_and_its_children_stay(self, drupal_world: DrupalWorld) -> None:
        w = drupal_world
        assert succeeded(await w.start())
        w.mutate(("page_delete", {"id": ROOT_PAGE}), ("page_edit", {"id": 102, "body_extra": "<p>moved up</p>"}))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a page was deleted and its child edited")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")

    async def test_tc_dwsim_del_007_page_with_a_sub_page_and_a_file_in_the_trash(self, drupal_world: DrupalWorld) -> None:
        w = drupal_world
        assert await w.start(enable=False, knobs={"trash_extension": True, "trashed_visibility": "trash_space"}) is None
        # Page 103 hangs under 102 and has the sub-page 107, whose lastModified the deletion leaves alone.
        added, _ = w.mutate(("attachment_add", {"page": 103, "file_name": "setup.txt", "content": "how to start"}),
                            ("space_update", {"id": TRASH_SPACE, "access": "AUTHENTICATED"}))
        trash = w.sim.other_spaces[TRASH_SPACE]
        trash.access = "AUTHENTICATED"
        assert succeeded(await w.enable())
        await w.assert_matches_source("after the first sync")
        w.mutate(("page_delete", {"id": 103, "mode": "ui"}))
        trash.pages[103] = {added["attachment"]: "setup.txt"}
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a page with a sub-page and a file went to the trash")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")
