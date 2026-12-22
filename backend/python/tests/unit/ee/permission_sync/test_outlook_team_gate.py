# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Who a company-wide Outlook connector lets read a shared or user mailbox and each of its folders, and that without a
licence key it reads none of it. The group mailbox grant and group member reads are pinned in test_collab_gate.py."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from app.connectors.sources.microsoft.common.exchange_admin import (
    ExchangeAdminClient,
    ExchangeAdminError,
    ExchangeFolder,
    FullAccess,
    Trustee,
    folder_rights,
)
from app.ee.permission_sync.outlook_team import OutlookPermissionsMixin
from app.models.permission import EntityType, PermissionType

MAILBOX = "mbx-help"
# Listed users (enabled, not guests), by Entra id. All but "u-nobox" have a mailbox of their own.
USERS = {
    "u-ann": "ann@example.com", "u-bob": "bob@example.com", "u-cat": "cat@example.com",
    "u-dan": "dan@example.com", "u-eve": "eve@example.com", "u-nobox": "nobox@example.com",
}


def _connector(*, gated: bool = False) -> OutlookPermissionsMixin:
    """The mixin alone, with every way it reaches Graph, Exchange or the graph store replaced by a mock."""
    connector = type("Connector", (OutlookPermissionsMixin,), {})()
    connector.connector_id = "connector-1"
    connector.logger = MagicMock()
    connector.data_entities_processor = MagicMock()
    connector.data_entities_processor.skips_permission_writes = AsyncMock(return_value=gated)
    connector.external_users_client = MagicMock()
    connector.external_outlook_client = MagicMock()
    connector._user_email_by_id = dict(USERS)
    connector._user_mailbox_ids = set(USERS) - {"u-nobox"}
    connector._delegate_ids = None
    return connector


def _member_pages(connector: OutlookPermissionsMixin, pages: dict[str, list[object]]) -> AsyncMock:
    """Graph's transitive members of each group, read as ``_get_group_members`` reads them: through the Graph client's
    request builder (``groups.by_group_id(id).transitive_members``), the first page by ``get`` and each next one by
    ``with_url(next link).get``. A page given as an exception is raised. Returns one mock awaited once per page read,
    with the group id."""
    remaining = {group_id: list(group_pages) for group_id, group_pages in pages.items()}
    read = AsyncMock(side_effect=lambda group_id: _next_page(remaining[group_id]))

    def by_group_id(group_id: str) -> SimpleNamespace:
        async def get(*_args: object, **_kwargs: object) -> object:
            return await read(group_id)

        builder = MagicMock()
        builder.get = AsyncMock(side_effect=get)
        builder.with_url.return_value.get = builder.get
        return SimpleNamespace(transitive_members=builder)

    connector.external_users_client.client.groups.by_group_id = MagicMock(side_effect=by_group_id)
    return read


def _next_page(group_pages: list[object]) -> object:
    page = group_pages.pop(0)
    if isinstance(page, Exception):
        raise page
    return page


def _page(user_ids: list[str], next_link: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(value=[SimpleNamespace(id=i) for i in user_ids], odata_next_link=next_link)


def _members(connector: OutlookPermissionsMixin, groups: dict[str, list[str]]) -> AsyncMock:
    """Graph's transitive member list of each group (nested groups already expanded), one page each."""
    return _member_pages(connector, {group_id: [_page(ids)] for group_id, ids in groups.items()})


def _exchange(access: FullAccess | None = None) -> AsyncMock:
    exchange = AsyncMock(spec=ExchangeAdminClient)
    exchange.full_access.return_value = access or FullAccess((), ())
    return exchange


def _user(object_id: str) -> Trustee:
    return Trustee(object_id, is_group=False)


def _group(object_id: str) -> Trustee:
    return Trustee(object_id, is_group=True)


def _who(grants: list) -> list[tuple]:
    """Who each grant names and what it gives (not its timestamps)."""
    return [(g.entity_type, g.external_id, g.email, g.type) for g in grants]


def _read(*user_ids: str) -> list[tuple]:
    return [(EntityType.USER, i, USERS[i], PermissionType.READ) for i in sorted(user_ids, key=USERS.get)]


# ---------------------------------------------------------------------------------------------------------------------
# Licence gate


GATED_ENTRY_POINTS = [
    # The processor keeps every stored grant; these empty answers only keep the run whole.
    ("_shared_mailbox_grants", (MAILBOX,), ([], set())),
    ("_folder_readers", (MAILBOX, ["folder-1"], set()), {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "args", "expected"), GATED_ENTRY_POINTS, ids=[e[0] for e in GATED_ENTRY_POINTS])
async def test_gated_connector_reads_nothing_from_exchange(name: str, args: tuple, expected: object) -> None:
    connector, exchange = _connector(gated=True), _exchange()

    assert await getattr(connector, name)(exchange, *args) == expected

    connector.data_entities_processor.skips_permission_writes.assert_awaited_with("connector-1")
    assert exchange.mock_calls == []
    assert connector.external_users_client.mock_calls == []
    assert connector.external_outlook_client.mock_calls == []


@pytest.mark.asyncio
async def test_gated_user_mailbox_is_granted_to_its_owner_only() -> None:
    connector, exchange = _connector(gated=True), _exchange()

    grants, denied = await connector._user_mailbox_grants(exchange, "u-ann", "ann@example.com")

    assert _who(grants) == [(EntityType.USER, "u-ann", "ann@example.com", PermissionType.OWNER)]
    assert denied == set()
    assert exchange.mock_calls == []


@pytest.mark.asyncio
async def test_an_unreadable_licence_gate_fails_the_read_instead_of_granting_nobody() -> None:
    connector, exchange = _connector(), _exchange(FullAccess((_user("u-ann"),), ()))
    connector.data_entities_processor.skips_permission_writes = AsyncMock(side_effect=RuntimeError("limit not set"))

    with pytest.raises(RuntimeError):
        await connector._shared_mailbox_grants(exchange, MAILBOX)
    assert exchange.mock_calls == []


# ---------------------------------------------------------------------------------------------------------------------
# Shared mailbox: Full Access holders


@pytest.mark.asyncio
async def test_full_access_holders_read_directly_and_through_nested_groups_less_the_denied() -> None:
    connector = _connector()
    # Graph's transitive list already holds the nested group's members (u-cat, u-dan).
    _members(connector, {"g-desk": ["u-bob", "u-cat", "u-dan"]})
    exchange = _exchange(FullAccess(allowed=(_user("u-ann"), _group("g-desk")), denied=(_user("u-dan"),)))

    grants, denied = await connector._shared_mailbox_grants(exchange, MAILBOX)

    assert _who(grants) == _read("u-ann", "u-bob", "u-cat")
    assert denied == {"u-dan"}
    # Full Access is the only right read: Send As and Send on Behalf let nobody read the mail, so are never asked.
    assert exchange.mock_calls == [call.full_access(MAILBOX)]


@pytest.mark.asyncio
async def test_a_deny_through_a_group_shuts_out_its_members_even_when_allowed_directly() -> None:
    connector = _connector()
    _members(connector, {"g-blocked": ["u-bob"]})
    exchange = _exchange(FullAccess(allowed=(_user("u-ann"), _user("u-bob")), denied=(_group("g-blocked"),)))

    grants, denied = await connector._shared_mailbox_grants(exchange, MAILBOX)

    assert _who(grants) == _read("u-ann")
    assert denied == {"u-bob"}


@pytest.mark.asyncio
async def test_only_listed_users_with_a_mailbox_of_their_own_are_granted() -> None:
    connector = _connector()
    # u-nobox is listed but has no mailbox; u-guest is not a listed user (a guest, a disabled account).
    exchange = _exchange(FullAccess(allowed=(_user("u-ann"), _user("u-nobox"), _user("u-guest")), denied=()))

    grants, _ = await connector._shared_mailbox_grants(exchange, MAILBOX)

    assert _who(grants) == _read("u-ann")


@pytest.mark.asyncio
async def test_nobody_is_granted_when_the_list_of_mailboxes_is_unknown() -> None:
    """The connector checks ``_keeps_stored_access`` first and keeps the stored grants instead of calling this."""
    connector = _connector()
    connector._user_mailbox_ids = None

    grants, _ = await connector._shared_mailbox_grants(_exchange(FullAccess((_user("u-ann"),), ())), MAILBOX)

    assert grants == []


@pytest.mark.asyncio
async def test_a_deny_on_someone_without_a_recipient_is_matched_by_address() -> None:
    connector = _connector()
    exchange = _exchange(FullAccess(allowed=(_user("u-ann"), _user("u-bob")), denied=(), unresolved_denied=("BOB@example.com",)))

    grants, denied = await connector._shared_mailbox_grants(exchange, MAILBOX)

    assert _who(grants) == _read("u-ann")
    assert denied == {"u-bob"}


@pytest.mark.asyncio
async def test_a_deny_that_names_no_listed_user_fails_the_read() -> None:
    """Granting the rest could let the unplaced person in through a group."""
    connector = _connector()
    exchange = _exchange(FullAccess(allowed=(_user("u-ann"),), denied=(), unresolved_denied=("gone@example.com",)))

    with pytest.raises(Exception, match="Full Access Deny"):
        await connector._shared_mailbox_grants(exchange, MAILBOX)


@pytest.mark.asyncio
async def test_an_exchange_error_fails_the_read_instead_of_granting_nobody() -> None:
    connector, exchange = _connector(), _exchange()
    exchange.full_access.side_effect = ExchangeAdminError("Get-MailboxPermission: 503", status=503)

    with pytest.raises(ExchangeAdminError):
        await connector._shared_mailbox_grants(exchange, MAILBOX)


@pytest.mark.asyncio
async def test_a_failed_member_page_fails_the_read_instead_of_granting_part_of_the_group() -> None:
    connector = _connector()
    throttled = ODataError()
    throttled.response_status_code = 429
    _member_pages(connector, {"g-desk": [_page(["u-bob"], next_link="next"), throttled]})

    with pytest.raises(ODataError):
        await connector._shared_mailbox_grants(_exchange(FullAccess((_group("g-desk"),), ())), MAILBOX)


@pytest.mark.asyncio
async def test_a_groups_members_are_read_once_per_sync() -> None:
    connector = _connector()
    members = _members(connector, {"g-desk": ["u-bob"]})
    exchange = _exchange(FullAccess((_group("g-desk"),), ()))

    for mailbox in ("mbx-1", "mbx-2"):
        grants, _ = await connector._shared_mailbox_grants(exchange, mailbox)
        assert _who(grants) == _read("u-bob")

    members.assert_awaited_once()


# ---------------------------------------------------------------------------------------------------------------------
# User mailbox


@pytest.mark.asyncio
async def test_a_user_mailbox_is_granted_to_its_owner_and_its_full_access_holders() -> None:
    connector = _connector()
    # The owner listed among the holders is granted once, as the owner.
    exchange = _exchange(FullAccess(allowed=(_user("u-ann"), _user("u-bob"), _user("u-cat")), denied=(_user("u-cat"),)))

    grants, denied = await connector._user_mailbox_grants(exchange, "u-ann", "ann@example.com")

    assert _who(grants) == [(EntityType.USER, "u-ann", "ann@example.com", PermissionType.OWNER), *_read("u-bob")]
    assert denied == {"u-cat"}


@pytest.mark.asyncio
async def test_without_exchange_a_user_mailbox_is_granted_to_its_owner_only() -> None:
    connector = _connector()

    grants, denied = await connector._user_mailbox_grants(None, "u-ann", "ann@example.com")

    assert _who(grants) == [(EntityType.USER, "u-ann", "ann@example.com", PermissionType.OWNER)]
    assert denied == set()
    connector.data_entities_processor.skips_permission_writes.assert_not_awaited()


# ---------------------------------------------------------------------------------------------------------------------
# Folder permissions


def _graph_id(entry: bytes) -> str:
    """How Graph writes a binary id: URL-safe base64, the padding replaced by its count."""
    text = base64.urlsafe_b64encode(entry).decode()
    return text.rstrip("=") + str(len(text) - len(text.rstrip("=")))


def _role(*names: str) -> frozenset[str]:
    return folder_rights({"AccessRights": list(names)})


# root ─┬─ Inbox ── Sub
#       └─ Projects
TREE = {
    b"root": ExchangeFolder("s-root", b"root", None, "Root"),
    b"inbox": ExchangeFolder("s-inbox", b"inbox", b"root", "Inbox"),
    b"sub": ExchangeFolder("s-sub", b"sub", b"inbox", "User Created"),
    b"projects": ExchangeFolder("s-projects", b"projects", b"root", "User Created"),
}
NONE = _role("None")


def _folders(
    connector: OutlookPermissionsMixin, permissions: dict[str, list[tuple[str, frozenset[str]]]],
    principals: dict[str, Trustee | None], tree: dict[bytes, ExchangeFolder] = TREE,
) -> AsyncMock:
    """Exchange with this folder tree and these permission entries (by StoreId; Default with no rights otherwise),
    and Graph translating each folder id "g-<entry>" to that entry id."""
    async def translate(mailbox_id: str, ids: list[str]) -> MagicMock:
        found = [SimpleNamespace(source_id=i, target_id=_graph_id(i[2:].encode())) for i in ids]
        return MagicMock(success=True, data=MagicMock(value=found))
    connector.external_outlook_client.users_translate_exchange_ids = AsyncMock(side_effect=translate)
    exchange = _exchange()
    exchange.folders.return_value = tree
    exchange.folder_permissions.side_effect = lambda mailbox, folder: permissions.get(folder.store_id, [("Default", NONE)])
    exchange.folder_principal.side_effect = lambda name: principals[name]
    return exchange


PEOPLE = {name: _user(f"u-{name.lower()}") for name in ("Ann", "Bob", "Cat", "Dan", "Eve")}


@pytest.mark.asyncio
async def test_read_items_counts_only_where_the_folder_and_each_above_it_up_to_the_root_or_inbox_are_visible() -> None:
    connector = _connector()
    exchange = _folders(connector, {
        # Ann: Reviewer on the Inbox, which Outlook opens on its own. Eve: ReadItems alone, the folder not visible.
        "s-inbox": [("Default", NONE), ("Ann", _role("Reviewer")), ("Dan", _role("FolderVisible")),
                    ("Eve", _role("ReadItems"))],
        # Bob: Reviewer on Sub, but the Inbox above it is not visible to him. Dan: it is.
        "s-sub": [("Default", NONE), ("Bob", _role("Reviewer")), ("Dan", _role("Reviewer"))],
        # Cat: Reviewer on a top-level folder and the root visible; Bob: the root not visible.
        "s-projects": [("Default", NONE), ("Cat", _role("Reviewer")), ("Bob", _role("Reviewer"))],
        "s-root": [("Default", NONE), ("Cat", _role("Contributor"))],
    }, PEOPLE)

    readers = await connector._folder_readers(exchange, MAILBOX, ["g-inbox", "g-sub", "g-projects"], set())

    assert readers == {
        "g-inbox": {"ann@example.com": "u-ann"},
        "g-sub": {"dan@example.com": "u-dan"},
        "g-projects": {"cat@example.com": "u-cat"},
    }


@pytest.mark.asyncio
async def test_a_persons_entry_wins_over_their_groups_and_a_groups_over_default() -> None:
    connector = _connector()
    _members(connector, {"g-blocked": ["u-bob", "u-cat"]})
    exchange = _folders(connector, {
        "s-inbox": [("Default", _role("Reviewer")), ("Blocked", NONE), ("Cat", _role("Reviewer"))],
    }, {**PEOPLE, "Blocked": _group("g-blocked")})

    readers = await connector._folder_readers(exchange, MAILBOX, ["g-inbox"], set())

    # Default lets in every delegate (not u-nobox, who has no mailbox); the group shuts out Bob, Cat's own entry wins.
    assert readers == {"g-inbox": {USERS[u]: u for u in ("u-ann", "u-cat", "u-dan", "u-eve")}}


@pytest.mark.asyncio
async def test_an_entry_naming_someone_who_cannot_be_told_leaves_only_resolved_peoples_own_entries() -> None:
    connector = _connector()
    _members(connector, {"g-desk": ["u-bob"]})
    exchange = _folders(connector, {
        "s-inbox": [("Default", _role("Reviewer")), ("Desk", _role("Reviewer")), ("Ann", _role("Reviewer")),
                    ("Two People", _role("Reviewer"))],
    }, {**PEOPLE, "Desk": _group("g-desk"), "Two People": None})

    readers = await connector._folder_readers(exchange, MAILBOX, ["g-inbox"], set())

    assert readers == {"g-inbox": {"ann@example.com": "u-ann"}}


@pytest.mark.asyncio
async def test_anonymous_and_deleted_accounts_grant_nothing_and_are_not_looked_up() -> None:
    connector = _connector()
    exchange = _folders(connector, {
        "s-inbox": [("Default", NONE), ("Anonymous", _role("Reviewer")), ("NT:S-1-5-21-9", _role("Reviewer"))],
    }, {})

    assert await connector._folder_readers(exchange, MAILBOX, ["g-inbox"], set()) == {"g-inbox": {}}
    exchange.folder_principal.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_full_access_deny_and_a_missing_mailbox_win_over_a_folder_grant() -> None:
    connector = _connector()
    exchange = _folders(connector, {
        "s-inbox": [("Default", NONE), ("Ann", _role("Reviewer")), ("Bob", _role("Reviewer")),
                    ("NoBox", _role("Reviewer"))],
    }, {**PEOPLE, "NoBox": _user("u-nobox")})

    readers = await connector._folder_readers(exchange, MAILBOX, ["g-inbox"], {"u-bob"})

    assert readers == {"g-inbox": {"ann@example.com": "u-ann"}}


@pytest.mark.asyncio
async def test_a_folder_not_matched_to_an_exchange_folder_is_unknown_not_unreadable() -> None:
    """None keeps the folder's stored access; an empty answer would withdraw it."""
    connector = _connector()
    exchange = _folders(connector, {"s-inbox": [("Default", NONE), ("Ann", _role("Reviewer"))]}, PEOPLE)

    readers = await connector._folder_readers(exchange, MAILBOX, ["g-inbox", "g-archived"], set())

    assert readers == {"g-inbox": {"ann@example.com": "u-ann"}, "g-archived": None}


@pytest.mark.asyncio
async def test_a_parent_loop_makes_no_folder_visible_and_ends() -> None:
    connector = _connector()
    loop = {
        b"a": ExchangeFolder("s-a", b"a", b"b", "User Created"),
        b"b": ExchangeFolder("s-b", b"b", b"a", "User Created"),
    }
    everyone = [("Default", _role("Reviewer"))]
    exchange = _folders(connector, {"s-a": everyone, "s-b": everyone}, {}, tree=loop)

    assert await connector._folder_readers(exchange, MAILBOX, ["g-a"], set()) == {"g-a": {}}


@pytest.mark.asyncio
async def test_no_folders_reads_nothing() -> None:
    connector, exchange = _connector(), _exchange()

    assert await connector._folder_readers(exchange, MAILBOX, [], set()) == {}
    assert exchange.mock_calls == []


@pytest.mark.asyncio
async def test_a_failed_folder_id_translation_fails_the_read() -> None:
    connector = _connector()
    exchange = _folders(connector, {}, PEOPLE)
    connector.external_outlook_client.users_translate_exchange_ids = AsyncMock(
        return_value=MagicMock(success=False, error="throttled"),
    )

    with pytest.raises(Exception, match="translate folder ids"):
        await connector._folder_readers(exchange, MAILBOX, ["g-inbox"], set())


@pytest.mark.asyncio
async def test_a_failed_folder_permission_read_fails_the_read() -> None:
    connector = _connector()
    exchange = _folders(connector, {}, PEOPLE)
    exchange.folder_permissions.side_effect = ExchangeAdminError("Get-MailboxFolderPermission: 500", status=500)

    with pytest.raises(ExchangeAdminError):
        await connector._folder_readers(exchange, MAILBOX, ["g-inbox"], set())
