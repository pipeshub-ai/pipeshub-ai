# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Zoom: reading who may see a meeting from Zoom.

The host, alternative hosts, participants (Zoom's report API) and invitees of each meeting, as grants
on its record. The free connector keeps syncing meetings and their transcripts and calls this; without
a licence key a company-wide connector reads none of it (the processor's licence gate).

The grant on each Zoom user's own record group (``ZoomConnector._build_record_group``) is not read
from Zoom: it says whose meetings the group holds, so it stays in the free connector.
"""

from datetime import datetime, timezone
from typing import Optional

from app.connectors.sources.zoom.models import (
    ZoomMeetingDetail,
    ZoomMeetingSettings,
    ZoomParticipant,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.error_class import error_text


def _epoch_ms(value: str) -> int | None:
    """A report time (ISO 8601) in epoch ms; None when it cannot be read, which the account check treats as unknown:
    an address shown with another account it cannot order against is granted to nobody."""
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


class ZoomPermissionsMixin:
    """The permission-reading half of ``ZoomConnector``. Without a licence key a meeting's grants are empty: the
    processor then keeps what is stored (``skips_permission_writes``), and the participants are not read for
    them. Empty, not an error: the meeting record is still written."""

    async def _build_meeting_permissions(
        self,
        meeting_detail: Optional[ZoomMeetingDetail],
        encoded_uuid: str,
        host_email: str,
        host_user_id: str = "",
        *,
        may_be_gone: bool = False,
    ) -> tuple[list[Permission], bool]:
        """Build permission list from host, alt-hosts, participants, and invitees.

        Flow:
        1. Host email → OWNER
        2. Participants (report API) → READ each
        3. Alt-hosts (settings.alternative_hosts, semicolon-separated) → READ each
        4. Invitees (settings.meeting_invitees[].email) → READ each
        5. All deduplicated via seen_emails set

        Returns (permissions, whether the grants were read in full): not when the participants read failed, nor
        when an alternative host named by user id is missing from a user listing that was cut short.
        ``may_be_gone``: a meeting Zoom no longer tells anything about has no participants; its host alone is granted.
        """
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            # Nothing read: added to, never replacing, the stored grants (which the processor keeps anyway).
            return [], False
        perms: list[Permission] = []
        seen_emails: set[str] = set()

        # 1 — host → OWNER, named by the Zoom user id of the listed user whose meeting report this is
        if host_email:
            perms.append(Permission(
                email=host_email,
                external_id=host_user_id or None,
                type=PermissionType.OWNER,
                entity_type=EntityType.USER,
            ))
            seen_emails.add(host_email)

        settings = meeting_detail.settings if meeting_detail else ZoomMeetingSettings()
        # An id missing from a whole listing names no active user; missing from a cut one, it is unknown.
        listing = self._user_listing
        directory_whole = listing is not None and not listing.is_cut

        # 2 — participants → READ, first: their grants carry the Zoom user id an address-only grant would shadow.
        # A read that fails part way still grants the participants it returned;
        # the caller then adds these grants instead of replacing the stored ones.
        participants_read = True
        read_so_far: list[ZoomParticipant] = []
        try:
            participants = await self._list_meeting_participants(
                encoded_uuid, raise_on_error=True, read_so_far=read_so_far, may_be_gone=may_be_gone
            )
        except Exception as exc:
            participants = read_so_far
            participants_read = False
            self.logger.warning("Zoom: failed to fetch participants: %s", error_text(exc))
        # A signed-in participant from another Zoom account is never listed; its participant_user_id names its account,
        # so its address passing to another account is caught before these grants are written. The report names the
        # account as it was at the meeting, so the join time goes with it: past meetings are read in no set order, and
        # one held before the address passed on must not take it back from the account that holds it now.
        listed = set(self._user_emails.values())
        outsiders = [(p.user_email.strip().lower(), p.participant_user_id, _epoch_ms(p.join_time)) for p in participants
                     if p.participant_user_id and directory_whole and p.user_email.strip()
                     and p.user_email.strip().lower() not in listed]
        if outsiders:
            accounts = self.data_entities_processor.source_accounts(self.connector_id)
            if not await accounts.before_grants(outsiders):
                raise RuntimeError("The stored users could not be read; the meeting's grants are not written this run")
            # Two accounts in one meeting may name one address, and one entry per address is kept below: the entry of
            # the account that holds it goes first. Only the order: the processor judges the grant before it writes it.
            others = {(email, account) for email, account, _ in outsiders if not accounts.holds(email, account)}
            participants = sorted(
                participants, key=lambda p: (p.user_email.strip().lower(), p.participant_user_id) in others)
        # A signed-in participant whose address a listed user holds, under another Zoom account than that user's, is
        # not that user: the listing says who holds the address now, so the other account's meeting is granted to no one.
        ids_by_email: dict[str, set[str]] = {}
        for user_id, email in self._user_emails.items():
            ids_by_email.setdefault(email, set()).add(user_id)
        participants = [p for p in participants if not (
            p.participant_user_id and (ids := ids_by_email.get(p.user_email.strip().lower()))
            and p.participant_user_id not in ids)]
        self._add_participant_permissions(perms, participants, seen_emails)

        # 3 — alt-hosts → READ
        # shortcut: an alternative host named by address, an invitee, and a participant who joined without signing in
        # carry no Zoom user id ("alternative hosts' email addresses or IDs"; an invitee has only "email"; such a
        # participant's participant_user_id is empty, https://developers.zoom.us/docs/api/meetings/), so after an address
        # passes to a new Zoom account that grant fails closed for the new holder; upgrade if Zoom adds ids.
        alt_hosts_read = True
        for raw_alt in settings.alternative_hosts.split(";"):
            # Zoom lists an alternative host by address or by user id.
            alt = raw_alt.strip()
            alt_email = alt.lower() if "@" in alt else self._user_emails.get(alt, "")
            if alt and not alt_email and not directory_whole:
                alt_hosts_read = False
            alt_id = alt if "@" not in alt else None
            if alt_email and alt_email not in seen_emails:
                perms.append(Permission(
                    email=alt_email,
                    external_id=alt_id,
                    type=PermissionType.READ,
                    entity_type=EntityType.USER,
                ))
                seen_emails.add(alt_email)
            elif alt_email and alt_id:
                # A participant who joined without signing in took the address first, with no id: the alternative
                # host's id names the account, so the grant still reaches it once the address changes hands.
                for i, granted in enumerate(perms):
                    if granted.entity_type == EntityType.USER and granted.email == alt_email and not granted.external_id:
                        perms[i] = granted.model_copy(update={"external_id": alt_id})

        # 4 — invitees → READ
        for inv in settings.meeting_invitees:
            inv_email = inv.email.strip().lower()
            if inv_email and inv_email not in seen_emails:
                perms.append(Permission(
                    email=inv_email,
                    type=PermissionType.READ,
                    entity_type=EntityType.USER,
                ))
                seen_emails.add(inv_email)

        return perms, participants_read and alt_hosts_read

    @staticmethod
    def _add_participant_permissions(
        perms: list[Permission],
        participants: list[ZoomParticipant],
        seen_emails: set[str],
    ) -> None:
        """Append READ permission per participant email."""
        # A person who joined more than once keeps the entry that names their Zoom account.
        for p in sorted(participants, key=lambda p: not p.participant_user_id):
            p_email = p.user_email.strip().lower()
            if p_email and p_email not in seen_emails:
                perms.append(Permission(
                    email=p_email,
                    external_id=p.participant_user_id or None,
                    type=PermissionType.READ,
                    entity_type=EntityType.USER,
                ))
                seen_emails.add(p_email)
