"""Scale: the real connector on an org of 100, 500 and 1,000 members, measured.

One repository with ~5,000 issues (with comments), ~2,000 PRs (with reviews and review
comments) and ~10,000 code files; about one team per 10 members, nested three deep;
outside collaborators at 5% of the members; base permission ``read`` and none. Per size:
(a) first sync, (b) incremental with nothing changed, (c) incremental after realistic
changes, (d) full sync; and at 1,000 members, 10 connectors on 10 repositories of the
same org, one after another.

Each scenario records wall time, GitHub calls per endpoint, GraphQL queries, peak RSS
over the run, time per connector phase, graph calls and time, the longest single data
source call (the connector gives each one 300 s), and WARNING/ERROR lines. Each checks
that every record is present and nothing stale, and compares PipesHub's access with
GitHub's: every user against every record on a first or full sync while users x records
stays within ``S1_FULL_MATRIX_CELLS``; otherwise, and on incremental rounds, a spread
sample of users against every record and every user against a sample of records (see
``check``). After the changes round, the edited issues and PRs must carry their new titles.

Stress only (``-m stress`` or ``RUN_STRESS_TESTS=1``): it takes minutes to tens of
minutes per size. Results go to ``$S1_OUT`` (JSON lines) when set.

    NEO4J_IT_URI=bolt://127.0.0.1:7687 pytest tests/integration/github_teams/test_95_scale.py \
        -m "integration and stress" -k neo4j -p no:randomly --timeout=0 -s
"""

from __future__ import annotations

import collections
import inspect
import json
import logging
import os
import re
import resource
import threading
import time
import uuid
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.github_teams.harness import World
from tests.integration.github_teams.sim import spec as gh_spec
from tests.integration.github_teams.sim.model import (
    Comment,
    Commit,
    PullRequest,
    Review,
    ReviewComment,
    git_blob_sha,
    next_id,
)

pytestmark = [pytest.mark.integration, pytest.mark.stress, pytest.mark.timeout(0)]

ISSUES = int(os.environ.get("S1_ISSUES", "5000"))
PULLS = int(os.environ.get("S1_PULLS", "2000"))
FILES = int(os.environ.get("S1_FILES", "10000"))
SIZES = [int(s) for s in os.environ.get("S1_SIZES", "100,500,1000").split(",")]
LISTING_BUDGET_S = 300.0  # constants._GITHUB_OP_DEFAULT_TIMEOUT_SECONDS
_PAGE = 4096


# ---------------------------------------------------------------- the world


def build_org(world: World, members: int, base: str | None) -> dict[str, Any]:
    """An org of ``members`` (plus the owner who syncs), teams three deep, outside collaborators, one big repository.

    Emails: 85% of members show a corporate address through the org's verified domain, 10% only a public
    profile email, 5% neither (GitHub shows PipesHub no email for them, so they cannot be matched)."""
    gh = world.gh
    admin = gh.add_user("admin", "admin@acme.com")
    org = gh.add_org("acme", owners=[admin], base_permission=base, verified_domain=True)
    gh.set_sync_account(admin)
    people = [_new_member(gh, org, i) for i in range(members)]
    files = {f"src/pkg{i % 50}/mod{i % 7}/file{i}.py": f"# file {i}\nprint({i})\n" for i in range(FILES - 1)}
    files["README.md"] = "# monorepo\n"
    repo = gh.add_repo(org, "monorepo", files=files)
    teams = _teams(gh, org, people, [repo])
    outside = []
    for i in range(max(1, members // 20)):
        u = gh.add_user(f"contractor{i}", f"contractor{i}@contractor.io")
        repo.collaborators[u.id] = "read" if i % 2 else "triage"
        outside.append(u)
    _fill_repo(gh, repo, people)
    return {"admin": admin, "org": org, "people": people, "teams": teams, "outside": outside, "repo": repo}


_member_no = iter(range(10**9))


def _new_member(gh: Any, org: Any, i: int) -> Any:  # noqa: ANN401
    n = next(_member_no)
    login = f"dev{n}"
    tier = i % 20
    if tier == 0:  # no email GitHub shows
        u = gh.add_user(login, None)
    elif tier in (1, 2):  # public profile email only
        u = gh.add_user(login, f"{login}@acme.com")
    else:  # org-verified-domain email only
        u = gh.add_user(login, None, corporate_email=f"{login}@acme.com")
    u._pipeshub_email = f"{login}@acme.com"  # the address the PipesHub directory has for them
    org.members[u.id] = "member"
    return u


def _teams(gh: Any, org: Any, people: list[Any], repos: list[Any]) -> list[Any]:  # noqa: ANN401
    """About one team per 10 members, in trees of root -> 2 children -> 2 grandchildren (three deep). Every
    other root grants each repository (read, then write); members are dealt round robin to 90% of them."""
    count = max(9, len(people) // 10)  # at least 9: the changes round moves a member into teams[8], the second tree
    teams: list[Any] = []
    roots: list[Any] = []
    for t in range(count):
        pos = t % 7
        parent = None if pos == 0 else (teams[t - pos] if pos in (1, 2) else teams[t - pos + 1 + (pos - 3) // 2])
        team = gh.add_team(org, f"team{t}", parent=parent)
        teams.append(team)
        if pos == 0:
            roots.append(team)
            if len(roots) % 2:
                for repo in repos:
                    team.repo_roles[repo.id] = "read" if len(roots) % 4 == 1 else "write"
    for i, u in enumerate(people):
        if i % 10 != 9:
            teams[i % count].members.add(u.id)
    return teams


def _fill_repo(gh: Any, repo: Any, people: list[Any], issues: int = ISSUES, pulls: int = PULLS) -> None:  # noqa: ANN401
    authors = people or [gh.users[gh.sync_token.user_id]]
    for n in range(issues):
        issue = gh.add_issue(repo, f"Issue {n}", body=f"Body of issue {n}", user=authors[n % len(authors)],
                             labels=["bug"] if n % 3 == 0 else [])
        for k in range(n % 3):  # 0-2 comments
            issue.comments.append(Comment(next_id(), f"comment {k} on {n}", authors[(n + k) % len(authors)],
                                          issue.created_at, issue.created_at))
    base = repo.head()
    for n in range(pulls):
        _bulk_pull(gh, repo, base, n, authors[n % len(authors)])


def _bulk_pull(gh: Any, repo: Any, base: Commit, n: int, author: Any) -> PullRequest:  # noqa: ANN401
    """``World.add_pull`` without its full-tree commit (10,000 files copied and hashed per PR). The head commit
    shares the base tree; the PR's own file list carries the change, which is all a sync reads of it."""
    gh.tick(1)
    now = gh.clock.now()
    path, text = f"src/pkg{n % 50}/mod{n % 7}/file{n}.py", f"# changed by PR {n}\n"
    sha = git_blob_sha(f"pr-head:{repo.id}:{n}".encode())
    repo.commits[sha] = Commit(sha, base.sha, base.tree, now, f"pr {n}")
    files = [{"filename": path, "status": "modified", "additions": 1, "deletions": 1, "changes": 2,
              "patch": f"@@ -1 +1 @@\n-x\n+{text}", "sha": git_blob_sha(text.encode())}]
    pr = PullRequest(repo.next_number(), next_id(), repo, f"PR {n}", f"Body of PR {n}", author, now, now, sha, base.sha,
                     state="open" if n % 4 else "closed", files=files, commits=[sha])
    pr.reviews.append(Review(next_id(), "looks good", author, "COMMENTED", now))
    pr.review_comments.append(ReviewComment(next_id(), "nit", author, path, 1, None, now, now))
    if n % 2:
        pr.comments.append(Comment(next_id(), f"conversation on PR {n}", author, now, now))
    repo.pulls[pr.number] = pr
    return pr


async def add_pipeshub_users(world: World, emails: list[str]) -> None:
    """``World.add_pipeshub_user`` in bulk: the same nodes and edges, two batched writes."""
    now = get_epoch_timestamp_in_ms()
    rows, edges, keys = [], [], []
    for email in emails:
        user_id, key = f"user-{uuid.uuid4().hex[:10]}", f"ukey-{uuid.uuid4().hex[:12]}"
        rows.append({"id": key, "userId": user_id, "orgId": world.org_id, "email": email, "fullName": email,
                     "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now})
        edges.append({"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": world.org_id,
                      "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                      "createdAtTimestamp": now, "updatedAtTimestamp": now})
        keys.append(key)
        world.users[email] = user_id
    for i in range(0, len(rows), 500):
        await world.graph.batch_upsert_nodes(rows[i:i + 500], collection=CollectionNames.USERS.value)
        await world.graph.batch_create_edges(edges[i:i + 500], collection=CollectionNames.BELONGS_TO.value)
    for key in keys:
        await world.graph.add_user_to_all_team(world.org_id, key)


def emails_of(people: list[Any]) -> dict[str, Any]:
    return {getattr(u, "_pipeshub_email", None) or u.email: u for u in people}


# ---------------------------------------------------------------- measuring


class RssSampler:
    """Peak resident memory of this process during a run (the simulator runs in it too: see the baseline)."""

    def __init__(self) -> None:
        self.peak = self.base = self._rss()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @staticmethod
    def _rss() -> int:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * _PAGE

    def _run(self) -> None:
        while not self._stop.wait(0.05):
            self.peak = max(self.peak, self._rss())

    def __enter__(self) -> RssSampler:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()
        self.end = self._rss()


class Meter:
    """Wraps the connector's phases, its data source calls, the graph provider and the simulator's handler."""

    PHASES = (("users", "users", "sync_users"), ("permissions", "projects", "_sync_repo_members"),
              ("record_groups", "projects", "_create_record_group_hierarchy"),
              ("issues", "issues", "fetch_issues_batched"), ("milestones", "milestones", "sync_milestones"),
              ("code", "repos", "run"), ("pull_requests", "pull_requests", "fetch_prs_batched"))

    def __init__(self, world: World) -> None:
        self.world = world
        self.reset()
        self._wrap_graph(world.graph)
        self._wrap_sim(world)

    def reset(self) -> None:
        self.phase_s: dict[str, float] = collections.defaultdict(float)
        self.ds_max: dict[str, float] = collections.defaultdict(float)
        self.ds_n: dict[str, int] = collections.defaultdict(int)
        self.graph_s: dict[str, float] = collections.defaultdict(float)
        self.graph_n: dict[str, int] = collections.defaultdict(int)
        self.sim_s = 0.0
        self.gql_kinds: collections.Counter[str] = collections.Counter()

    def _timed(self, bucket: str, name: str, fn: Any, counts: str | None = None) -> Any:  # noqa: ANN401
        # Buckets are looked up per call: reset() replaces them between scenarios.
        async def wrapper(*a: Any, **k: Any) -> Any:  # noqa: ANN401
            t = time.perf_counter()
            try:
                return await fn(*a, **k)
            finally:
                getattr(self, bucket)[name] += time.perf_counter() - t
                if counts is not None:
                    getattr(self, counts)[name] += 1
        return wrapper

    def wrap_connector(self, connector: Any) -> None:  # noqa: ANN401
        for label, attr, method in self.PHASES:
            obj = getattr(connector, attr, None)
            if obj is None:  # a connector without this phase (e.g. no milestone sync yet)
                continue
            if not getattr(getattr(obj, method), "_s1", False):
                w = self._timed("phase_s", label, getattr(obj, method))
                w._s1 = True
                setattr(obj, method, w)
        runtime = connector.runtime
        if not getattr(runtime.ds_call, "_s1", False):
            original = runtime.ds_call

            async def ds_call(method: Any, /, *a: Any, **k: Any) -> Any:  # noqa: ANN401
                name = getattr(method, "__name__", "?")
                if name == "graphql_query" and a:
                    # Which query: its first selections after the operation, e.g. "repository issues totalCount".
                    words = re.findall(r"[A-Za-z_]+", str(a[0]))
                    self.gql_kinds[" ".join(w for w in words if w not in ("query", "String", "Int", "ID"))[:60]] += 1
                t = time.perf_counter()
                try:
                    return await original(method, *a, **k)
                finally:
                    d = time.perf_counter() - t
                    self.ds_max[name] = max(self.ds_max[name], d)
                    self.ds_n[name] += 1
            ds_call._s1 = True
            runtime.ds_call = ds_call

    def _wrap_graph(self, graph: Any) -> None:  # noqa: ANN401
        for name, _fn in inspect.getmembers(type(graph), inspect.iscoroutinefunction):
            if not name.startswith("_"):
                setattr(graph, name, self._timed("graph_s", name, getattr(graph, name), "graph_n"))

    def _wrap_sim(self, world: World) -> None:
        api = world.api
        original = api._handle

        async def handle(request: Any) -> Any:  # noqa: ANN401
            t = time.perf_counter()
            try:
                return await original(request)
            finally:
                self.sim_s += time.perf_counter() - t
        api._handle = handle
        # aiohttp bound the router to the old method at start(): re-route to the wrapper.
        for r in api.runner.app.router.routes():
            r._handler = handle


def endpoint(call: Any) -> str:  # noqa: ANN401
    if call.path == "/graphql":
        return "POST /graphql"
    path = call.path
    if path.startswith("/repositories/"):
        parts = path.split("/")
        path = "/repositories/{id}" + ("/" + "/".join(parts[3:]) if len(parts) > 3 else "")
        return f"{call.method} {path}"
    return f"{call.method} {gh_spec.match(path) or path}"


async def measured(world: World, meter: Meter, label: str, *, full: bool = False, connectors: list[World] | None = None,
                   ) -> dict[str, Any]:
    """Run one sync (or several connectors one after another) and return its numbers."""
    worlds = connectors or [world]
    for w in worlds:
        if w.connector is None:
            await w.start()
        meter.wrap_connector(w.connector)
    meter.reset()
    since = len(world.gh.calls)
    logs_since = {id(w): len(w.logs.records) for w in worlds}
    ru0 = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.perf_counter()
    errors: list[str] = []
    with RssSampler() as rss:
        for w in worlds:
            try:
                await w.sync(full=full, index=False)
            except Exception as exc:  # recorded and reported: the scenario's numbers are still wanted
                errors.append(repr(exc)[:500])
    wall = time.perf_counter() - t0
    ru1 = resource.getrusage(resource.RUSAGE_SELF)
    calls = world.gh.calls[since:]
    by_ep = collections.Counter(endpoint(c) for c in calls)
    statuses = collections.Counter(c.status for c in calls)
    warn: collections.Counter[str] = collections.Counter()
    for w in worlds:
        for r in w.logs.records[logs_since[id(w)]:]:
            if r.levelno >= logging.WARNING:
                warn[re.sub(r"\d+", "N", f"{r.levelname}: {r.getMessage()[:200]}")] += 1
    core = sum(n for ep, n in by_ep.items() if ep != "POST /graphql")
    gql = by_ep.get("POST /graphql", 0)
    return {
        "label": label, "wall_s": round(wall, 2), "sim_s": round(meter.sim_s, 2),
        "connector_s": round(wall - meter.sim_s, 2),
        "cpu_s": round((ru1.ru_utime - ru0.ru_utime) + (ru1.ru_stime - ru0.ru_stime), 2),
        "calls": len(calls), "core_calls": core, "graphql": gql, "statuses": dict(statuses),
        "by_endpoint": dict(by_ep.most_common()),
        "rss_base_mb": rss.base // 2**20, "rss_peak_mb": rss.peak // 2**20, "rss_end_mb": rss.end // 2**20,
        "rss_growth_mb": (rss.peak - rss.base) // 2**20, "maxrss_mb": ru1.ru_maxrss // 1024,
        "phase_s": {k: round(v, 2) for k, v in meter.phase_s.items()},
        "ds_max_s": {k: round(v, 2) for k, v in sorted(meter.ds_max.items(), key=lambda x: -x[1])[:8]},
        "ds_calls": dict(meter.ds_n),
        "gql_kinds": dict(meter.gql_kinds.most_common(8)),
        "listing_queries": [f"{c.path.rsplit('/', 1)[-1]}?" + "&".join(f"{k}={v[:24]}" for k, v in sorted(c.query.items()))
                            for c in calls if c.path.endswith(("/issues", "/pulls"))][:6],
        "graph_s": round(sum(meter.graph_s.values()), 2), "graph_calls": sum(meter.graph_n.values()),
        "graph_top": {k: [meter.graph_n[k], round(v, 2)] for k, v in sorted(meter.graph_s.items(), key=lambda x: -x[1])[:10]},
        "warnings": dict(warn.most_common(25)), "errors": errors,
        "hours_on_5000_per_h": round(core / 5000, 3), "gql_hours_on_5000_points": round(gql / 5000, 3),
    }


# ---------------------------------------------------------------- correctness


FULL_MATRIX_CELLS = int(os.environ.get("S1_FULL_MATRIX_CELLS", "2000000"))
SAMPLE_RECORDS = 400  # per user, when the full matrix is too big: every record type, spread over the repository
FULL_USERS = 12  # users still checked against every record then


async def check(world: World, people: dict[str, Any], scope_repos: list[Any], *, full: bool = True) -> dict[str, Any]:
    """Every record present and none stale (the harness's own check), and PipesHub's access
    (``filter_accessible_record_ids``) against GitHub's for every PipesHub user. ``people`` maps a PipesHub email
    to the GitHub account it belongs to (by construction, so unmatched members are counted too).

    Each user is checked against every record when users x records <= ``FULL_MATRIX_CELLS`` and ``full``;
    otherwise every user against ``SAMPLE_RECORDS`` records (every type, evenly spread) and ``FULL_USERS`` users
    (spread over the list) against every record. One access query per user costs about 1.4 s at 17,000 ids."""
    t0 = time.perf_counter()
    records = await world.diff([world.creator_email])
    docs = await world.live_docs()
    by_repo: dict[int, list[str]] = collections.defaultdict(list)
    ids = []
    by_type: dict[str, list[str]] = collections.defaultdict(list)
    for d in docs.values():
        head = d["externalRecordId"].lstrip("/").split("/", 1)[0]
        by_repo[int(head) if head.isdigit() else -1].append(d["id"])
        ids.append(d["id"])
        by_type[str(d.get("recordType"))].append(d["id"])
    users = [(e, u) for e, u in world.users.items() if e != world.creator_email]
    matrix = full and len(users) * len(ids) <= FULL_MATRIX_CELLS
    sample = ids
    if not matrix:
        sample = []
        for rows in by_type.values():
            step = max(1, len(rows) * len(by_type) // SAMPLE_RECORDS)
            sample += rows[::step]
    every = set(users[:: max(1, len(users) // FULL_USERS)]) if not matrix else set(users)
    over, under, unmatched_under = [], [], []
    for email, user_id in users:
        gh_user = people.get(email)
        asked = ids if (email, user_id) in every else sample
        asked_set = set(asked)
        seen = set(await world.graph.filter_accessible_record_ids(asked, user_id, world.org_id))
        for repo in scope_repos:
            in_repo = [i for i in by_repo[repo.id] if i in asked_set]
            truth = gh_user is not None and world._readable(gh_user, repo)
            got = [i for i in in_repo if i in seen]
            if got and not truth:
                over.append((email, repo.name, len(got)))
            if truth and len(got) < len(in_repo):
                missing = len(in_repo) - len(got)
                findable = gh_user.email or (gh_user.corporate_email and gh_user.id in world.gh.orgs["acme"].members)
                (under if findable else unmatched_under).append((email, repo.name, missing))
    return {"records_missing": len(records.missing), "records_stale": len(records.stale),
            "missing_sample": records.missing[:5], "stale_sample": records.stale[:5],
            "creator_diff_clean": not (records.over or records.under),
            "users_checked": len(users), "records_checked": len(ids), "full_matrix": matrix,
            "sampled_records_per_user": len(sample), "users_on_every_record": len(every),
            "over_granted": len(over), "under_granted": len(under), "under_granted_no_email": len(unmatched_under),
            "over_sample": over[:5], "under_sample": under[:5], "check_s": round(time.perf_counter() - t0, 1)}


def emit(row: dict[str, Any]) -> None:
    print("S1RESULT " + json.dumps(row, default=str), flush=True)
    out = os.environ.get("S1_OUT")
    if out:
        with open(out, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")


# ---------------------------------------------------------------- scenarios


@pytest.mark.parametrize("base", ["read", "none"])
@pytest.mark.parametrize("size", SIZES)
async def test_org_scale(world: World, backend: str, size: int, base: str) -> None:
    t = time.perf_counter()
    o = build_org(world, size, None if base == "none" else base)
    gh, repo, org = world.gh, o["repo"], o["org"]
    people = emails_of(o["people"] + o["outside"])
    await add_pipeshub_users(world, list(people))
    world.configure([repo])
    build_s = time.perf_counter() - t
    meter = Meter(world)
    tag = {"size": size, "base": base, "backend": backend, "issues": ISSUES, "pulls": PULLS, "files": FILES,
           "teams": len(o["teams"]), "outside": len(o["outside"]), "build_s": round(build_s, 1)}
    failures = []

    async def step(label: str, **kw: Any) -> None:  # noqa: ANN401
        row = await measured(world, meter, label, **kw)
        row.update(tag)
        row["check"] = await check(world, people, [repo], full=label[0] in "ad")
        emit(row)
        c = row["check"]
        if (row["errors"] or c["records_missing"] or c["records_stale"] or c["over_granted"] or c["under_granted"]
                or not c["creator_diff_clean"]):
            failures.append(f"{label}: errors={row['errors']} check={c}")

    await step("a_first_sync")
    await step("b_incremental_nothing_changed")

    # (c) 50 issues and 20 PRs updated, 10 members added, 10 removed, one team membership changed.
    edited = []
    for issue in list(repo.issues.values())[:50]:
        gh.edit_issue(issue, title=issue.title + " (edited)")
        edited.append(f"{repo.id}/issues/{issue.number}")
    for pr in list(repo.pulls.values())[:20]:
        gh.edit_pull(pr, title=pr.title + " (edited)")
        edited.append(f"{repo.id}/pull/{pr.number}")
    added = [_new_member(gh, org, 3 + i) for i in range(10)]  # tier 3: verified-domain email
    for i, u in enumerate(added):
        o["teams"][i % len(o["teams"])].members.add(u.id)
    removed = [u for u in o["people"][3:] if not getattr(u, "_removed", False)][:10]
    for u in removed:
        u._removed = True
        org.members.pop(u.id, None)
        for team in o["teams"]:
            team.members.discard(u.id)
    mover = next(u for u in o["people"] if u.id in o["teams"][1].members and not getattr(u, "_removed", False))
    o["teams"][1].members.discard(mover.id)
    # Into a child of the second root, which grants nothing: with base permission none the mover loses access.
    o["teams"][8].members.add(mover.id)
    new = emails_of(added)
    people.update(new)
    await add_pipeshub_users(world, list(new))
    await step("c_incremental_after_changes")
    docs = await world.live_docs()  # presence and staleness say nothing about an edit the incremental sync missed
    unedited = [k for k in edited if not str(docs.get(k, {}).get("recordName", "")).endswith("(edited)")]
    if unedited:
        failures.append(f"c_incremental_after_changes: {len(unedited)} edited records keep their old title: {unedited[:5]}")
    await step("d_full_sync", full=True)
    assert not failures, "\n".join(failures)


async def test_ten_connectors_on_one_org(world: World, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """(e) 1,000 members, 10 connectors in one PipesHub org, each on its own repository of the same GitHub org,
    synced one after another: how often the org's users are re-read and re-written."""
    size = int(os.environ.get("S1_TEN_SIZE", "1000"))
    gh = world.gh
    admin = gh.add_user("admin", "admin@acme.com")
    org = gh.add_org("acme", owners=[admin], base_permission="read", verified_domain=True)
    gh.set_sync_account(admin)
    people_list = [_new_member(gh, org, i) for i in range(size)]
    repos = [gh.add_repo(org, f"svc{n}", files={f"src/f{i}.py": f"print({i})\n" for i in range(100)}) for n in range(10)]
    teams = _teams(gh, org, people_list, repos)
    outside = []
    for i in range(size // 20):
        u = gh.add_user(f"contractor{i}", f"contractor{i}@contractor.io")
        repos[i % 10].collaborators[u.id] = "read"
        outside.append(u)
    for r in repos:
        _fill_repo(gh, r, people_list, issues=50, pulls=20)
    people = emails_of(people_list + outside)
    await add_pipeshub_users(world, list(people))
    world.configure([repos[0]])
    siblings = [world] + [await _sibling(world, r) for r in repos[1:]]
    meter = Meter(world)
    tag = {"size": size, "base": "read", "backend": backend, "connectors": 10, "teams": len(teams),
           "outside": len(outside), "issues": 50, "pulls": 20, "files": 100}
    failures = []
    for label, full in (("e_ten_connectors_first", False), ("e_ten_connectors_incremental", False)):
        row = await measured(world, meter, label, full=full, connectors=siblings)
        row.update(tag)
        if label.endswith("first"):  # one access pass (after the incremental round): ~10,000 access queries each
            emit(row)
            if row["errors"]:
                failures.append(f"{label}: errors={row['errors']}")
            continue
        checks = [await check(w, people, [r], full=False) for w, r in zip(siblings, repos)]
        row["check"] = {k: sum(c[k] for c in checks) for k in
                        ("records_missing", "records_stale", "over_granted", "under_granted", "under_granted_no_email")}
        row["check"]["creator_diff_clean"] = all(c["creator_diff_clean"] for c in checks)
        row["check"]["over_sample"] = [s for c in checks for s in c["over_sample"]][:5]
        row["check"]["under_sample"] = [s for c in checks for s in c["under_sample"]][:5]
        row["per_connector_user_listing"] = {
            "GET /orgs/{org}/members": row["by_endpoint"].get("GET /orgs/{org}/members", 0) / 10}
        emit(row)
        c = row["check"]
        if (row["errors"] or c["records_missing"] or c["records_stale"] or c["over_granted"] or c["under_granted"]
                or not c["creator_diff_clean"]):
            failures.append(f"{label}: errors={row['errors']} check={c}")
    for w in siblings[1:]:
        await _destroy_sibling(w)
    assert not failures, "\n".join(failures)


async def _sibling(first: World, repo: Any) -> World:  # noqa: ANN401
    """Another connector in the same PipesHub org, on the same simulated GitHub and graph."""
    w = World(first.backend, first.graph, first.gh)
    w.api, w.internet = first.api, first.internet
    w.org_id, w.creator_id, w.users = first.org_id, first.creator_id, first.users
    w.processor.org_id = first.org_id
    now = get_epoch_timestamp_in_ms()
    await first.graph.batch_upsert_nodes(
        [{"id": w.connector_id, "name": "GitHub Teams", "type": Connectors.GITHUB_TEAMS.value,
          "appGroup": "Github", "scope": "team", "isActive": True, "createdBy": first.creator_id,
          "authType": "API_TOKEN", "isConfigured": True, "isAuthenticated": True, "orgId": first.org_id,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.APPS.value)
    w.configure([repo])
    return w


async def _destroy_sibling(w: World) -> None:
    if w.connector is not None:
        await w.connector.cleanup()
    # The org belongs to the first World: delete only this connector's nodes.
    for collection in CollectionNames:
        try:
            docs = await w.graph.get_nodes_by_filters(collection.value, {"connectorId": w.connector_id}) or []
        except Exception:
            continue
        keys = sorted({str(d.get("_key") or d.get("id")) for d in docs if d.get("_key") or d.get("id")})
        if keys:
            await w.graph.delete_nodes_and_edges(keys, collection.value)
    await w.graph.delete_nodes_and_edges([w.connector_id], CollectionNames.APPS.value)



@pytest.mark.parametrize("size", [int(s) for s in os.environ.get("S1_USER_SIZES", "2000,5000,10000").split(",")])
async def test_user_sync_beyond_a_thousand(world: World, backend: str, size: int) -> None:
    """Where the user sync stops being linear: members only (a small repository), first and incremental sync,
    base permission ``read`` so every member is a collaborator of the repository."""
    gh = world.gh
    admin = gh.add_user("admin", "admin@acme.com")
    org = gh.add_org("acme", owners=[admin], base_permission="read", verified_domain=True)
    gh.set_sync_account(admin)
    people_list = [_new_member(gh, org, i) for i in range(size)]
    repo = gh.add_repo(org, "small", files={f"f{i}.py": f"print({i})\n" for i in range(10)})
    teams = _teams(gh, org, people_list, [repo])
    _fill_repo(gh, repo, people_list, issues=10, pulls=5)
    people = emails_of(people_list)
    await add_pipeshub_users(world, list(people))
    world.configure([repo])
    meter = Meter(world)
    failures = []
    for label in ("users_first_sync", "users_incremental"):
        row = await measured(world, meter, label)
        row.update({"size": size, "base": "read", "backend": backend, "teams": len(teams), "issues": 10, "pulls": 5,
                    "files": 10, "outside": 0})
        row["check"] = await check(world, people, [repo], full=False)
        emit(row)
        c = row["check"]
        if (row["errors"] or c["over_granted"] or c["under_granted"] or c["records_missing"] or c["records_stale"]
                or not c["creator_diff_clean"]):
            failures.append(f"{label}: errors={row['errors']} check={c}")
    assert not failures, "\n".join(failures)
