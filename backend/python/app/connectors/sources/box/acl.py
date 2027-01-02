"""Reading a Box item's collaborators into PipesHub grants.

A read either lists every collaboration created on the item (FULL), is Box's settled refusal to the identity that
asked (REFUSED: another identity, its owner first, may still read it), or stops part way (PARTIAL: a page failed).
Only a FULL read says who may read the item. A REFUSED or PARTIAL one says nothing, so the item's stored grants are
kept: it is never written as an empty list, which a full sync's first write would take as "nobody" and replace the
stored grants with.

A collaboration whose end date (``expires_at``) has passed grants nothing, whether or not Box has removed it yet; a FULL
read also says when the grants it gives end (``AclRead.expiring``), which the connector keeps (``expiry.py``).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from app.connectors.sources.box import expiry
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.box.box import BoxResponse

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.sources.external.box.box import BoxDataSource

# Box's settled answers to the identity that asked: it may not list these collaborators, or cannot see the item. Not one
# about the caller (``BoxResponse.about_caller``), which says nothing about the item.
REFUSED_STATUSES = (403, 404)


class AclStatus(enum.Enum):
    FULL = "full"
    REFUSED = "refused"
    PARTIAL = "partial"


@dataclass(frozen=True)
class AclRead:
    """What one identity's read of an item's collaborators said. ``permissions`` is meaningful only when ``complete``."""

    status: AclStatus
    permissions: tuple[Permission, ...] = ()
    # The failed response or exception, for the caller's read-complete bookkeeping (a 401 settles the account).
    failure: Optional[object] = field(default=None, compare=False)
    # No collaborator was read because there is no licence key: complete for the grants (the processor keeps the
    # stored ones), but it says nothing about who the item is shared with.
    gated: bool = False
    # When a FULL read's item must be read again for the end dates of its collaborations (``expiry.next_check``):
    # (epoch s, "USER" or "GROUP", Box id).
    expiring: tuple[expiry.Expiry, ...] = ()
    # The time (epoch s, rounded down) the read left out the shares that had ended by: not the later time it is kept at.
    read_s: Optional[int] = field(default=None, compare=False)
    # Shares Box still lists past their end date: they grant nothing (``expiry.passed``).
    past_end: int = field(default=0, compare=False)

    @property
    def complete(self) -> bool:
        return self.status is AclStatus.FULL

    @classmethod
    def none_listed(cls) -> "AclRead":
        """Box says the item has no collaboration (``has_collaborations`` false): a complete, empty list, read for free."""
        return cls(AclStatus.FULL)

    @classmethod
    def not_read_without_licence(cls) -> "AclRead":
        """No collaborator read, by the licence gate: complete and empty for the grants, unknown for ``shared_with``."""
        return cls(AclStatus.FULL, gated=True)


def has_no_collaborations(entry: Mapping[str, Any]) -> bool:
    """Only an explicit false skips the read: Box answers true for inherited collaborations too, and an entry that does
    not carry the field says nothing."""
    return entry.get("has_collaborations") is False


def _read_grants(
    collaborations: Sequence[Mapping[str, Any]], item_id: str, now_s: float,
) -> tuple[list[Permission], tuple[expiry.Expiry, ...], int]:
    """The grants, when the item must be read again for the end dates of the collaborations that give them, and how many
    more would grant had their end date not come."""
    permissions: list[Permission] = []
    checks: set[expiry.Expiry] = set()
    past_end = 0
    for collab in collaborations:
        status = collab.get("status")
        if status and status != "accepted":
            continue
        created_on = (collab.get("item") or {}).get("id")
        if created_on and str(created_on) != str(item_id):
            continue
        accessible_by = collab.get("accessible_by") or {}
        if not isinstance(accessible_by, dict) or not accessible_by.get("id"):
            continue
        role = str(collab.get("role") or "viewer").lower()
        # Box shows an uploader item names, but no preview or download.
        if role == "uploader":
            continue
        permission_type = PermissionType.READ
        # A viewer uploader may edit a file, though not rename or delete it (Box's collaborator roles table,
        # https://support.box.com/hc/en-us/articles/360044196413).
        if role in ("editor", "co-owner", "viewer uploader"):
            permission_type = PermissionType.WRITE
        elif role == "owner":
            permission_type = PermissionType.OWNER
        permission = Permission(
            external_id=accessible_by.get("id"),
            email=accessible_by.get("login"),
            type=permission_type,
            entity_type=EntityType.GROUP if accessible_by.get("type") == "group" else EntityType.USER,
        )
        if (due := expiry.next_check(collab, now_s)) is not None:
            checks.add((due, "GROUP" if permission.entity_type is EntityType.GROUP else "USER", str(permission.external_id)))
        if expiry.passed(collab, now_s):
            past_end += 1
        else:
            permissions.append(permission)
    return permissions, tuple(sorted(checks)), past_end


def collabs_to_permissions(
    collaborations: Sequence[Mapping[str, Any]], item_id: str, now_s: Optional[float] = None,
) -> list[Permission]:
    """The grants of the collaborations created on this item. Inherited ones (created on an ancestor, which Box lists
    with that ancestor's id) come through the parent instead. An access-only collaboration grants like any other: Box
    lets its grantee open the item and everything under it, and only keeps it out of their All Files. One whose end date
    has come by ``now_s`` (default: now) grants nothing (``expiry.passed``)."""
    now_s = expiry.utc_now().timestamp() if now_s is None else now_s
    return _read_grants(collaborations, item_id, now_s)[0]


def link_grants(entry: Mapping[str, Any], org_id: str) -> list[Permission]:
    """The grants an item's shared link gives: none. A ``company`` link lets a member of the company open the item
    only when they hold the link; Box does not list it in their files or search, so granting the organization would
    let every member find it here. A link share is never an organization grant (``docs/connectors/06-permissions.md``)."""
    return []


def _to_dict(obj: object) -> dict:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raw = getattr(obj, "response_object", None)
    return raw if isinstance(raw, dict) else {}


async def read_item_acl(view: "BoxDataSource", item_id: str, item_type: str) -> AclRead:
    """Every collaboration on ``item_id``, read as ``view``'s identity and paged by marker."""
    collaborations: list[Mapping[str, Any]] = []
    marker: Optional[str] = None
    seen_markers: set[str] = set()
    try:
        while True:
            if item_type == "file":
                response = await view.collaborations_get_file_collaborations(file_id=item_id, marker=marker)
            else:
                response = await view.collaborations_get_folder_collaborations(folder_id=item_id, marker=marker)
            if not response.success:
                refused = (not collaborations and isinstance(response, BoxResponse) and response.status in REFUSED_STATUSES
                           and not response.about_caller)
                return AclRead(AclStatus.REFUSED if refused else AclStatus.PARTIAL, failure=response)
            data = _to_dict(response.data)
            collaborations.extend(data.get("entries") or [])
            marker = data.get("next_marker") or None
            if marker is None:
                break
            if marker in seen_markers:
                # A list that never ends is not a list read to its end.
                return AclRead(AclStatus.PARTIAL, failure=RuntimeError("Box repeated a collaborations marker"))
            seen_markers.add(marker)
    except Exception as e:
        return AclRead(AclStatus.PARTIAL, failure=e)
    now_s = expiry.utc_now().timestamp()
    permissions, checks, past_end = _read_grants(collaborations, item_id, now_s)
    return AclRead(AclStatus.FULL, tuple(permissions), expiring=checks, read_s=int(now_s), past_end=past_end)
