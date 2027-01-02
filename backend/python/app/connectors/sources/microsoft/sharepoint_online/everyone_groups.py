"""SharePoint's two tenant-wide claims, as user groups PipesHub can hold members for.

"Everyone" and "Everyone except external users" open a site to the tenant's accounts. Granting either to the
PipesHub organization handed it to every PipesHub user, including guests a PipesHub admin invited and people with
no account in the Microsoft tenant at all. Each claim is instead a group whose members are the tenant's enabled
accounts, rewritten from the user list on every sync, so a disabled account drops out.

Guests are in neither group. Microsoft's own pages disagree on whether a guest holds the Everyone claim:
https://learn.microsoft.com/troubleshoot/microsoft-365/admin/access-management/grant-everyone-claim-to-external-users
(updated 2025-09-11) says that since 2018-03-23 "External users will no longer be granted the Everyone … claims by
default" unless an admin runs ``Set-SPOTenant -ShowEveryoneClaim $true``, while its FAQ note says that property
defaults to True; https://learn.microsoft.com/powershell/module/sharepoint-online/set-spotenant (updated 2026-11-11)
says an item shared with Everyone reaches "active external users who have previously accepted invitations" and that
the setting's default depends on whether the tenant predates March 2018. Graph does not expose the setting
(sharepointSettings has no such property), so a guest gets only what is shared with them or their groups.
"""

from __future__ import annotations

from app.models.entities import AppUser, AppUserGroup

EVERYONE = "sharepoint-everyone"
EVERYONE_EXCEPT_EXTERNAL = "sharepoint-everyone-except-external"

_NAMES = {EVERYONE: "Everyone", EVERYONE_EXCEPT_EXTERNAL: "Everyone except external users"}


def everyone_group_for_claim(login_name: str) -> str | None:
    """The group a tenant-wide claim stands for, or None for any other login name."""
    if "spo-grid-all-users" in login_name:
        return EVERYONE_EXCEPT_EXTERNAL
    if "c:0(.s|true" in login_name:
        return EVERYONE
    return None


def everyone_groups(connector_name: str, connector_id: str, users: list[AppUser]) -> list[tuple[AppUserGroup, list[AppUser]]]:
    """Both groups with their members: the tenant's own enabled accounts, guests left out (see the module docstring)."""
    members = [user for user in users if user.is_active is not False and user.email and not user.is_guest]
    return [
        (
            AppUserGroup(
                source_user_group_id=group_id,
                app_name=connector_name,
                connector_id=connector_id,
                name=_NAMES[group_id],
                description="SharePoint tenant-wide claim",
            ),
            list(members),
        )
        for group_id in (EVERYONE, EVERYONE_EXCEPT_EXTERNAL)
    ]
