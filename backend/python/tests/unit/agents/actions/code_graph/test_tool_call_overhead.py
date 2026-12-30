"""What one MCP code tool call costs the graph before the tool runs.

Resolving the repo name (record groups, repo names, an access sample) is the same on every call by the same
caller; with a permission-epoch store registered, a repeated call reads only the live connector list again.
"""
import inspect
import os
import sys
from collections import Counter

import pytest

from .test_external_access import MAIN, Repos, _client

_REPOS_PY = os.path.join("code_graph", "repos.py")


def _from_resolution() -> bool:
    """True when a function of repos.py (other than the live connector list) made the read."""
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code.co_filename.endswith(_REPOS_PY):
            return frame.f_code.co_name != "_code_connectors"
        frame = frame.f_back
    return False


class Counting(Repos):
    """Repos that counts every awaited graph method by name, and apart the ones repo resolution made."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.calls: Counter[str] = Counter()
        self.resolution: Counter[str] = Counter()

    def __getattribute__(self, name):  # noqa: ANN204
        attr = super().__getattribute__(name)
        if not name.startswith("_") and inspect.iscoroutinefunction(attr):
            calls = super().__getattribute__("calls")
            resolution = super().__getattribute__("resolution")

            async def counted(*a, **k):  # noqa: ANN202
                calls[name] += 1
                if _from_resolution():
                    resolution[name] += 1
                return await attr(*a, **k)
            return counted
        return attr


class Epochs:
    """A permission-epoch store nobody moves."""

    async def bump(self, keys) -> None: ...

    async def retire(self, keys, ttl_s) -> None: ...

    async def values(self, keys) -> list[int]:
        return [0 for _ in keys]


@pytest.fixture
def epochs():  # noqa: ANN201
    from app.services.cache import invalidation_hooks
    invalidation_hooks.init_permission_epochs(Epochs())
    yield
    invalidation_hooks.reset_permission_epochs()


@pytest.fixture
def blobs(monkeypatch) -> None:
    from app.api.routes import code_graph as routes

    from .test_repo_identity import BLOBS
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: BLOBS)


def _per_call(graph: Counting, client, n: int, path: str, body: dict) -> list[tuple[Counter[str], Counter[str]]]:
    """(every read, the reads repo resolution made) of each of `n` identical calls."""
    out = []
    for _ in range(n):
        graph.calls.clear()
        graph.resolution.clear()
        res = client.post(path, json=body)
        assert res.status_code == 200, res.text
        out.append((Counter(graph.calls), Counter(graph.resolution)))
    return out


def test_report_reads_per_tool_call(blobs, epochs, capsys) -> None:
    """Not an assertion: prints the per-call read counts for the evidence file."""
    graph = Counting()
    client = _client(graph)
    for path, body in (
        ("/api/v1/code-graph/read", {"repo": "acme/admin", "file_path": MAIN}),
        ("/api/v1/code-graph/outline", {"repo": "acme/admin", "file_path": MAIN}),
        ("/api/v1/code-graph/neighbours", {"repo": "acme/admin", "file_path": MAIN,
                                           "qualified_name": "function:create_app"}),
    ):
        for i, (c, res) in enumerate(_per_call(graph, client, 3, path, body), 1):
            with capsys.disabled():
                print(f"{path} call {i}: total={sum(c.values())} resolution={dict(res)} all={dict(sorted(c.items()))}")


def test_a_repeated_call_does_not_resolve_the_repo_again(blobs, epochs) -> None:
    """Call 2 reads the connector list (live by design) and nothing else to resolve the repo."""
    graph = Counting()
    client = _client(graph)
    body = {"repo": "acme/admin", "file_path": MAIN}
    (first, first_res), (second, second_res) = _per_call(graph, client, 2, "/api/v1/code-graph/read", body)
    assert first_res["sample_record_ids_in_group"] and first_res["get_nodes_by_field_in"], first_res
    assert first["get_user_connector_instances"] == second["get_user_connector_instances"] == 1
    assert not second_res, f"second identical call re-resolved the repo: {dict(second_res)}"
    # What the tool reads for its answer is unchanged: only resolution got cheaper.
    assert second == first - first_res - Counter(get_document=1), (first, second)


def test_without_an_epoch_store_every_call_resolves_again(blobs) -> None:
    graph = Counting()
    client = _client(graph)
    body = {"repo": "acme/admin", "file_path": MAIN}
    (_, first_res), (_, second_res) = _per_call(graph, client, 2, "/api/v1/code-graph/read", body)
    assert second_res == first_res and second_res["sample_record_ids_in_group"] == 1
