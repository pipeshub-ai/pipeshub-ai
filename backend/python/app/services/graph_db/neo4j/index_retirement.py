"""Retiring Neo4j indexes without breaking the members of a rolling upgrade that still read them.

``ensure_schema`` runs at the start of every pod, while older pods keep serving. An index that the new code no longer needs may be the only
index of a statement an older pod still runs, and dropping it turns that statement into a label scan (and a downgrade rebuilds it, which takes
minutes on a large label). So a retirement is applied only when

* no release needs the index (``Retirement.any_fleet``), or the fleet verdict says every member runs a schema generation at or above the
  retirement's (``FleetVerdict``): an unknown verdict, a verdict that cannot be read and a member that is older all refuse, and
* the index that replaces it, if any, is ONLINE.

Nothing here supplies a verdict: a provider with no ``FleetVerdict`` set refuses every retirement that needs one, so a store keeps those
indexes until the fleet membership source (the one the upgrade gate reads) is wired in.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    import logging

#: The generation of the schema code that no longer reads the indexes of ``RETIRED_INDEXES``. A member reports the generation it runs.
SCHEMA_GENERATION = 1


class FleetVerdict(Protocol):
    """The fleet's schema generation, as the members of the services that run statements against the graph report it.

    The answer must be **monotone**: once a member of a lower generation has been up, the lowest generation stays that low until the source is
    told the records that member may have written are accounted for (``settle``, optional). A source that only reports who is up now cannot
    see a member that joined and left between two reads, and its records would be missed by the flag reads. The members counted are the
    indexing and connectors services; the query service runs read statements of the code-graph tools, none of which names a retired index
    today, so it is left out (a retirement whose index a query statement needs must add it)."""

    async def oldest_schema_generation(self) -> int | None:
        """The lowest schema generation among those members, or None when that is not known."""
        ...


class UnknownFleet:
    """The verdict of a provider nobody has told about its fleet: not known, so nothing is retired."""

    async def oldest_schema_generation(self) -> int | None:
        return None


@dataclass(frozen=True)
class Retirement:
    name: str
    replaced_by: str | None = None      # an index that must be ONLINE before this one goes
    generation: int = SCHEMA_GENERATION
    why: str = ""
    # No statement of any release that created this index needs it: none filters on its properties, or the ones that do are served by
    # ``replaced_by`` or an index that release has too. The fleet is then not asked, whoever is up. Say in ``why`` what serves them, and
    # leave it False where a member of another release would read or write something wrong, not only slower.
    any_fleet: bool = False


# One-way for a downgrade within the population time of the index: the older code's ``CREATE INDEX IF NOT EXISTS`` rebuilds it, and the
# statements that need it are scans meanwhile (a one-way door for a downgrade).
RETIRED_INDEXES: tuple[Retirement, ...] = (
    Retirement("block_org_record_qualified_name", replaced_by="block_record_id", any_fleet=True,
               why="the symbol lookup of a file reads the file's blocks by recordId"),
    Retirement("block_org_qualified_name", any_fleet=True, why="no statement filters Block on qualifiedName alone"),
    Retirement("block_org_group_name", any_fleet=True, why="no statement filters Block on recordGroupId and name"),
    Retirement("block_org_connector_name_folded", replaced_by="block_connector_name_folded", any_fleet=True,
               why="swapped for the index without the orgId prefix, which serves the same statements"),
    Retirement("record_duplicate_reconcile_pending", replaced_by="record_duplicate_reconcile_flag", any_fleet=True,
               why="the sweep counts a missing due time as due, which an index on both properties cannot answer, so it was never used"),
    Retirement("record_parked_while_off", replaced_by="record_parked_flag", why="re-keyed on the parkedWhileOff flag"),
)
RETIRED_NAMES = frozenset(r.name for r in RETIRED_INDEXES)

_CREATE_NAME = re.compile(r"CREATE\s+INDEX\s+(\w+)")


def statement_names(statements: list[str]) -> list[str | None]:
    return [m.group(1) if (m := _CREATE_NAME.search(s)) else None for s in statements]


async def verdict_allows(verdict: FleetVerdict, retirement: Retirement, logger: logging.Logger) -> bool:
    if retirement.any_fleet:
        return True
    try:
        oldest = await verdict.oldest_schema_generation()
    except Exception as exc:
        logger.warning("Not retiring index %s: the fleet verdict could not be read (%s)", retirement.name, type(exc).__name__)
        return False
    if oldest is None:
        logger.info("Not retiring index %s: the fleet verdict is not known", retirement.name)
        return False
    if oldest < retirement.generation:
        logger.info("Not retiring index %s: a member runs schema generation %s, below %s", retirement.name, oldest, retirement.generation)
        return False
    return True


async def allowed_by_fleet(verdict: FleetVerdict, logger: logging.Logger) -> list[Retirement]:
    """The retirements the fleet allows. Asked before the indexes are created, so that a retired index is not created again by the same start."""
    return [r for r in RETIRED_INDEXES if await verdict_allows(verdict, r, logger)]


def without_retired(statements: list[str], allowed: list[Retirement]) -> list[str]:
    """``statements`` minus the creation of every index in ``allowed``."""
    names = {r.name for r in allowed}
    return [s for s, name in zip(statements, statement_names(statements), strict=True) if name not in names]


async def still_there(client: Any, allowed: list[Retirement], logger: logging.Logger) -> list[Retirement]:  # noqa: ANN401
    """The ``allowed`` retirements whose index the store still has. What no release needs is allowed at every start, long after it is gone:
    only an index that is there is worth waiting for its replacement. A read that fails counts them all, so the drop is still tried."""
    if not allowed:
        return []
    try:
        rows = await client.execute_query("SHOW INDEXES YIELD name WHERE name IN $names RETURN name", parameters={"names": [r.name for r in allowed]})
    except Exception as exc:
        logger.warning("Could not read which retired indexes are left (%s)", type(exc).__name__)
        return list(allowed)
    left = {row.get("name") for row in rows or []}
    return [r for r in allowed if r.name in left]


async def drop_retired(
    client: Any, allowed: list[Retirement], logger: logging.Logger, verdict: FleetVerdict | None = None,  # noqa: ANN401
) -> list[str]:
    """Drop each allowed index whose replacement is ONLINE (or that has none); the others wait for the next start.

    ``verdict`` is read again here, after the indexes were created and awaited: if the fleet is no longer clean for every retirement that was
    allowed, nothing is retired in this pass (a pass never retires some and keeps others because a member joined meanwhile). It is read again
    before each DROP too, and the pass stops at the first refusal. A DROP that fails is logged and the next one still runs."""
    if verdict is not None and {r.name for r in await allowed_by_fleet(verdict, logger)} != {r.name for r in allowed}:
        logger.info("Not retiring any index in this pass: the fleet verdict changed during the start")
        return []
    dropped: list[str] = []
    for retirement in allowed:
        if verdict is not None and not await verdict_allows(verdict, retirement, logger):
            break
        try:
            if retirement.replaced_by is not None:
                rows = await client.execute_query(
                    "SHOW INDEXES YIELD name, state WHERE name = $name RETURN state", parameters={"name": retirement.replaced_by})
                if not any(row.get("state") == "ONLINE" for row in rows or []):
                    logger.info("Not retiring index %s yet: %s is not online", retirement.name, retirement.replaced_by)
                    continue
            await client.execute_query(f"DROP INDEX {retirement.name} IF EXISTS")
        except Exception as exc:
            logger.warning("Could not retire index %s (%s); the next start tries again", retirement.name, type(exc).__name__)
            continue
        dropped.append(retirement.name)
        logger.info("Retired index %s (%s)", retirement.name, retirement.why)
    return dropped
