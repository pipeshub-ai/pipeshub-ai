"""A graph store outage is a 503 + Retry-After, never "you have no repos".

The fake answers a failed read the way the real providers do (Neo4j, ArangoDB and PostgreSQL alike): the soft default
(``[]``) unless the caller passed ``raise_on_error=True``. ``sample_record_ids_in_group`` has no flag; on Neo4j and
ArangoDB it is the interface default over ``get_records_by_record_group``, which answers ``[]`` on a failed read.
The access check raises ``PermissionVerificationUnavailableError`` whatever the flag, as the real one does.
"""
import json
import logging

import pytest

from app.agents.actions.code_graph import code_graph
from app.agents.actions.code_graph.repos import list_code_repos
from app.api.routes import code_graph as routes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.agents.qna.helpers import clean_tool_result
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from tests.support.log_capture import assert_text_free, failure_line

from .conftest import ORG, USER
from .test_external_access import Repos, _client
from .test_repo_identity import BLOBS, MAIN

SECRET = "bolt://neo4j:7687 refused for user secret-driver-text"


class LikeRealStore(Repos):
    """``Repos`` whose store can go down, answering a failed read as the real providers do."""

    down_reads: frozenset[str] = frozenset()  # which reads fail; "*" is every read

    def _fails(self, name: str) -> bool:
        return "*" in self.down_reads or name in self.down_reads

    async def get_user_connector_instances(self, collection, user_id, org_id, team_scope, personal_scope,
                                           transaction=None, *, apply_access_limit=False, raise_on_error=False) -> list[dict]:
        if self._fails("get_user_connector_instances"):
            if raise_on_error:
                raise ConnectionError(SECRET)
            return []  # neo4j_provider.py / arango_http_provider.py: log, return []; postgres @_soft(list, flag=True)
        return await super().get_user_connector_instances(collection, user_id, org_id, team_scope, personal_scope)

    async def sample_record_ids_in_group(self, record_group_id, connector_id, org_id, record_type, limit) -> list[str]:
        if self._fails("sample_record_ids_in_group"):
            # Neo4j and ArangoDB run the interface default, over get_records_by_record_group.
            return await IGraphDBProvider.sample_record_ids_in_group(
                self, record_group_id, connector_id, org_id, record_type, limit)
        return await super().sample_record_ids_in_group(record_group_id, connector_id, org_id, record_type, limit)

    async def get_records_by_record_group(self, *a, raise_on_error=False, **k) -> list:
        if self._fails("sample_record_ids_in_group"):
            if raise_on_error:
                raise ConnectionError(SECRET)
            return []  # neo4j_provider.py / arango_http_provider.py: log, return []
        raise AssertionError("only the sample default reads this")

    async def get_nodes_by_field_in(self, *a, raise_on_error=False, **k) -> list:
        if self._fails("get_nodes_by_field_in"):
            if raise_on_error:
                raise ConnectionError(SECRET)
            return []
        return await super().get_nodes_by_field_in(*a, raise_on_error=raise_on_error, **k)

    async def filter_accessible_record_ids(self, record_ids, user_id, org_id, **k) -> object:
        if self._fails("filter_accessible_record_ids"):
            raise PermissionVerificationUnavailableError()
        return await super().filter_accessible_record_ids(record_ids, user_id, org_id, **k)


def _down(*reads: str) -> LikeRealStore:
    graph = LikeRealStore()
    graph.down_reads = frozenset(reads or ("*",))
    return graph


def _is_try_again(res) -> None:
    assert res.status_code == 503, (res.status_code, res.text)
    assert res.headers.get("Retry-After") == "5"
    assert res.json() == {"error": "graph unavailable"}


def test_the_fake_serves_when_the_store_is_up() -> None:
    assert [r["repo"] for r in _client(LikeRealStore()).get("/api/v1/code-graph/repos").json()["repos"]] == [
        "acme/admin", "acme/shop"]


async def test_a_connector_list_that_could_not_be_read_raises_not_no_repos() -> None:
    with pytest.raises(ConnectionError):
        await list_code_repos(_down(), ORG, USER)


def test_repos_is_a_503_with_retry_after_when_the_store_is_down(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _is_try_again(_client(_down()).get("/api/v1/code-graph/repos"))
    assert_text_free(caplog.records, SECRET)
    # An outage is logged once, by class (unavailable: WARNING), without the driver's text.
    failure_line(caplog.records, "code_graph.repo_listing_failed", "unavailable", logging.WARNING, SECRET,
                 handler="_code_repos")


def test_only_a_503_carries_retry_after() -> None:
    up = _client(LikeRealStore())
    listed = up.get("/api/v1/code-graph/repos")
    missing = up.post("/api/v1/code-graph/read", json={"repo": "acme/nowhere", "file_path": MAIN})
    assert (listed.status_code, missing.status_code) == (200, 404)
    assert "Retry-After" not in listed.headers and "Retry-After" not in missing.headers


@pytest.mark.parametrize(("path", "body"), [
    ("read", {"repo": "acme/shop", "file_path": MAIN}),
    ("outline", {"repo": "acme/shop", "file_path": MAIN}),
    ("query", {"repo": "acme/shop", "select": "functions"}),
    ("search", {"repo": "acme/shop", "pattern": "main"}),
    ("entry-points", {"repo": "acme/shop"}),
    ("neighbours", {"repo": "acme/shop", "file_path": MAIN}),
    ("impact", {"repo": "acme/shop", "file_path": MAIN}),
    ("history", {"repo": "acme/shop", "file_path": MAIN}),
])
def test_a_tool_is_a_503_with_retry_after_not_no_repo_you_can_read(path: str, body: dict, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _is_try_again(_client(_down()).post(f"/api/v1/code-graph/{path}", json=body))
    assert_text_free(caplog.records, SECRET)


def test_an_access_sample_that_could_not_be_read_is_a_503_not_a_shorter_list() -> None:
    """Connectors and groups read fine; only the per-repo sample fails, as one timed-out query would."""
    _is_try_again(_client(_down("sample_record_ids_in_group")).get("/api/v1/code-graph/repos"))
    _is_try_again(_client(_down("sample_record_ids_in_group")).post(
        "/api/v1/code-graph/read", json={"repo": "acme/shop", "file_path": MAIN}))



def test_a_toolset_that_could_not_be_built_is_a_text_free_503(monkeypatch, caplog) -> None:
    """The repo resolves; building the tool's store client fails (the route's own tool-call catch)."""
    caplog.set_level(logging.DEBUG)

    def unavailable(**_) -> None:
        raise ConnectionError(SECRET)

    monkeypatch.setattr(routes, "BlobStorage", unavailable)
    _is_try_again(_client(LikeRealStore()).post("/api/v1/code-graph/read", json={"repo": "acme/shop", "file_path": MAIN}))
    failure_line(caplog.records, "code_graph.tool_call_failed", "unavailable", logging.WARNING, SECRET)


def _tool_body_raises(monkeypatch, exc: Exception) -> None:
    async def read_code_impl(*_a, **_k) -> None:
        raise exc

    monkeypatch.setattr(routes, "BlobStorage", lambda **_: BLOBS)
    monkeypatch.setattr(code_graph, "read_code_impl", read_code_impl)


def test_an_outage_after_the_repo_resolved_is_a_503_with_retry_after(monkeypatch, caplog) -> None:
    """The repo resolves; the tool's own read fails as a stopped store does."""
    caplog.set_level(logging.DEBUG)
    _tool_body_raises(monkeypatch, ConnectionError(SECRET))
    res = _client(LikeRealStore()).post("/api/v1/code-graph/read", json={"repo": "acme/shop", "file_path": MAIN})
    assert (res.status_code, res.headers.get("Retry-After")) == (503, "5"), res.text
    assert res.json()["error"].startswith("Failed to read the code (error id ")
    assert "_unavailable" not in res.text
    fields = failure_line(caplog.records, "code_graph.tool_failed", "unavailable", logging.WARNING, SECRET)
    assert fields["tool"] == "read_code" and res.json()["error"].endswith(f"(error id {fields['error_id']})")


def test_a_bug_after_the_repo_resolved_stays_a_200_error_without_retry_after(monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _tool_body_raises(monkeypatch, ValueError(SECRET))
    res = _client(LikeRealStore()).post("/api/v1/code-graph/read", json={"repo": "acme/shop", "file_path": MAIN})
    assert res.status_code == 200 and "Retry-After" not in res.headers, res.text
    assert res.json()["error"].startswith("Failed to read the code (error id ")
    failure_line(caplog.records, "code_graph.tool_failed", "internal", logging.ERROR, SECRET)


async def test_the_model_reads_the_same_error_on_an_outage(monkeypatch) -> None:
    """The retry marker is for the HTTP route; the agent's cleaned result carries only the error."""
    _tool_body_raises(monkeypatch, ConnectionError(SECRET))
    graph = LikeRealStore()
    repo = next(r for r in await list_code_repos(graph, ORG, USER) if r.name == "acme/shop")
    ok, raw = await routes._toolset(_Logs(), graph, ORG, USER, repo).read_code(
        connector_id=repo.connector_id, file_path=MAIN, repo=repo.group_id)
    assert not ok and json.loads(raw)["_unavailable"] is True
    cleaned = json.loads(clean_tool_result(raw))
    assert list(cleaned) == ["error"] and cleaned["error"].startswith("Failed to read the code (error id ")


class _Logs:
    def logger(self) -> logging.Logger:
        return logging.getLogger("outage-test")

    def config_service(self) -> None:
        return None
