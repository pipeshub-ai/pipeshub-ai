"""An address that passes from one source account to another, from Zoom's own answers to what the access check admits.

Run on Neo4j and ArangoDB (``connectors/test_address_hand_over_write_path.py``) and on PostgreSQL
(``graph_db/postgres/test_address_hand_over.py``), with the source-account setting on and off: who reads what is the same.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.connector.source_user_listing import Presence
from app.connectors.core.base.data_processor.source_accounts import (
    account_node_id,
    graph_mode_key,
)
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.run_context import (
    reset_run_sync_id,
    set_run_sync_id,
)
from app.connectors.sources.zoom.connector import ZoomConnector
from app.connectors.sources.zoom.models import ZoomParticipant
from app.ee.permission_sync.zoom import ZoomPermissionsMixin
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

OWNER, LEFT, SECOND, OWN = "acct-owner", "acct-left", "acct-second", "acct-own"      # Zoom user ids
NOW = datetime.now(timezone.utc)


def at(hours: int) -> str:
    """A join time as Zoom's participant report writes it, ``hours`` from now."""
    return (NOW + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Space(ZoomPermissionsMixin):
    """One connector of one organization. ``users``: person -> PipesHub user key; ``emails``: person -> address. ``holder`` is
    the PipesHub user of the address that passes on, ``moved`` the one of the address the earlier account has afterwards."""

    def __init__(self, processor: Any, connector_id: str, users: dict[str, str], emails: dict[str, str],  # noqa: ANN401
                 allowed: Callable[[str, str], Awaitable[bool]], bind: Callable[[], Any] = contextlib.nullcontext) -> None:
        self.data_entities_processor, self.connector_id, self.logger = processor, connector_id, logging.getLogger("t")
        self.users, self.emails, self.allowed, self.bind = users, emails, allowed, bind
        self.records: dict[str, FileRecord] = {}
        self.drive = f"space-{uuid.uuid4().hex[:8]}"
        self.group = AppUserGroup(source_user_group_id=f"g-{uuid.uuid4().hex[:8]}", app_name=Connectors.ZOOM,
                                  connector_id=connector_id, name="Crew")
        self._user_emails: dict[str, str] = {}
        self._user_listing, self._read_everything = SimpleNamespace(is_cut=False), True

    async def _list_meeting_participants(self, encoded_uuid: str, **_: object) -> list[ZoomParticipant]:
        return [ZoomParticipant(**row) for row in self._reports[encoded_uuid]]

    async def setting(self, *, on: bool) -> None:
        await self.data_entities_processor.config_service.set_config(graph_mode_key(self.connector_id), {"enabled": on})

    async def list_users(self, *listed: tuple[str, str]) -> None:
        """A whole Zoom user list, (account, person) each, as a sync takes it before it reads the meetings."""
        self._user_emails = {account: self.emails[person] for account, person in listed}
        await self.data_entities_processor.on_new_app_users([
            AppUser(app_name=Connectors.ZOOM, connector_id=self.connector_id, source_user_id=account, email=email, full_name=account, is_active=True)
            for account, email in self._user_emails.items()])
        await ZoomConnector._note_accounts_gone(self, [SimpleNamespace(id=a, email=e) for a, e in self._user_emails.items()])
        assert self._read_everything

    async def listing(self, *listed: tuple[str, str], full: bool) -> None:
        """The user list of one sync run, whole or only what changed, of a connector that says nothing of the accounts it leaves out."""
        processor = self.data_entities_processor
        token = set_run_sync_id(uuid.uuid4().hex)
        seen = processor.begin_full_sync_run(self.connector_id) if full else None
        try:
            await processor.on_new_app_users([
                AppUser(app_name=Connectors.ZOOM, connector_id=self.connector_id, source_user_id=account, email=self.emails[person],
                        full_name=account, is_active=True) for account, person in listed])
            await processor.source_accounts(self.connector_id).settle()     # as before the run's first grant
        finally:
            if seen is not None:
                processor.end_full_sync_run(self.connector_id, seen)
            reset_run_sync_id(token)

    async def put(self, name: str, grants: list[Permission]) -> None:
        record = self.records.setdefault(name, FileRecord(
            id=str(uuid.uuid4()), org_id=self.data_entities_processor.org_id, record_name=name, record_type=RecordType.FILE,
            record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=self.drive,
            external_record_id=f"{name}-{uuid.uuid4().hex[:8]}", version=0, origin=OriginTypes.CONNECTOR.value,
            connector_name=Connectors.ZOOM, connector_id=self.connector_id, is_file=True, extension="pdf",
            mime_type="application/pdf", inherit_permissions=False, rewrite_permissions=True))
        await self.data_entities_processor.on_new_records([(record, grants)])

    async def content_of_the_earlier_account(self, person: str = "holder") -> None:
        """What a sync writes for the account LEFT under ``person``'s address: a direct grant, and one to a group it is in."""
        await self.data_entities_processor.on_new_user_groups([(self.group, [
            AppUser(app_name=Connectors.ZOOM, connector_id=self.connector_id, source_user_id=LEFT, email=self.emails[person], full_name=LEFT)])])
        await self.put("direct", [Permission(email=self.emails[person], external_id=LEFT, type=PermissionType.READ, entity_type=EntityType.USER)])
        await self.put("by-group", [Permission(external_id=self.group.source_user_group_id, type=PermissionType.READ, entity_type=EntityType.GROUP)])

    async def write(self) -> None:
        await self.data_entities_processor.on_new_record_groups([(RecordGroup(
            org_id=self.data_entities_processor.org_id, name="Space", external_group_id=self.drive, connector_name=Connectors.ZOOM,
            connector_id=self.connector_id, group_type=RecordGroupType.DRIVE, inherit_permissions=False), [])])
        await self.list_users((OWNER, "owner"), (LEFT, "holder"))
        await self.content_of_the_earlier_account()

    async def meeting(self, name: str, account: str, joined: str) -> None:
        """A meeting ``account`` joined under the passing address, granted as Zoom's participant report says."""
        self._reports = {name: [{"name": "someone", "user_email": self.emails["holder"], "participant_user_id": account, "join_time": joined}]}
        grants, whole = await self._build_meeting_permissions(None, name, self.emails["owner"], OWNER)
        assert whole
        await self.put(name, grants)

    async def reads(self, person: str) -> set[str]:
        return {name for name, record in self.records.items() if await self.allowed(self.users[person], record.id)}

    async def full_sync_owed(self) -> bool:
        app = await self.data_entities_processor.data_store_provider.graph_provider.get_document(
            self.connector_id, CollectionNames.APPS.value, raise_on_error=True)
        return app.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True

    async def linked_accounts(self, person: str) -> set[str]:
        """This connector's accounts the person is linked to in the graph."""
        nodes = {account_node_id(self.data_entities_processor.org_id, self.connector_id, a): a for a in (OWNER, LEFT, SECOND, OWN)}
        edges = await self.data_entities_processor.data_store_provider.graph_provider.get_edges_from_node(
            f"{CollectionNames.USERS.value}/{self.users[person]}", CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True)
        return {nodes[key] for e in edges if (key := str(e.get("_to") or e.get("to_id")).rsplit("/", 1)[-1]) in nodes}


ALL_OF_IT = {"direct", "by-group"}


async def the_new_holder_reads_only_their_own(space: Space, others: list[Space], *, on: bool) -> None:
    """The earlier account left the user list, then another one joins a meeting under its address."""
    for s in (space, *others):
        with s.bind():
            await s.setting(on=on)
            await s.write()
            assert await s.reads("holder") == ALL_OF_IT
    with space.bind():
        await space.list_users((OWNER, "owner"))
        assert await space.reads("holder") == ALL_OF_IT, "an account that left keeps its address until another is shown with it"
        assert await space.linked_accounts("holder") == ({LEFT} if on else set())

        await space.meeting("joined", OWN, at(1))
        assert await space.reads("holder") == {"joined"}
        assert await space.linked_accounts("holder") == set()

        # Older news of the earlier account, the same meeting again, and its content read again, change nothing.
        await space.meeting("long-ago", LEFT, at(-48))
        await space.meeting("joined", OWN, at(1))
        await space.content_of_the_earlier_account()
        await space.list_users((OWNER, "owner"))
        assert await space.reads("holder") == {"joined"}
        assert await space.linked_accounts("holder") == set()
        assert await space.reads("owner") == {"joined", "long-ago"}
    for s in others:
        with s.bind():
            assert await s.reads("holder") == ALL_OF_IT, "another connector's and another organization's account keep the address"
            assert await s.linked_accounts("holder") == ({LEFT} if on else set())


async def the_earlier_account_keeps_its_own_under_its_new_address(space: Space, *, on: bool, listed_first: bool) -> None:
    """The earlier account has another address now; its person reads its content under that one, and only that."""
    with space.bind():
        await space.setting(on=on)
        await space.write()
        # A meeting joined under an address the list still gives to LEFT is not granted, so a list without LEFT at it comes first.
        await space.list_users((OWNER, "owner"), *([(LEFT, "moved")] if listed_first else []))
        await space.meeting("joined", OWN, at(1))
        assert await space.reads("holder") == {"joined"}
        # Read through the account where the accounts are kept, so there at once; else when the content is read again. Without
        # its new address known, the account is nobody's until a list shows it.
        assert await space.reads("moved") == (ALL_OF_IT if on and listed_first else set())
        await space.list_users((OWNER, "owner"), (LEFT, "moved"))
        # Kept by address, the grants went with it. The full sync asked for here reads the content again and writes them.
        assert await space.reads("moved") == (ALL_OF_IT if on else set())
        assert await space.full_sync_owed()
        await space.content_of_the_earlier_account("moved")
        await space.meeting("joined", OWN, at(1))
        assert await space.reads("moved") == ALL_OF_IT
        assert await space.reads("holder") == {"joined"}


async def a_pair_without_a_time_passes_the_address_on_too(space: Space, others: list[Space], *, on: bool) -> None:
    """A source that says who holds the address now (``before_grants`` with no time), as Zendesk's end users."""
    for s in (space, *others):
        with s.bind():
            await s.setting(on=on)
            await s.write()
    with space.bind():
        accounts = space.data_entities_processor.source_accounts(space.connector_id)
        for _ in range(2):      # and once more: a replay changes nothing
            assert await accounts.before_grants([(space.emails["holder"], OWN)])
            await space.put("joined", [Permission(email=space.emails["holder"], external_id=OWN, type=PermissionType.READ, entity_type=EntityType.USER)])
            await space.content_of_the_earlier_account()
            assert await space.reads("holder") == {"joined"}
            assert await space.linked_accounts("holder") == set()
    for s in others:
        with s.bind():
            assert await s.reads("holder") == ALL_OF_IT


async def an_account_that_left_long_ago_is_not_linked_again(space: Space, *, on: bool, then: str) -> None:
    """LEFT leaves the user list, SECOND is listed with its address and leaves too. Whatever says so that the address goes on from
    there, LEFT is not the one that has it again, and nobody reads its content by the address."""
    with space.bind():
        await space.setting(on=on)
        await space.write()
        await space.list_users((OWNER, "owner"))
        await space.list_users((OWNER, "owner"), (SECOND, "holder"))
        assert await space.reads("holder") == set()
        await space.list_users((OWNER, "owner"))
        if then == "listed_elsewhere":
            await space.list_users((OWNER, "owner"), (SECOND, "moved"))
            assert await space.reads("moved") == set()
        elif then == "untimed":
            assert await space.data_entities_processor.source_accounts(space.connector_id).before_grants([(space.emails["holder"], OWN)])
        else:
            await space.meeting("joined", OWN, at(1 if then == "joined_later" else -48))
        own = {"joined"} if then == "joined_later" else set()
        for _ in range(2):      # and once more, with LEFT's content read again
            assert await space.reads("holder") == own
            assert await space.linked_accounts("holder") == set()
            await space.content_of_the_earlier_account()


async def an_account_withdrawn_before_its_listing_was_judged_stays_withdrawn(space: Space, *, on: bool) -> None:
    """A list of changes shows SECOND with LEFT's address, which only a whole list judges. SECOND is deactivated before that list,
    which shows neither. What the first list left open is judged then, and links nobody."""
    with space.bind():
        await space.setting(on=on)
        await space.write()
        await space.listing((SECOND, "holder"), full=False)
        await space.put("seconds-own", [Permission(email=space.emails["holder"], external_id=SECOND, type=PermissionType.READ, entity_type=EntityType.USER)])
        await space.data_entities_processor.withdraw_app_user_access(space.connector_id, [
            AppUser(id=space.users["holder"], app_name=Connectors.ZOOM, connector_id=space.connector_id, source_user_id=SECOND,
                    email=space.emails["holder"], full_name=SECOND)])
        assert SECOND not in await space.linked_accounts("holder")
        for _ in range(2):
            await space.listing((OWNER, "owner"), full=True)
            assert await space.linked_accounts("holder") == set()
            assert await space.reads("holder") == set()
        await space.listing((OWNER, "owner"), (SECOND, "holder"), full=True)
        assert await space.linked_accounts("holder") == ({SECOND} if on else set()), "a list that shows it again links it again"


async def an_account_that_moves_while_its_address_passes_on_keeps_its_own(space: Space) -> None:
    """LEFT gets its new address in another process, after the hand-over of the old one read it there and before it wrote."""
    processor, read, moved = space.data_entities_processor, GraphTransactionStore.get_nodes_by_field_in, []

    async def then_it_moves(store: GraphTransactionStore, *args: object, **kwargs: object) -> list[dict]:
        found = await read(store, *args, **kwargs)
        if not moved:
            moved.append(found)
            graph = await processor._account_graph(space.connector_id)
            async with processor.data_store_provider.transaction() as other:
                listed = [AppUser(app_name=Connectors.ZOOM, connector_id=space.connector_id, source_user_id=LEFT,
                                  email=space.emails["moved"], full_name=LEFT, is_active=True)]
                await other.batch_upsert_app_users(listed, processor.org_id)      # both, as a listing writes them
                await graph.upsert(other, listed)
        return found

    with space.bind():
        await space.setting(on=True)
        await space.write()
        with patch.object(GraphTransactionStore, "get_nodes_by_field_in", then_it_moves):
            await processor.source_accounts(space.connector_id).on_hand_over(space.emails["holder"], set(), revive=True)
        assert [a["sourceUserId"] for a in moved[0]] == [LEFT], "it had the old address when that was read"
        assert await space.linked_accounts("moved") == {LEFT}
        assert await space.reads("moved") == ALL_OF_IT
        assert await space.linked_accounts("holder") == set()
        assert await space.reads("holder") == set()


async def a_state_is_written_only_while_the_account_has_the_address(space: Space) -> None:
    processor = space.data_entities_processor
    account = account_node_id(processor.org_id, space.connector_id, LEFT)

    async def write(state: str, expected: dict[str, str]) -> bool:
        async with processor.data_store_provider.transaction() as store:
            return await store.set_source_account_state_if(account, state, expected)

    async def stored() -> tuple[str, str]:
        doc = await processor.data_store_provider.graph_provider.get_document(account, CollectionNames.SOURCE_ACCOUNTS.value, raise_on_error=True)
        return doc["email"], doc["state"]

    with space.bind():
        await space.setting(on=True)
        await space.write()
        await space.list_users((OWNER, "owner"), (LEFT, "moved"))
        assert await stored() == (space.emails["moved"], "listed")
        assert not await write("withdrawn", {"email": space.emails["holder"]})
        assert await stored() == (space.emails["moved"], "listed")
        assert await space.linked_accounts("moved") == {LEFT}
        assert not await write("unlisted", {"email": space.emails["moved"], "state": "withdrawn"}), "it was never withdrawn"
        assert await write("withdrawn", {"email": space.emails["moved"]})
        assert await stored() == (space.emails["moved"], "withdrawn")


async def the_signer_of_an_account_reads_it_under_its_new_address(space: Space) -> None:
    """``owner`` signed the connector in as LEFT, whose address passed on. LEFT is in no list again; it signs in under its new
    address, which says that it is still there. Under the address it lost, nothing says so."""
    async def sign_in(person: str) -> None:
        await space.data_entities_processor.link_authenticator_to_source_user(
            space.connector_id, f"uid-{space.users['owner']}", space.emails[person], LEFT, Connectors.ZOOM, presence=Presence.UNKNOWN)

    with space.bind():
        await space.setting(on=True)
        await space.write()
        await sign_in("holder")
        assert await space.reads("owner") == ALL_OF_IT
        await space.list_users((OWNER, "owner"))
        await space.meeting("joined", OWN, at(1))
        await sign_in("holder")
        assert await space.reads("owner") == {"joined"}
        await sign_in("moved")
        assert await space.reads("owner") == {"joined"} | ALL_OF_IT
        assert await space.reads("holder") == {"joined"}
        assert await space.linked_accounts("holder") == set()
