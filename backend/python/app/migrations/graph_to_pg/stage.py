"""The steps of a copy: fill-source, preflight, bulk, verify, status, reset. Each returns an exit code and a JSON report.

The copy is of one install, so it holds one org: the org the install's identity holds, which must be the source's only organization of its
own, and the PostgreSQL graph must hold no other. A run stops (exit 3) on anything it cannot copy exactly: another org's rows, two source
rows that would become one, a row the PostgreSQL writer refuses, fields the source has not derived yet, a source that takes writes or
restarted during an offline copy. Differences named in an accept-list file, each with the digest it was reviewed at, are the one exception,
and the run records which list it used.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org, system
from app.migrations.code_path_scope_migration import fill_org
from app.migrations.graph_to_pg import oracle
from app.migrations.graph_to_pg.model import EDGE, NODE, Row, digest, entry
from app.migrations.graph_to_pg.pg import JOB, PgGraphReader, PgGraphWriter, refusal
from app.migrations.graph_to_pg.ports import Problem, UnknownShape
from harness_core.contracts.canonical_json import canonical_sha256

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import KernelDB
    from app.migrations.graph_to_pg.checkpoints import CheckpointStore
    from app.migrations.graph_to_pg.ports import SourceGraphReader, Stream
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

OK, ERROR, USAGE, RED = 0, 1, 2, 3
PAGE = {NODE: 1000, EDGE: 5000}
REFUSED_KEPT = 50          # refused rows kept in the job state, with their digests and reasons; the count is exact
REASON_KEPT = 300          # characters of a reason, as JSON escapes them in the job state, which has a size limit
KEYS_SHOWN = 20            # rows a preflight problem names
REASONS_SHOWN = 100        # different reasons preflight counts apart
ACCESS_NODES = 250         # per sampled user: as many records it can open on the source, and as many drawn at random
RESTART_SLACK = 5.0        # seconds: clocks read a moment apart
WIPE_PAGE = 5000
# The type of a custom source's app document. Its rows are not graph data, so a copy would leave them behind.
_CUSTOM_SOURCE_TYPE = "Custom Source"
_LIVE_ORGS = "/* pipeshub:graph_to_pg.live_orgs */ SELECT o.org_id AS live FROM identity.gauge_live_orgs() o"

Accept = frozenset[tuple[str, str, str]]


class StoppedForTest(Exception):
    """``--stop-after-batches``: the run ends as a kill would, after that many pages of rows were written and saved."""


@dataclass
class Stores:
    reader: SourceGraphReader
    source: IGraphDBProvider               # the source's provider: its derived-field check and fill, and the access sample
    target: PostgresGraphProvider
    db: KernelDB                           # with the jobs login (PG_JOBS_URL), which reads the install's live org
    jobs: CheckpointStore
    close: Callable[[], Awaitable[None]] | None = None      # the source's connection


def accept_digest(accept: Accept) -> str:
    return canonical_sha256([list(row) for row in sorted(accept)])


def _short(why: str) -> str:
    # A field's name can be in it: the job state is jsonb, which takes neither U+0000 nor an unpaired surrogate.
    why = why[:REASON_KEPT].replace("\0", "\\0").encode("utf-8", "backslashreplace").decode()
    while len(json.dumps(why)) - 2 > REASON_KEPT:
        why = why[:-1]
    return why


def _as_entries(entries: list[tuple[str, str, str]]) -> list[dict[str, str]]:
    return [dict(zip(("row", "diff", "digest"), e, strict=True)) for e in entries]


class GraphStage:
    def __init__(self, stores: Stores, emit: Callable[[dict[str, Any]], None] = lambda _e: None) -> None:
        self.s, self.emit = stores, emit

    async def install_org(self) -> tuple[str | None, list[Problem]]:
        orgs = await self.s.reader.organizations()
        problems = [] if len(orgs) == 1 else [Problem("install_org", f"the source holds {len(orgs)} organizations of its own; an install holds one")]
        org = orgs[0] if len(orgs) == 1 else None
        with system("graph-to-pg: the install's org"):
            live = [r["live"] for r in await self.s.db.run(lambda tx: tx.fetch(_LIVE_ORGS), jobs=True)]
            held = {o["_key"] for o in await self.s.target.get_all_orgs(active=False, is_external=False, raise_on_error=True)}
        if org is not None and live != [org]:
            problems.append(Problem("identity_org", f"the install's identity holds {len(live)} live org(s)"
                                    f"{'' if org in live else ', none of them the source organization'}; the graph is copied into that org only"))
        if org is not None and held - {org}:
            problems.append(Problem("target_org", f"the PostgreSQL graph holds {len(held - {org})} other org(s)"))
        return org, problems

    async def _refused_nodes(self) -> list[Problem]:
        """The nodes PostgreSQL would refuse, by collection and reason. Reads every node once, a page at a time, and holds counts."""
        found: dict[str, list[Any]] = {}
        unknown: list[Problem] = []
        for stream in await self.s.reader.streams():
            after, more = None, stream.kind == NODE
            while more:
                try:
                    page = await self.s.reader.page(stream, after, PAGE[NODE])
                except UnknownShape as e:      # the rest of this collection was not checked
                    unknown.append(Problem("unknown_shape", f"{stream.coll}: {e}"))
                    break
                for row in page.rows:
                    if reason := refusal(row):      # it names the collection too
                        held = found.setdefault(reason if reason in found or len(found) < REASONS_SHOWN else "other reasons", [0, []])
                        held[0] += 1
                        if len(held[1]) < KEYS_SHOWN:
                            held[1].append(entry(row.ident, "missing", digest(row)))
                after, more = page.after, page.after is not None
        return unknown + [Problem("refused_node", f"{n} nodes: {reason[:REASON_KEPT]}", tuple(keys), more=n > len(keys))
                          for reason, (n, keys) in found.items()]

    async def preflight(self, accept: Accept = frozenset(), *, nodes: bool = False) -> tuple[int, dict[str, Any], str | None]:
        """``nodes`` also checks that PostgreSQL would take every node, which reads them all; ``bulk`` does without, as its writes check them."""
        org, problems = await self.install_org()
        if org is not None:
            with for_org(org, job=JOB):
                sources = await self.s.source.get_nodes_by_filters(
                    CollectionNames.APPS.value, {"type": _CUSTOM_SOURCE_TYPE}, raise_on_error=True)
            if sources:
                problems.append(Problem("custom_source", f"the source holds {len(sources)} custom source(s), whose rows this copy "
                                        "does not carry; delete them, then copy"))
            problems += await self.s.reader.preflight(org)
            with for_org(org, job=JOB):
                if await self.s.source.code_path_scope_pending(org_id=org):
                    problems.append(Problem("derived_fields_pending", "the source holds code files or record groups its scope backfill has not filled; "
                                            "run fill-source while the source still takes writes, then copy"))
            if nodes:
                problems += await self._refused_nodes()
        red = [p for p in problems if not p.keys or p.more or not all(oracle.covered(k, accept) for k in p.keys)]
        report = {"ok": not red, "org": org,
                  "problems": [{"code": p.code, "detail": p.detail if all(map(oracle.acceptable, p.keys)) else f"{p.detail}; {oracle.INSTEAD}",
                                "keys": _as_entries(list(p.keys[:KEYS_SHOWN])), "accepted": p not in red} for p in problems]}
        return (OK if not red else RED), report, org

    async def fill_source(self) -> tuple[int, dict[str, Any]]:
        """Before the copy, while the source still takes writes: the source's own backfill of the fields one collection keeps in step with
        another (the code files' scope, the groups' repoKey), so the copy carries them and derives nothing."""
        await self.s.jobs.lock()
        org, _ = await self.install_org()
        if org is None:
            return RED, {"ok": False, "error": "install_org"}
        with for_org(org, job=JOB):
            done, updated = await fill_org(self.s.source, org)
        self.emit({"event": "graph_to_pg.fill_source", "updated": updated, "done": done})
        return (OK if done else RED), {"ok": done, "org": org, "updated": updated,
                                       **({} if done else {"detail": "rows remain that the backfill cannot fill"})}

    def _restarted(self, progress: dict[str, Any], uptime: float) -> bool:
        clock = progress.get("source_clock")
        return bool(clock) and uptime + RESTART_SLACK < clock["uptime"] + (time.time() - clock["at"])

    @staticmethod
    def _unaccepted(progress: dict[str, Any], accept: Accept) -> int:
        """Refused rows not covered by ``accept``, re-judged on every run: those past the kept ones count as not covered."""
        kept = progress["refused"]
        return progress["refused_count"] - len(kept) + sum(1 for i, d, *_ in kept if not oracle.covered((i, "missing", d), accept))

    async def bulk(self, *, workers: int = 4, stop_after: int | None = None, accept: Accept = frozenset()) -> tuple[int, dict[str, Any]]:
        jobs = self.s.jobs
        await jobs.lock()
        # First, so preflight judges the source as it will be copied; the clock with it, so a restart during preflight is seen.
        if not await self.s.reader.read_only():
            return RED, {"ok": False, "error": "source_writable", "detail": "an offline copy needs the source in read-only mode first"}
        uptime = await self.s.reader.uptime()
        code, pre, org = await self.preflight(accept)
        if code != OK or org is None:
            return RED, {"ok": False, "preflight": pre}
        progress = await jobs.running()
        if progress is None:
            if census := await PgGraphReader(self.s.db, org).census():
                return RED, {"ok": False, "error": "target_not_empty", "rows": sum(census.values())}
            progress = {"version": 1, "org": org, "mode": "offline", "phase": "bulk", "streams": {}, "refused": [], "refused_count": 0,
                        "target_empty_at_start": True, "source_clock": {"uptime": uptime, "at": time.time()}}
            await jobs.start(progress)
        elif progress.get("org") != org:
            return RED, {"ok": False, "error": "job_org", "detail": "the running copy is of another org; reset it first"}
        elif self._restarted(progress, uptime):
            return RED, {"ok": False, "error": "source_restarted", "detail": "the source restarted during the copy; read-only mode may have lapsed"}
        progress["accept"] = {"rows": len(accept), "sha256": accept_digest(accept)}
        writer, lock, gate, pages = PgGraphWriter(self.s.target, org), asyncio.Lock(), asyncio.Semaphore(workers), [0]

        async def run(stream: Stream) -> None:
            async with gate:
                st = progress["streams"].setdefault(stream.name, {"after": None, "rows": 0, "done": False})
                while not st["done"]:
                    page = await self.s.reader.page(stream, st["after"], PAGE[stream.kind])
                    refused = await writer.write(page.rows)
                    # Grants of one pair share an ident, so a refusal may keep the other grant's digest: it then matches no accept
                    # entry and stays red (fails closed).
                    by_ident: dict[str, Row] = {r.ident: r for r in page.rows}
                    async with lock:      # the one writer of the job's progress, after the page committed
                        st["after"], st["done"], st["rows"] = page.after, page.after is None, st["rows"] + len(page.rows)
                        progress["refused_count"] += len(refused)
                        progress["refused"] = (progress["refused"] + [[i, f"{digest(by_ident[i]):064x}", _short(why)]
                                                                    for i, why in refused if i in by_ident])[:REFUSED_KEPT]
                        await jobs.save(progress)
                        pages[0] += bool(page.rows)
                        self.emit({"event": "graph_to_pg.page", "stream": stream.name, "rows": len(page.rows), "refused": len(refused)})
                        if stop_after is not None and pages[0] >= stop_after:
                            raise StoppedForTest

        try:
            streams = await self.s.reader.streams()
            for kind in (NODE, EDGE):      # nodes first: the provider refuses a link to a taxonomy node that is not there yet
                async with asyncio.TaskGroup() as tg:      # one stream's failure cancels the others; a cancelled page is rolled back and read again
                    for s in streams:
                        if s.kind == kind:
                            tg.create_task(run(s))
        except ExceptionGroup as eg:
            stopped, other = eg.split(StoppedForTest)
            if stopped is None or other is not None:
                raise
            return ERROR, {"ok": False, "stopped_after": pages[0]}
        await jobs.analyze()
        progress["phase"] = "copied"
        progress["unaccepted"] = unaccepted = self._unaccepted(progress, accept)
        await jobs.save(progress)
        return (OK if not unaccepted else RED), {
            "ok": not unaccepted, "org": org, "rows": sum(s["rows"] for s in progress["streams"].values()), "refused": progress["refused_count"],
            "unaccepted": unaccepted, "refused_rows": [
                {"row": i, "diff": "missing", "digest": d, "refused_because": why[0] if why else None,
                 **({} if oracle.acceptable((i, "missing", d)) else {"instead": oracle.INSTEAD})} for i, d, *why in progress["refused"]]}

    async def _reservoir(self, pg: PgGraphReader, coll: str, k: int, rng: random.Random) -> list[Row]:
        """``k`` rows of a collection drawn uniformly at random (one pass, ``k`` rows held)."""
        out: list[Row] = []
        seen, after = 0, None
        while True:
            rows, after = await pg.page(NODE, coll, after, oracle.PAGE)
            for r in rows:
                seen += 1
                if len(out) < k:
                    out.append(r)
                elif (j := rng.randrange(seen)) < k:
                    out[j] = r
            if after is None:
                return out

    async def _sample(self, pg: PgGraphReader, org: str, users: int, seed: int) -> dict[str, list[str]]:
        """Users drawn at random, each with records the source lets it open and as many drawn at random from the whole collection."""
        rng = random.Random(seed)
        records = [r.key[0] for r in await self._reservoir(pg, "records", ACCESS_NODES, rng)]
        sample: dict[str, list[str]] = {}
        for u in sorted(await self._reservoir(pg, "users", users, rng), key=lambda r: r.key):
            granted: list[str] = []
            if user_id := u.doc.get("userId"):
                with for_org(org, job=JOB):
                    # shortcut: lists every record the user can open before sampling (about 1M ids for org-wide access in a 1M-record
                    # org); measure in the 1M run and, if heavy, sample the user's records on the source by key range.
                    copies = await self.s.source.get_accessible_virtual_record_copies(user_id, org)
                ids = sorted({i for t in copies.values() for i in t})
                granted = rng.sample(ids, min(len(ids), ACCESS_NODES))
            sample[u.key[0]] = sorted(set(granted) | set(records))
        return sample

    async def _source_changed(self, progress: dict[str, Any] | None) -> dict[str, Any] | None:
        if not await self.s.reader.read_only():
            return {"error": "source_writable", "source_writable": True, "detail": "the source takes writes: a compare proves nothing"}
        if progress is not None and self._restarted(progress, await self.s.reader.uptime()):
            return {"error": "source_restarted", "detail": "the source restarted during the copy; read-only mode may have lapsed"}
        return None

    async def verify(self, *, sample: int = 0, seed: int | None = None, accept: Accept = frozenset()) -> tuple[int, dict[str, Any]]:
        await self.s.jobs.lock()
        progress = await self.s.jobs.running()
        if changed := await self._source_changed(progress):      # before the compare, and again after it
            return RED, {"ok": False, **changed}
        org = progress.get("org") if progress else (await self.install_org())[0]
        if org is None:
            return RED, {"ok": False, "error": "install_org"}
        pg = PgGraphReader(self.s.db, org)
        report = await oracle.verify(self.s.reader, pg, accept=accept)
        if sample:
            seed = random.SystemRandom().randrange(1 << 32) if seed is None else seed
            access = await oracle.access_parity(self.s.source, self.s.target, org, await self._sample(pg, org, sample, seed))
            report["access"] = {**access, "seed": seed}
            # A sample the source admits nothing in checked two empty sets.
            report["ok"] = report["ok"] and access["over"] == 0 and access["under"] == 0 and (access["admitted"] > 0 or access["pairs"] == 0)
        if changed := await self._source_changed(progress):
            report = {**report, "ok": False, **changed}
        if progress is not None and (refused := self._unaccepted(progress, accept)):
            # The compare alone cannot tell: a grant refused beside a kept one of the same pair reads as collapsed.
            report = {**report, "ok": False, "refused_unaccepted": refused}
        report["accepted_rows"] = len(accept)
        if progress is not None:
            progress["verify"] = {"ok": report["ok"], "unexplained": report["unexplained"], "accept_sha256": accept_digest(accept)}
            await self.s.jobs.save(progress)
        return (OK if report["ok"] else RED), report

    async def status(self) -> tuple[int, dict[str, Any]]:
        progress = await self.s.jobs.running()
        return OK, {"running": progress is not None, "job": self.s.jobs.job, "progress": progress}

    async def reset(self, *, wipe_org: str | None = None) -> tuple[int, dict[str, Any]]:
        """End the running copy's job; with ``wipe_org`` (the copy's org, typed again) first delete every row of that org in the PostgreSQL
        graph: what the copy wrote, and anything the services wrote there since, so wipe before they run on PostgreSQL."""
        await self.s.jobs.lock()
        progress = await self.s.jobs.running()
        if progress is None:
            return (ERROR if wipe_org else OK), {"reset": False, "detail": "no copy is running"}
        report: dict[str, Any] = {"reset": True, "job": self.s.jobs.job}
        if wipe_org is not None:
            org = progress.get("org")
            if wipe_org != org:
                return USAGE, {"reset": False, "error": "confirm", "detail": "--confirm names another org than the copy's"}
            if not progress.get("target_empty_at_start"):
                return RED, {"reset": False, "error": "target_not_empty_at_start", "detail": "the copy did not start on an empty graph"}
            # The graph was empty when the copy started and nothing else writes it during an offline copy: all the org's rows are the copy's.
            census = await PgGraphReader(self.s.db, org).census()
            with for_org(org, job=JOB):
                while await self.s.target.delete_org_data_page(org, WIPE_PAGE):
                    pass
            report["wiped"] = {f"{k}:{c}": n for (k, c), n in sorted(census.items())}
            self.emit({"event": "graph_to_pg.wipe_target", "rows": sum(census.values()), "collections": len(census)})
        await self.s.jobs.finish("cancelled")
        return OK, report
