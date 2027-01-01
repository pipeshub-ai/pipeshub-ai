"""Operator command: how fast an organization's records are deleted, and how many reports that would take the content of.

A report of a dashboard loses its content once any record in it is deleted. This says how often that would happen here,
before anybody relies on reports. It changes nothing in the store:

    python -m app.scripts.deleted_records_report --org-id ORG --save FILE       # today
    python -m app.scripts.deleted_records_report --org-id ORG --compare FILE    # some days later, seven or more

A deleted record leaves no trace where the trash is off, so it takes two readings. ``--save`` writes the ids, apps and
containers of the records there are to FILE, a new one (no title or other text; delete it afterwards). ``--compare``
counts the ones that are gone or in the trash since, and scales that to 30 days.

The reports it imagines are made of records of one app: ``ofOneContainer`` is one for each container, of all of its tickets,
deals and tasks (at most 2,000, the most a report may have to be shared), ``bySize`` many of so many records drawn by chance.
Real deletions come in groups, so the first is the better guide. Stdout is one JSON object of counts; the log goes to
stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from dotenv import load_dotenv

from app.config.constants.arangodb import CollectionNames, OriginTypes, RecordTypes
from app.core.org_context import org_of
from harness_core.artifacts.types import MAX_PROVENANCE_SOURCES

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DAY_MS: Final = 86_400_000
MONTH_DAYS: Final = 30
_PAGE: Final = 1000
_SIZES: Final = (25, 200, 2000)
_DRAWS: Final = 1000
_FIELDS: Final = ["_key", "orgId", "recordType", "origin", "connectorName", "recordGroupId", "isDeleted"]
# What a dashboard mostly counts.
_WORK: Final = frozenset(t.value for t in (RecordTypes.TICKET, RecordTypes.DEAL, RecordTypes.TASK))


class Held(NamedTuple):
    app: str
    kind: str
    container: str


async def read(graph: Any, org_id: str) -> dict[str, Held]:  # noqa: ANN401 - IGraphDBProvider
    """The records of the organization that came from a source and are not in the trash, by id."""
    out: dict[str, Held] = {}
    after: str | None = None
    while True:
        page = await graph.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=_PAGE, filters={"orgId": org_id}, sort_field="_key", after_key=after,
            return_fields=_FIELDS, raise_on_error=True,
        )
        for r in page:
            if org_of(r) == org_id and r.get("origin") == OriginTypes.CONNECTOR.value and r.get("isDeleted") is not True:
                out[str(r["_key"])] = Held(
                    str(r.get("connectorName") or ""), str(r.get("recordType") or ""), str(r.get("recordGroupId") or ""))
        if len(page) < _PAGE:
            return out
        after = str(page[-1]["_key"])


def compare(then: Mapping[str, Held], now: Mapping[str, Held], days: float, *, seed: int = 0) -> dict[str, Any]:
    """What went between two readings ``days`` apart, and the reports of the first that would have lost their content."""
    gone = then.keys() - now.keys()
    by_app: dict[str, Counter[str]] = defaultdict(Counter)
    containers: dict[tuple[str, str], list[str]] = defaultdict(list)
    work: dict[str, list[str]] = defaultdict(list)
    for record_id, held in then.items():
        by_app[held.app].update(records=1, deleted=record_id in gone)
        if held.kind in _WORK:
            work[held.app].append(record_id)
            if held.container:
                containers[held.app, held.container].append(record_id)
    rng = random.Random(seed)
    drawn = {size: _drawn(work, size, rng) for size in _SIZES}
    return {
        "days": round(days, 2),
        "records": len(then),
        "deleted": len(gone),
        "apps": {app: {"records": n["records"], "deleted": n["deleted"]} for app, n in sorted(by_app.items())},
        "reports": {
            "ofOneContainer": _lost([ids[:MAX_PROVENANCE_SOURCES] for ids in containers.values()], gone, days),
            "bySize": {str(size): _lost(reports, gone, days) for size, reports in drawn.items()},
        },
    }


def _drawn(work: Mapping[str, Sequence[str]], size: int, rng: random.Random) -> list[list[str]]:
    apps = [ids for ids in work.values() if len(ids) >= size]
    return [rng.sample(rng.choice(apps), size) for _ in range(_DRAWS)] if apps else []


def _lost(reports: Sequence[Sequence[str]], gone: set[str], days: float) -> dict[str, Any]:
    """Of ``reports`` those that hold a record that is gone, and which share of them a month would take, if each day takes
    the same share of those that are left."""
    lost = sum(not gone.isdisjoint(ids) for ids in reports)
    share = lost / len(reports) if reports else None
    month = None if share is None else round(1 - (1 - share) ** (MONTH_DAYS / days), 4)
    return {"reports": len(reports), "lost": lost, "shareIn30Days": month}


def save(path: Path, org_id: str, at_ms: int, held: Mapping[str, Held]) -> None:
    """To a new file: one that is there keeps the mode it has, which others may read, and may be the earlier reading."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(json.dumps({"org": org_id, "atMs": at_ms, "records": held}))


def saved(path: Path, org_id: str) -> tuple[int, dict[str, Held]]:
    kept = json.loads(path.read_text(encoding="utf-8"))
    if kept["org"] != org_id:
        raise ValueError("this file is of another organization")
    return int(kept["atMs"]), {record_id: Held(*held) for record_id, held in kept["records"].items()}


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.scripts.deleted_records_report", description="Reads the store only.")
    parser.add_argument("--org-id", required=True)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--save", type=Path, metavar="FILE")
    which.add_argument("--compare", type=Path, metavar="FILE")
    args = parser.parse_args(argv)
    if args.save and args.save.exists():
        parser.error(f"{args.save} is there already")
    then_ms, then = saved(args.compare, args.org_id) if args.compare else (0, {})

    load_dotenv()
    from app.config.configuration_service import ConfigurationService
    from app.config.providers.encrypted_store import EncryptedKeyValueStore
    from app.core.org_context import for_org
    from app.scripts.record_diagnostics_contract import logs_to_stderr
    from app.services.graph_db.graph_db_provider_factory import GraphDBProviderFactory
    from app.utils.logger import create_logger

    logs_to_stderr()
    logger = create_logger("deleted_records_report")
    graph = await GraphDBProviderFactory.create_provider(logger, ConfigurationService(logger, EncryptedKeyValueStore(logger)))
    try:
        with for_org(args.org_id, job="deleted_records_report"):
            now_ms, now = int(time.time() * 1000), await read(graph, args.org_id)
    finally:
        await graph.disconnect()
    if args.save:
        save(args.save, args.org_id, now_ms, now)
        out: dict[str, Any] = {"saved": len(now)}
    else:
        out = compare(then, now, max((now_ms - then_ms) / DAY_MS, 1 / 24))
    sys.stdout.write(json.dumps(out, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
