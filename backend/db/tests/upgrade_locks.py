"""Lock time of the upgrade from the previous release: how long `db.migrate` holds each table that existed before it in a mode
that blocks writers (SHARE and above), and how long application sessions wait meanwhile.

    cd backend && python -m db.tests.upgrade_locks --pg 127.0.0.1:5432 [--from v1.3.0] [--runs 10] [--online] [--json out.jsonl] [--report out.md]

Point it at a throwaway server (superuser ``postgres``, trust authentication): it creates the ``pipeshub_*`` roles and the
databases ``lock_base_<shape>`` and ``lock_run``. The previous release (default: the ``release`` of db/released_heads.json) is built
with its own code from ``git archive <tag>``, once per shape:

- ``realistic``: as that release's own code builds it, with its own month leaves;
- ``leaves64``: plus month leaves on ``platform.notifications`` and ``platform.mail_log``, 64 in all (an upper bound for now);
- ``rows1m``: plus 1,000,000 rows each in ``graph.nodes`` and ``kg.records``, upgraded with the app stopped only (it reports the
  wall time at volume).

One org is seeded. Each run copies a base and upgrades the copy with this checkout's ``db.migrate`` under one load:

- ``stopped``: no application session, as the installer's Compose stack and the native launcher run it (the app is stopped first);
- ``none``: the probes only;
- ``rowlock``: a session holds ``FOR UPDATE`` on the org's ``retrieval.org_spaces`` row for 3 s, again and again, 0.2 s apart;
- ``batch10k``: a session inserts and deletes 10,000 ``content.documents`` rows per transaction, in a loop.

The probes run in every run but ``stopped``: a graph.edges writer, point reads of graph.nodes, identity.users and kg.records, and one
transaction that updates identity.users and then identity.orgs. A sampler reads pg_locks every few ms for the upgrade's sessions.

The gate, per shape. Upgrade rules: the migrate exits 0 in 10 of 10 runs of every load; with the app stopped, the runner logs no
lock-timeout or deadlock retry and the migrate takes at most 60 s. Online readiness rules, for a path that would upgrade beside
serving processes: no retry beside application sessions (but the held row lock's, which the runner waits out by design), no probe op over 3 s, no application session error (a lost deadlock, 40P01,
included), and no table that existed before held in a writer-blocking mode for over 3 s without a break.
``realistic``'s upgrade rules and ``rows1m``'s exit rule block (exit 1 on a FAIL); the rest is reported. ``--online`` makes every rule
of ``realistic`` and ``leaves64`` block; the rest of ``rows1m`` is always reported only. ``--report-only`` makes every rule a report.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
MODES = ("Share", "ShareRowExclusive", "Exclusive", "AccessExclusive")        # the modes that block writers, weakest first
SHARE, AE = 1, 4                                                               # a sampled lock is oid * 10 + its 1-based index here
LIMIT_S = 3.0
WALL_LIMIT_S = 60.0                # a ceiling against an accidental table rewrite or lock-wait loop, not a downtime budget
REQUIRED_RUNS = 10
LOADS = ("stopped", "none", "rowlock", "batch10k")
SHAPES = ("realistic", "leaves64", "rows1m")
BLOCKING = frozenset({"realistic"})                     # shapes whose upgrade rules block
EXIT_BLOCKING = frozenset({"rows1m"})                   # shapes whose exit rule alone blocks: a failed app-stopped upgrade fails users
SHAPE_LOADS = {"rows1m": ("stopped",)}                  # the loads a shape runs, if not all
ONLINE_BLOCKING = frozenset({"realistic", "leaves64"})  # with --online, shapes whose every rule blocks
UPGRADE, ONLINE = "upgrade", "online readiness"
RETRY = re.compile(r"\b(lock timeout|deadlock), retrying \(")     # db.migrate's _until_deadline, one line per retried attempt
ORG, USER = "a" * 24, "b" * 24
RUN_DB = "lock_run"
LEAD_S = 0.5                       # probe ops started this long before the migrate count: they can be the first to queue


class Runs:
    """The longest continuous run of each key over samples fed in time order, with the label it had when that run began.
    Fed one sample at a time: thousands of locks every few ms would not fit in memory as a list."""

    def __init__(self) -> None:
        self.open: dict = {}
        self.best: dict = {}

    def add(self, t: float, keys: dict) -> None:
        for k in self.open.keys() - keys.keys():
            self._close(k)
        for k, label in keys.items():
            if k in self.open:
                self.open[k][1] = t
            else:
                self.open[k] = [t, t, label]

    def _close(self, k: object) -> None:
        start, last, label = self.open.pop(k)
        if last - start > self.best.get(k, (-1.0,))[0]:
            self.best[k] = (last - start, label)

    def done(self) -> dict:
        for k in list(self.open):
            self._close(k)
        return self.best


def lock_keys(held: dict) -> dict:
    return {(pid, code): stmt for pid, (stmt, codes) in held.items() for code in codes}


def session_keys(held: dict, min_ae: int = 0) -> dict:
    return {pid: stmt for pid, (stmt, codes) in held.items() if codes and sum(c % 10 == AE for c in codes) >= min_ae}


def table_holds(best: dict, tables: dict) -> list[dict]:
    """Per table (an index counts as its table) and mode, the longest hold; locks on relations made by the upgrade are left out."""
    out: dict = {}
    for (_pid, code), (dur, stmt) in best.items():
        table = tables.get(code // 10)
        if table is not None and dur > out.get((table, code % 10), (-1.0,))[0]:
            out[(table, code % 10)] = (dur, stmt)
    rows = [{"table": t, "mode": MODES[m - 1], "hold_s": round(d, 3), "stmt": s} for (t, m), (d, s) in out.items()]
    return sorted(rows, key=lambda h: (-h["hold_s"], h["table"], h["mode"]))


def holds(samples: Iterable, tables: dict) -> list[dict]:
    """samples: (t, {pid: (statement, (oid * 10 + mode, ...))}) in time order."""
    r = Runs()
    for t, held in samples:
        r.add(t, lock_keys(held))
    return table_holds(r.done(), tables)


def window(samples: Iterable, min_ae: int = 0) -> float:
    """The longest span in which one upgrade session held, without a break, a writer-blocking lock (min_ae: that many AccessExclusive)."""
    r = Runs()
    for t, held in samples:
        r.add(t, session_keys(held, min_ae))
    return round(max((d for d, _ in r.done().values()), default=0.0), 3)


def worst_stall(lat: Iterable, t0: float, t1: float) -> float:
    """lat: (started, seconds) per op; the slowest op started while the upgrade ran (or just before)."""
    return round(max((s for start, s in lat if t0 - LEAD_S <= start <= t1), default=0.0), 3)


def retry_lines(out: str) -> list[str]:
    return [x for x in out.splitlines() if RETRY.search(x)]


def _retries(rs: list[dict]) -> tuple[bool, str]:
    n = sum(len(r["retry_lines"]) for r in rs)
    first = next((f"{r['load']} run {r['run']}: {r['retry_lines'][0]}" for r in rs if r["retry_lines"]), "")
    return not n, f"{n} retry lines" + (f"; first {first}" if first else "")


def gate(results: list[dict], limit: float = LIMIT_S, need: int = REQUIRED_RUNS, online: bool = False) -> list[dict]:
    rules = []
    blocking = ONLINE_BLOCKING if online else BLOCKING
    for shape in sorted({r["shape"] for r in results}, key=lambda s: (SHAPES.index(s) if s in SHAPES else len(SHAPES), s)):
        rs = [r for r in results if r["shape"] == shape]
        stopped = [r for r in rs if r["load"] == "stopped"]

        def rule(name: str, ok: bool, detail: str, group: str = ONLINE, shape: str = shape, blocks: bool = False) -> None:
            rules.append({"shape": shape, "rule": name, "group": group, "ok": ok, "detail": detail,
                          "blocking": blocks or (shape in blocking and (online or group == UPGRADE))})

        per_load = Counter(r["load"] for r in rs)
        fewest = min(per_load.get(load, 0) for load in SHAPE_LOADS.get(shape, LOADS))
        zero = sum(r["rc"] == 0 for r in rs)
        rule(f"migrate exits 0 in {need} of {need} runs of every load", zero == len(rs) and fewest >= need,
             f"exit 0 in {zero}/{len(rs)}; runs per load {dict(per_load)}; exit codes {sorted(Counter(r['rc'] for r in rs).items())}", UPGRADE,
             blocks=shape in EXIT_BLOCKING)
        ok, detail = _retries(stopped)
        rule("no lock-timeout or deadlock retry with the app stopped", ok and bool(stopped), detail if stopped else "no app-stopped run", UPGRADE)
        walls = [r["wall_s"] for r in stopped]
        rule(f"migrate wall time at most {WALL_LIMIT_S:g} s with the app stopped", bool(walls) and max(walls) <= WALL_LIMIT_S,
             f"longest {max(walls):.2f} s; per run {[round(w, 2) for w in walls]}" if walls else "no app-stopped run", UPGRADE)
        # rowlock holds a row of a table the upgrade locks for 3 s at a time: the runner's lock timeout and retry is the designed wait
        rule("no lock-timeout or deadlock retry beside application sessions", *_retries([r for r in rs if r["load"] not in ("stopped", "rowlock")]))
        stall, where = max(((p["max_s"], f"{r['load']} run {r['run']} {name}") for r in rs for name, p in r["probes"].items()),
                           default=(0.0, "-"))
        rule(f"no probe stall over {limit} s", stall <= limit, f"worst {stall:.2f} s ({where})")
        errors: Counter = Counter()
        for r in rs:
            for name, p in {**r["probes"], **r["loads"]}.items():
                errors.update({f"{name} {code}": n for code, n in p["errors"].items()})
        rule("no application session error (40P01 included)", not errors, ", ".join(f"{k} x{n}" for k, n in sorted(errors.items())) or "none")
        hold, what = max(((h["hold_s"], f"{h['table']} {h['mode']} ({r['load']} run {r['run']})") for r in rs for h in r["holds"]),
                         default=(0.0, "-"))
        rule(f"no writer-blocking hold over {limit} s on a table that existed before", hold <= limit, f"longest {hold:.2f} s: {what}")
    return rules


def exit_code(rules: list[dict], report_only: bool) -> int:
    return 0 if report_only else int(any(r["blocking"] and not r["ok"] for r in rules))


# ---- running it against a server ---------------------------------------------------------------------------------------------------

def _connect(pg: tuple[str, int], db: str = "postgres"):
    import psycopg
    return psycopg.connect(host=pg[0], port=pg[1], user="postgres", dbname=db, autocommit=True)


def previous_release(tag: str, dest: Path) -> Path:
    """What `db.migrate` of the tag runs on: its backend/db, and the files it reads by path, as backend/db/Dockerfile copies them.
    A missing tag, or one from before backend/db, fails: a skip would pass the gate."""
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=BACKEND, capture_output=True, text=True, check=True).stdout.strip()
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"], cwd=top, capture_output=True).returncode:
        sys.exit(f"upgrade_locks: no tag {tag} in this checkout (fetch the tags, e.g. fetch-depth: 0)")
    app = "backend/python/app"
    paths = subprocess.run(["git", "ls-tree", "--name-only", tag, "backend/db", f"{app}/core/db/tls.py", f"{app}/edition.py"], cwd=top,
                           capture_output=True, text=True, check=True).stdout.split()      # only those the tag has
    if "backend/db" not in paths:              # with no path at all, git archive would take the whole repository
        sys.exit(f"upgrade_locks: {tag} has no backend/db to upgrade from")
    tar = subprocess.run(["git", "archive", tag, *paths], cwd=top, capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=tar, check=True)
    return dest / "backend"


def migrate(backend: Path, pg: tuple[str, int], db: str, timeout: int) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(backend), "PYTHONDONTWRITEBYTECODE": "1",
           "PG_MIGRATE_URL": f"postgresql+psycopg://pipeshub_migrate@{pg[0]}:{pg[1]}/{db}"}
    try:
        return subprocess.run([sys.executable, "-m", "db.migrate"], env=env, capture_output=True, text=True, timeout=timeout,
                              cwd=tempfile.gettempdir())
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        return subprocess.CompletedProcess(e.cmd, -9, out, f"timed out after {timeout} s")


def bootstrap(old: Path, pg: tuple[str, int], db: str) -> None:
    """The previous release's administrator bootstrap: the roles on the first run, the database's grants (a copy lacks them) on each."""
    code = ("import sys, psycopg; sys.path.insert(0, sys.argv[1]); from db import bootstrap_roles; "
            "c = psycopg.connect(host=sys.argv[2], port=int(sys.argv[3]), user='postgres', dbname=sys.argv[4], autocommit=True); "
            "bootstrap_roles.bootstrap(c, ['retrieval'], extensions=['vector', 'pg_trgm'])")
    subprocess.run([sys.executable, "-c", code, str(old), pg[0], str(pg[1]), db], check=True, capture_output=True,
                   env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, cwd=tempfile.gettempdir())


SEED = """
INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, created_at, updated_at)
    VALUES (%(org)s, 'example.com', 'admin@example.com', 'business', now(), now());
INSERT INTO identity.users (org_id, id, slug, email, created_at, updated_at) VALUES (%(org)s, %(user)s, 'probe', 'probe@example.com', now(), now());
INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %(org)s, 'records', 'r' || i, '{}' FROM generate_series(1, 2000) i;
INSERT INTO kg.records (org_id, sk, coll, id, kind) SELECT %(org)s, i, 1, 'r' || i, 1 FROM generate_series(1, 2000) i;
INSERT INTO retrieval.org_spaces (org_id, space_id, dim, role) VALUES (%(org)s, 1, 8, 'active');
"""
ROWS1M = """
INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %(org)s, 'records', 'r' || i, '{}' FROM generate_series(2001, 1000000) i;
INSERT INTO kg.records (org_id, sk, coll, id, kind) SELECT %(org)s, i, 1, 'r' || i, 1 FROM generate_series(2001, 1000000) i;
"""
MONTHLY = ("platform.notifications", "platform.mail_log")


def build_base(shape: str, old: Path, pg: tuple[str, int], timeout: int) -> dict:
    base = f"lock_base_{shape}"
    with _connect(pg) as a:
        a.execute(f"DROP DATABASE IF EXISTS {RUN_DB} WITH (FORCE)")
        a.execute(f"DROP DATABASE IF EXISTS {base} WITH (FORCE)")
        a.execute(f"CREATE DATABASE {base}")
    bootstrap(old, pg, base)
    r = migrate(old, pg, base, timeout)
    if r.returncode:
        sys.exit(f"upgrade_locks: the previous release's migrate exited {r.returncode} on {base}:\n{(r.stdout + r.stderr)[-3000:]}")
    with _connect(pg, base) as a:
        if shape == "leaves64":
            add_month_leaves(a)
        with a.transaction():
            for stmt in filter(str.strip, (SEED + (ROWS1M if shape == "rows1m" else "")).split(";")):
                a.execute(stmt, {"org": ORG, "user": USER})
        leaves = a.execute("SELECT count(*) FROM pg_inherits WHERE inhparent = ANY(%s::regclass[])", (list(MONTHLY),)).fetchone()[0]
        epochs = dict(a.execute("SELECT branch, epoch FROM kernel.schema_epoch ORDER BY branch").fetchall())
    return {"shape": shape, "month_leaves": leaves, "epochs": epochs}


def add_month_leaves(a) -> None:
    """Month leaves from 26 months back to 3 ahead on each monthly table (64 leaves in all with the release's own), secured with the
    release's own kernel.apply_rls_partition, as its owner role."""
    a.execute("SET ROLE pipeshub_owner")
    have = {n for (n,) in a.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                                    "WHERE i.inhparent = ANY(%s::regclass[])", (list(MONTHLY),))}
    first = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for parent in MONTHLY:
        for k in range(-26, 4):
            m = (first + timedelta(days=32 * k)).replace(day=1)
            name = f"{parent.split('.')[1]}_y{m:%Y}m{m:%m}"
            if name in have:
                continue
            have.add(name)
            nxt = (m + timedelta(days=32)).replace(day=1)
            a.execute(f"CREATE TABLE platform.{name} PARTITION OF {parent} FOR VALUES FROM ('{m.isoformat()}') TO ('{nxt.isoformat()}')")
            a.execute("SELECT kernel.apply_rls_partition(%s::regclass, %s::regclass)", (f"platform.{name}", parent))
    a.execute("RESET ROLE")


def _share(k, i) -> None:
    k.execute("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) "
              "VALUES (%s, 'permission', 'users', 'u1', 'records', %s, 'USER')", (ORG, f"r{i % 2000 + 1}"))
    k.execute("DELETE FROM graph.edges WHERE org_id = %s AND coll = 'permission' AND to_id = %s", (ORG, f"r{i % 2000 + 1}"))


def _read_node(k, i) -> None:
    k.execute("SELECT count(*) FROM graph.nodes WHERE org_id = %s AND id = %s", (ORG, f"r{i % 2000 + 1}")).fetchone()


def _read_user(k, _i) -> None:
    k.execute("SELECT email FROM identity.users WHERE org_id = %s AND id = %s", (ORG, USER)).fetchone()


def _read_record(k, i) -> None:
    k.execute("SELECT name FROM kg.records WHERE org_id = %s AND sk = %s", (ORG, i % 2000 + 1)).fetchone()


def _user_then_org(k, _i) -> None:
    with k.transaction():
        k.execute("UPDATE identity.users SET updated_at = now() WHERE org_id = %s AND id = %s", (ORG, USER))
        k.execute("UPDATE identity.orgs SET updated_at = now() WHERE org_id = %s", (ORG,))


def _batch(k, i) -> None:
    with k.transaction():
        k.execute("INSERT INTO content.documents (org_id, id, document_name, document_path, mime_type, extension, storage_vendor, "
                  "size_in_bytes, tags, custom_metadata, version_history, connector_id, created_at, updated_at) "
                  "SELECT %s, substr(md5(%s || g), 1, 24), 'doc ' || g, '/b/' || g, 'text/plain', 'txt', 'local', g, ARRAY['a', 'b'], "
                  "'[{\"k\": \"v\"}]'::jsonb, '[]'::jsonb, 'conn-1', now(), now() FROM generate_series(1, 10000) g", (ORG, str(i)))
        k.execute("DELETE FROM content.documents WHERE org_id = %s", (ORG,))


def _hold_row(k, _i) -> None:
    with k.transaction():
        k.execute("SELECT 1 FROM retrieval.org_spaces WHERE org_id = %s FOR UPDATE", (ORG,))
        time.sleep(3)


PROBES: dict[str, tuple[str, Callable]] = {
    "edges_writer": ("pipeshub_connectors", _share),
    "nodes_reader": ("pipeshub_connectors", _read_node),
    "users_reader": ("pipeshub_node", _read_user),
    "records_reader": ("pipeshub_connectors", _read_record),
    "user_org_tx": ("pipeshub_node", _user_then_org),
}
LOAD_LOOPS: dict[str, tuple[str, Callable, float]] = {"rowlock": ("pipeshub_jobs", _hold_row, 0.2), "batch10k": ("pipeshub_node", _batch, 0.01)}


class Loop(threading.Thread):
    """An application session: the org bound, the service's role set, one op after another; latency and SQLSTATE of each."""

    def __init__(self, name: str, pg: tuple[str, int], role: str, op: Callable, pause: float = 0.01) -> None:
        super().__init__(daemon=True, name=name)
        self.pg, self.role, self.op, self.pause = pg, role, op, pause
        self.stop, self.lat, self.errors = threading.Event(), [], Counter()

    def run(self) -> None:
        try:
            self._loop()
        except Exception as e:        # a session that could not start or lost its connection is an error, never a quiet probe
            self.errors[type(e).__name__] += 1

    def _loop(self) -> None:
        import psycopg
        with _connect(self.pg, RUN_DB) as k:
            k.execute("SELECT set_config('app.org_id', %s, false)", (ORG,))
            k.execute(f"SET ROLE {self.role}")
            i = 0
            while not self.stop.is_set():
                t = time.perf_counter()
                try:
                    self.op(k, i)
                except psycopg.Error as e:
                    self.errors[e.sqlstate or type(e).__name__] += 1
                self.lat.append((t, time.perf_counter() - t))
                i += 1
                time.sleep(self.pause)

    def summary(self, t0: float, t1: float) -> dict:
        during = [s for start, s in self.lat if t0 - LEAD_S <= start <= t1]
        return {"ops": len(during), "max_s": worst_stall(self.lat, t0, t1), "over_3s": sum(s > LIMIT_S for s in during),
                "errors": dict(self.errors)}


SAMPLE = ("SELECT a.pid, left(regexp_replace(regexp_replace(a.query, '^(\\s*--[^\\n]*\\n)+', ''), '\\s+', ' ', 'g'), 70), "
          "array_agg(l.relation::int8 * 10 + array_position(%(modes)s::text[], l.mode::text)) FILTER (WHERE l.relation IS NOT NULL) "
          "FROM pg_stat_activity a LEFT JOIN pg_locks l ON l.pid = a.pid AND l.locktype = 'relation' AND l.granted "
          "AND l.database = %(db)s AND l.relation <= %(maxoid)s::oid AND l.mode = ANY(%(modes)s::text[]) "
          "WHERE a.usename = 'pipeshub_migrate' GROUP BY a.pid, a.query")
TABLES = ("SELECT c.oid::int8, COALESCE(pg_partition_root(t.oid), t.oid)::regclass::text FROM pg_class c "
          "LEFT JOIN pg_index i ON i.indexrelid = c.oid CROSS JOIN LATERAL (SELECT COALESCE(i.indrelid, c.oid) AS oid) t "
          "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') "
          "AND n.nspname NOT LIKE 'pg\\_temp%%'")      # an index counts as its table, a partition or its index as the partitioned root


class Sampler(threading.Thread):
    def __init__(self, pg: tuple[str, int], dboid: int, maxoid: int) -> None:
        super().__init__(daemon=True, name="sampler")
        self.pg, self.args = pg, {"db": dboid, "maxoid": maxoid, "modes": [m + "Lock" for m in MODES]}
        self.stop, self.locks, self.sessions, self.ae20 = threading.Event(), Runs(), Runs(), Runs()
        self.count, self.max_gap = 0, 0.0

    def run(self) -> None:
        last, before = None, {}
        with _connect(self.pg, RUN_DB) as k:
            while not self.stop.is_set():
                rows = k.execute(SAMPLE, self.args).fetchall()
                # a fast statement is done before the next sample: name the one before too, as "before >> now"
                held = {pid: (stmt if before.get(pid, stmt) == stmt else f"{before[pid]} >> {stmt}", tuple(codes or ()))
                        for pid, stmt, codes in rows}
                before = {pid: stmt for pid, stmt, _ in rows}
                t = time.perf_counter()
                self.locks.add(t, lock_keys(held))
                self.sessions.add(t, session_keys(held))
                self.ae20.add(t, session_keys(held, 20))
                self.max_gap, last, self.count = max(self.max_gap, t - last) if last else 0.0, t, self.count + 1
                time.sleep(0.005)


def measure(pg: tuple[str, int], old: Path, new: Path, shape: str, load: str, n: int, timeout: int) -> dict:
    with _connect(pg) as a:
        a.execute(f"DROP DATABASE IF EXISTS {RUN_DB} WITH (FORCE)")
        a.execute(f"CREATE DATABASE {RUN_DB} TEMPLATE lock_base_{shape}")
    bootstrap(old, pg, RUN_DB)
    with _connect(pg, RUN_DB) as k:
        dboid = k.execute("SELECT oid::int8 FROM pg_database WHERE datname = current_database()").fetchone()[0]
        maxoid = k.execute("SELECT max(oid)::int8 FROM pg_class").fetchone()[0]       # relations made by the upgrade come after it
        tables = dict(k.execute(TABLES).fetchall())
    probes = [Loop(name, pg, role, op) for name, (role, op) in PROBES.items() if load != "stopped"]
    loads = [Loop(load, pg, *LOAD_LOOPS[load])] if load in LOAD_LOOPS else []
    sampler = Sampler(pg, dboid, maxoid)
    for th in [sampler, *probes, *loads]:
        th.start()
    time.sleep(1.0)
    t0 = time.perf_counter()
    r = migrate(new, pg, RUN_DB, timeout)
    t1 = time.perf_counter()
    time.sleep(LEAD_S)
    for th in [*probes, *loads, sampler]:
        th.stop.set()
    for th in [*probes, *loads, sampler]:
        th.join(timeout=60)
    out = r.stdout + r.stderr
    res = {"shape": shape, "load": load, "run": n, "rc": r.returncode, "wall_s": t1 - t0,       # exact: the 60 s ceiling compares it; the report rounds
           "window_s": round(max((d for d, _ in sampler.sessions.done().values()), default=0.0), 3),
           "ae20_window_s": round(max((d for d, _ in sampler.ae20.done().values()), default=0.0), 3),
           "samples": sampler.count, "max_sample_gap_s": round(sampler.max_gap, 3),
           "holds": table_holds(sampler.locks.done(), tables),
           "probes": {p.name: p.summary(t0, t1) for p in probes}, "loads": {lp.name: lp.summary(t0, t1) for lp in loads},
           "retry_lines": retry_lines(out), "migrate_lines": [x for x in out.splitlines() if any(w in x.lower() for w in ("retry", "deadlock", "lock", "fail", "error"))][:10]}
    if r.returncode:
        res["tail"] = out[-2000:]
    return res


def _span(vals: list[float]) -> str:
    return f"{min(vals):.2f}-{max(vals):.2f}" if vals else "-"


def report(header: list[str], results: list[dict], rules: list[dict], top: int = 20) -> str:
    lines = [*header, ""]
    for shape in dict.fromkeys(r["shape"] for r in results):
        for load in dict.fromkeys(r["load"] for r in results if r["shape"] == shape):
            rs = [r for r in results if r["shape"] == shape and r["load"] == load]
            lines += [f"## {shape}, load {load}: {len(rs)} runs", "",
                      f"migrate exit codes {[r['rc'] for r in rs]}; wall s per run {[round(r['wall_s'], 2) for r in rs]}; "
                      f"retry lines per run {[len(r['retry_lines']) for r in rs]}; "
                      f"window {_span([r['window_s'] for r in rs])} s (one upgrade session holding a writer-blocking lock without a break); "
                      f"AccessExclusive on 20+ tables {_span([r['ae20_window_s'] for r in rs])} s; "
                      f"widest sample gap {max(r['max_sample_gap_s'] for r in rs):.3f} s; tables held over {LIMIT_S} s per run "
                      f"{[len({h['table'] for h in r['holds'] if h['hold_s'] > LIMIT_S}) for r in rs]}", "",
                      "| session | worst stall s | ops over 3 s | errors |", "|---|---|---|---|"]
            for name in dict.fromkeys(k for r in rs for k in (*r["probes"], *r["loads"])):
                ps = [p for r in rs for p in (r["probes"].get(name), r["loads"].get(name)) if p]
                errs = sum((Counter(p["errors"]) for p in ps), Counter())
                kind = "" if name in PROBES else " (load)"
                lines.append(f"| {name}{kind} | {max(p['max_s'] for p in ps):.2f} | {sum(p['over_3s'] for p in ps)} | "
                             f"{', '.join(f'{c} x{n}' for c, n in sorted(errs.items())) or '-'} |")
            worst: dict = {}
            for r in rs:
                for h in r["holds"]:
                    k = (h["table"], h["mode"])
                    w = worst.setdefault(k, {**h, "over": 0})
                    w["over"] += h["hold_s"] > LIMIT_S
                    if h["hold_s"] > w["hold_s"]:
                        w.update(hold_s=h["hold_s"], stmt=h["stmt"])
            lines += ["", f"Tables held longest (worst run; top {top})", "", "| table | mode | hold s | runs over 3 s | statement when first seen (the one before >> it) |",
                      "|---|---|---|---|---|"]
            for w in sorted(worst.values(), key=lambda w: -w["hold_s"])[:top]:
                lines.append(f"| {w['table']} | {w['mode']} | {w['hold_s']:.2f} | {w['over']} | `{w['stmt'].replace('|', '/')}` |")
            lines.append("")
    lines += ["## Gate", "", "| shape | group | rule | kind | result | detail |", "|---|---|---|---|---|---|"]
    lines += [f"| {r['shape']} | {r['group']} | {r['rule']} | {'blocking' if r['blocking'] else 'report'} | {'PASS' if r['ok'] else 'FAIL'} "
              f"| {r['detail']} |"
              for r in rules]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pg", default=os.environ.get("MIGRATE_TEST_PG_EXTERNAL", "127.0.0.1:5432"), help="host:port of a throwaway server")
    ap.add_argument("--from", dest="tag", default=json.loads((BACKEND / "db" / "released_heads.json").read_text())["release"])
    ap.add_argument("--new", type=Path, default=BACKEND, help="backend/ whose db.migrate upgrades (default: this checkout)")
    ap.add_argument("--shapes", default=",".join(SHAPES))
    ap.add_argument("--loads", default=",".join(LOADS))
    ap.add_argument("--runs", type=int, default=REQUIRED_RUNS)
    ap.add_argument("--timeout", type=int, default=900, help="seconds per migrate")
    ap.add_argument("--json", type=Path, help="one line per run is appended here")
    ap.add_argument("--report", type=Path, help="the report (markdown) is written here")
    ap.add_argument("--online", action="store_true", help="the online readiness rules block too (a path that upgrades beside serving processes)")
    ap.add_argument("--report-only", action="store_true", help="exit 0 whatever the gate says")
    a = ap.parse_args(argv)
    host, _, port = a.pg.rpartition(":")
    pg = (host or "127.0.0.1", int(port))
    shapes, loads = a.shapes.split(","), a.loads.split(",")
    if unknown := (set(shapes) - set(SHAPES)) | (set(loads) - set(LOADS)):
        ap.error(f"unknown shape or load: {sorted(unknown)}")
    if a.runs < 1:
        ap.error("--runs must be at least 1")
    if idle := [s for s in shapes if not set(loads) & set(SHAPE_LOADS.get(s, LOADS))]:    # the gate makes no rule for a shape with no result
        ap.error(f"no given load runs on {idle}; {', '.join(f'{s} runs {SHAPE_LOADS[s]}' for s in idle)}")
    with _connect(pg) as c:
        server = c.execute("SELECT version()").fetchone()[0].split(" on ")[0]
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=a.new, capture_output=True, text=True).stdout.strip()
    results: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        old = previous_release(a.tag, Path(tmp))
        bases = [build_base(s, old, pg, a.timeout) for s in shapes]        # every base before any upgrade touches the roles
        for b in bases:
            print(json.dumps({"base": b}), flush=True)
        for n in range(a.runs):
            for shape in shapes:
                for load in (x for x in loads if x in SHAPE_LOADS.get(shape, LOADS)):
                    res = measure(pg, old, a.new, shape, load, n, a.timeout)
                    res["server"] = server
                    results.append(res)
                    if a.json:
                        with a.json.open("a") as f:
                            f.write(json.dumps(res) + "\n")
                    print(f"{shape} {load} run {n}: rc {res['rc']}, wall {res['wall_s']:.2f} s, retries {len(res['retry_lines'])}, "
                          f"window {res['window_s']} s, worst stall "
                          f"{max((p['max_s'] for p in res['probes'].values()), default=0):.2f} s", flush=True)
    rules = gate(results, online=a.online)
    header = [f"# Upgrade lock time: {a.tag} -> {head or 'this checkout'} on {server}", "",
              "Bases: " + "; ".join(f"{b['shape']} ({b['month_leaves']} month leaves)" for b in bases),
              f"Limits {LIMIT_S} s (online readiness), {WALL_LIMIT_S:g} s wall with the app stopped; {a.runs} runs per load; blocking: "
              + (f"every rule of {', '.join(sorted(ONLINE_BLOCKING))} (--online)" if a.online else f"the upgrade rules of {', '.join(sorted(BLOCKING))}")
              + f"; the exit rule of {', '.join(sorted(EXIT_BLOCKING))}"
              + (" (report only: --report-only)" if a.report_only else "")]
    text = report(header, results, rules)
    print(text, flush=True)
    if a.report:
        a.report.write_text(text)
    return exit_code(rules, a.report_only)


if __name__ == "__main__":
    sys.exit(main())
