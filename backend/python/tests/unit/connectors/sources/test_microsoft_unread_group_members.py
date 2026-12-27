"""Outlook and SharePoint: a group whose member read Microsoft refuses keeps its stored members for at most
``UNCONFIRMED_SYNCS_BEFORE_CLOSE`` syncs in a row, then is written with no members.

Before, the stored members were kept for as long as the refusal lasted, so a person removed from the group kept
reading its mail, posts and files with no bound.
"""

import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.microsoft.common.account_check import (
    GROUP_CHECK_KEY,
    UNCONFIRMED_SYNCS_BEFORE_CLOSE,
)
from app.connectors.sources.microsoft.common.msgraph_client import EmptyGraphAnswer
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SyncHealth,
)
from app.services.notification.types import NotificationOutcome
from tests.support.log_capture import logged_line
from tests.unit.connectors.sources.microsoft.source_accounts_stub import (
    stub_source_accounts,
)

N = UNCONFIRMED_SYNCS_BEFORE_CLOSE


class _SyncPoint:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}
        self.fail_reads = False

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        if self.fail_reads:
            raise RuntimeError("store down")
        return dict(self.data.get(key, {}))

    async def update_sync_point(self, key: str, sync_point_data: dict[str, Any]) -> None:
        # As the stores do: a write is merged into the stored point, and a field written as None goes.
        self.data[key] = {k: v for k, v in {**self.data.get(key, {}), **sync_point_data}.items() if v is not None}


def _odata(code: int) -> ODataError:
    e = ODataError()
    e.response_status_code = code
    return e


def _member(email: str) -> MagicMock:
    m = MagicMock()
    m.mail = m.user_principal_name = email
    m.display_name = email
    m.id = f"u-{email.split('@')[0]}"  # the Entra id the user cache names the address by
    m.odata_type = "#microsoft.graph.user"
    return m


def _group(gid: str) -> MagicMock:
    g = MagicMock()
    g.id = gid
    g.display_name = gid
    g.description = None
    g.additional_data = {}
    g.mail = f"{gid}@x.com"
    g.mail_nickname = gid
    g.created_date_time = None
    return g


def _processor() -> MagicMock:
    proc = MagicMock()
    proc.org_id = "org"
    proc.on_new_user_groups = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.note_kept_user_group = AsyncMock()
    proc.skips_permission_writes = AsyncMock(return_value=False)
    return proc


def _written(proc: MagicMock, gid: str) -> list[list[str]]:
    """The member emails of every write of group ``gid``, in order."""
    out = []
    for call in proc.on_new_user_groups.await_args_list:
        for group, users in call.args[0]:
            if group.source_user_group_id == gid:
                out.append([u.email for u in users])
    return out


class Outlook:
    def __init__(self) -> None:
        self.proc = _processor()
        self.c = stub_source_accounts(OutlookConnector(logging.getLogger("t"), self.proc, MagicMock(), MagicMock(), "c1", "team", "creator"))
        self.c.user_sync_point = _SyncPoint()
        self.c.notify_and_wait = AsyncMock(return_value=NotificationOutcome.SENT)
        self.c.sync_filters = FilterCollection()
        self.c._skipped = {"mailboxes": 0, "folders": 0, "groups": 0, "mails": 0}
        self.c._full_sync_incomplete = False
        self.c._user_cache = {"ann@x.com": "u-ann"}
        self.c._get_all_microsoft_365_groups = AsyncMock(return_value=[_group("g1")])
        self.c._drop_missing_groups = AsyncMock()
        self.c._transform_group_to_record_group = MagicMock(return_value=None)
        self.c.external_users_client = MagicMock()
        self.answer: object = [_member("ann@x.com")]
        self.answers: dict[str, object] = {}  # per group, over ``answer``

        def builder(gid: str) -> MagicMock:
            async def get(*_a: object, **_k: object) -> MagicMock:
                answer = self.answers.get(gid, self.answer)
                if isinstance(answer, BaseException):
                    raise answer
                page = MagicMock()
                page.value, page.odata_next_link = answer, None
                return page

            b = MagicMock()
            b.transitive_members.get = get
            return b

        self.c.external_users_client.client.groups.by_group_id.side_effect = builder

    async def sync(self) -> None:
        await self.c._sync_user_groups()


class SharePoint:
    def __init__(self) -> None:
        self.proc = _processor()
        self.c = stub_source_accounts(SharePointConnector(logging.getLogger("t"), self.proc, MagicMock(), MagicMock(), "c1", "team", "creator"))
        self.c.user_sync_point = _SyncPoint()
        self.c._group_grace.sync_point = self.c.user_sync_point
        self.c.notify_and_wait = AsyncMock(return_value=NotificationOutcome.SENT)
        self.c.msgraph_client = MagicMock()
        self.c.msgraph_client.get_all_user_groups = AsyncMock(return_value=[_group("g1")])
        self.c.msgraph_client.get_groups_delta_response = AsyncMock(
            return_value={"groups": [_group("g1")], "delta_link": "https://graph/next-delta"})
        self.c._containing_groups = AsyncMock(return_value=[])
        self.c.client = MagicMock()

        def by_group_id(gid: str) -> MagicMock:
            b = MagicMock()
            b.get = AsyncMock(return_value=_group(gid))
            return b

        self.c.client.groups.by_group_id.side_effect = by_group_id
        self.answer: object = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]
        self.answers: dict[str, object] = {}  # per group, over ``answer``

        async def members(group_id: str, is_owner: bool = False) -> list[dict]:
            answer = self.answers.get(group_id, self.answer)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        self.c._fetch_graph_group_members = members
        self.applied: list[bool] = []
        self.full = False

    async def sync(self) -> None:
        g = self.c._group_grace
        await g.load()
        try:
            if self.full:
                await self.c._perform_initial_full_sync()
            else:
                self.applied.append(await self.c._perform_delta_sync("https://graph/delta", "k"))
            await self.c._reread_closed_groups()
        finally:
            await g.finish()  # as run_sync does


WORLDS = {"outlook": Outlook, "sharepoint": SharePoint}


@pytest.fixture(params=["outlook", "sharepoint-delta", "sharepoint-full"])
def world(request: pytest.FixtureRequest) -> Outlook | SharePoint:
    w = WORLDS[request.param.split("-")[0]]()
    if request.param == "sharepoint-full":
        w.full = True
    return w


@pytest.mark.asyncio
async def test_a_lasting_refusal_withdraws_the_stored_members_at_the_bound_and_tells_the_owner_once(
        world: Outlook | SharePoint, caplog: pytest.LogCaptureFixture) -> None:
    await world.sync()
    assert _written(world.proc, "g1") == [["ann@x.com"]]
    world.answer = _odata(403)
    for _ in range(N - 1):
        await world.sync()
    assert _written(world.proc, "g1") == [["ann@x.com"]], "kept within the grace"
    world.c.notify_and_wait.assert_not_awaited()
    with caplog.at_level(logging.ERROR):
        await world.sync()
    assert _written(world.proc, "g1")[-1] == [], "the stored members lose the group's access at the bound"
    assert any("unverified past the grace" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    world.c.notify_and_wait.assert_awaited_once()
    await world.sync()
    assert _written(world.proc, "g1")[-1] == [], "stays closed while the refusal lasts"
    world.c.notify_and_wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_read_after_the_close_writes_the_members_back(world: Outlook | SharePoint) -> None:
    world.answer = _odata(403)
    for _ in range(N):
        await world.sync()
    assert _written(world.proc, "g1")[-1] == []
    world.answer = [_member("ann@x.com")] if isinstance(world, Outlook) else [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]
    await world.sync()
    assert _written(world.proc, "g1")[-1] == ["ann@x.com"]
    assert world.c.user_sync_point.data[GROUP_CHECK_KEY]["streaks"] == "{}"


@pytest.mark.asyncio
async def test_a_successful_read_starts_the_count_again(world: Outlook | SharePoint) -> None:
    ok = world.answer
    for _ in range(3):
        world.answer = _odata(503)
        for _ in range(N - 1):
            await world.sync()
        world.answer = ok
        await world.sync()
    assert [] not in _written(world.proc, "g1")
    world.c.notify_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_read_that_never_reached_microsoft_keeps_and_is_not_counted(world: Outlook | SharePoint) -> None:
    world.answer = ConnectionError("transport closed")
    for _ in range(N + 2):
        await world.sync()
    assert [] not in _written(world.proc, "g1")
    world.c.notify_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_count_closes_no_group(world: Outlook | SharePoint) -> None:
    world.c.user_sync_point.fail_reads = True
    world.answer = _odata(403)
    for _ in range(N + 2):
        await world.sync()
    assert [] not in _written(world.proc, "g1")


@pytest.mark.asyncio
async def test_sharepoint_moves_past_a_change_page_once_its_group_is_closed_and_applies_the_next_page() -> None:
    """A group refused for good (hidden membership) held its group-change page forever, so a member removal on a
    later page was never read. Past the grace the page moves on and the closed group is read again each sync."""
    w = SharePoint()
    pages = {"https://graph/delta": {"groups": [_group("g1")], "next_link": "https://graph/delta?page=2"},
             "https://graph/delta?page=2": {"groups": [_group("g2")], "delta_link": "https://graph/next-delta"}}
    w.c.msgraph_client.get_groups_delta_response = AsyncMock(side_effect=lambda url: pages[url])
    w.c.user_group_sync_point = MagicMock(update_sync_point=AsyncMock())
    w.answers["g1"] = _odata(403)
    w.answers["g2"] = []  # ann left g2
    for _ in range(N - 1):
        await w.sync()
    assert _written(w.proc, "g2") == [] and w.applied == [False] * (N - 1), "held within the grace"
    await w.sync()
    assert _written(w.proc, "g1")[-1] == [] and _written(w.proc, "g2")[-1] == [], "closed, and the next page applied"
    assert w.applied[-1] is True
    w.c.user_group_sync_point.update_sync_point.assert_any_await("k", {"nextLink": None, "deltaLink": "https://graph/next-delta"})
    pages["https://graph/delta"] = {"groups": [], "delta_link": "https://graph/next-delta"}  # nothing changed since
    reads = w.c.client.groups.by_group_id.call_count
    await w.sync()
    assert w.c.client.groups.by_group_id.call_count == reads + 1, "the closed group is read again each sync"
    w.answers["g1"] = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]
    await w.sync()
    assert _written(w.proc, "g1")[-1] == ["ann@x.com"], "its first good read writes the members back"


@pytest.mark.asyncio
async def test_a_page_with_no_body_is_not_the_end_of_the_member_list() -> None:
    """Outlook and SharePoint: a members page answered with no body raises (it would save the pages read so far, or
    none, as the whole group) and is counted like a refusal, so it keeps the stored members only for the grace."""
    o = Outlook()
    full = MagicMock(value=[_member("ann@x.com")], odata_next_link="https://graph/next")
    builder = MagicMock()
    builder.transitive_members.get = AsyncMock(return_value=None)
    o.c.external_users_client.client.groups.by_group_id.side_effect = lambda gid: builder
    with pytest.raises(EmptyGraphAnswer):
        await o.c._get_group_members("g1")
    builder.transitive_members.get = AsyncMock(return_value=full)
    builder.transitive_members.with_url.return_value.get = AsyncMock(return_value=None)
    with pytest.raises(EmptyGraphAnswer):
        await o.c._get_group_members("g1")
    for _ in range(N):
        await o.sync()
    assert _written(o.proc, "g1") == [[]], "never a partial list; closed at the bound like a refusal"

    sp = SharePoint()
    del sp.c._fetch_graph_group_members  # the real read
    sp.c._disabled_set_unknown = False
    members = MagicMock()
    sp.c.client.groups.by_group_id.side_effect = lambda gid: MagicMock(transitive_members=members)
    members.get = AsyncMock(return_value=None)
    with pytest.raises(EmptyGraphAnswer):
        await sp.c._fetch_graph_group_members("g1")
    members.get = AsyncMock(return_value=MagicMock(value=[], odata_next_link="https://graph/next"))
    members.with_url.return_value.get = AsyncMock(return_value=None)
    with pytest.raises(EmptyGraphAnswer):
        await sp.c._fetch_graph_group_members("g1")


@pytest.mark.asyncio
async def test_sharepoint_counts_a_group_read_twice_in_one_sync_once() -> None:
    w = SharePoint()
    w.answer = _odata(403)
    g = w.c._group_grace
    for _ in range(N - 1):
        await g.load()
        await w.c._perform_delta_sync("https://graph/delta", "k")
        await w.c._perform_initial_full_sync()
        await g.finish()
    assert [] not in _written(w.proc, "g1")


@pytest.mark.asyncio
async def test_sharepoint_site_group_drops_an_entra_group_refused_past_the_grace_and_keeps_its_other_members() -> None:
    """A SharePoint group holding an Entra group (its claim) flattens the Entra group's people into its own members,
    so the same bound applies there; the SharePoint group's own users stay."""
    w = SharePoint()
    gid = "abcdefab-1234-5678-9012-abcdefabcdef"
    principals = [{"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{gid}", "PrincipalType": 4},
                  {"LoginName": "i:0#.f|membership|bob@x.com", "Email": "bob@x.com", "Id": 7, "Title": "Bob", "PrincipalType": 1}]
    g = w.c._group_grace

    async def members() -> list[str]:
        await g.load()
        try:
            return sorted(u.email for u in await w.c._site_group_member_users("s1", "5", principals))
        finally:
            await g.finish()

    assert await members() == ["ann@x.com", "bob@x.com"]
    w.answer = _odata(403)
    for _ in range(N - 1):
        with pytest.raises(ODataError):
            await members()  # the SharePoint group keeps its stored members within the grace
    assert await members() == ["bob@x.com"]
    w.c.notify_and_wait.assert_awaited_once()
    w.answer = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]
    assert await members() == ["ann@x.com", "bob@x.com"]


@pytest.mark.asyncio
async def test_outlook_keeps_within_the_grace_through_note_kept() -> None:
    w = Outlook()
    w.answer = _odata(404)
    await w.sync()
    w.proc.note_kept_user_group.assert_awaited_once_with("c1", "g1")
    assert w.c._full_sync_incomplete


def _notices(w: Outlook | SharePoint) -> list[str]:
    return [c.kwargs["message"] for c in w.c.notify_and_wait.await_args_list]


@pytest.mark.asyncio
async def test_the_notice_is_owed_before_the_group_is_written_empty(world: Outlook | SharePoint) -> None:
    owed_at_write: list[str] = []

    async def write(batch: list) -> None:
        if any(g.source_user_group_id == "g1" and not users for g, users in batch):
            owed_at_write.append(world.c.user_sync_point.data[GROUP_CHECK_KEY]["pending_notice"])

    world.proc.on_new_user_groups.side_effect = write
    world.answer = _odata(403)
    for _ in range(N):
        await world.sync()
    assert owed_at_write and owed_at_write[0] == '["g1"]'
    assert world.c.user_sync_point.data[GROUP_CHECK_KEY]["pending_notice"] == "[]", "cleared once sent"


@pytest.mark.asyncio
async def test_an_undelivered_notice_is_sent_again_until_it_is_delivered(world: Outlook | SharePoint) -> None:
    world.c.notify_and_wait.return_value = NotificationOutcome.FAILED
    world.answer = _odata(403)
    for _ in range(N + 1):
        await world.sync()
    assert len(_notices(world)) == 2, "owed from the close, sent again the next sync"
    assert world.c.user_sync_point.data[GROUP_CHECK_KEY]["pending_notice"] == '["g1"]'
    world.c.notify_and_wait.return_value = NotificationOutcome.SENT
    await world.sync()
    await world.sync()
    assert len(_notices(world)) == 3, "sent once more, then no longer owed"
    assert all(c.kwargs["suppress_repeats"] is False for c in world.c.notify_and_wait.await_args_list)


@pytest.mark.asyncio
async def test_two_closes_give_two_notices() -> None:
    w = Outlook()
    w.c._get_all_microsoft_365_groups = AsyncMock(return_value=[_group("g1"), _group("g2")])
    w.answers["g1"] = _odata(403)
    for _ in range(N):
        await w.sync()
    w.answers["g2"] = _odata(403)
    for _ in range(N):
        await w.sync()
    assert len(_notices(w)) == 2, "the second close is not suppressed as a repeat of the first"


@pytest.mark.asyncio
async def test_a_close_waits_while_its_notice_cannot_be_saved(world: Outlook | SharePoint) -> None:
    groups = [_group("g1"), _group("g2")]
    if isinstance(world, Outlook):
        world.c._get_all_microsoft_365_groups = AsyncMock(return_value=groups)
        world.answer = [_member("ann@x.com"), _member("bob@x.com")]
        world.c._user_cache["bob@x.com"] = "u-bob"
        without_ann = [_member("bob@x.com")]
    else:
        world.c.msgraph_client.get_all_user_groups = AsyncMock(return_value=groups)
        world.c.msgraph_client.get_groups_delta_response = AsyncMock(return_value={"groups": groups, "delta_link": "https://graph/next-delta"})
        world.answer = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}, {"id": "u-bob", "email": "bob@x.com", "name": "Bob"}]
        without_ann = [{"id": "u-bob", "email": "bob@x.com", "name": "Bob"}]
    world.answers["g1"] = _odata(403)
    for _ in range(N - 1):
        await world.sync()
    sp = world.c.user_sync_point
    saved = sp.update_sync_point
    sp.update_sync_point = AsyncMock(side_effect=RuntimeError("store down"))
    world.c.notify_and_wait.return_value = NotificationOutcome.FAILED
    world.answers["g2"] = without_ann  # ann leaves g2 in the very sync whose save fails
    await world.sync()
    assert [] not in _written(world.proc, "g1"), "no group is closed while its notice cannot be owed"
    assert _written(world.proc, "g2")[-1] == ["bob@x.com"], "a member removal read in that sync is still applied"
    assert not _notices(world)
    sp.update_sync_point = saved
    await world.sync()
    assert _written(world.proc, "g1")[-1] == [] and len(_notices(world)) == 1
    assert sp.data[GROUP_CHECK_KEY]["pending_notice"] == '["g1"]', "still owed: the notice was not delivered"


async def _run_sync(w: SharePoint, read: Callable[[], Awaitable[object]]) -> object:
    """One sync's worth of a role-assignment read: the grace loaded, the run's caches empty, the grace finished."""
    w.c._reset_permission_caches()
    await w.c._group_grace.load()
    try:
        return await read()
    finally:
        await w.c._group_grace.finish()


@pytest.mark.asyncio
async def test_an_owners_claim_and_a_group_nested_in_a_directory_role_are_bounded_too() -> None:
    """The owners of an M365 group named by a role assignment, and an Entra group nested in a directory role, were
    read without the grace: a lasting refusal kept the stored grants (role assignments unreadable) with no bound."""
    from types import SimpleNamespace

    from app.models.permission import PermissionType

    w = SharePoint()
    w.c._disabled_set_unknown = False
    w.answer = _odata(403)
    owners = lambda: w.c._m365_owner_permissions("g1", PermissionType.OWNER)  # noqa: E731
    page = SimpleNamespace(value=[SimpleNamespace(odata_type="#microsoft.graph.group", id="g2")], odata_next_link=None)
    w.c.client.directory_roles.by_directory_role_id.return_value.members.get = AsyncMock(return_value=page)
    role = lambda: w.c._get_directory_role_member_users("r1")  # noqa: E731
    for _ in range(N - 1):
        with pytest.raises(ODataError):
            await _run_sync(w, owners)
        with pytest.raises(ODataError):
            await _run_sync(w, role)
    assert await _run_sync(w, owners) == [], "past the grace the owners count as none"
    assert await _run_sync(w, role) == [], "past the grace the nested group counts as none"
    assert len(_notices(w)) == 2
    w.answer = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]
    assert [p.email for p in await _run_sync(w, owners)] == ["ann@x.com"]
    assert [u["email"] for u in await _run_sync(w, role)] == ["ann@x.com"]


@pytest.mark.asyncio
async def test_a_group_read_again_before_its_notice_is_delivered_is_dropped_from_the_notice(world: Outlook | SharePoint) -> None:
    ok = world.answer
    world.c.notify_and_wait.return_value = NotificationOutcome.FAILED
    world.answer = _odata(403)
    for _ in range(N):
        await world.sync()
    assert _written(world.proc, "g1")[-1] == [] and len(_notices(world)) == 1
    world.answer = ok
    await world.sync()
    assert _written(world.proc, "g1")[-1] == ["ann@x.com"], "members written back"
    assert len(_notices(world)) == 1, "no close notice for a group that has its members again"
    assert world.c.user_sync_point.data[GROUP_CHECK_KEY]["pending_notice"] == "[]"


@pytest.mark.asyncio
async def test_a_write_that_fails_after_a_good_read_keeps_the_count_and_the_owed_notice(world: Outlook | SharePoint) -> None:
    """The count and the owed notice are cleared only once the group's members are written. Cleared at the read, a
    write that raised (a partial batch the graph refuses) left a closed group uncounted, and once its change page had
    moved on nothing read it again."""
    import json

    ok = world.answer
    world.c.notify_and_wait.return_value = NotificationOutcome.FAILED
    world.answer = _odata(403)
    for _ in range(N):
        await world.sync()
    if isinstance(world, SharePoint) and not world.full:
        # the group's change is behind the delta link now: only the re-read of closed groups reaches it
        world.c.msgraph_client.get_groups_delta_response = AsyncMock(return_value={"groups": [], "delta_link": "https://graph/next-delta"})
    world.answer = ok

    async def refuse_the_write(batch: list) -> None:
        if any(g.source_user_group_id == "g1" and users for g, users in batch):
            raise RuntimeError("graph memory limit")

    world.proc.on_new_user_groups.side_effect = refuse_the_write
    with contextlib.suppress(RuntimeError):
        await world.sync()
    state = world.c.user_sync_point.data[GROUP_CHECK_KEY]
    assert json.loads(state["streaks"]).get("g1", 0) >= N, "still counted: its members were not written"
    assert state["pending_notice"] == '["g1"]', "the close is still owed"
    world.proc.on_new_user_groups.side_effect = None
    await world.sync()
    assert _written(world.proc, "g1")[-1] == ["ann@x.com"], "the next sync reads it again and writes the members"
    assert world.c.user_sync_point.data[GROUP_CHECK_KEY]["streaks"] == "{}"


@pytest.mark.asyncio
async def test_sharepoint_a_failed_write_of_re_read_closed_groups_still_syncs_the_site_groups() -> None:
    """The write of the re-read closed groups raised out of ``_sync_user_groups``, so the site groups and every
    site's items were skipped that run, and on every run while the write kept failing. Now it is reported to the
    run's health (the run is recorded as incomplete) and the count stays, so the next sync reads them again."""
    import json

    w = SharePoint()
    w.answer = _odata(403)
    for _ in range(N):
        await w.sync()
    w.answer = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]
    w.proc.on_new_user_groups.side_effect = RuntimeError("graph memory limit")
    w.c._sync_azure_ad_groups = AsyncMock()
    w.c._sync_site_groups = AsyncMock()
    await w.c._group_grace.load()
    try:
        await w.c._sync_user_groups([])
    finally:
        await w.c._group_grace.finish()
    w.c._sync_site_groups.assert_awaited_once_with([])
    assert not w.c._health.complete and "re-read closed Entra groups" in w.c._health.summary()
    assert json.loads(w.c.user_sync_point.data[GROUP_CHECK_KEY]["streaks"]).get("g1", 0) >= N, "still counted"


# The SharePoint freshness bound and the grace together (both group-sync sites) ------------------------------------------

ANN = [{"id": "u-ann", "email": "ann@x.com", "name": "Ann"}]


class _Bounded(SharePoint):
    """``full``: the initial full sync, else the delta sync; ``stale``: past the freshness bound."""

    def __init__(self, *, full: bool, stale: bool) -> None:
        super().__init__()
        self.full = full
        self.c._permissions_stale = stale
        self.c._health = SyncHealth()
        self.results: list[bool] = []

    async def sync(self) -> None:
        g = self.c._group_grace
        await g.load()
        try:
            if self.full:
                self.results.append(await self.c._perform_initial_full_sync())
            else:
                self.results.append(await self.c._perform_delta_sync("https://graph/delta", "k"))
            await self.c._reread_closed_groups()
        finally:
            await g.finish()


UNREAD = {
    "5xx": lambda: _odata(503),
    "429": lambda: _odata(429),
    "network": lambda: ConnectionError("reset"),
    "timeout": lambda: TimeoutError("read timeout"),
    "empty-body": lambda: EmptyGraphAnswer("none"),
}
SITES = pytest.mark.parametrize("full", [True, False], ids=["full", "delta"])


@pytest.mark.asyncio
@SITES
@pytest.mark.parametrize("kind", list(UNREAD))
async def test_past_the_bound_any_unread_group_loses_its_members_until_read_again(full: bool, kind: str) -> None:
    w = _Bounded(full=full, stale=False)
    await w.sync()
    w.c._permissions_stale = True
    w.answer = UNREAD[kind]()
    await w.sync()
    assert _written(w.proc, "g1")[-1] == [], "past the freshness bound an unread group is withdrawn"
    assert w.results[-1] is False, "withdrawn for staleness, still incomplete: the next run reads it again"
    w.answer = ANN
    await w.sync()
    assert _written(w.proc, "g1")[-1] == ["ann@x.com"], "the first good read writes the members back"
    assert w.results[-1] is True


@pytest.mark.asyncio
@SITES
@pytest.mark.parametrize("kind", list(UNREAD))
async def test_inside_the_bound_one_failure_keeps_the_members_and_leaves_the_group_sync_incomplete(full: bool, kind: str) -> None:
    w = _Bounded(full=full, stale=False)
    await w.sync()
    w.answer = UNREAD[kind]()
    await w.sync()
    assert _written(w.proc, "g1") == [["ann@x.com"]], "nothing withdrawn on one failure inside the bound"
    assert w.results == [True, False]


@pytest.mark.asyncio
@SITES
@pytest.mark.parametrize("stale", [False, True], ids=["fresh", "stale"])
async def test_a_refusal_past_the_grace_withdraws_and_the_group_sync_stays_complete(full: bool, stale: bool) -> None:
    w = _Bounded(full=full, stale=False)
    await w.sync()
    w.answer = _odata(403)
    w.c._permissions_stale = stale
    for _ in range(N - 1):
        await w.sync()
    if stale:
        assert all(m == [] for m in _written(w.proc, "g1")[1:]), "past the bound, withdrawn from the first refusal"
    else:
        assert _written(w.proc, "g1") == [["ann@x.com"]], "kept within the grace"
    assert w.results[1:] == [False] * (N - 1)
    await w.sync()
    assert _written(w.proc, "g1")[-1] == []
    assert w.results[-1] is True, "refused past the grace: complete, the change page moves on"
    w.c.notify_and_wait.assert_awaited_once()
    await w.sync()  # read again by _reread_closed_groups, still refused: stays closed, no second notice
    assert _written(w.proc, "g1")[-1] == []
    w.c.notify_and_wait.assert_awaited_once()


@pytest.mark.asyncio
@SITES
async def test_a_group_closed_and_told_is_settled_for_the_runs_health(full: bool) -> None:
    """A group refused past the grace counts as a part the run could not read until its owner has been told; from the
    next sync on it is settled, so it does not keep the run from confirming."""
    w = _Bounded(full=full, stale=False)
    w.answer = _odata(403)
    healthy = []
    for _ in range(N + 2):
        w.c._health = SyncHealth()
        await w.sync()
        healthy.append(w.c._health.complete)
    assert healthy == [False] * N + [True, True]
    w.c.notify_and_wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_closed_group_whose_notice_is_not_delivered_keeps_the_run_incomplete() -> None:
    w = _Bounded(full=False, stale=False)
    w.c.notify_and_wait = AsyncMock(return_value=NotificationOutcome.FAILED)
    w.answer = _odata(403)
    for _ in range(N + 2):
        w.c._health = SyncHealth()
        await w.sync()
        assert w.c._health.complete is False, "the owner has not been told: not settled"
    assert _written(w.proc, "g1")[-1] == []


@pytest.mark.asyncio
@SITES
async def test_an_unreadable_list_of_owed_notices_keeps_every_closed_group_owed(
    full: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A told group is one whose close notice was delivered. A stored list of owed notices that does not parse says
    nothing about that: every group past the grace stays owed (not settled), and it is logged once."""
    w = _Bounded(full=full, stale=False)
    w.c.notify_and_wait = AsyncMock(return_value=NotificationOutcome.FAILED)
    w.answer = _odata(403)
    for _ in range(N):
        await w.sync()
    w.c.user_sync_point.data[GROUP_CHECK_KEY]["pending_notice"] = "{not json"
    w.c._health = SyncHealth()
    with caplog.at_level(logging.WARNING):
        await w.sync()
    assert w.c._health.complete is False, "never delivered, so not settled"
    assert "g1" in json.loads(w.c.user_sync_point.data[GROUP_CHECK_KEY]["pending_notice"])
    logged_line(caplog.records, logging.WARNING, "owed group notices could not be read")


def _group_reads(w: SharePoint, answers: list[object]) -> None:
    """The group's own read (``GET /groups/{id}``) answers these in turn, then the group."""
    def by_group_id(gid: str) -> MagicMock:
        b = MagicMock()

        async def get(*_a: object, **_k: object) -> MagicMock:
            answer = answers.pop(0) if answers else _group(gid)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        b.get = get
        return b

    w.c.client.groups.by_group_id.side_effect = by_group_id


async def _closed_and_off_the_change_page(w: _Bounded) -> None:
    w.c.notify_and_wait = AsyncMock(return_value=NotificationOutcome.FAILED)  # its close notice stays owed
    w.answer = _odata(403)
    for _ in range(N):
        await w.sync()
    assert _written(w.proc, "g1")[-1] == []
    # The change page no longer lists it: only the re-read of closed groups reads it.
    w.c.msgraph_client.get_groups_delta_response = AsyncMock(return_value={"groups": [], "delta_link": "x"})


def _state(w: SharePoint) -> tuple[dict, list]:
    held = w.c.user_sync_point.data[GROUP_CHECK_KEY]
    return json.loads(held["streaks"]), json.loads(held["pending_notice"])


@pytest.mark.asyncio
async def test_one_404_on_a_closed_group_keeps_its_count_and_its_owed_notice() -> None:
    """A group Graph answers 404 for once (a replica behind, a brief outage) may still be there: its count and its
    owed close notice stay, and the next read finds it still refused."""
    w = _Bounded(full=False, stale=False)
    await _closed_and_off_the_change_page(w)
    _group_reads(w, [_odata(404)])
    w.c._health = SyncHealth()
    await w.sync()
    assert w.c._health.complete is False, "a first 404 is a part this run could not read: it confirms nothing"
    streaks, pending = _state(w)
    assert streaks.get("g1", 0) >= N and pending == ["g1"]
    await w.sync()  # there again, still refused: stays closed and owed
    streaks, pending = _state(w)
    assert streaks.get("g1", 0) >= N and pending == ["g1"]
    assert _written(w.proc, "g1")[-1] == []


@pytest.mark.asyncio
async def test_a_404_a_read_and_another_404_are_not_two_in_a_row() -> None:
    """The read between them clears the stored 404: the second one is again a first, and the group's count and owed
    close notice stay."""
    w = _Bounded(full=False, stale=False)
    await _closed_and_off_the_change_page(w)
    _group_reads(w, [_odata(404), _group("g1"), _odata(404)])
    for _ in range(3):
        w.c._health = SyncHealth()
        await w.sync()
        assert w.c._health.complete is False
        streaks, pending = _state(w)
        assert streaks.get("g1", 0) >= N and pending == ["g1"]


@pytest.mark.asyncio
async def test_two_404s_in_a_row_on_a_closed_group_confirm_it_is_gone(caplog: pytest.LogCaptureFixture) -> None:
    """Its owed close notice goes with it, at WARNING: a group that still exists but answered 404 twice in a row keeps
    no access (fails closed), and an operator can see that its close was never told."""
    w = _Bounded(full=False, stale=False)
    await _closed_and_off_the_change_page(w)
    _group_reads(w, [_odata(404), _odata(404)])
    await w.sync()
    assert "g1" in _state(w)[0], "one 404 confirms nothing"
    with caplog.at_level(logging.WARNING, logger="t"):
        await w.sync()
    streaks, pending = _state(w)
    assert "g1" not in streaks and pending == [], "gone: its count and owed notice go with it"
    logged_line(caplog.records, logging.WARNING, "g1", "notice")

