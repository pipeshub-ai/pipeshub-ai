"""The harness lets the connector reach the simulator's loopback address and nothing else on loopback, scales its
world and its budgets together, and guards the CI legs that run the scale worlds.

Most of it needs no graph store. The CI legs select tests with ``-k <store>``, which matches ids: the file name
here carries ``harness``, and each leg also selects ``harness`` (for the other store's id excluded), so these run too.
"""

import http.server
import json
import pathlib
import re
import threading
from collections.abc import Iterator

import pytest
import requests
import yaml

from app.sources.client.http.address_guard import (
    AddressGuardAdapter,
    AddressNotAllowedError,
    guarded_async_client,
)
from tests.integration.gitlab_simulated import scale
from tests.integration.gitlab_simulated.glsim.model import Behaviour
from tests.integration.gitlab_simulated.glsim.model import World as GitLabWorld
from tests.integration.gitlab_simulated.glsim.server import HOST
from tests.integration.gitlab_simulated.helpers import allow_the_simulator

_WORKFLOW = pathlib.Path(__file__).resolve().parents[5] / ".github" / "workflows" / "backend-matrix.yml"

# Loopback in other spellings: IPv4-mapped, 6to4 (2002:7f00:1::/48) and Teredo, whose client
# field is 127.0.0.1 stored inverted (0x80fffffe).
_LOOPBACK_IN_DISGUISE = ["[::ffff:127.0.0.1]", "[2002:7f00:1::1]", "[2001:0:808:808::80ff:fffe]", "localhost", "127.0.0.2"]


@pytest.fixture
def simulator_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer((HOST, 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    allow_the_simulator(monkeypatch)
    yield f"http://{HOST}:{server.server_port}"
    server.shutdown()


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.mount("http://", AddressGuardAdapter())
    return session


async def test_the_simulator_is_reached_through_the_guard(simulator_url: str) -> None:
    assert _session().get(f"{simulator_url}/api/v4/version").status_code == 200
    async with guarded_async_client() as client:
        assert (await client.get(f"{simulator_url}/api/v4/version")).status_code == 200


@pytest.mark.parametrize("host", _LOOPBACK_IN_DISGUISE)
async def test_loopback_in_any_other_spelling_stays_refused(simulator_url: str, host: str) -> None:
    port = simulator_url.rsplit(":", 1)[1]
    url = f"http://{host}:{port}/api/v4/version"
    with pytest.raises(AddressNotAllowedError):
        _session().get(url)
    async with guarded_async_client() as client:
        with pytest.raises(AddressNotAllowedError):
            await client.get(url)


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data/", "http://[fd00:ec2::254]/"])
async def test_cloud_metadata_stays_refused(simulator_url: str, url: str) -> None:
    del simulator_url
    with pytest.raises(AddressNotAllowedError):
        _session().get(url)


def test_the_schema_check_takes_an_integer_group_parent_id_and_rejects_a_string() -> None:
    """A subgroup's ``parent_id`` is an integer on a real GitLab; the vendor spec says string."""
    from tests.integration.gitlab_simulated.glsim import spec

    schema = spec.response_schema("/api/v4/groups/{id}")
    base = spec.make("API_Entities_GroupDetail", id=2, name="n", path="n", full_path="a/n", parent_id=1)
    assert spec.validate(schema, base) == []
    assert spec.validate(schema, {**base, "parent_id": "1"})


def test_the_spec_supplement_gives_no_key_twice() -> None:
    """A second entry for a key would silently replace the first override."""
    from tests.integration.gitlab_simulated.glsim import spec

    json.loads((spec.ROOT / "supplement.json").read_text(), object_pairs_hook=spec._unique_keys)
    with pytest.raises(ValueError, match="twice"):
        json.loads('{"a": {"b": 1}, "a": {"b": 2}}', object_pairs_hook=spec._unique_keys)


def _workflow() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _legs() -> list[dict]:
    return [leg for leg in _workflow()["jobs"]["backend"]["strategy"]["matrix"]["include"] if leg.get("suite") == "gitlab"]


# The markers a leg's ``marks`` may name.
_MARKERS = {"gitlab_scale_s", "gitlab_scale_m", "gitlab_scale_l"}
_KINDS = {"plain": set(), "s": {"gitlab_scale_s"}, "m": {"gitlab_scale_m"}, "l": {"gitlab_scale_l"}}


def _selected(marks: str, carried: set[str]) -> bool:
    """Whether pytest's own ``-m`` expression selects a test carrying ``carried``."""
    from _pytest.mark.expression import Expression

    return Expression.compile(f"integration and not redis_restart and ({marks})" if marks else "integration").evaluate(
        lambda name, **_kw: name == "integration" or name in carried)


def _legs_selection(leg: dict, size: str = "m") -> set[str]:
    marks = f"gitlab_scale_{size}" if leg.get("scale") else leg.get("marks", "")
    names = set(re.findall(r"[A-Za-z_]\w*", marks)) - {"and", "or", "not"}
    assert names <= _MARKERS, f"leg {leg} names a marker that does not exist: {names - _MARKERS}"
    return {kind for kind, carried in _KINDS.items() if _selected(marks, carried | {"integration"})}


def test_every_scale_size_has_a_ci_leg() -> None:
    """A size no leg selects is a size that is not measured: the guard reads the workflow and asks pytest's own
    expression parser what each leg selects (a substring match would accept a mistyped marker)."""
    legs = _legs()
    assert legs, "no gitlab leg in backend-matrix.yml"
    stores = {"neo4j": "neo4j", "arangodb": "arango"}
    for leg in legs:
        assert "gitlab_simulated" in leg["tests"]
        assert leg["select"].startswith(stores[leg["backend"]]), f"leg {leg} starts one store and selects the other"
    by = {(leg["backend"], bool(leg.get("scale"))): leg for leg in legs}
    assert len(by) == len(legs), "two legs with the same store and kind"
    # S on Neo4j only (the scale baselines are Neo4j's); M and L only in the scale leg.
    assert _legs_selection(by[("neo4j", False)]) == {"plain", "s"}
    assert _legs_selection(by[("arangodb", False)]) == {"plain"}
    scaled = by[("neo4j", True)]
    assert _legs_selection(scaled, "m") == {"m"} and _legs_selection(scaled, "l") == {"l"}


def test_the_weekly_cron_runs_the_large_world_and_nothing_else() -> None:
    workflow = _workflow()
    crons = [entry["cron"] for entry in workflow[True]["schedule"]]  # YAML reads the key ``on`` as True
    env = workflow["jobs"]["backend"]["env"]
    weekly = re.search(r"github\.event\.schedule == '([^']+)' && 'l'", env["SCALE_SIZE"])
    assert weekly, env["SCALE_SIZE"]
    assert weekly.group(1) in crons, f"SCALE_SIZE compares with {weekly.group(1)!r}, which is not a cron ({crons})"
    assert len(crons) == 2 and all(re.fullmatch(r"\S+( \S+){4}", c) for c in crons)
    assert f"github.event.schedule == '{weekly.group(1)}'" in env["SUITE_RUNS"], "the other legs still run on the weekly cron"
    assert f"github.event.schedule != '{weekly.group(1)}'" in workflow["jobs"]["storage"]["if"], "storage still runs weekly"
    assert env["MARKS"] and "gitlab_scale_$SCALE_SIZE" in _WORKFLOW.read_text(encoding="utf-8")
    nightly = next(c for c in crons if c != weekly.group(1))
    assert nightly.split()[2:] == ["*", "*", "*"], f"the nightly cron {nightly!r} skips days: M is not run every night"


class _Ctx(dict):
    """A GitHub expression context: a property that is not set is null."""

    def __getattr__(self, name: str) -> object:
        return self.get(name)


def _suite_runs(event: str, schedule: str | None, scale: bool) -> str:
    """The backend job's ``SUITE_RUNS`` for one event and leg; ``changes`` stands for the pr-changes output."""
    expr = re.fullmatch(r"\s*\$\{\{(.*)\}\}\s*", _workflow()["jobs"]["backend"]["env"]["SUITE_RUNS"], re.S).group(1)
    expr = expr.replace("needs.changes.outputs[format('matrix_{0}', matrix.suite)]", "'changes'")
    # shortcut: maps &&, || and ! onto Python's and/or/not (same truthiness, same value returned); Python's `not`
    # binds looser than `==`, which no clause here depends on. Write a real parser if the expression grows one.
    py = re.sub(r"!(?!=)", " not ", expr.replace("&&", " and ").replace("||", " or "))
    ctx = {"github": _Ctx(event_name=event, event=_Ctx(schedule=schedule)), "matrix": _Ctx(scale=scale or None)}
    return eval(py, {"__builtins__": {}}, ctx)  # the repository's own workflow file, not outside input


def test_the_scale_leg_never_runs_on_a_pull_request() -> None:
    """Evaluates ``SUITE_RUNS`` for every event and leg: the scale leg (an M sync, 12-15 minutes) must stay off
    pull requests, and the weekly cron must start it alone."""
    workflow = _workflow()
    assert set(workflow[True]) == {"pull_request", "schedule", "workflow_dispatch"}, "a new event: add it below"
    weekly = re.search(r"github\.event\.schedule == '([^']+)' && 'l'", workflow["jobs"]["backend"]["env"]["SCALE_SIZE"]).group(1)
    nightly = next(entry["cron"] for entry in workflow[True]["schedule"] if entry["cron"] != weekly)
    expected = {  # (event, schedule): (scale leg, every other leg)
        ("pull_request", None): ("false", "changes"),
        ("schedule", nightly): ("changes", "changes"),
        ("schedule", weekly): ("changes", "false"),
        ("workflow_dispatch", None): ("changes", "changes"),
    }
    for (event, schedule), (scale_leg, other) in expected.items():
        assert _suite_runs(event, schedule, True) == scale_leg, f"scale leg on {event} {schedule or ''}"
        assert _suite_runs(event, schedule, False) == other, f"other legs on {event} {schedule or ''}"


def test_every_budget_names_a_run_and_a_number() -> None:
    budgets = json.loads((pathlib.Path(__file__).parent / "scale" / "budgets.json").read_text())
    assert set(budgets) <= set(scale.RUN_LABELS)
    for size, runs in budgets.items():
        assert set(runs) <= scale.RUN_LABELS[size], f"{size}: budget for a run nobody measures: {set(runs) - scale.RUN_LABELS[size]}"
        for label, limits in runs.items():
            assert limits and set(limits) <= scale.BUDGET_KEYS, f"{size} {label}: {limits}"


def test_the_scale_world_is_deterministic_and_matches_its_table() -> None:
    sizes = {"S": scale.SHAPES["S"], "M": scale.SHAPES["M"], "L": scale.SHAPES["L"]}
    assert (sizes["S"].members, sizes["S"].issues, sizes["S"].files, sizes["S"].biggest_mr_commits) == (100, 200, 300, 150)
    assert (sizes["M"].members, sizes["M"].issues, sizes["M"].files) == (2000, 2500, 1000)
    assert (sizes["L"].members, sizes["L"].issues, sizes["L"].biggest_mr_commits) == (50000, 100000, 11000)
    assert sizes["L"].issues > Behaviour().x_total_cap and sizes["L"].biggest_mr_commits > Behaviour().x_total_cap
    assert scale.pages(sizes["L"].members) == 500 and scale.pages(sizes["S"].files) == 3


def test_a_scale_world_has_one_digest_per_seed() -> None:
    first = scale.build(GitLabWorld(), "S", 7)
    again = scale.build(GitLabWorld(), "S", 7)
    other = scale.build(GitLabWorld(), "S", 8)
    assert first.digest() == again.digest() != other.digest()
    c = first.counts()
    shape = first.shape
    assert (c["members"], c["issues"], c["mrs"], c["uploads"], c["biggest_mr_commits"]) == (
        shape.members, shape.issues, shape.mrs, shape.uploads, shape.biggest_mr_commits)
    assert c["files"] == 1 + shape.files + shape.special_paths
    assert sum(1 for m in first.members if not m.public_email) == shape.hidden_email
    assert sum(i.confidential for i in first.project.issues.values()) > 0


@pytest.mark.gitlab_scale_m
def test_the_medium_world_is_deterministic() -> None:
    assert scale.build(GitLabWorld(), "M", 7).digest() == scale.build(GitLabWorld(), "M", 7).digest()


@pytest.mark.gitlab_scale_l
def test_the_large_world_is_deterministic() -> None:
    assert scale.build(GitLabWorld(), "L", 7).digest() == scale.build(GitLabWorld(), "L", 7).digest()


def test_latency_and_budgets_scale_together(monkeypatch: pytest.MonkeyPatch, scaled_budgets) -> None:
    """A 0.6 s page on a 300 s operation is a 6 ms page on a 3 s one: the ratio is the real one."""
    import time

    from app.connectors.sources.gitlab import constants, runtime

    scaled = scaled_budgets(0.01)
    assert scaled["_GITLAB_OP_DEFAULT_TIMEOUT_SECONDS"] == pytest.approx(3.0)
    assert runtime._GITLAB_OP_DEFAULT_TIMEOUT_SECONDS == pytest.approx(3.0)
    assert constants._GITLAB_OP_DEFAULT_TIMEOUT_SECONDS == pytest.approx(3.0)
    assert runtime._GITLAB_PAGE_BATCH_TIMEOUT_SECONDS == pytest.approx(3.0)
    behaviour = Behaviour(latency_s={r"/members/all$": 0.006})
    assert behaviour.latency_for("/api/v4/projects/1/members/all") == 0.006
    assert behaviour.latency_for("/api/v4/projects/1/issues") == 0.0
    # And the server really holds the request that long.
    gl = GitLabWorld(behaviour)
    admin = gl.add_user("admin", "admin@example.com")
    token = gl.set_sync_account(admin)
    group = gl.add_group("g", members={admin: 50})
    project = gl.add_project(group, "p")
    from tests.integration.gitlab_simulated.glsim.server import Server

    server = Server(gl)
    server.start()
    try:
        allow_the_simulator(monkeypatch)
        session = requests.Session()
        session.trust_env = False
        started = time.monotonic()
        for page in range(10):
            reply = session.get(f"{gl.base_url}/api/v4/projects/{project.id}/members/all", params={"page": page + 1},
                                headers={"PRIVATE-TOKEN": token.value}, timeout=10)
            assert reply.status_code == 200
        assert time.monotonic() - started >= 0.06
        assert all(c.served_s >= 0.006 for c in gl.calls[-10:])
        # The simulator's own work counts toward the page time: 20 ms of work in a 50 ms page is a 50 ms page.
        # On the server's own clock (only its sleeps and the work below move it), so a late thread cannot fail it.
        from tests.integration.gitlab_simulated.glsim import server as server_module

        class Clock:
            now, slept = 0.0, []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.slept.append(seconds)
                self.now += seconds

        clock = Clock()
        monkeypatch.setattr(server_module, "time", clock)
        gl.behaviour.latency_s = {r"/members/all$": 0.05}
        dispatch = server._dispatch

        def slow(*args: object) -> object:
            clock.now += 0.02
            return dispatch(*args)

        monkeypatch.setattr(server, "_dispatch", slow)
        for _ in range(3):
            session.get(f"{gl.base_url}/api/v4/projects/{project.id}/members/all",
                        headers={"PRIVATE-TOKEN": token.value}, timeout=10)
        assert [c.served_s for c in gl.calls[-3:]] == pytest.approx([0.05] * 3)
        assert clock.slept == pytest.approx([0.03] * 3)
    finally:
        server.stop()


def test_a_reader_off_the_server_thread_sees_live_member_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server keeps a project's member rows for the request it answers; a test's oracle reading them on
    another thread during that request gets the live rows, not the request's snapshot."""
    from tests.integration.gitlab_simulated.glsim.server import Server

    allow_the_simulator(monkeypatch)
    gl = GitLabWorld(Behaviour())
    admin = gl.add_user("admin", "admin@example.com")
    token = gl.set_sync_account(admin)
    bob = gl.add_user("bob", "bob@example.com")
    project = gl.add_project(gl.add_group("g", members={admin: 50}), "p", members={bob: 30})
    server = Server(gl)
    inside, release = threading.Event(), threading.Event()
    dispatch = server._dispatch

    def held(*args: object) -> object:
        try:
            return dispatch(*args)
        finally:
            inside.set()
            release.wait(5)

    monkeypatch.setattr(server, "_dispatch", held)
    server.start()
    session = requests.Session()
    session.trust_env = False
    reader = threading.Thread(target=lambda: session.get(
        f"{gl.base_url}/api/v4/projects/{project.id}/members/all", headers={"PRIVATE-TOKEN": token.value}, timeout=10))
    reader.start()
    try:
        assert inside.wait(5)
        assert gl.row_cache is None  # this thread has no request
        del project.members[bob.id]
        assert bob.id not in gl.project_member_rows(project)
    finally:
        release.set()
        reader.join(5)
        server.stop()
