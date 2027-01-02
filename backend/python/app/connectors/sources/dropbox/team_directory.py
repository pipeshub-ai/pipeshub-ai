"""The team's members as one complete list, and what that list says about who may still read.

`team/members/list` returns at most 1000 members per call (team.stone MembersListArg.limit); the rest come from
`members/list/continue`. Reading only the first page left every later member unsynced and without access. The
list includes active, invited and suspended members; removed members are left out unless asked for
(`include_removed`, team.stone).

Only a member whose status is active can open anything in Dropbox ("Suspended team members lose access to their
Dropbox team account, including all files, folders", Dropbox Help). A member who is suspended, invited or no
longer listed keeps no access in PipesHub: their membership of the connector is withdrawn, and saved again when
they are active. Withdrawal needs the complete list: a member missing from a partial one is not gone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.connectors.sources.dropbox.errors import is_auth_error
from app.models.entities import SourcePerson

if TYPE_CHECKING:
    from app.models.entities import AppUser
    from app.sources.external.dropbox.dropbox_ import DropboxDataSource


@dataclass
class TeamMembers:
    raw: list[Any] = field(default_factory=list)
    complete: bool = False
    error: str | None = None
    auth_error: bool = False

    def active_ids(self) -> set[str]:
        return {m.profile.team_member_id for m in self.raw if m.profile.status.is_active()}

    def people_by_account(self) -> dict[str, SourcePerson]:
        """Each listed member as a person, by account id (``dbid:``): the id a file's ``sharing_info.modified_by``
        names, while the connector's users are keyed by team member id (``dbmid:``). A member Dropbox lists without
        an account id (the field is optional in team.stone ``MemberProfile``) is left out."""
        people: dict[str, SourcePerson] = {}
        for member in self.raw:
            profile = member.profile
            account_id = getattr(profile, "account_id", None)
            if account_id:
                name = getattr(getattr(profile, "name", None), "display_name", None)
                people[account_id] = SourcePerson(source_id=profile.team_member_id, email=profile.email, display_name=name)
        return people

    def people_by_member(self) -> dict[str, SourcePerson]:
        """Each listed member as a person, by team member id (``dbmid:``): the id a member's own listing runs under."""
        return {
            member.profile.team_member_id: SourcePerson(
                source_id=member.profile.team_member_id, email=member.profile.email,
                display_name=getattr(getattr(member.profile, "name", None), "display_name", None))
            for member in self.raw
        }


def space_owner(entry: Any, space_member_id: str | None, people: dict[str, SourcePerson]) -> SourcePerson | None:  # noqa: ANN401 - a Dropbox SDK entry
    """The member who owns an item of their own space, or None when Dropbox does not tell it to us.

    ``space_member_id`` is the member whose personal space the item is stored under (its record group), never the
    member it was read as: a file shared on its own is read as any member who can open it. ``sharing_info`` is set on
    a file or folder inside a shared folder, and on a shared folder's mount point (files.stone
    ``FileMetadata.sharing_info``, ``FolderMetadata.sharing_info``). Without it the item lives in that member's own
    namespace, so it is theirs. Inside a shared folder, or in a team folder, the owner is another read (the folder's
    members), so it stays unknown, never "nobody"; so does a member the team list did not name."""
    if not space_member_id or getattr(entry, "sharing_info", None) is not None:
        return None
    return people.get(space_member_id)


def last_editor(entry: Any, people: dict[str, SourcePerson]) -> SourcePerson | None:  # noqa: ANN401 - a Dropbox SDK entry
    """The member who last changed a file, or None when Dropbox does not say who it is to us: the file is not in a shared
    folder (only then is ``sharing_info`` set), the account was deleted (``modified_by`` null), or the account is not a
    member the team list named (an outsider, or a list read short). files.stone ``FileSharingInfo.modified_by``."""
    account_id = getattr(getattr(entry, "sharing_info", None), "modified_by", None)
    return people.get(account_id) if account_id else None


async def read_team_members(data_source: DropboxDataSource) -> TeamMembers:
    """Every member of the team, every page; `complete` only when all pages were read."""
    result = TeamMembers()
    try:
        response = await data_source.team_members_list()
    except Exception as e:
        result.error = str(e)
        return result
    while True:
        if not response.success:
            result.error = str(response.error)
            result.auth_error = is_auth_error(response.error)
            return result
        page_members = getattr(response.data, "members", None)
        has_more = getattr(response.data, "has_more", None)
        if not isinstance(page_members, list) or not isinstance(has_more, bool):
            # Not a page of members: the ones read before it are kept, and the list is incomplete.
            result.error = "a page had no member list or did not say whether more follow"
            return result
        result.raw.extend(page_members)
        if not has_more:
            result.complete = True
            return result
        if not response.data.cursor:
            result.error = "the member list says more follows but gave no cursor"
            return result
        try:
            response = await data_source.team_members_list_continue(response.data.cursor)
        except Exception as e:  # the data source normally answers failures, it does not raise
            result.error = str(e)
            return result


def withdrawn(stored: list[AppUser], members: TeamMembers) -> list[AppUser]:
    """Stored members of the connector who may read nothing any more: not active, or gone from the team."""
    if not members.complete:
        return []
    active = members.active_ids()
    return [user for user in stored if user.source_user_id and user.source_user_id.startswith("dbmid:")
            and user.source_user_id not in active]
