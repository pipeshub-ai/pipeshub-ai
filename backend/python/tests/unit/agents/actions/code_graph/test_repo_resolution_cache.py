"""The repo-resolution cache: checked against the permission epochs before every use, never past its limit."""
import pytest

from app.agents.actions.code_graph import repo_cache
from app.agents.actions.code_graph.repos import list_code_repos, matching_code_repos
from app.services.cache import invalidation_hooks
from app.services.permissions.epochs import connector_epoch_key, principal_epoch_key

from .conftest import CONN, ORG, USER
from .test_external_access import LIMITED, MAIN, Repos, _client, _limit_admits
from .test_tool_call_overhead import Counting

OTHER = "user-2"


class Epochs:
    def __init__(self) -> None:
        self.v: dict[str, int] = {}
        self.broken = False
        self.reads = 0

    async def bump(self, keys) -> None:
        for k in keys:
            self.v[k] = self.v.get(k, 0) + 1

    async def retire(self, keys, ttl_s) -> None:
        await self.bump(keys)

    async def values(self, keys):  # noqa: ANN201
        self.reads += 1
        if self.broken:
            raise ConnectionError("down")
        return [self.v.get(k, 0) for k in keys]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class AnyUser(Counting):
    """Every user sees the connectors; only `allow_user` may read records."""

    async def get_user_connector_instances(self, collection, user_id, org_id, team_scope, personal_scope):  # noqa: ANN201
        return self.instances


@pytest.fixture
def env(monkeypatch):  # noqa: ANN201
    epochs, clock = Epochs(), Clock()
    invalidation_hooks.init_permission_epochs(epochs)
    monkeypatch.setattr(repo_cache.CACHE, "clock", clock)
    yield epochs, clock
    invalidation_hooks.reset_permission_epochs()


async def _names(graph, user=USER, org=ORG, repo="acme/admin"):  # noqa: ANN202
    return [r.name for r in await matching_code_repos(graph, org, user, repo)]


async def test_a_repeated_resolution_reads_only_the_live_connector_list(env) -> None:
    graph = AnyUser()
    assert await _names(graph) == ["acme/admin"]
    graph.calls.clear()
    assert await _names(graph) == ["acme/admin"]
    assert graph.calls["get_user_connector_instances"] == 1
    assert graph.calls["sample_record_ids_in_group"] == 0
    assert graph.calls["get_nodes_by_field_in"] == 0
    assert graph.calls["filter_accessible_record_ids"] == 0


async def test_a_revoke_with_a_connector_bump_takes_effect_on_the_next_call(env) -> None:
    epochs, _ = env
    graph = AnyUser()
    assert await _names(graph) == ["acme/admin"]
    graph.deny_records.add("rec-admin")
    await epochs.bump([connector_epoch_key(ORG, CONN)])
    assert await _names(graph) == []


async def test_a_principal_bump_rechecks_the_verdict_not_the_groups(env) -> None:
    epochs, _ = env
    graph = AnyUser()
    await _names(graph)
    graph.deny_records.add("rec-admin")
    await epochs.bump([principal_epoch_key(ORG, USER)])
    graph.calls.clear()
    assert await _names(graph) == []
    assert graph.calls["sample_record_ids_in_group"] == 1
    assert graph.calls["get_nodes_by_field_in"] == 0


async def test_a_revoke_no_epoch_saw_lasts_at_most_the_ttl(env) -> None:
    _, clock = env
    graph = AnyUser()
    await _names(graph)
    graph.deny_records.add("rec-admin")
    clock.t += repo_cache.TTL_S - 1
    assert await _names(graph) == ["acme/admin"]
    clock.t += 1
    assert await _names(graph) == []


async def test_a_denied_verdict_is_not_kept_past_the_ttl(env) -> None:
    _, clock = env
    graph = AnyUser(deny={"rec-admin"})
    assert await _names(graph) == []
    graph.deny_records.clear()
    clock.t += repo_cache.TTL_S
    assert await _names(graph) == ["acme/admin"]


async def test_one_users_verdict_never_answers_for_another(env) -> None:
    graph = AnyUser()
    assert await _names(graph) == ["acme/admin"]
    assert await _names(graph, user=OTHER) == []


async def test_one_orgs_groups_never_answer_for_another(env) -> None:
    graph = AnyUser()
    assert await _names(graph) == ["acme/admin"]
    assert await _names(graph, org="org-2") == []


async def test_an_unreadable_epoch_store_means_no_cache(env) -> None:
    epochs, _ = env
    epochs.broken = True
    graph = AnyUser()
    await _names(graph)
    graph.calls.clear()
    assert await _names(graph) == ["acme/admin"]
    assert graph.calls["sample_record_ids_in_group"] == 1


async def test_a_bump_during_the_load_is_not_hidden_by_the_entry_it_stored(env) -> None:
    epochs, _ = env
    graph = AnyUser()
    check = graph.filter_accessible_record_ids

    async def revoking(*a, **k):  # noqa: ANN202
        out = await check(*a, **k)   # answered before the revoke: the old answer
        graph.deny_records.add("rec-admin")
        await epochs.bump([connector_epoch_key(ORG, CONN)])
        return out
    graph.filter_accessible_record_ids = revoking
    assert await _names(graph) == ["acme/admin"]
    graph.filter_accessible_record_ids = check
    assert await _names(graph) == []


async def test_a_failed_local_bump_turns_the_cache_off_for_a_ttl(env, monkeypatch) -> None:
    _, clock = env
    graph = AnyUser()
    await _names(graph)
    monkeypatch.setitem(invalidation_hooks._epoch_failures, "count", 1)
    graph.deny_records.add("rec-admin")
    assert await _names(graph) == []
    clock.t += repo_cache.TTL_S - 1
    graph.deny_records.clear()
    graph.calls.clear()
    await _names(graph)
    assert graph.calls["sample_record_ids_in_group"] == 1


async def test_a_graph_failure_is_not_cached(env) -> None:
    graph = AnyUser()
    sample = graph.sample_record_ids_in_group

    async def down(*a, **k):  # noqa: ANN202
        raise ConnectionError("graph down")
    graph.sample_record_ids_in_group = down
    with pytest.raises(ConnectionError):
        await _names(graph)
    graph.sample_record_ids_in_group = sample
    assert await _names(graph) == ["acme/admin"]


async def test_the_caps_bound_verdicts_and_the_repos_held(env, monkeypatch) -> None:
    graph = AnyUser()
    await list_code_repos(graph, ORG, USER)
    held = len(repo_cache.CACHE._groups.rows[(ORG, CONN)][2])
    assert held > 1 and len(repo_cache.CACHE._verdicts.rows) == held
    monkeypatch.setattr(repo_cache, "MAX_VERDICTS", 1)
    monkeypatch.setattr(repo_cache, "MAX_REPOS", held - 1)
    repo_cache.CACHE.reset()
    await list_code_repos(graph, ORG, USER)
    assert len(repo_cache.CACHE._verdicts.rows) == 1
    assert not repo_cache.CACHE._groups.rows  # one connector's list larger than the cap is not kept
    assert repo_cache.CACHE._groups.held == 0


def test_lru_counts_what_it_holds_and_drops_the_oldest() -> None:
    lru = repo_cache._Lru(3, len)
    lru.put(("a",), (1,), 0.0, [1, 2])
    lru.put(("a",), (2,), 0.0, [1])  # a replaced entry stops counting
    lru.put(("b",), (1,), 0.0, [1, 2])
    assert lru.held == 3 and list(lru.rows) == [("a",), ("b",)]
    lru.put(("c",), (1,), 0.0, [1])
    assert list(lru.rows) == [("b",), ("c",)] and lru.held == 3


@pytest.mark.parametrize(("raw", "ttl"), [("30", 30.0), ("3600", 30.0), ("5", 5.0), ("-1", 0.0), ("junk", 30.0)])
def test_the_limit_is_never_past_30_seconds(raw, ttl, monkeypatch) -> None:
    monkeypatch.setenv("CODE_REPO_CACHE_TTL_S", raw)
    assert repo_cache._ttl() == ttl


async def test_an_entry_started_before_a_slow_load_expires_from_that_start(env) -> None:
    _, clock = env
    graph = AnyUser()
    check = graph.filter_accessible_record_ids

    async def slow(*a, **k):  # noqa: ANN202
        clock.t += repo_cache.TTL_S - 1  # the load itself takes almost the whole limit
        return await check(*a, **k)
    graph.filter_accessible_record_ids = slow
    assert await _names(graph) == ["acme/admin"]
    graph.filter_accessible_record_ids = check
    graph.deny_records.add("rec-admin")
    clock.t += 1
    assert await _names(graph) == []


def test_a_connected_apps_limit_is_checked_live_after_an_unlimited_call(env, monkeypatch) -> None:
    from app.api.routes import code_graph as routes

    from .test_repo_identity import BLOBS
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: BLOBS)
    _limit_admits(monkeypatch, "g-shop-code")
    graph = Repos()
    body = {"repo": "acme/admin", "file_path": MAIN}
    assert _client(graph).post("/api/v1/code-graph/read", json=body).status_code == 200
    assert _client(graph, user=LIMITED).post("/api/v1/code-graph/read", json=body).status_code == 404


def test_repos_route_reuses_verdicts_on_the_second_listing(env) -> None:
    graph = Counting()
    client = _client(graph)
    first = client.get("/api/v1/code-graph/repos").json()["repos"]
    graph.calls.clear()
    assert client.get("/api/v1/code-graph/repos").json()["repos"] == first
    assert graph.calls["sample_record_ids_in_group"] == 0


def test_repos_route_with_unreadable_build_states_reports_every_repo_unknown() -> None:
    class Down(Repos):
        async def get_nodes_by_field_in(self, collection, *a, **k):  # noqa: ANN202
            if collection == "syncPoints":
                raise ConnectionError("down")
            return await super().get_nodes_by_field_in(collection, *a, **k)
    repos = _client(Down()).get("/api/v1/code-graph/repos").json()["repos"]
    assert sorted(r["repo"] for r in repos) == ["acme/admin", "acme/shop"]
    assert {r["graph_status"] for r in repos} == {"unknown"}


def test_a_503_carries_retry_after() -> None:
    class Broken(Repos):
        async def get_user_connector_instances(self, *a, **k):  # noqa: ANN202
            raise RuntimeError("down")
    res = _client(Broken()).get("/api/v1/code-graph/repos")
    assert res.status_code == 503 and res.headers.get("Retry-After") == "5"
    res = _client(Broken()).post("/api/v1/code-graph/read", json={"repo": "acme/admin", "file_path": MAIN})
    assert res.status_code == 503 and res.headers.get("Retry-After") == "5"


async def test_read_many_keeps_only_the_callers_org() -> None:
    from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for

    class G:
        async def get_nodes_by_field_in(self, **k):  # noqa: ANN202
            key = sync_point_key_for("g1")
            return [{"orgId": "org-2", "syncPointKey": key, "edgeBuildStatus": "failed", "edgeBuildLastError": "theirs"},
                    {"orgId": ORG, "syncPointKey": key, "lastEdgeBuildAt": 5}]
    states = await BuildStateStore(G()).read_many(ORG, ["g1"])
    assert states["g1"].last_build == 5 and not states["g1"].last_error


async def test_a_zero_ttl_turns_the_cache_off(env, monkeypatch) -> None:
    monkeypatch.setattr(repo_cache, "TTL_S", 0)
    graph = AnyUser()
    await _names(graph)
    graph.calls.clear()
    await _names(graph)
    assert graph.calls["sample_record_ids_in_group"] == 1
    assert env[0].reads == 0  # off means not even the epoch read


async def test_a_verdict_is_kept_per_organisation_even_for_the_same_ids(env) -> None:
    """Group ids are global today; the key does not rely on it."""
    stamps = {connector_epoch_key(o, CONN): 0 for o in (ORG, "org-2")} | {
        principal_epoch_key(o, USER): 0 for o in (ORG, "org-2")}

    async def yes() -> bool:
        return True

    async def no() -> bool:
        return False
    assert await repo_cache.CACHE.readable(ORG, USER, CONN, "g1", stamps, yes) is True
    assert await repo_cache.CACHE.readable("org-2", USER, CONN, "g1", stamps, no) is False
