"""An outside address seen with two accounts, read in either order, on each graph: the real processor and access check.

A source that names an account as it was at some time (a past meeting's participants) passes that time with the pair.
Items are read in no set order, so the account seen with the address later must keep it whichever item comes first:
it reads its own items and none of the earlier account's, nobody else loses anything, and nothing reaches a user of
another organization with the same address.
"""

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.constants import ConnectorStateKeys
from app.models.entities import AppUser
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms

from ..write_path_support import ORG, TS, _suffix
from . import test_onedrive_inheritance_write_path as onedrive
from .test_onedrive_inheritance_write_path import Drive

drive = onedrive.drive      # the fixture: Ana's OneDrive; the guest below is in no listing

pytestmark = pytest.mark.integration

PAST, PRESENT = 1_700_000_000_000, 1_750_000_000_000


async def _user(drive: Drive, email: str, org: str) -> str:
    key = f"user-{_suffix()}"
    await drive.backend.provider.batch_upsert_nodes(
        [{"_key": key, "email": email, "orgId": org, "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
        collection=CollectionNames.USERS.value,
    )
    return key


async def _read(drive: Drive, user: str, org: str, names: list[str]) -> set[str]:
    readable = set()
    for name in names:      # one at a time: the answer for one node is not mixed with another's
        node = drive.records[name].id
        if node in set((await drive.backend.provider.check_access(user, org, node_ids=[node])).node_ids):
            readable.add(name)
    return readable


async def _full_sync_owed(drive: Drive) -> bool:
    app = await drive.backend.provider.get_document(drive.connector_id, CollectionNames.APPS.value, raise_on_error=True)
    return app.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True


async def _item(drive: Drive, name: str, guest: str, account: str, at: int | None) -> None:
    """One item granted to ``guest`` as ``account``, written as a connector does: the pair is checked first."""
    if at is not None:
        assert await drive.processor.source_accounts(drive.connector_id).before_grants([(guest, account, at)])
    record = drive.records.get(name) or drive.record(name, "root", inherits=False)
    await drive.processor.on_new_records([(record, [
        Permission(email=drive.emails["ana"], type=PermissionType.OWNER, entity_type=EntityType.USER),
        Permission(email=guest, external_id=account, type=PermissionType.READ, entity_type=EntityType.USER),
    ])])


@pytest.mark.parametrize("order", ["present_first", "past_first"])
async def test_the_account_seen_later_keeps_the_address_in_either_order(drive: Drive, order: str) -> None:
    await drive.write()
    guest = f"guest-{_suffix()}@else.org"
    guest_user = await _user(drive, guest, ORG)
    # Linked to the connector with no account of its own, as a member who uses the app but is in no listing of it.
    await drive.processor.on_new_app_users([AppUser(app_name=Connectors.ONEDRIVE, connector_id=drive.connector_id,
                                                    source_user_id="", email=guest, full_name="guest", is_active=True)])
    other_org = f"org-other-{_suffix()}"
    elsewhere = await _user(drive, guest, other_org)
    everyone_before = {n: await drive.readers(n) for n in ("root", "Plans", "plan.pdf", "budget.pdf")}

    items = {"present": ("acct-new", PRESENT), "past": ("acct-old", PAST)}
    for which in (("present", "past") if order == "present_first" else ("past", "present")):
        await _item(drive, which, guest, *items[which])
    # The holder's own grants went after its item was read, or the earlier account's went and it may have another address.
    assert await _full_sync_owed(drive)
    # The first time the address is seen with two accounts its user's grants go, fail-closed: one written by address
    # alone may have been the earlier account's. The present account's item comes back when it is read again.
    await _item(drive, "present", guest, *items["present"])
    # A grant naming an id the source never showed with the address (a guessed one) reaches nobody.
    await _item(drive, "guessed", guest, "acct-guessed", None)

    names = ["present", "past", "guessed"]
    assert await _read(drive, guest_user, ORG, names) == {"present"}
    assert {n: await drive.readers(n) for n in everyone_before} == everyone_before
    for name in names:
        assert "ana" in await drive.readers(name)
    for org in (ORG, other_org):
        assert await _read(drive, elsewhere, org, names) == set()

    # The next run reads the past item again: it still does not take the address back.
    await _item(drive, "past", guest, *items["past"])
    assert await _read(drive, guest_user, ORG, names) == {"present"}


@pytest.mark.parametrize("order", ["own_first", "other_first"])
async def test_a_holder_without_a_time_is_judged_alike_in_either_order(drive: Drive, order: str) -> None:
    """An account noted without a time held the address until now: another one shown before now leaves it to nobody,
    whichever of the two dated items is read first."""
    await drive.write()
    guest = f"guest-{_suffix()}@else.org"
    guest_user = await _user(drive, guest, ORG)
    other_org = f"org-other-{_suffix()}"
    elsewhere = await _user(drive, guest, other_org)
    await drive.processor.on_new_app_users([AppUser(app_name=Connectors.ONEDRIVE, connector_id=drive.connector_id,
                                                    source_user_id="", email=guest, full_name="guest", is_active=True)])
    assert await drive.processor.source_accounts(drive.connector_id).before_grants([(guest, "acct-own")])
    await _item(drive, "own", guest, "acct-own", None)
    assert await _read(drive, guest_user, ORG, ["own"]) == {"own"}

    items = {"own": ("acct-own", PRESENT), "other": ("acct-other", PAST)}
    for which in (("own", "other") if order == "own_first" else ("other", "own")) * 2:      # and once more
        await _item(drive, which, guest, *items[which])

    assert await _read(drive, guest_user, ORG, ["own", "other"]) == set()
    for name in items:
        assert "ana" in await drive.readers(name)
    for org in (ORG, other_org):
        assert await _read(drive, elsewhere, org, list(items)) == set()


async def test_someone_whose_account_left_reads_what_they_join_under_their_own(drive: Drive) -> None:
    """A listed account leaves the source: its address reads its items until another account is shown with it. One shown
    before it left opens nothing; shown after, it holds the address, and what was refused is owed a full sync."""
    await drive.write()
    guest = f"guest-{_suffix()}@else.org"
    guest_user = await _user(drive, guest, ORG)
    other_org = f"org-other-{_suffix()}"
    elsewhere = await _user(drive, guest, other_org)
    await drive.processor.on_new_app_users([AppUser(app_name=Connectors.ONEDRIVE, connector_id=drive.connector_id,
                                                    source_user_id="acct-left", email=guest, full_name="guest", is_active=True)])
    now, names = get_epoch_timestamp_in_ms(), ["work"]
    await _item(drive, "work", guest, "acct-left", None)
    await drive.processor.source_accounts(drive.connector_id).note_unlisted(
        [(f"u-{person}", email) for person, email in drive.emails.items()])
    assert await _read(drive, guest_user, ORG, names) == {"work"}

    names.append("before")
    await _item(drive, "before", guest, "acct-own", now - 86_400_000)
    assert await _read(drive, guest_user, ORG, names) == set()
    assert not await _full_sync_owed(drive)
    names.append("after")
    await _item(drive, "after", guest, "acct-own", now + 86_400_000)
    assert await _full_sync_owed(drive)
    await _item(drive, "work", guest, "acct-left", None)
    await _item(drive, "before", guest, "acct-own", now - 86_400_000)
    assert await _read(drive, guest_user, ORG, names) == {"before", "after"}
    for name in names:
        assert "ana" in await drive.readers(name)
    for org in (ORG, other_org):
        assert await _read(drive, elsewhere, org, names) == set()
