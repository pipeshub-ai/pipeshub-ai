"""One connector's writes through the real processor, with its accounts kept as SourceAccount nodes or not, on any graph store.

The store's own test seeds the PipesHub users (``PEOPLE``, plus the creator, a user with a userId) and the app, then calls ``write``.
``readers`` asks the store's access check who reads each record; ``new_kinds`` lists what the writes left that the code before the setting
never writes.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.connector.source_user_listing import Presence
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

APP = Connectors.CONFLUENCE
PEOPLE = ("ana", "ana2", "ben", "cal", "dup")
# the accounts the source lists: two of them share dup's address
ACCOUNTS = {"s-ana": "ana", "s-ben": "ben", "s-cal": "cal", "s-d1": "dup", "s-d2": "dup"}


def account(connector_id: str, emails: dict[str, str], source_id: str, person: str | None = None) -> AppUser:
    person = person or ACCOUNTS[source_id]
    return AppUser(app_name=APP, connector_id=connector_id, source_user_id=source_id, email=emails[person], full_name=person, is_active=True)


def grant(email: str, source_id: str | None, role: PermissionType = PermissionType.READ) -> Permission:
    return Permission(email=email, external_id=source_id, type=role, entity_type=EntityType.USER)


async def enable(processor: Any, connector_id: str) -> None:  # noqa: ANN401
    # the setting's key, written out: the contract an operator sets (source_accounts.graph_mode_key)
    await processor.config_service.set_config(f"/services/connectors/{connector_id}/sourceAccounts/graph", {"enabled": True})


async def write(processor: Any, connector_id: str, org_id: str, emails: dict[str, str], users: dict[str, str], creator: str) -> dict[str, FileRecord]:  # noqa: ANN401
    """The listing, a group, records granted by account id, by an id another account shares the address of and by address only, the
    creator's sign-in as cal's account, and ben withdrawn. Returns the records by name."""
    await processor.on_new_app_users([account(connector_id, emails, sid) for sid in ACCOUNTS])
    group = AppUserGroup(source_user_group_id=f"g-{uuid.uuid4().hex[:8]}", app_name=APP, connector_id=connector_id, name="Readers")
    await processor.on_new_user_groups([(group, [account(connector_id, emails, "s-ben"), account(connector_id, emails, "s-cal")])])
    space = RecordGroup(org_id=org_id, name="Space", external_group_id=f"space-{uuid.uuid4().hex[:8]}", connector_name=APP,
                        connector_id=connector_id, group_type=RecordGroupType.DRIVE, inherit_permissions=False)
    await processor.on_new_record_groups([(space, [])])
    records: dict[str, FileRecord] = {}
    for name in ("by-id", "shared-address", "by-address", "by-group"):
        records[name] = FileRecord(
            id=str(uuid.uuid4()), org_id=org_id, record_name=name, record_type=RecordType.FILE, record_group_type=RecordGroupType.DRIVE.value,
            external_record_group_id=space.external_group_id, external_record_id=f"{name}-{uuid.uuid4().hex[:8]}", version=0,
            origin=OriginTypes.CONNECTOR.value, connector_name=APP, connector_id=connector_id, is_file=True, extension="pdf",
            mime_type="application/pdf", inherit_permissions=False, rewrite_permissions=True,
        )
    await processor.on_new_records([
        (records["by-id"], [grant(emails["ana"], "s-ana", PermissionType.OWNER)]),
        (records["shared-address"], [grant(emails["dup"], "s-d2")]),
        (records["by-address"], [grant(emails["ben"], None)]),
        (records["by-group"], [Permission(external_id=group.source_user_group_id, type=PermissionType.READ, entity_type=EntityType.GROUP)]),
    ])
    await processor.link_authenticator_to_source_user(connector_id, creator, emails["cal"], "s-cal", APP, presence=Presence.UNKNOWN)
    await processor.withdraw_app_user_access(connector_id, [account(connector_id, emails, "s-ben").model_copy(update={"id": users["ben"]})])
    return records


async def readers(records: dict[str, FileRecord], users: dict[str, str], allowed: Callable[[str, str], Awaitable[bool]]) -> dict[str, set[str]]:
    """Who reads each record: the people of ``users`` (person -> user key) the access check admits."""
    return {name: {p for p, key in users.items() if await allowed(key, rec.id)} for name, rec in records.items()}


def new_kinds(accounts: list[dict], links: list[dict], grants_from: set[str]) -> list[str]:
    """What only the setting writes: SourceAccount nodes, links with a ``via`` or to a SourceAccount, grants held by a SourceAccount."""
    out = [f"source account {a.get('sourceUserId')}" for a in accounts]
    out += [f"link {link.get('_to')} via {link.get('via')}" for link in links
            if link.get("via") or str(link.get("_to", "")).startswith(f"{ACCOUNTS_COLL}/")]
    out += [f"a grant held by {holder}" for holder in sorted(grants_from) if holder.startswith(f"{ACCOUNTS_COLL}/")]
    return out


ACCOUNTS_COLL = CollectionNames.SOURCE_ACCOUNTS.value


async def state(provider: Any, connector_id: str, users: dict[str, str], records: dict[str, FileRecord]) -> tuple[list[dict], list[dict], set[str]]:  # noqa: ANN401
    """The connector's SourceAccount nodes, the users' authenticatedAs links, and every holder of a grant on the records."""
    accounts = await provider.get_nodes_by_filters(ACCOUNTS_COLL, {"connectorId": connector_id}, raise_on_error=True)
    links = [e for key in users.values()
             for e in await provider.get_edges_from_node(f"{CollectionNames.USERS.value}/{key}", CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True)]
    holders = {e.get("_from") or f"{e.get('from_collection')}/{e.get('from_id')}" for r in records.values()
               for e in await provider.get_edges_to_node(f"{CollectionNames.RECORDS.value}/{r.id}", CollectionNames.PERMISSION.value, raise_on_error=True)}
    return accounts, links, holders


async def delete_and_restore(provider: Any, config_service: Any, org_id: str, email: str, user_id: str,  # noqa: ANN401
                             check: Callable[[], Awaitable[None]], check_restored: Callable[[], Awaitable[None]]) -> None:
    """The user is soft-deleted and restored through the entity events, with ``check`` run while deleted and ``check_restored`` after."""
    import logging
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.messaging.kafka.handlers.entity import EntityEventService

    container = MagicMock()
    container.config_service = lambda: config_service
    service = EntityEventService(logging.getLogger("source-accounts"), provider, container)
    # the side effects these events also have (caches, the user's own collection, the All team, other connectors) are not under test
    with patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()), \
         patch.object(service, "_get_or_create_knowledge_base", AsyncMock()), \
         patch.object(service, "_get_or_create_all_team_and_add_user", AsyncMock()), \
         patch.object(service, "_schedule_connector_link", MagicMock()):
        assert await service._handle_user_deleted({"email": email, "orgId": org_id})
        await check()
        assert await service._handle_user_added({"email": email, "orgId": org_id, "userId": user_id})
        await check_restored()


async def mark_indexed(provider: Any, record: FileRecord) -> None:  # noqa: ANN401
    """The search scope holds indexed records only; a new record is written queued for indexing."""
    await provider.batch_upsert_nodes([{"_key": record.id, "indexingStatus": "COMPLETED", "virtualRecordId": record.id}], CollectionNames.RECORDS.value)


async def links_of(provider: Any, user_key: str) -> set[tuple[str, str | None]]:  # noqa: ANN401
    """``(target, via)`` of the user's authenticatedAs links."""
    edges = await provider.get_edges_from_node(f"{CollectionNames.USERS.value}/{user_key}", CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True)
    return {(e.get("_to") or f"{e.get('to_collection')}/{e.get('to_id')}", e.get("via")) for e in edges}


async def authenticator_survives_relinks(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                                         emails: dict[str, str], users: dict[str, str], cal_user_id: str) -> None:
    """cal signs the connector in as its own account, which its address also links (two links of one pair: authenticator and
    directory). A second live account with the address, a withdrawal, a re-listing and a rename each relink the address; only the
    directory link may come and go, the authenticator link always stays. Run after ``write``."""
    from app.connectors.core.base.data_processor.source_accounts import account_node_id

    target = f"{ACCOUNTS_COLL}/{account_node_id(org_id, connector_id, 's-cal')}"
    signed_in, listed = (target, "authenticator"), (target, "directory")
    cal = users["cal"]
    await processor.link_authenticator_to_source_user(connector_id, cal_user_id, emails["cal"], "s-cal", APP, presence=Presence.UNKNOWN)
    assert {signed_in, listed} <= await links_of(provider, cal), "signed in as the account its address links"

    await processor.on_new_app_users([account(connector_id, emails, "s-cal2", "cal")])
    got = await links_of(provider, cal)
    assert signed_in in got and listed not in got, f"a second live account with the address: the directory link goes, not the sign-in: {got}"

    await processor.withdraw_app_user_access(connector_id, [account(connector_id, emails, "s-cal2", "cal").model_copy(update={"id": cal})])
    await processor.on_new_app_users([account(connector_id, emails, "s-cal")])
    got = await links_of(provider, cal)
    assert {signed_in, listed} <= got, f"the directory link comes back beside the sign-in, not over it: {got}"

    await processor.on_new_app_users([account(connector_id, emails, "s-cal", "ana2")])
    got = await links_of(provider, cal)
    assert signed_in in got and listed not in got, f"renamed away from cal's address: {got}"
    assert listed in await links_of(provider, users["ana2"]), "the new address links the renamed account"

    await processor.withdraw_app_user_access(connector_id, [account(connector_id, emails, "s-cal", "ana2").model_copy(update={"id": users["ana2"]})])
    got = await links_of(provider, cal)
    assert signed_in in got, f"a withdrawal relinks the addresses; the sign-in stays: {got}"
    # a relink that chose s-cal before the withdrawal (a user event racing the sync) writes after it: the store decides again and links nobody
    await provider.set_directory_link(users["ana2"], connector_id, emails["ana2"], org_id)
    assert listed not in await links_of(provider, users["ana2"]), "a withdrawn account is never linked again"


async def another_orgs_user_is_not_linked(provider: Any, org_id: str, connector_id: str, users: dict[str, str], foreign_key: str) -> None:  # noqa: ANN401
    """After ``write``: ana's address is linked to this org's ana only, never to another org's user with the same address."""
    from app.connectors.core.base.data_processor.source_accounts import account_node_id

    assert await links_of(provider, foreign_key) == set(), "another org's user with the address is linked to nothing here"
    assert (f"{ACCOUNTS_COLL}/{account_node_id(org_id, connector_id, 's-ana')}", "directory") in await links_of(provider, users["ana"])


async def role_memberships_stay_with_the_old_account(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                                                     emails: dict[str, str], users: dict[str, str]) -> None:
    """After ``write`` with the setting on: ana's account is a member of a role. When a new account takes ana's address, the membership
    stays on the old account, which nobody is linked to from then on; the new holder gets none of it."""
    from app.config.constants.arangodb import CollectionNames
    from app.connectors.core.base.data_processor.source_accounts import account_node_id
    from app.models.entities import AppRole

    role = AppRole(app_name=APP, connector_id=connector_id, source_role_id=f"r-{uuid.uuid4().hex[:8]}", name="Reviewers", org_id=org_id)
    await processor.on_new_app_roles([(role, [account(connector_id, emails, "s-ana")])])

    async def roles_of(node: str) -> set[str]:
        edges = await provider.get_edges_from_node(node, CollectionNames.PERMISSION.value, raise_on_error=True)
        return {e.get("_to") or f"{e.get('to_collection')}/{e.get('to_id')}" for e in edges
                if CollectionNames.ROLES.value in str(e.get("_to") or e.get("to_collection"))}

    async def linked_to(node: str) -> set[str]:
        edges = await provider.get_edges_to_node(node, CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True)
        return {e.get("_from") or f"{e.get('from_collection')}/{e.get('from_id')}" for e in edges}

    ana = f"{CollectionNames.USERS.value}/{users['ana']}"
    old, new = (f"{ACCOUNTS_COLL}/{account_node_id(org_id, connector_id, sid)}" for sid in ("s-ana", "s-ana-new"))
    held = await roles_of(old)
    assert held and await roles_of(ana) == set() and ana in await linked_to(old), "the membership is the account's, read through ana's link"

    newcomer = account(connector_id, emails, "s-ana-new", "ana")
    await processor.on_new_app_users([newcomer])
    assert await linked_to(old) == set() and await linked_to(new) == {ana}, "the address passed on: it links the new account only"
    assert await roles_of(new) == set() and await roles_of(ana) == set() and await roles_of(old) == held

    await processor.withdraw_app_user_access(connector_id, [account(connector_id, emails, "s-ana").model_copy(update={"id": users["ana"]})])
    await processor.on_new_app_users([newcomer])
    assert await linked_to(old) == set(), "a withdrawn account's memberships grant nobody"
    assert ana in await linked_to(new), "the address now links the new account"
    assert await roles_of(new) == set() and await roles_of(ana) == set(), "the new holder has none of the old account's memberships"
    assert await roles_of(old) == held, "the old account keeps its memberships after withdrawal"


async def a_deleted_user_is_not_linked_again(processor: Any, provider: Any, connector_id: str, emails: dict[str, str], users: dict[str, str],  # noqa: ANN401
                                            cal_user_id: str) -> None:
    """While cal is deleted: the next listing of its account and its own sign-in as that account link nothing."""
    await processor.on_new_app_users([account(connector_id, emails, "s-cal")])
    await processor.link_authenticator_to_source_user(connector_id, cal_user_id, emails["cal"], "s-cal", APP, presence=Presence.UNKNOWN)
    assert not [link for link in await links_of(provider, users["cal"]) if link[0].startswith(f"{ACCOUNTS_COLL}/")], \
        "a deleted user is linked to no source account until restored"


async def revocations_reach_the_account(processor: Any, provider: Any, connector_id: str, emails: dict[str, str],  # noqa: ANN401
                                        records: dict[str, FileRecord]) -> None:
    """After ``write`` with the setting on: a grant and a membership revoked by address are taken from the account that holds them."""
    from app.config.constants.arangodb import CollectionNames
    from app.connectors.core.base.data_processor.source_accounts import account_node_id

    org_id = records["by-id"].org_id

    async def targets(source_id: str) -> set[str]:
        node = f"{ACCOUNTS_COLL}/{account_node_id(org_id, connector_id, source_id)}"
        edges = await provider.get_edges_from_node(node, CollectionNames.PERMISSION.value, raise_on_error=True)
        return {e.get("_to") or f"{e.get('to_collection')}/{e.get('to_id')}" for e in edges}

    by_id = f"{CollectionNames.RECORDS.value}/{records['by-id'].id}"
    assert by_id in await targets("s-ana")
    await processor.delete_permission_from_record(records["by-id"].id, emails["ana"], connector_id)
    assert by_id not in await targets("s-ana"), "the revoked grant is taken from the account"

    # The same for a caller that first reads who holds a grant, and for the removal from many records at a time.
    record, ana, cal = records["by-id"], emails["ana"].lower(), emails["cal"].lower()

    async def one(email: str) -> None:
        await processor.delete_principal_permission_from_record(record.id, email, connector_id)

    async def many(email: str) -> None:
        assert await processor.remove_user_grants_from_records([record.id], {email}, connector_id) == 1

    for remove in (one, many):
        await processor.add_permission_to_record(record, [grant(emails["ana"], "s-ana", PermissionType.WRITE), grant(emails["cal"], "s-cal")])
        held = (await processor.get_roles_on_record(record.id))[0]
        assert (held.get(ana), held.get(cal)) == (PermissionType.WRITE.value, PermissionType.READ.value)
        await remove(emails["ana"])
        held = (await processor.get_roles_on_record(record.id))[0]
        assert ana not in held and held.get(cal) == PermissionType.READ.value, "only the one asked for goes"
        assert by_id not in await targets("s-ana") and by_id in await targets("s-cal")

    # A withdrawn account holds nothing, and its grant would open the record again once it is listed: it can be dropped.
    listed_ana = account(connector_id, emails, "s-ana")
    await processor.add_permission_to_record(record, [grant(emails["ana"], "s-ana")])
    await processor.withdraw_app_user_access(connector_id, [listed_ana])
    assert ana not in (await processor.get_roles_on_record(record.id))[0] and by_id in await targets("s-ana")
    await processor.drop_withdrawn_grants(record.id, connector_id, lambda email: email in (ana, cal))
    assert by_id not in await targets("s-ana") and by_id in await targets("s-cal"), "a live account keeps its grant"
    await processor.on_new_app_users([listed_ana])
    assert ana not in (await processor.get_roles_on_record(record.id))[0], "nothing comes back with the account"

    # An account is found by the address it has now, and not by one that passed to another account.
    await processor.add_permission_to_record(record, [grant(emails["ana"], "s-ana")])
    await processor.on_new_app_users([account(connector_id, emails, "s-ana", "ana2")])
    await processor.on_new_app_users([account(connector_id, emails, "s-new", "ana")])
    await processor.add_permission_to_record(record, [grant(emails["ana"], "s-new")])
    assert by_id in await targets("s-ana") and by_id in await targets("s-new")
    await processor.delete_principal_permission_from_record(record.id, emails["ana"], connector_id)
    assert by_id in await targets("s-ana") and by_id not in await targets("s-new"), "the first account keeps its own"
    await processor.add_permission_to_record(record, [grant(emails["ana"], "s-new")])
    await processor.delete_principal_permission_from_record(record.id, emails["ana2"], connector_id)
    assert by_id not in await targets("s-ana") and by_id in await targets("s-new"), "found by its new address"
    await processor.delete_principal_permission_from_record(record.id, emails["ana"], connector_id)
    assert by_id not in await targets("s-new")

    granted_by = await provider.get_edges_to_node(f"{CollectionNames.RECORDS.value}/{records['by-group'].id}", CollectionNames.PERMISSION.value,
                                                  raise_on_error=True)
    in_group = next(h for e in granted_by if (h := e.get("_from") or f"{e.get('from_collection')}/{e.get('from_id')}").startswith("groups/"))
    group_id = (await provider.get_document(in_group.split("/", 1)[1], CollectionNames.GROUPS.value))["externalGroupId"]
    assert in_group in await targets("s-cal")
    assert await processor.on_user_group_member_removed(group_id, emails["cal"], connector_id)
    assert in_group not in await targets("s-cal"), "the removed membership is taken from the account"


async def a_deactivated_signer_keeps_no_link(processor: Any, provider: Any, connector_id: str, emails: dict[str, str],  # noqa: ANN401
                                             users: dict[str, str], cal_user_id: str) -> None:
    """After ``write``: cal signs in as its account, then is deactivated without its links being removed (a sync that read it live
    racing its delete). The next sign-in removes the link instead of keeping it."""
    from app.config.constants.arangodb import CollectionNames

    def signed_in(links: set[tuple[str, str | None]]) -> bool:
        return any(via == "authenticator" for _, via in links)

    await processor.link_authenticator_to_source_user(connector_id, cal_user_id, emails["cal"], "s-cal", APP, presence=Presence.UNKNOWN)
    assert signed_in(await links_of(provider, users["cal"]))
    await provider.batch_upsert_nodes([{"_key": users["cal"], "isActive": False}], CollectionNames.USERS.value)
    await processor.link_authenticator_to_source_user(connector_id, cal_user_id, emails["cal"], "s-cal", APP, presence=Presence.UNKNOWN)
    assert not signed_in(await links_of(provider, users["cal"])), "a deactivated user keeps no authenticator link"


async def a_stale_address_links_nothing(provider: Any, connector_id: str, org_id: str, emails: dict[str, str], users: dict[str, str]) -> None:  # noqa: ANN401
    """After ``write``: cal's address changes to one no account holds, and the relink of the new address leaves cal unlinked. A relink
    that read cal under the old address and writes afterwards links nothing: the user no longer holds that address."""
    from app.config.constants.arangodb import CollectionNames

    moved = f"moved-{uuid.uuid4().hex[:8]}@acme.com"
    await provider.batch_upsert_nodes([{"_key": users["cal"], "email": moved}], CollectionNames.USERS.value)
    await provider.set_directory_link(users["cal"], connector_id, moved, org_id)
    assert not [x for x in await links_of(provider, users["cal"]) if x[1] == "directory"], "no account holds the new address"
    await provider.set_directory_link(users["cal"], connector_id, emails["cal"], org_id)
    assert not [x for x in await links_of(provider, users["cal"]) if x[1] == "directory"], "the stale address links nothing"


async def an_address_change_moves_the_directory_link(provider: Any, config_service: Any, org_id: str, connector_id: str,  # noqa: ANN401
                                                     emails: dict[str, str], users: dict[str, str], user_id: str) -> None:
    """After ``write`` with the setting on: cal's PipesHub address changes (the user-updated event). The link to the account at the old
    address goes, and the account at the new address is linked when it is the only live one there."""
    import contextlib
    import logging
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.connectors.core.base.data_processor.source_accounts import account_node_id
    from app.services.messaging.kafka.handlers.entity import EntityEventService

    def directory(links: set[tuple[str, str | None]]) -> set[str]:
        return {to for to, via in links if via == "directory"}

    old = f"{ACCOUNTS_COLL}/{account_node_id(org_id, connector_id, 's-cal')}"
    assert directory(await links_of(provider, users["cal"])) == {old}
    container = MagicMock()
    container.config_service = lambda: config_service
    service = EntityEventService(logging.getLogger("source-accounts"), provider, container)
    with patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()):
        moved = f"moved-{uuid.uuid4().hex[:8]}@acme.com"
        # the address is stored, then the move fails: the event is delivered again and must still move the link
        with patch.object(service, "_relink_source_accounts", AsyncMock(side_effect=RuntimeError("relink failed"))), \
                contextlib.suppress(RuntimeError):
            await service.process_event("userUpdated", {"userId": user_id, "orgId": org_id, "email": moved})
        assert ((await provider.get_user_by_user_id(user_id)) or {}).get("email") == moved, "the address was stored before the move failed"
        assert directory(await links_of(provider, users["cal"])) == {old}
        assert await service.process_event("userUpdated", {"userId": user_id, "orgId": org_id, "email": moved})
        assert directory(await links_of(provider, users["cal"])) == set(), "no account holds the new address: the old link goes"
        assert await service.process_event("userUpdated", {"userId": user_id, "orgId": org_id, "email": emails["cal"]})
        assert directory(await links_of(provider, users["cal"])) == {old}, "back at its address: the one live account there is linked again"


async def two_live_accounts_of_one_address_keep_their_grants(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                                                            emails: dict[str, str], users: dict[str, str],
                                                            allowed: Callable[[str, str], Awaitable[bool]]) -> None:
    """dup and dup-twin are two PipesHub users whose addresses differ only in case, and the source lists two live accounts with that
    address. Listed together, run after run, they are no change of hands: nothing is removed, and every grant stays exactly where it
    was. A new account listed alone with the address afterwards is one, and takes the address's grants away."""
    removed = _spy_removals(processor)
    pair = [account(connector_id, emails, "s-d1"), account(connector_id, emails, "s-d2").model_copy(update={"email": emails["dup"].upper()})]
    await processor.on_new_app_users(pair)
    # Each of the two users is linked to its own account: a grant naming the address reaches whichever the store resolves.
    await _link_twin(provider, connector_id, users, "s-d2")
    records = {name: _record(connector_id, org_id, name) for name in ("by-address", "by-id")}
    await processor.on_new_records([
        (records["by-address"], [grant(emails["dup"], None)]),
        (records["by-id"], [grant(emails["dup"].upper(), "s-d2")]),
    ])
    people = {p: users[p] for p in ("dup", "dup-twin")}
    first = await readers(records, people, allowed)
    held = (await state(provider, connector_id, people, records))[2]
    assert first["by-address"], "the address's user reads its grant"

    for _ in range(3):
        await processor.on_new_app_users(pair)
        await processor.on_new_app_users(list(reversed(pair)))
    assert removed == [], "two live accounts listed together are no change of hands"
    assert await readers(records, people, allowed) == first, "nobody lost a grant"
    assert (await state(provider, connector_id, people, records))[2] == held, "every grant is held where it was"

    await processor.on_new_app_users([account(connector_id, emails, "s-d3", "dup")])
    assert removed == [emails["dup"].lower()], "a new account listed alone with the address takes it over"
    assert (await readers(records, people, allowed))["by-address"] == set(), "the earlier accounts' address grant is gone"


async def _link_twin(provider: Any, connector_id: str, users: dict[str, str], source_id: str) -> None:  # noqa: ANN401
    """dup-twin's own link to the connector, naming ``source_id``: each of the two users is linked to its own account."""
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    now = get_epoch_timestamp_in_ms()
    assert await provider.batch_create_edges(
        [{"from_id": users["dup-twin"], "from_collection": CollectionNames.USERS.value, "to_id": connector_id,
          "to_collection": CollectionNames.APPS.value, "sourceUserId": source_id, "syncState": "NOT_STARTED",
          "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.USER_APP_RELATION.value)


def _spy_removals(processor: Any) -> list[str]:  # noqa: ANN401
    """The addresses ``remove_user_access_to_connector`` is called for, in order; the call still runs."""
    from unittest.mock import AsyncMock

    remove, removed = processor.remove_user_access_to_connector, []

    async def spy(connector: str, email: str, **kw: Any) -> int:  # noqa: ANN401
        removed.append(email.lower())
        return await remove(connector, email, **kw)

    processor.remove_user_access_to_connector = AsyncMock(side_effect=spy)
    return removed


def _record(connector_id: str, org_id: str, name: str) -> FileRecord:
    return FileRecord(
        id=str(uuid.uuid4()), org_id=org_id, record_name=name, record_type=RecordType.FILE, external_record_id=f"{name}-{uuid.uuid4().hex[:8]}",
        version=0, origin=OriginTypes.CONNECTOR.value, connector_name=APP, connector_id=connector_id, is_file=True, extension="pdf",
        mime_type="application/pdf", inherit_permissions=False, rewrite_permissions=True,
    )


async def _holders(provider: Any, records: dict[str, FileRecord]) -> dict[str, set[str]]:  # noqa: ANN401
    """Who holds a grant on each record (``collection/key``)."""
    return {name: {e.get("_from") or f"{e.get('from_collection')}/{e.get('from_id')}"
                   for e in await provider.get_edges_to_node(f"{CollectionNames.RECORDS.value}/{r.id}", CollectionNames.PERMISSION.value,
                                                             raise_on_error=True)}
            for name, r in records.items()}


async def an_old_account_gone_with_two_live_accounts_listed(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                                                           emails: dict[str, str], users: dict[str, str],
                                                           allowed: Callable[[str, str], Awaitable[bool]]) -> None:
    """dup's account is gone and two live accounts are listed with dup's address (one in other case): a change of hands. The old
    account's grants reach nobody, grants naming either live account are written, one naming only the address is refused, and later
    listings remove nothing more and change no grant."""
    removed = _spy_removals(processor)
    await processor.on_new_app_users([account(connector_id, emails, "s-d1")])
    await _link_twin(provider, connector_id, users, "s-d1")    # both users were linked to the account the address had
    records = {name: _record(connector_id, org_id, name) for name in ("old-by-address", "old-by-id", "by-b", "by-c", "new-by-address")}
    await processor.on_new_records([(records["old-by-address"], [grant(emails["dup"], None)]),
                                    (records["old-by-id"], [grant(emails["dup"], "s-d1")])])
    people = {p: users[p] for p in ("dup", "dup-twin")}
    assert (await readers({"old": records["old-by-address"]}, people, allowed))["old"], "the old account's address grant is read"

    pair = [account(connector_id, emails, "s-b", "dup"), account(connector_id, emails, "s-c", "dup").model_copy(update={"email": emails["dup"].upper()})]
    await processor.on_new_app_users(pair)
    assert removed == [emails["dup"].lower()], "the old account's address changed hands"
    await processor.on_new_records([(records["by-b"], [grant(emails["dup"], "s-b")]),
                                    (records["by-c"], [grant(emails["dup"].upper(), "s-c")]),
                                    (records["new-by-address"], [grant(emails["dup"], None)])])
    read = await readers(records, people, allowed)
    assert read["old-by-address"] == set() and read["old-by-id"] == set(), f"the old account's grants reach nobody: {read}"
    held = await _holders(provider, records)
    assert held["by-b"] and held["by-c"], f"grants naming a live account are written: {held}"
    assert held["new-by-address"] == set(), "a grant naming only a re-used address is refused"

    for listing in (pair, list(reversed(pair))):
        await processor.on_new_app_users(listing)
    assert removed == [emails["dup"].lower()], "the live accounts listed again are no change of hands"
    assert await _holders(provider, records) == held and await readers(records, people, allowed) == read


async def a_shared_address_split_over_pages_is_no_change_of_hands(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                                                                   emails: dict[str, str], users: dict[str, str],
                                                                   allowed: Callable[[str, str], Awaitable[bool]]) -> None:
    """A connector that lists its users a page per call, judged over the whole listing:
    - dup's two live accounts (one in other case) on different pages, in either order, run after run: nothing is removed and every
      grant stays where it was;
    - ana's account on a later page than a new account with ana's address, with a sync point saved between the pages:
      nothing is removed either;
    - ana2's account withdrawn and a new account with its address in an incremental listing: a change of hands at once;
    - cal's account gone and two new accounts with cal's address on two pages: an incremental listing judges nothing (it may just
      not have listed cal's account); a full one is a change of hands, judged once the listing is whole (before the run's next
      grant write), so cal's earlier grant reaches nobody."""
    from app.connectors.core.sync.run_context import reset_run_sync_id, set_run_sync_id

    removed = _spy_removals(processor)
    first, second = account(connector_id, emails, "s-d1"), account(connector_id, emails, "s-d2").model_copy(update={"email": emails["dup"].upper()})

    async def run(*pages: list[AppUser], checkpoint: bool = False, full: bool = True) -> None:
        from app.connectors.core.base.sync_point.sync_point import (
            SyncDataPointType,
            SyncPoint,
        )

        token = set_run_sync_id(str(uuid.uuid4()))
        seen = processor.begin_full_sync_run(connector_id) if full else None
        try:
            for n, page in enumerate(pages):
                await processor.on_new_app_users(page)
                if checkpoint:      # the connector saves its user sync point after each page
                    await SyncPoint(connector_id, org_id, SyncDataPointType.USERS, processor.data_store_provider).update_sync_point(
                        "users", {"page": n})
        finally:
            if seen is not None:
                processor.end_full_sync_run(connector_id, seen)
            reset_run_sync_id(token)

    await run([first, account(connector_id, emails, "s-ana"), account(connector_id, emails, "s-ana2", "ana2")],
              [second, account(connector_id, emails, "s-cal")])
    await _link_twin(provider, connector_id, users, "s-d2")
    records = {name: _record(connector_id, org_id, name) for name in ("by-address", "by-id", "ana", "cal")}
    await processor.on_new_records([(records["by-address"], [grant(emails["dup"], None)]),
                                    (records["by-id"], [grant(emails["dup"].upper(), "s-d2")]),
                                    (records["ana"], [grant(emails["ana"], None)]),
                                    (records["cal"], [grant(emails["cal"], None)])])
    people = {p: users[p] for p in ("dup", "dup-twin", "ana", "cal")}
    read, held = await readers(records, people, allowed), await _holders(provider, records)
    assert read["by-address"] and read["ana"] == {"ana"} and read["cal"] == {"cal"}, f"each address's user reads its grant: {read}"
    assert held["by-id"], "the grant naming a live account is written"

    for pages in (([second], [first]), ([first], [second]), ([second], [first])):
        await run(*pages)
    await run([account(connector_id, emails, "s-ana-new", "ana")], [account(connector_id, emails, "s-ana")], checkpoint=True)
    await processor.on_new_records([(_record(connector_id, org_id, "after"), [grant(emails["ben"], None)])])   # the run's next grant write
    assert removed == [], "accounts of one address on different pages of one run are no change of hands"
    assert await _holders(provider, records) == held and await readers(records, people, allowed) == read

    await run([account(connector_id, emails, "s-cal2", "cal")], [account(connector_id, emails, "s-cal3", "cal")], full=False)
    await processor.on_new_records([(_record(connector_id, org_id, "after1"), [grant(emails["ben"], None)])])
    assert removed == [], "an incremental listing judges nothing it did not list: cal's account may still be there"
    assert (await readers(records, people, allowed))["cal"] == {"cal"}

    await run([account(connector_id, emails, "s-cal2", "cal")], [account(connector_id, emails, "s-cal3", "cal")])
    assert removed == [], "nothing is removed while the listing may go on"
    await processor.on_new_records([(_record(connector_id, org_id, "after2"), [grant(emails["ben"], None)])])
    assert removed == [emails["cal"].lower()], "cal's account was on no page: a change of hands, once"
    assert (await readers(records, people, allowed))["cal"] == set(), "cal's earlier grant reaches nobody"

    # Positive evidence needs no full listing: ana2's account is withdrawn, then an incremental listing names a new one.
    await processor.withdraw_app_user_access(connector_id, [account(connector_id, emails, "s-ana2", "ana2").model_copy(update={"id": users["ana2"]})])
    await run([account(connector_id, emails, "s-ana2-new", "ana2")], full=False)
    await processor.on_new_records([(_record(connector_id, org_id, "after3"), [grant(emails["ben"], None)])])
    assert removed == [emails["cal"].lower(), emails["ana2"].lower()], "a withdrawn account's address changes hands at once"


async def linked_account_reads(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                               users: dict[str, str], creator: str) -> None:
    """The source account id the connector's authenticator link names, with the setting on: the SourceAccount node it points
    at, never a directory link beside it, and only when the node is this org's account of this connector. Run after ``write``
    (the creator signed in as cal's account)."""
    from app.connectors.core.base.data_processor.source_accounts import account_node_id
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    assert await processor.get_linked_source_user_id(connector_id, creator) == "s-cal", "the account the link points at"
    now, creator_key = get_epoch_timestamp_in_ms(), users["creator"]

    def link(node: str, via: str) -> dict:
        return {"from_id": creator_key, "from_collection": CollectionNames.USERS.value, "to_id": node, "to_collection": ACCOUNTS_COLL,
                "connectorId": connector_id, "via": via, "orgId": org_id, "createdAtTimestamp": now, "updatedAtTimestamp": now}

    # the creator's own address also links an account: the directory link is not the sign-in
    await provider.batch_create_edges([link(account_node_id(org_id, connector_id, "s-ana"), "directory")], CollectionNames.AUTHENTICATED_AS.value)
    assert await processor.get_linked_source_user_id(connector_id, creator) == "s-cal", "a directory link beside the sign-in"

    async def linked_to(node: str, doc: dict | None) -> str | None:
        """The answer once the sign-in names ``node`` (stored as ``doc``, or not stored): written as no writer would."""
        if doc is not None:
            await provider.batch_upsert_nodes([{"id": node, "_key": node, "email": f"{node}@acme.example", "previousEmails": [],
                                                "fullName": None, "isGuest": False, "state": "listed", "createdAtTimestamp": now,
                                                "updatedAtTimestamp": now, **doc}], ACCOUNTS_COLL)
        await provider.remove_authenticated_as(connector_id)
        await provider.batch_create_edges([link(node, "authenticator")], CollectionNames.AUTHENTICATED_AS.value)
        return await processor.get_linked_source_user_id(connector_id, creator)

    other_org = "0" * 24
    elsewhere = account_node_id(other_org, connector_id, "s-other")
    assert await linked_to(elsewhere, {"orgId": other_org, "connectorId": connector_id, "sourceUserId": "s-other"}) is None, \
        "another org's account is never read"
    misnamed = account_node_id(other_org, connector_id, "s-misnamed")
    assert await linked_to(misnamed, {"orgId": org_id, "connectorId": connector_id, "sourceUserId": "s-misnamed"}) is None, \
        "a node whose key another org derives is not this org's account"
    foreign = account_node_id(org_id, "conn-other", "s-foreign")
    assert await linked_to(foreign, {"orgId": org_id, "connectorId": "conn-other", "sourceUserId": "s-foreign"}) is None, \
        "another connector's account"
    assert await linked_to(account_node_id(org_id, connector_id, "s-gone"), None) is None, "a node that is not stored"
    assert await linked_to(account_node_id(org_id, connector_id, "s-cal"), None) == "s-cal", "the real account again"


async def credentials_moved_unlink(processor: Any, connector_id: str, creator: str,  # noqa: ANN401
                                   readers: Callable[[dict[str, FileRecord]], Awaitable[dict[str, set[str]]]],
                                   records: dict[str, FileRecord]) -> None:
    """The GitHub sync's check after a credentials move, with the setting on. Run after ``write`` (the creator signed in as cal's
    account, a member of the group that reads ``by-group``): the same account keeps the link; another account's id removes it,
    and the creator then reads nothing through the old account."""
    from unittest.mock import MagicMock

    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector

    connector = MagicMock()
    connector.connector_id, connector.created_by, connector.data_entities_processor = connector_id, creator, processor
    assert {n for n, who in (await readers(records)).items() if "creator" in who} == {"by-group"}

    await GitHubTeamsConnector._unlink_an_earlier_account(connector, "s-cal")
    kept = await processor.get_linked_source_user_id(connector_id, creator)
    assert {n for n, who in (await readers(records)).items() if "creator" in who} == {"by-group"}, "the same account: still read"

    await GitHubTeamsConnector._unlink_an_earlier_account(connector, "s-new-account")
    assert {n for n, who in (await readers(records)).items() if "creator" in who} == set(), "credentials moved: nothing through the old account"
    assert kept == "s-cal", "the same account keeps its link"
    assert await processor.get_linked_source_user_id(connector_id, creator) is None, "credentials moved: the link goes"
    connector.logger.warning.assert_not_called()


async def linked_account_edges(processor: Any, provider: Any, connector_id: str, org_id: str,  # noqa: ANN401
                               users: dict[str, str], creator: str) -> None:
    """What the lookup answers for links and account nodes no writer makes, with the setting on. Run after ``write``."""
    from app.connectors.core.base.data_processor.source_accounts import account_node_id
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    now, creator_key = get_epoch_timestamp_in_ms(), users["creator"]
    cal = account_node_id(org_id, connector_id, "s-cal")

    async def put(node: str, doc: dict) -> None:
        await provider.batch_upsert_nodes([{"id": node, "_key": node, "email": f"{node}@acme.example", "previousEmails": [],
                                            "fullName": None, "isGuest": False, "state": "listed", "createdAtTimestamp": now,
                                            "updatedAtTimestamp": now, **doc}], ACCOUNTS_COLL)

    async def point(node: str, via: str | None = "authenticator") -> str | None:
        edge = {"from_id": creator_key, "from_collection": CollectionNames.USERS.value, "to_id": node, "to_collection": ACCOUNTS_COLL,
                "connectorId": connector_id, "orgId": org_id, "createdAtTimestamp": now, "updatedAtTimestamp": now}
        await provider.remove_authenticated_as(connector_id)
        await provider.batch_create_edges([{**edge, **({"via": via} if via is not None else {})}], CollectionNames.AUTHENTICATED_AS.value)
        return await processor.get_linked_source_user_id(connector_id, creator)

    await provider.update_node(cal, ACCOUNTS_COLL, {"state": "withdrawn"})
    assert await processor.get_linked_source_user_id(connector_id, creator) == "s-cal", "a withdrawn account still names itself"
    await provider.update_node(cal, ACCOUNTS_COLL, {"state": "listed"})

    # The key binds the org (uuid5 of org, connector and id), so a node under this org's key is this org's account whatever
    # its orgId label says; the answer is the id that key encodes, and it only decides whether to remove a link.
    labelled = account_node_id(org_id, connector_id, "s-labelled")
    await put(labelled, {"orgId": "f" * 24, "connectorId": connector_id, "sourceUserId": "s-labelled"})
    assert await point(labelled) == "s-labelled", "this org's key with another org's label"

    mismatched = account_node_id(org_id, connector_id, "s-keyed")
    await put(mismatched, {"orgId": org_id, "connectorId": connector_id, "sourceUserId": "s-named"})
    assert await point(mismatched) is None, "a doc naming another id than its key's"

    colons = account_node_id(org_id, connector_id, "a:b:c")
    await put(colons, {"orgId": org_id, "connectorId": connector_id, "sourceUserId": "a:b:c"})
    assert await point(colons) == "a:b:c", "an id with colons resolves to its own key only"

    relabelled = account_node_id(org_id, "conn-other", "s-relabelled")
    await put(relabelled, {"orgId": org_id, "connectorId": connector_id, "sourceUserId": "s-relabelled"})
    assert await point(relabelled) is None, "another connector's key relabelled as this connector's"

    assert await point(cal, None) == "s-cal", "a link with no via is the sign-in, as the stores read it"
    assert await point(cal, "AUTHENTICATOR") is None, "an unknown via is not the sign-in"

    await point(cal)
    saved = processor.org_id
    try:
        for missing in ("", None):
            processor.org_id = missing
            assert await processor.get_linked_source_user_id(connector_id, creator) is None, f"no processor org ({missing!r})"
    finally:
        processor.org_id = saved
    # last: a directory link outlives remove_authenticated_as
    assert await point(cal, "directory") is None, "a directory link alone is not the sign-in"
