# pyright: ignore-file

"""
Outlook on the Microsoft Graph simulator: sync filters and indexing settings
============================================================================

  TC-OLSIM-FLT-001  Standard folders In [Inbox] keeps Inbox mail (with its subfolders') and, custom folders being on
                    by default, every custom folder's; switched to custom folders off with no selection, only the
                    standard folders' own mail but Deleted Items' stays (a folder below a standard one is custom)
  TC-OLSIM-FLT-002  Received date after a moment: older mail and group posts are not synced; switched to before it,
                    the scope follows for every person
  TC-OLSIM-FLT-003  Users In [some people]: only their mailboxes; Groups In [one group]: only that group's conversations
  TC-OLSIM-IDX-001  Manual indexing: mail and attachments are synced but not indexed
  TC-OLSIM-IDX-002  Index Emails off, attachments on: mail waits, attachments are indexed; group conversations off
"""

from collections import Counter

import pytest

from connectors.onedrive.graph_sim_world import (
    NOT_INDEXED,
    GraphWorld,
    Scope,
    date_filter,
    iso_ms,
    succeeded,
)

STANDARD = ("Inbox", "Sent Items", "Drafts", "Archive", "Outbox", "Junk Email", "Conversation History", "Deleted Items")


def _mail(m: dict) -> bool:
    return "mailbox" in m


def _cut(times: list[int]) -> int:
    t = sorted(set(times))
    k = len(t) // 2
    return (t[k - 1] + t[k]) // 2 // 1000 * 1000


@pytest.mark.integration
@pytest.mark.outlook_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOutlookSimFilters:

    async def test_tc_olsim_flt_001_folders(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        assert succeeded(await w.start(filters={"folders": {"operator": "in", "type": "multiselect", "value": ["Inbox"]}}))
        await w.assert_matches_source("Standard folders In [Inbox]",
                                      Scope(lambda m: not _mail(m) or m["top"] == "Inbox" or m["top"] not in STANDARD))
        await w.set_filters({"custom_folders": {"operator": "is", "type": "boolean", "value": False}})
        assert succeeded(await w.enable())
        await w.assert_matches_source("custom folders off",
                                      Scope(lambda m: not _mail(m) or (m["top"] in STANDARD and m["top"] != "Deleted Items"
                                                                      and not m["nested"])))

    async def test_tc_olsim_flt_002_received_date(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        mail = [m for m in w.oracle().meta.values() if _mail(m) and m.get("received")]
        # The filter applies to group posts too (OutlookConnector._process_group_thread), by their receivedDateTime.
        cut = _cut([iso_ms(m["received"]) for m in mail])
        assert succeeded(await w.start(filters=date_filter("received_date", after_ms=cut)))
        await w.assert_matches_source("received after the middle mail",
                                      Scope(lambda m: (iso_ms(m.get("received")) or 0) >= cut))
        await w.set_filters(date_filter("received_date", before_ms=cut))
        assert succeeded(await w.enable())
        await w.assert_matches_source("received before the middle mail",
                                      Scope(lambda m: (iso_ms(m.get("received")) or 0) < cut))

    async def test_tc_olsim_flt_003_users_and_groups(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        synced = sorted(e for e in w.synced_people() if e in w.people)
        chosen = synced[: max(2, len(synced) // 3)]
        assert succeeded(await w.start(filters={"users": {"operator": "in", "type": "multiselect", "value": chosen}}))
        await w.assert_matches_source(f"Users In {chosen}", Scope(lambda m: not _mail(m) or m["mailbox"] in chosen))
        groups = Counter(m["group_mail"] for m in w.oracle().meta.values() if m.get("group_mail"))
        group = groups.most_common(1)[0][0]
        await w.set_filters({"groups": {"operator": "in", "type": "multiselect", "value": [group]}})
        assert succeeded(await w.enable())
        await w.assert_matches_source(f"Groups In [{group}]", Scope(lambda m: _mail(m) or m.get("group_mail") == group))


@pytest.mark.integration
@pytest.mark.outlook_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOutlookSimIndexing:

    async def test_tc_olsim_idx_001_manual_indexing(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        assert succeeded(await w.start(manual_indexing=True))
        records = await w.records()
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {Counter(r['indexingStatus'] for r in records)}")

    async def test_tc_olsim_idx_002_mails_off_attachments_on(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        off = {"operator": "is", "type": "boolean", "value": False}
        assert succeeded(await w.start(manual_indexing=False, indexing={"mails": off, "group_conversations": off}))
        records = await w.records()
        by_type = {t: Counter(r["indexingStatus"] for r in records if r["recordType"] == t)
                   for t in {r["recordType"] for r in records}}
        assert set(by_type.get("MAIL", {})) == {NOT_INDEXED}, f"mail indexed with Index Emails off: {by_type}"
        assert set(by_type.get("GROUP_MAIL", {})) == {NOT_INDEXED}, f"conversations indexed while off: {by_type}"
        files = by_type.get("FILE", Counter())
        assert files and NOT_INDEXED not in files, f"attachments wait with Index Attachments on: {by_type}"
