"""A connected app limited to some connections reaches nothing outside them on the data explorer and local repos routes.

It reuses the helpers of ``test_data_explorer_routes.py`` and the fixture of ``test_local_repos.py``.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.api.connection_limit import CANNOT_ADD_SOURCE_MESSAGE
from app.api.routes import local_repos
from app.connectors.sources.local_repo import store
from app.core.org_context import OrgContext, set_request_context
from tests.unit.api.routes.test_data_explorer_routes import (
    ADMIN,
    ORG,
    admins,
    client,
    read,
    start,
)
from tests.unit.api.routes.test_local_repos import (
    KEY,
    put_files,
    sha,
    world,  # noqa: F401 - the fixture
)
from tests.unit.modules.data_explorer.fakes import world as graph_world

if TYPE_CHECKING:
    from collections.abc import Callable

LIMIT = {"apps": ["another-app"], "recordGroups": [], "records": []}


# ----------------------------------------------------------------------------------------------- data explorer
LIMITED_ADMIN = {"orgId": ORG, "userId": ADMIN, "isOAuth": True, "oauthScopes": ["data_explorer:read"], "knowledgeLimit": LIMIT}
UNLIMITED_ADMIN = {"orgId": ORG, "userId": ADMIN, "isOAuth": True, "oauthScopes": ["data_explorer:read"]}

READS = [
    ("schema", {}),
    ("search", {"collection": "users"}),
    ("node", {"collection": "records", "id": "r1"}),
    ("expand", {"collection": "records", "id": "r1", "edgeCollection": "permission", "direction": "in"}),
]


@pytest.mark.parametrize(("path", "body"), READS)
def test_a_limited_token_reads_nothing_from_the_explorer(path: str, body: dict) -> None:
    graph = graph_world()
    with admins(ADMIN):
        session = start(client(graph))  # the same admin's session, from the dashboard
        res = read(client(graph, LIMITED_ADMIN), path, body, session)
    assert res.status_code == 403, res.text
    assert graph.calls == []


@pytest.mark.parametrize(("path", "body"), READS)
def test_an_unlimited_token_still_reads_the_explorer(path: str, body: dict) -> None:
    graph = graph_world()
    with admins(ADMIN):
        c = client(graph, UNLIMITED_ADMIN)
        res = read(c, path, body, start(c))
    assert res.status_code == 200, res.text


def test_a_token_whose_limit_names_nothing_reads_nothing_from_the_explorer() -> None:
    graph = graph_world()
    empty = {**UNLIMITED_ADMIN, "knowledgeLimit": {"apps": [], "recordGroups": [], "records": []}}
    with admins(ADMIN):
        res = read(client(graph, empty), "schema", {}, start(client(graph)))
    assert res.status_code == 403, res.text
    assert graph.calls == []


def test_a_limited_token_cannot_start_an_explorer_session() -> None:
    with admins(ADMIN):
        res = client(graph_world(), LIMITED_ADMIN).post("/api/v1/data-explorer/session", json={"reason": "debugging"})
    assert res.status_code == 403, res.text


# ------------------------------------------------------------------------------------------------- local repos
def _limited_client(built, limit: dict) -> TestClient:
    """The same user's personal token, limited to ``limit``, on the state the ``world`` fixture built."""
    app = FastAPI()
    app.state.connector_registry, app.state.graph_provider = built.registry, built.graph

    @app.middleware("http")
    async def identify(request: Request, call_next):  # noqa: ANN202
        request.state.user = {"userId": "u1", "orgId": "org1", "isOAuth": True, "oauthScopes": ["code:read", "code:write"],
                              "knowledgeLimit": limit}
        set_request_context(OrgContext(org_id="org1", user_id="u1", kind="user", source="jwt", request_id="t"))
        return await call_next(request)

    app.include_router(local_repos.router)
    return TestClient(app)


async def _coverage_of(_graph, _user_id, _org_id, limit):  # noqa: ANN202
    # The limit's whole apps, as connection_coverage resolves them against the graph.
    return frozenset(limit.get("apps") or ()), frozenset()


@pytest.fixture
def repo_c1(world):  # noqa: ANN201, F811 - the imported fixture
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}).json()["connectorId"] == "c1"
    with patch("app.api.connection_limit.connection_coverage", _coverage_of):
        yield world


def test_a_limited_token_does_not_list_a_repository_outside_its_limit(repo_c1) -> None:
    res = _limited_client(repo_c1, LIMIT).get("/api/v1/local-repos")
    assert res.status_code == 200, res.text
    assert res.json()["repos"] == []


def test_a_limited_token_reads_a_repository_outside_its_limit_as_absent(repo_c1) -> None:
    c = _limited_client(repo_c1, LIMIT)
    hidden, missing = c.get(f"/api/v1/local-repos/{KEY}"), c.get("/api/v1/local-repos/no-such-repo")
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json())
    assert missing.status_code == 404, missing.text


def test_a_limit_that_names_the_repository_connector_reads_it(repo_c1) -> None:
    c = _limited_client(repo_c1, {**LIMIT, "apps": ["c1"]})
    assert [r["repoKey"] for r in c.get("/api/v1/local-repos").json()["repos"]] == [KEY]
    assert c.get(f"/api/v1/local-repos/{KEY}").status_code == 200


def test_a_limit_that_names_only_part_of_the_repository_connector_does_not_show_it(repo_c1) -> None:
    # The status counts the whole connector, which a limit naming a folder in it could not bound.
    async def part_of_c1(*_a: object) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(), frozenset({"c1"})

    c = _limited_client(repo_c1, {"apps": [], "recordGroups": ["folder-in-c1"], "records": []})
    with patch("app.api.connection_limit.connection_coverage", part_of_c1):
        assert c.get("/api/v1/local-repos").json()["repos"] == []
        assert c.get(f"/api/v1/local-repos/{KEY}").status_code == 404


NO_REPO = "no-such-repo"
REPO_WRITES = [
    ("POST", "/manifest", {"files": [], "complete": True}),
    ("PUT", "/files", {"files": []}),
    ("POST", "/commit", {}),
    ("DELETE", "", None),
]


def _paths_of(key: str) -> list[str]:
    return list(store.Repo("org1", "u1", key).iter_paths())


def _nothing_was_called() -> bool:
    return not (local_repos.delete_connector_instance.await_count or local_repos.update_connector_instance_name.await_count)


@pytest.mark.parametrize(("method", "path", "body"), REPO_WRITES, ids=[f"{m} {p or '/'}" for m, p, _ in REPO_WRITES])
def test_a_limited_token_changes_no_repository_outside_its_limit(repo_c1, method: str, path: str, body: dict | None) -> None:
    put_files(repo_c1, **{"a.py": "x = 1"})
    c = _limited_client(repo_c1, LIMIT)
    hidden, missing = (c.request(method, f"/api/v1/local-repos/{key}{path}", json=body) for key in (KEY, NO_REPO))
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json()) == (404, {"detail": "Repository not found"})
    assert _paths_of(KEY) == ["a.py"] and store.Repo("org1", "u1", KEY).meta()["generation"] == 0
    assert _nothing_was_called() and repo_c1.submitted == []


@pytest.mark.parametrize("repo_json", [None, "{not json"], ids=["no repo.json", "an unreadable repo.json"])
def test_a_limited_token_does_not_delete_a_repository_whose_connector_is_unknown(repo_c1, repo_json: str | None) -> None:
    file = store.Repo("org1", "u1", KEY).dir / "repo.json"
    file.unlink() if repo_json is None else file.write_text(repo_json)
    assert _limited_client(repo_c1, {**LIMIT, "apps": ["c1"]}).delete(f"/api/v1/local-repos/{KEY}").status_code == 404
    assert file.parent.exists()
    assert repo_c1.c.delete(f"/api/v1/local-repos/{KEY}").status_code == 202  # its owner still can


def test_a_limited_token_registers_no_repository_outside_its_limit(repo_c1) -> None:
    toggled = repo_c1.toggle.await_count
    c = _limited_client(repo_c1, LIMIT)
    hidden, new = (c.put(f"/api/v1/local-repos/{key}", json={"name": "renamed"}) for key in (KEY, NO_REPO))
    assert (new.status_code, new.json()) == (403, {"detail": CANNOT_ADD_SOURCE_MESSAGE})
    assert (hidden.status_code, hidden.json()) == (new.status_code, new.json())  # an existing one is not told apart
    assert len(repo_c1.created) == 1 and not store.Repo("org1", "u1", NO_REPO).dir.exists()
    assert store.Repo("org1", "u1", KEY).meta()["name"] == "shop"
    assert repo_c1.toggle.await_count == toggled and _nothing_was_called()


def test_a_limited_token_makes_no_new_connector_for_a_repository_it_names(repo_c1) -> None:
    repo_c1.registry.instances.clear()  # the connector is gone, the repository is not
    refused = _limited_client(repo_c1, {**LIMIT, "apps": ["c1"]}).put(f"/api/v1/local-repos/{KEY}")
    assert (refused.status_code, refused.json()) == (403, {"detail": CANNOT_ADD_SOURCE_MESSAGE})
    assert len(repo_c1.created) == 1


def test_a_limit_that_names_the_repository_connector_changes_it(repo_c1) -> None:
    c, url = _limited_client(repo_c1, {**LIMIT, "apps": ["c1"]}), f"/api/v1/local-repos/{KEY}"
    assert c.put(url, json={"name": "renamed"}).status_code == 200
    for method, path, body in REPO_WRITES:
        res = c.request(method, f"{url}{path}", json=body)
        assert res.status_code in (200, 202), (method, path, res.text)
    local_repos.delete_connector_instance.assert_awaited_once()


# The key is registered again for another connector between a call's check and what it does.
IN_LIMIT = {**LIMIT, "apps": ["c1"]}


def _register_again(world) -> None:  # noqa: F811
    """Another repository, of the connector c2, under KEY."""
    repo = store.Repo("org1", "u1", KEY)
    repo.destroy()
    repo.save_meta(name="other", connectorId="c2")
    world.registry.instances["c2"] = {"createdBy": "u1", "name": "other", "status": None, "isActive": False}


def _after_the_check(monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]) -> None:
    """Run ``then`` once the first check of the call has answered."""
    check, pending = local_repos._outside_limit, [then]

    async def checked(repo: store.Repo, visible: frozenset[str] | None) -> bool:
        outside = await check(repo, visible)
        if pending:
            pending.pop()()
        return outside

    monkeypatch.setattr(local_repos, "_outside_limit", checked)


def _the_other_repository_is_untouched() -> None:
    meta = store.Repo("org1", "u1", KEY).meta()
    assert (meta["name"], meta["connectorId"], meta["generation"]) == ("other", "c2", 0)


def test_a_limited_register_changes_only_the_repository_it_checked(repo_c1, monkeypatch: pytest.MonkeyPatch) -> None:
    toggled = repo_c1.toggle.await_count
    _after_the_check(monkeypatch, lambda: _register_again(repo_c1))
    refused = _limited_client(repo_c1, IN_LIMIT).put(f"/api/v1/local-repos/{KEY}", json={"name": "renamed"})
    assert (refused.status_code, refused.json()) == (403, {"detail": CANNOT_ADD_SOURCE_MESSAGE})
    assert repo_c1.toggle.await_count == toggled and _nothing_was_called()
    _the_other_repository_is_untouched()


def test_a_limited_delete_removes_only_the_repository_it_checked(repo_c1, monkeypatch: pytest.MonkeyPatch) -> None:
    _after_the_check(monkeypatch, lambda: _register_again(repo_c1))
    assert _limited_client(repo_c1, IN_LIMIT).delete(f"/api/v1/local-repos/{KEY}").status_code == 404
    assert _nothing_was_called()
    _the_other_repository_is_untouched()


@pytest.mark.parametrize("limited", [True, False], ids=["limit", "no limit"])
def test_a_delete_leaves_the_files_of_a_repository_registered_while_it_ran(repo_c1, limited: bool) -> None:
    async def deleted(*_a: object) -> None:
        _register_again(repo_c1)

    local_repos.delete_connector_instance.side_effect = deleted
    c = _limited_client(repo_c1, IN_LIMIT) if limited else repo_c1.c
    assert c.delete(f"/api/v1/local-repos/{KEY}").status_code == 202
    assert [call.args[0] for call in local_repos.delete_connector_instance.await_args_list] == ["c1"]
    _the_other_repository_is_untouched()


def test_a_limited_delete_leaves_a_folder_that_names_no_connector_any_more(repo_c1, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = store.Repo("org1", "u1", KEY).dir
    _after_the_check(monkeypatch, (folder / "repo.json").unlink)
    assert _limited_client(repo_c1, IN_LIMIT).delete(f"/api/v1/local-repos/{KEY}").status_code == 404
    assert folder.exists() and _nothing_was_called()


@pytest.mark.parametrize("path", ["", f"/{KEY}"], ids=["list", "status"])
@pytest.mark.parametrize("when", ["after the check", "after the metadata was read"])
def test_a_limited_status_is_only_of_the_repository_it_checked(repo_c1, monkeypatch: pytest.MonkeyPatch, path: str, when: str) -> None:
    if when == "after the check":
        _after_the_check(monkeypatch, lambda: _register_again(repo_c1))
    else:
        count, pending = store.Repo.file_count, [1]

        def counted(repo) -> int:
            if pending:
                pending.pop()
                _register_again(repo_c1)
            return count(repo)

        monkeypatch.setattr(store.Repo, "file_count", counted)
    res = _limited_client(repo_c1, IN_LIMIT).get(f"/api/v1/local-repos{path}")
    assert (res.status_code, res.json()) == ((404, {"detail": "Repository not found"}) if path else (200, {"repos": []}))


@pytest.mark.parametrize("path", ["", f"/{KEY}"], ids=["list", "status"])
def test_a_limited_status_restarts_the_build_of_no_other_repository(repo_c1, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    def with_a_cut_off_build() -> None:
        _register_again(repo_c1)
        other = store.Repo("org1", "u1", KEY)
        other.store([{"path": "b.py", "sha256": sha("y = 2"), "content": "y = 2"}])
        with other._db().tx() as conn:  # what a process that exits during its build leaves
            store.ManifestDB.set_meta(conn, "commit_epoch", 1)
            store.ManifestDB.set_meta(conn, "commit_state", "building")

    started: list[str] = []
    monkeypatch.setattr(store.Repo, "_start_build", lambda repo: started.append(repo.meta()["connectorId"]))
    _after_the_check(monkeypatch, with_a_cut_off_build)
    res = _limited_client(repo_c1, IN_LIMIT).get(f"/api/v1/local-repos{path}")
    assert (res.status_code, res.json()) == ((404, {"detail": "Repository not found"}) if path else (200, {"repos": []}))
    assert started == []
    assert _limited_client(repo_c1, {**IN_LIMIT, "apps": ["c2"]}).get(f"/api/v1/local-repos/{KEY}").status_code == 200
    assert started == ["c2"]


def test_a_rename_is_of_the_repository_and_its_connector_or_of_neither(repo_c1, monkeypatch: pytest.MonkeyPatch) -> None:
    c, url = _limited_client(repo_c1, IN_LIMIT), f"/api/v1/local-repos/{KEY}"
    monkeypatch.setattr(local_repos, "update_connector_instance_name", AsyncMock(side_effect=HTTPException(status_code=409, detail="taken")))
    assert c.put(url, json={"name": "renamed"}).status_code == 409
    assert store.Repo("org1", "u1", KEY).meta()["name"] == "shop"  # so the same request, sent again, renames both
    instance, rename = local_repos._instance, AsyncMock()

    async def then_registered_again(*args: object) -> dict | None:
        found = await instance(*args)
        _register_again(repo_c1)
        return found

    monkeypatch.setattr(local_repos, "update_connector_instance_name", rename)
    monkeypatch.setattr(local_repos, "_instance", then_registered_again)
    assert c.put(url, json={"name": "renamed"}).status_code == 404
    assert rename.await_count == 0
    _the_other_repository_is_untouched()


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/manifest", {"files": [], "complete": True}),
    ("PUT", "/files", {"files": [{"path": "a.py", "sha256": sha("x = 1"), "content": "x = 1"}]}),
    ("POST", "/commit", {"excluded": {"too_large": 1}}),
], ids=["manifest", "files", "commit"])
def test_a_limited_push_changes_only_the_repository_it_checked(
    repo_c1, monkeypatch: pytest.MonkeyPatch, method: str, path: str, body: dict,
) -> None:
    def with_a_file() -> None:
        _register_again(repo_c1)
        store.Repo("org1", "u1", KEY).store([{"path": "b.py", "sha256": sha("y = 2"), "content": "y = 2"}])

    _after_the_check(monkeypatch, with_a_file)
    res = _limited_client(repo_c1, IN_LIMIT).request(method, f"/api/v1/local-repos/{KEY}{path}", json=body)
    assert (res.status_code, res.json()) == (404, {"detail": "Repository not found"})
    assert _paths_of(KEY) == ["b.py"] and repo_c1.submitted == []
    assert store.Repo("org1", "u1", KEY).commit_status()["epoch"] == 0
    assert "clientExcluded" not in store.Repo("org1", "u1", KEY).meta()
    _the_other_repository_is_untouched()


@pytest.mark.parametrize("change", ["counts of a commit", "name"])
def test_a_limited_metadata_write_reaches_only_the_repository_it_checked(repo_c1, change: str) -> None:
    repo = store.Repo("org1", "u1", KEY)
    incarnation = repo.ensure_incarnation() if change == "counts of a commit" else None
    repo.save_meta(connectorId="c2")  # the same folder, registered for a new connector
    assert not repo.update_meta(incarnation=incarnation, only_connector_id="c1", name="mine")
    assert repo.meta()["name"] == "shop"
    assert repo.update_meta(incarnation=incarnation, only_connector_id="c2", name="mine")


def test_a_kick_stamps_only_the_repository_of_the_connector_it_started(repo_c1) -> None:
    repo = store.Repo("org1", "u1", KEY)
    asyncio.run(local_repos._kick_org("org1", repo_c1.graph, repo, "c1"))
    assert repo.meta()["kickedAt"] > 0
    _register_again(repo_c1)
    asyncio.run(local_repos._kick_org("org1", repo_c1.graph, repo, "c1"))  # a status that read the repository before it was replaced
    assert {spec.connector_id for spec in repo_c1.submitted} == {"c1"}
    assert "kickedAt" not in repo.meta()
    _the_other_repository_is_untouched()
