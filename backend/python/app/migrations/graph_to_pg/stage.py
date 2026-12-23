"""The steps of a copy: preflight, bulk, verify, status, reset. Each returns an exit code and a JSON report.

The copy is of one install, so it holds one org: the source's only organization, which the PostgreSQL graph must not hold any other org
beside. A run stops (exit 3) on anything it cannot copy exactly: another org's rows, two source rows that would become one, a row the
PostgreSQL writer refuses, a source that accepts writes during an offline copy. Rows named in an accept-list file are the one exception,
and the run records how many it accepted.
"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from app.core.org_context import for_org, system
from app.migrations.graph_to_pg import oracle
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.pg import JOB, PgGraphReader, PgGraphWriter
from app.migrations.graph_to_pg.ports import Problem

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import KernelDB
    from app.migrations.graph_to_pg.checkpoints import CheckpointStore
    from app.migrations.graph_to_pg.ports import SourceGraphReader, Stream
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

OK, ERROR, USAGE, RED = 0, 1, 2, 3
PAGE = {NODE: 1000, EDGE: 5000}
REFUSED_KEPT = 50          # refused rows named in the job state; the count is exact
ACCESS_NODES = 500         # records per user in the access sample
BACKFILL = 5000            # rows per pass of the derived-field backfill


class StoppedForTest(Exception):
    """``--stop-after-batches``: the run ends as a kill would, after that many pages of rows were written and saved."""


@dataclass
class Stores:
    reader: SourceGraphReader
    source: IGraphDBProvider | None        # the source's provider, for the access sample
    target: PostgresGraphProvider
    db: KernelDB
    jobs: CheckpointStore
    close: Callable[[], Awaitable[None]] | None = None      # the source's connection


def accept_digest(accept: frozenset[str]) -> str:
    return hashlib.sha256("\n".join(sorted(accept)).encode()).hexdigest()


class GraphStage:
    def __init__(self, stores: Stores, emit: Callable[[dict[str, Any]], None] = lambda _e: None) -> None:
        self.s, self.emit = stores, emit

    async def install_org(self) -> tuple[str | None, list[Problem]]:
        orgs = await self.s.reader.organizations()
        problems = [] if len(orgs) == 1 else [Problem("install_org", f"the source holds {len(orgs)} organizations; an install holds one")]
        org = orgs[0] if len(orgs) == 1 else None
        with system("graph-to-pg: the orgs the target holds"):
            held = {o["_key"] for ext in (False, True) for o in await self.s.target.get_all_orgs(active=False, is_external=ext, raise_on_error=True)}
        if org is not None and held - {org}:
            problems.append(Problem("target_org", f"the PostgreSQL graph holds {len(held - {org})} other org(s)"))
        return org, problems

    async def preflight(self, accept: frozenset[str] = frozenset()) -> tuple[int, dict[str, Any], str | None]:
        org, problems = await self.install_org()
        if org is not None:
            problems += await self.s.reader.preflight(org)
        red = [p for p in problems if not p.keys or not set(p.keys) <= accept]
        report = {"ok": not red, "org": org, "problems": [{**asdict(p), "keys": list(p.keys[:20]), "accepted": p not in red} for p in problems]}
        return (OK if not red else RED), report, org

    async def bulk(self, *, workers: int = 4, stop_after: int | None = None, accept: frozenset[str] = frozenset()) -> tuple[int, dict[str, Any]]:
        code, pre, org = await self.preflight(accept)
        if code != OK or org is None:
            return RED, {"ok": False, "preflight": pre}
        if not await self.s.reader.read_only():
            return RED, {"ok": False, "error": "source_writable", "detail": "an offline copy needs the source in read-only mode first"}
        jobs = self.s.jobs
        progress = await jobs.running()
        if progress is None:
            if census := await PgGraphReader(self.s.db, org).census():
                return RED, {"ok": False, "error": "target_not_empty", "rows": sum(census.values())}
            progress = {"version": 1, "org": org, "mode": "offline", "phase": "bulk", "streams": {}, "refused": [], "refused_count": 0, "unaccepted": 0}
            await jobs.start(progress)
        elif progress.get("org") != org:
            return RED, {"ok": False, "error": "job_org", "detail": "the running copy is of another org; reset it first"}
        progress["accept"] = {"rows": len(accept), "sha256": accept_digest(accept)}
        writer, lock, gate, pages = PgGraphWriter(self.s.target, org), asyncio.Lock(), asyncio.Semaphore(workers), [0]

        async def run(stream: Stream) -> None:
            async with gate:
                st = progress["streams"].setdefault(stream.name, {"after": None, "rows": 0, "done": False})
                while not st["done"]:
                    page = await self.s.reader.page(stream, st["after"], PAGE[stream.kind])
                    refused = await writer.write(page.rows)
                    async with lock:      # the one writer of the job's progress, after the page committed
                        st["after"], st["done"], st["rows"] = page.after, page.after is None, st["rows"] + len(page.rows)
                        progress["refused_count"] += len(refused)
                        progress["unaccepted"] += sum(1 for i, _ in refused if i not in accept)
                        progress["refused"] = (progress["refused"] + [i for i, _ in refused])[:REFUSED_KEPT]
                        await jobs.save(progress)
                        pages[0] += bool(page.rows)
                        self.emit({"event": "graph_to_pg.page", "stream": stream.name, "rows": len(page.rows), "refused": len(refused)})
                        if stop_after is not None and pages[0] >= stop_after:
                            raise StoppedForTest

        try:
            async with asyncio.TaskGroup() as tg:      # one stream's failure cancels the others; a cancelled page is rolled back and read again
                for s in await self.s.reader.streams():
                    tg.create_task(run(s))
        except ExceptionGroup as eg:
            stopped, other = eg.split(StoppedForTest)
            if stopped is None or other is not None:
                raise
            return ERROR, {"ok": False, "stopped_after": pages[0]}
        # Streams land in any order, so a field one collection keeps in step with another (the code files' scope, the groups' repoKey)
        # is filled here, after all of them, where the source lacks it; the copy itself derives nothing.
        with for_org(org, job=JOB):
            while await self.s.target.backfill_code_path_scope(BACKFILL, org_id=org):
                pass
        await jobs.analyze()
        progress["phase"] = "copied"
        await jobs.save(progress)
        ok = progress["unaccepted"] == 0
        return (OK if ok else RED), {"ok": ok, "org": org, "rows": sum(s["rows"] for s in progress["streams"].values()),
                                     "refused": progress["refused_count"], "unaccepted": progress["unaccepted"], "refused_rows": progress["refused"]}

    async def verify(self, *, sample: int = 0, accept: frozenset[str] = frozenset()) -> tuple[int, dict[str, Any]]:
        progress = await self.s.jobs.running()
        org = progress.get("org") if progress else (await self.install_org())[0]
        if org is None:
            return RED, {"ok": False, "error": "install_org"}
        pg = PgGraphReader(self.s.db, org)
        report = await oracle.verify(self.s.reader, pg, accept=accept)
        report["refused"] = (progress or {}).get("refused_count", 0)      # a refused row is missing on PostgreSQL: the diff names it unless accepted
        if (progress or {}).get("mode") == "offline" and not await self.s.reader.read_only():
            report["ok"], report["source_writable"] = False, True       # the source may have changed after the copy: the copy proves nothing
        if sample and self.s.source is not None:
            users = [r.key[0] for r in (await pg.page(NODE, "users", None, sample))[0]]
            nodes = [r.key[0] for r in (await pg.page(NODE, "records", None, ACCESS_NODES))[0]]
            report["access"] = await oracle.access_parity(self.s.source, self.s.target, org, users, nodes)
            report["ok"] = report["ok"] and report["access"]["over"] == 0 and report["access"]["under"] == 0
        report["accepted_rows"] = len(accept)
        if progress is not None:
            progress["verify"] = {"ok": report["ok"], "unexplained": report["unexplained"], "accept_sha256": accept_digest(accept)}
            await self.s.jobs.save(progress)
        return (OK if report["ok"] else RED), report

    async def status(self) -> tuple[int, dict[str, Any]]:
        progress = await self.s.jobs.running()
        return OK, {"running": progress is not None, "job": self.s.jobs.job, "progress": progress}

    async def reset(self) -> tuple[int, dict[str, Any]]:
        if await self.s.jobs.running() is None:
            return OK, {"reset": False, "detail": "no copy is running"}
        await self.s.jobs.finish("cancelled")
        return OK, {"reset": True, "job": self.s.jobs.job}
