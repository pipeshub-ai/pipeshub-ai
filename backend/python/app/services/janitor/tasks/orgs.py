"""Walking every org, one keyset page of one collection at a time, with a cursor the runner saves between batches."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


async def org_ids(graph: IGraphDBProvider) -> list[str]:
    """Every org, inactive ones included, in a stable order. A failed read raises: an empty answer would walk nothing
    and still look finished. External orgs are accounts a connector synced (one per Salesforce account); they own no
    agents, chats or files, and walking them would multiply every pass."""
    orgs = await graph.get_all_orgs(active=False, raise_on_error=True)
    return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})


def position(cursor: dict[str, Any], orgs: list[str], phases: tuple[str, ...]) -> tuple[str, str, str | None] | None:
    """Where the walk resumes: (org, phase, after key); None once every org is done. A cursor naming an org that is
    gone moves on to the next one in order."""
    if not orgs:
        return None
    org = cursor.get("org")
    phase = cursor.get("phase") if cursor.get("phase") in phases else phases[0]
    after = cursor.get("after") if isinstance(cursor.get("after"), str) else None
    if not isinstance(org, str):
        return orgs[0], phases[0], None
    if org in orgs:
        return org, phase, after
    later = [o for o in orgs if o > org]
    return (later[0], phases[0], None) if later else None


def advance(
    orgs: list[str], phases: tuple[str, ...], org: str, phase: str, last_key: str | None, *, page_full: bool,
) -> dict[str, Any] | None:
    """The cursor after one page; None when the walk is over."""
    if page_full and last_key:
        return {"org": org, "phase": phase, "after": last_key}
    index = phases.index(phase)
    if index + 1 < len(phases):
        return {"org": org, "phase": phases[index + 1], "after": None}
    later = [o for o in orgs if o > org]
    return {"org": later[0], "phase": phases[0], "after": None} if later else None


__all__ = ["advance", "org_ids", "position"]
