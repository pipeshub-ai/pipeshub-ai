"""A fetch inside a window where drafts are hidden at the source while the kept digest says they are shown, and the
window closes before the next sync.

Drafts hidden live, the digest says shown: a fetch then reads the published version, or refuses a never-published
item. If drafts are shown again before the next sync, that sync reads the same settings as its digest and sees no eTag
move, so nothing would revisit the record. A fetch on settings that differ from the kept digest, in either direction,
therefore waits (the settling 429) until a complete sync has kept them.
"""
from __future__ import annotations

from sharepoint_behaviour_fakes import site_record_group
from test_sharepoint_draft_sync_worlds import (  # noqa: F401
    AUTHOR,
    READER,
    _fix_library,
    _settle,
    make_world,
)


async def _run_with_window(h, *, during) -> None:
    """One sync, then the after-run indexing pass inside a window opened by ``during`` and closed right after it."""
    c = h.connector
    c._reset_permission_caches()
    c._metadata_reader().new_sync()
    c._health = type(c._health)()
    before = set(h.db.records)
    await c._sync_site_content(site_record_group(c))
    during(hidden=True)
    await h.index(before)
    for ext in sorted(h.retry):
        await h.index_one(ext)
    during(hidden=False)


def _window(h):  # noqa: ANN202
    def toggle(*, hidden: bool) -> None:
        h.world.lib.visibility = AUTHOR if hidden else READER
        h.world.clock += 1
    return toggle


async def test_an_edit_fetched_in_a_hidden_window_converges_once_drafts_are_shown_again(make_world) -> None:  # noqa: F811
    h = await make_world(61803398, n_files=1, n_pages=0)
    _fix_library(h, True, False, READER)                 # minor versions, drafts shown to readers
    item = next(iter(h.world.files.values()))
    item.restart()
    item.save(h.world.rng)
    item.publish()                                        # 1.0
    item.save(h.world.rng)                                # 1.1 draft, readers see it
    h.world.touch(item)
    await _settle(h)
    assert h.indexed[item.key] == item.current.text
    item.save(h.world.rng)                                # 1.2 draft, eTag moves
    h.world.touch(item)
    await _run_with_window(h, during=_window(h))          # fetched while drafts are briefly hidden: 1.0
    assert h.indexed[item.key] != item.current.text, "the window's fetch does not read the draft"
    await _settle(h, 3)
    assert h.indexed[item.key] == item.current.text, "the draft readers see never reaches the index"


async def test_a_new_file_refused_in_a_hidden_window_converges_once_drafts_are_shown_again(make_world) -> None:  # noqa: F811
    h = await make_world(61803399, n_files=1, n_pages=0)
    _fix_library(h, True, False, READER)
    await _settle(h)
    fresh = h.world.new_item(h.world.files, h.world.lib, "f")   # 0.1, never published; readers see it (drafts shown)
    h.world.touch(fresh)                                  # changed after the last sync's token, so the next sync lists it
    await _run_with_window(h, during=_window(h))          # listed, then fetched while drafts are hidden: 422
    assert h.indexed.get(fresh.key) is None, "the window's fetch does not read the draft"
    await _settle(h, 3)
    assert h.indexed.get(fresh.key) == fresh.current.text, "a file readers see stays unindexed"
