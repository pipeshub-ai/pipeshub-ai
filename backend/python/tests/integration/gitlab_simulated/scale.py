"""A deterministic GitLab world at three sizes, for the scale cases of ``test_gitlab_sim_scale.py``.

``build(gl, size, seed)`` fills one simulated GitLab with one project (a connector syncs one project) and what
surrounds it: ancestor groups, many members, issues, merge requests with notes, a large code tree and uploads.
Everything that varies (names, which members hide their email, which issues are confidential, which paths carry
special characters) comes from ``random.Random(seed)``, so a seed names one world, and ``ScaleWorld.digest()`` is
a hash of it that a run reports beside its numbers so a later run can tell it measured the same thing.

A full sync costs about 0.14 s a record against a simulator, which sets the sizes: S is a small team (200
issues, 40 merge requests); M is a full sync of 2,500 issues whose listing cap the test lowers to 1,000, so the
issue listing still runs past the cap; L is read by listings only (members, issues, one 11,000-commit merge
request: no notes, no code walk) with the shapes that break at that size: 500 pages of members, 100,000 issues
past the cap, an 11,000-commit merge request.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from typing import Any

from tests.integration.gitlab_simulated.glsim.model import (
    Commit,
    Group,
    Issue,
    Membership,
    MergeRequest,
    Note,
    Project,
    User,
    World,
)

PAGE = 100

# The runs each size measures: the names a budget in ``scale/budgets.json`` may use, and the numbers it may limit.
RUN_LABELS: dict[str, set[str]] = {"S": {"full", "incremental"}, "M": {"full", "incremental"},
                                   "L": {"issues", "mr_commits", "members_fast"}}
BUDGET_KEYS = {"calls", "wall_s", "longest_op_s", "connector_s"}


@dataclass(frozen=True)
class Shape:
    members: int
    hidden_email: int          # members whose public email is hidden
    ancestors: int             # ancestor groups above the project's group
    issues: int
    confidential_percent: int
    mrs: int
    biggest_mr_commits: int
    notes_per_item: int
    files: int
    special_paths: int
    uploads: int


SHAPES: dict[str, Shape] = {
    "S": Shape(100, 86, 2, 200, 5, 40, 150, 3, 300, 10, 20),
    "M": Shape(2_000, 1_720, 5, 2_500, 5, 500, 1_000, 2, 1_000, 50, 50),
    "L": Shape(50_000, 43_000, 20, 100_000, 5, 20_000, 11_000, 0, 2_000, 100, 1_000),
}

_SPECIAL = [" ", "#", "%", "+", "é", "日本", "(", ")", "&", "=", "'", "@"]
_WORDS = ["login", "export", "search", "cache", "billing", "upload", "report", "queue", "sync", "index",
          "token", "email", "timeout", "retry", "audit", "folder", "mobile", "theme", "import", "webhook"]


def pages(count: int) -> int:
    return -(-count // PAGE)


@dataclass
class ScaleWorld:
    size: str
    seed: int
    shape: Shape
    admin: User
    group: Group
    project: Project
    members: list[User] = field(default_factory=list)
    special_paths: list[str] = field(default_factory=list)
    upload_links: list[str] = field(default_factory=list)
    _digest: str = ""

    def digest(self) -> str:
        return self._digest

    def counts(self) -> dict[str, int]:
        p = self.project
        return {"members": len(self.members), "issues": len(p.issues), "mrs": len(p.mrs),
                "files": len(p.tree()), "uploads": len(p.uploads),
                "biggest_mr_commits": max((len(m.commits) for m in p.mrs.values()), default=0)}


def _title(rng: random.Random, n: int) -> str:
    return f"{rng.choice(_WORDS)} {rng.choice(_WORDS)} fails on step {n}"


def build(gl: World, size: str, seed: int, domain: str = "scale.example") -> ScaleWorld:
    shape = SHAPES[size.upper()]
    rng = random.Random(seed)
    hasher = hashlib.sha256()

    def note(*parts: Any) -> None:  # noqa: ANN401
        hasher.update("\x1f".join(str(x) for x in parts).encode() + b"\n")

    note(size.upper(), seed)
    admin = gl.add_user("admin", f"admin@{domain}")
    gl.set_sync_account(admin)
    parent: Group | None = None
    for depth in range(shape.ancestors + 1):
        parent = gl.add_group(f"team{depth}", parent=parent, members={admin: 50} if depth == 0 else None)
    assert parent is not None
    project = gl.add_project(parent, "app", members={}, files={"README.md": "# app\n"})

    members: list[User] = []
    hidden = set(rng.sample(range(shape.members), shape.hidden_email))
    for n in range(shape.members):
        name = f"user{n:05d}"
        user = gl.add_user(name, f"{name}@{domain}", public_email="" if n in hidden else f"{name}@{domain}")
        project.members[user.id] = Membership(rng.choice((10, 15, 20, 30, 40)))
        members.append(user)
        note("member", name, n in hidden, project.members[user.id].access_level)
    authors = [m for m in members if project.members[m.id].access_level >= 20] or members

    # The code tree: one commit, 100 files to a folder, some paths with characters that need encoding.
    tree: dict[str, str | bytes] = {"README.md": "# app\n"}
    special: list[str] = []
    for n in range(shape.files):
        tree[f"src/pkg{n // PAGE:04d}/mod{n:06d}.py"] = f"def f{n}():\n    return {n}\n"
    for n in range(shape.special_paths):
        path = f"docs/odd{n:04d}{rng.choice(_SPECIAL)}{rng.choice(_SPECIAL)}name.md"
        tree[path] = f"# odd {n}\n"
        special.append(path)
    head = gl.commit(project, tree, message="the code")
    for path in sorted(tree):  # paths and contents
        note("file", path, hashlib.sha256(tree[path].encode() if isinstance(tree[path], str) else tree[path]).hexdigest())
    shared_tree = head.tree

    # Uploads, each linked from one of the first issues.
    links = []
    for n in range(shape.uploads):
        data = f"upload {seed} {n}\n".encode()
        links.append(gl.add_upload(project, f"file{n:04d}.txt", data))
        note("upload", n, hashlib.sha256(data).hexdigest())

    def noted(item: Any, count: int) -> None:  # noqa: ANN401
        for k in range(count):
            t = gl.clock.tick()
            text, who = f"comment {k}: {rng.choice(_WORDS)}", rng.choice(authors)
            item.notes.append(Note(gl.next_id(), text, who, t, t))
            note("note", getattr(item, "iid", 0), k, text, who.username)

    # Issues and MRs are built directly: ``add_issue`` looks up the next iid by scanning, quadratic at 100k.
    for n in range(1, shape.issues + 1):
        t = gl.clock.tick()
        confidential = rng.randrange(100) < shape.confidential_percent
        body = f"details {n}"
        if n <= len(links):
            body += f" see [file]({links[n - 1]})"
        issue = Issue(gl.next_id(), n, project, _title(rng, n), body, rng.choice(authors), t, t,
                      state=rng.choice(("opened", "opened", "closed")), confidential=confidential)
        noted(issue, shape.notes_per_item)
        project.issues[n] = issue
        note("issue", n, issue.title, issue.description, issue.author.username,
             issue.state, confidential, len(issue.notes))

    biggest = shape.biggest_mr_commits
    for n in range(1, shape.mrs + 1):
        t = gl.clock.tick()
        count = biggest if n == 1 else 1
        shas = [hashlib.sha1(f"mr{project.id}:{n}:{k}".encode()).hexdigest() for k in range(count)]
        title = _title(rng, n)
        for k, sha in enumerate(shas):
            project.commits[sha] = Commit(sha, shared_tree, [], t, f"{title}\n\ncommit {k}")
        mr = MergeRequest(gl.next_id(), n, project, title, f"change {n}", rng.choice(authors), t, t,
                          sha=shas[0], commits=shas)
        noted(mr, shape.notes_per_item)
        project.mrs[n] = mr
        note("mr", n, title, mr.description, mr.author.username, count, len(mr.notes))

    world = ScaleWorld(size.upper(), seed, shape, admin, parent, project, members, special, links)
    world._digest = hasher.hexdigest()[:16]
    return world


# --------------------------------------------------------------------------- measuring a run

class Measurement:
    """What one stretch of a sync cost: requests per route, wall time, the longest single GitLab operation
    the connector waited on, and memory.

    ``simulator_s`` is the time the simulator spent on the requests (GitLab's modelled page time, its own work
    included) and ``connector_s`` the rest of the wall time: the connector's own time, for a read that makes one
    request at a time (with requests in parallel the sum can pass the wall time, and ``connector_s`` is 0).

    Memory is the process's peak resident size (it includes the simulator's own world, so the growth over
    ``rss_before_mb`` is the number to compare) and, when ``trace`` is set, the Python allocator's peak
    (``tracemalloc`` slows a run by half or more, so it is off unless ``GITLAB_SCALE_TRACE=1``).
    """

    def __init__(self, gl: World, label: str, *, trace: bool = False) -> None:
        self.gl, self.label, self.trace = gl, label, trace
        self.result: dict[str, Any] = {}
        self._ops: list[float] = []
        self._patch: Any = None

    def __enter__(self) -> Measurement:
        import resource
        import time

        from app.connectors.sources.gitlab import runtime

        self._since = len(self.gl.calls)
        self._rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        original = runtime.RuntimeHelper._execute_gitlab_op
        ops = self._ops

        async def timed(helper: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            started = time.monotonic()
            try:
                return await original(helper, *args, **kwargs)
            finally:
                ops.append(time.monotonic() - started)

        self._patch = (runtime.RuntimeHelper, original)
        runtime.RuntimeHelper._execute_gitlab_op = timed
        if self.trace:
            import tracemalloc

            tracemalloc.start()
        self._t0 = time.monotonic()
        return self

    def __exit__(self, *exc: object) -> None:
        import resource
        import time

        wall = time.monotonic() - self._t0
        cls, original = self._patch
        cls._execute_gitlab_op = original
        calls = self.gl.calls[self._since:]
        by_route: dict[str, int] = {}
        for c in calls:
            route = f"{c.method} {re.sub(r'/repository/files/.+$', '/repository/files/:path', re.sub(r'/uploads/[^/]+/[^/]+$', '/uploads/:secret/:file', re.sub(r'/groups/[^/]+', '/groups/:path', c.resource)))}"
            by_route[route] = by_route.get(route, 0) + 1
        out: dict[str, Any] = {
            "label": self.label, "wall_s": round(wall, 2), "calls": len(calls),
            "simulator_s": round(sum(c.served_s for c in calls), 2),
            "connector_s": round(max(0.0, wall - sum(c.served_s for c in calls)), 2),
            "calls_by_route": dict(sorted(by_route.items(), key=lambda kv: -kv[1])),
            "longest_op_s": round(max(self._ops, default=0.0), 3), "ops": len(self._ops),
            "rss_before_mb": round(self._rss_before),
            "rss_peak_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
        }
        if self.trace:
            import tracemalloc

            out["traced_peak_mb"] = round(tracemalloc.get_traced_memory()[1] / 1e6, 1)
            tracemalloc.stop()
        self.result = out
