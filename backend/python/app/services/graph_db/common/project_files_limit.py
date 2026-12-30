"""Which grants on a project's file collection go, and which are lowered, so that nobody holds more than the project gives: one rule for
the three graph stores (``limit_project_files_access``). It only ever takes away: it names no grant that isn't held, and no higher role."""
from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from app.config.constants.arangodb import CollectionNames
from app.models.permission import read_role

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

HOLDERS = (CollectionNames.USERS.value, CollectionNames.TEAMS.value, CollectionNames.ORGS.value)
_RANK = {"READER": 1, "WRITER": 2, "OWNER": 3}


class HeldGrant(NamedTuple):
    """A grant as stored. ``holder``: the user's or team's id as the project names it; None when they aren't the organization's."""

    ref: object
    collection: str
    holder: str | None
    role: str | None


class Limit(NamedTuple):
    remove: list
    lower: list[tuple[HeldGrant, str]]      # the grant and the role it gets
    owners_left: int      # the organization's users kept as owners though the project names another, who holds no such grant yet
    owned: bool      # whether the owner the project names holds the role


def limit_grants(held: Sequence[HeldGrant], users: Mapping[str, str], teams: Mapping[str, str]) -> Limit:
    owned = any(
        g.collection == CollectionNames.USERS.value and read_role(g.role) == "OWNER" and users.get(g.holder or "") == "OWNER" for g in held)
    # Without a named owner nobody is waited for.
    waits = not owned and "OWNER" in users.values()
    gives = {CollectionNames.USERS.value: users, CollectionNames.TEAMS.value: teams}
    out = Limit([], [], 0, owned)
    left = 0
    for g in held:
        allowed = gives.get(g.collection, {}).get(g.holder or "")
        role = read_role(g.role)
        # No role: a team's grant from before teams had one, which only reads.
        if allowed is not None and (not role or _RANK.get(role, 9) <= _RANK[allowed]):
            continue
        # A collection keeps an owner until the named one has the grant, but only a user of its organization.
        if role == "OWNER" and waits and g.collection == CollectionNames.USERS.value and g.holder is not None:
            left += 1
        elif allowed is None or role not in _RANK:      # what a role the model doesn't know gives can't be compared
            out.remove.append(g.ref)
        else:
            out.lower.append((g, allowed))
    return out._replace(owners_left=left)
