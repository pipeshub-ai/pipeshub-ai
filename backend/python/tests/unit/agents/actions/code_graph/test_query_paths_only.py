"""`query_code_graph` answers "what is in this place", and nothing else.

It previously also took a symbol and returned its edges, which overlapped
`get_neighbour` entirely. In a live trace the agent used it as
`select="...events.py#method:EventProcessor._check_duplicate_by_md5"` with
`depth=0` and got back the address it had just typed -- the only two answers a
symbol select can produce are that echo, or edges, and edges belong elsewhere.
"""
import pytest

from app.agents.actions.code_graph.query import query_code_graph_impl
from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.interface.graph_db_provider import CodeFileInfo

CTX = {"graph_provider": None, "org_id": "org-1", "user_id": "user-1", "connector_id": "conn-1"}


@pytest.fixture
def query_graph() -> object:
    """One source file holding one method — enough to reach `_degrees`."""
    return _one_file_graph("app/events/events.py")


def _one_file_graph(path: str) -> object:
    class _Graph:
        async def get_sync_point(self, *a, **k) -> None:
            return None

        async def get_nodes_by_field_prefix(self, collection, field_name, prefix,
                                            filters=None, limit=None, raise_on_error=False,
                                            return_fields=None) -> list[dict]:
            if collection != CollectionNames.CODE_FILES.value or not path.startswith(prefix):
                return []
            return [{"_key": "rec-1", "filePath": path, "fileRole": "source"}]

        async def get_nodes_by_field_in(self, collection, field_name, field_values,
                                        return_fields=None, raise_on_error=False) -> list[dict]:
            return [{
                "_key": "b1", "id": "b1", "orgId": "org-1", "connectorId": "conn-1",
                "recordId": "rec-1", "qualifiedName": "method:EventProcessor.on_event",
                "kind": "method", "name": "on_event", "startLine": 1, "endLine": 9,
            }]

        async def get_neighbors_for_nodes_by_relationship_types(self, **kwargs) -> list[dict]:
            return [{"anchorKey": "b1", "key": "b2", "collection": "blocks"}]

        async def filter_accessible_record_ids(self, record_ids, *a, **k) -> set:
            return set(record_ids)

        async def check_record_access_with_details(self, *a, **k) -> dict:
            return {"record": {"_key": "rec-1"}}

        async def get_nodes_by_filters(self, collection, filters, return_fields=None,
                                       transaction=None, raise_on_error=False) -> list[dict]:
            return []

        async def get_file_paths_for_records(self, org_id, record_ids, transaction=None,
                                             raise_on_error=False) -> dict:
            return {"rec-1": CodeFileInfo(file_path=path, referenced_names=())}

    return _Graph()


@pytest.fixture
def empty_graph() -> object:
    """A repo the prefix scan finds nothing in."""

    class _Graph:
        async def get_sync_point(self, *a, **k) -> None:
            return None

        async def get_nodes_by_field_prefix(self, **kwargs) -> list[dict]:
            return []

        async def get_nodes_by_field_in(self, **kwargs) -> list[dict]:
            return []

        async def filter_accessible_record_ids(self, record_ids, *a, **k) -> set:
            return set(record_ids)

        async def get_nodes_by_filters(self, **kwargs) -> list[dict]:
            return []

    return _Graph()


@pytest.fixture
def repo_root_graph() -> object:
    """Paths are stored repo-relative, so `backend` carries no slash."""

    paths = ["backend/python/app/events/events.py", "backend/nodejs/apps/src/app.ts"]

    class _Graph:
        async def get_sync_point(self, *a, **k) -> None:
            return None

        async def get_nodes_by_field_prefix(self, collection, field_name, prefix,
                                            filters=None, limit=None, raise_on_error=False,
                                            return_fields=None) -> list[dict]:
            return [{"_key": p, "filePath": p, "fileRole": "source"}
                    for p in paths if p.startswith(prefix)]

        # The listing is gated on the owning records: readable by the caller
        # and in the connector asked for.
        async def filter_accessible_record_ids(self, record_ids: list[str], user_id: str,
                                               org_id: str, **kwargs: object) -> set[str]:
            return set(record_ids) & set(paths)

        async def get_nodes_by_field_in(self, collection: str, field_name: str,
                                        field_values: list[str],
                                        return_fields: list[str] | None = None, raise_on_error=False) -> list[dict]:
            if collection != CollectionNames.RECORDS.value:
                return []
            return [{"_key": p, "orgId": "org-1", "connectorId": "conn-1"}
                    for p in paths if p in set(field_values)]

    return _Graph()


async def _select(select) -> dict:
    return await query_code_graph_impl(**CTX, select=select)


class TestRejectedShapes:
    @pytest.mark.asyncio
    async def test_a_symbol_locator_is_rejected(self) -> None:
        r = await _select("app/events/events.py#method:EventProcessor.on_event")
        assert "read_code" in r["error"] and "get_neighbour" in r["error"], (
            "the error is the only place the agent learns where that job moved"
        )
        assert "nodes" not in r

    @pytest.mark.asyncio
    @pytest.mark.parametrize("select", ["deduplication md5", "function:main"])
    async def test_free_text_is_rejected_without_a_lookup(self, select) -> None:
        """A space or a `:` cannot be a directory, so no graph call is needed --
        `graph_provider` is None here and reaching it would raise."""
        r = await _select(select)
        assert "is not a path" in r["error"]
        assert "knowledge base" in r["error"], "must point at where a path comes from"

    @pytest.mark.asyncio
    async def test_a_bare_name_that_is_no_directory_is_rejected(self, empty_graph) -> None:
        """`stream_record` is shaped exactly like a top-level directory, so the
        listing is what settles it."""
        r = await query_code_graph_impl(
            **{**CTX, "graph_provider": empty_graph}, select="stream_record"
        )
        assert "is not a path" in r["error"]

    @pytest.mark.asyncio
    async def test_empty_select_is_rejected(self) -> None:
        assert "directory or a file path" in (await _select("  "))["error"]


class TestAcceptedShapes:
    """These reach the graph; with no provider they raise rather than reject,
    which is how we tell "accepted" from "refused at the door"."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("select", [
        "backend/python/app/events/",      # directory
        "backend/python/app/events",       # directory, no trailing slash
        "backend/python/app/events.py",    # file
        "backend/python/app/**",           # glob
    ])
    async def test_paths_are_not_rejected(self, select) -> None:
        with pytest.raises(AttributeError):
            await _select(select)

    @pytest.mark.asyncio
    async def test_a_top_level_directory_lists_its_children(self, repo_root_graph) -> None:
        r = await query_code_graph_impl(
            **{**CTX, "graph_provider": repo_root_graph}, select="backend"
        )
        assert r["resolved_as"] == "directory"
        assert [d["select"] for d in r["directories"]] == ["backend/nodejs/", "backend/python/"]


class TestFileSelectRunsEndToEnd:
    """The rejection tests above all return before touching the graph, so they
    passed while `_degrees` raised `NameError: Counter` in production. This one
    walks the whole path."""

    @pytest.mark.asyncio
    async def test_a_file_returns_symbol_addresses_and_no_edges(self, query_graph) -> None:
        r = await query_code_graph_impl(
            graph_provider=query_graph, org_id="org-1", user_id="user-1",
            connector_id="conn-1", select="app/events/events.py",
        )
        assert "error" not in r
        assert r["matches"] == 1
        assert r["nodes"][0]["qualified_name"] == "method:EventProcessor.on_event"
        assert "edges" not in r, "the tool no longer returns relationships"
        assert "get_neighbour" in r["next"], "must say where edge work moved"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["main.go", "Main.java", "lib.rs", "app.rb", "util.c", "setup.py"])
    async def test_a_top_level_file_in_any_indexed_language_is_a_file(self, path) -> None:
        """A slash-free name is a file only by its extension; one the parser
        indexes but this list missed was tried as a directory and refused."""
        r = await query_code_graph_impl(
            graph_provider=_one_file_graph(path), org_id="org-1", user_id="user-1",
            connector_id="conn-1", select=path,
        )
        assert "error" not in r, r.get("error")
        assert r["matches"] == 1


@pytest.mark.asyncio
async def test_edge_parameters_are_gone() -> None:
    """`relations`/`direction`/`depth`/`group_by` moved to get_neighbour; a
    caller still passing them should fail loudly rather than have them ignored."""
    with pytest.raises(TypeError):
        await query_code_graph_impl(**CTX, select="a/b.py", depth=2, relations=["CALLS"])


class TestCappedGlobSteersToTheDirectory:
    """A glob that hit the scan cap returns a slice that reads like an answer.

    Across the traces this was written from, globs were 46.7% of all selects and
    11 of 14 came back capped or empty, while the exact directory listing was
    used once in thirty calls. The `next` line is where that gets corrected.
    """

    @pytest.mark.asyncio
    async def test_next_names_the_directory_and_says_the_result_is_a_sample(
        self, monkeypatch
    ) -> None:
        from app.agents.actions.code_graph import query as q

        monkeypatch.setattr(q, "_SELECT_SCAN_LIMIT", 1)
        r = await query_code_graph_impl(
            **{**CTX, "graph_provider": _CappedGraph()}, select="app/events/**"
        )
        assert r["scan_capped"] is True
        assert "SAMPLE" in r["next"]
        assert "'app/events/'" in r["next"], "must name the exact select to run"

    @pytest.mark.parametrize("select,parent", [
        ("backend/python/app/**", "backend/python/app/"),
        ("backend/**/router.py", "backend/"),
        ("backend/py*/app", "backend/"),
        ("**", "**"),
    ])
    def test_the_named_directory_is_the_globs_own_root(self, select, parent) -> None:
        from app.agents.actions.code_graph.query import _glob_parent

        assert _glob_parent(select) == parent


class _CappedGraph:
    """Two files where the scan only looks at one."""

    async def get_sync_point(self, *a, **k) -> None:
        return None

    async def get_nodes_by_field_prefix(self, collection, field_name, prefix,
                                        filters=None, limit=None, raise_on_error=False,
                                            return_fields=None) -> list[dict]:
        if collection != CollectionNames.CODE_FILES.value:
            return []
        return [{"_key": f"rec-{i}", "filePath": f"app/events/e{i}.py",
                 "fileRole": "source"} for i in range(2)][:limit]

    async def get_nodes_by_field_in(self, collection, field_name, field_values,
                                    return_fields=None, raise_on_error=False) -> list[dict]:
        return [{
            "_key": "b1", "id": "b1", "orgId": "org-1", "connectorId": "conn-1",
            "recordId": "rec-0", "qualifiedName": "function:handle",
            "kind": "function", "name": "handle", "startLine": 1, "endLine": 9,
        }]

    async def get_neighbors_for_nodes_by_relationship_types(self, **kwargs) -> list[dict]:
        return []

    async def filter_accessible_record_ids(self, record_ids, *a, **k) -> set:
        return set(record_ids)

    async def check_record_access_with_details(self, *a, **k) -> dict:
        return {"record": {"_key": "rec-0"}}

    async def get_nodes_by_filters(self, collection, filters, return_fields=None,
                                   transaction=None, raise_on_error=False) -> list[dict]:
        return []

    async def get_file_paths_for_records(self, org_id, record_ids, transaction=None,
                                         raise_on_error=False) -> dict:
        return {f"rec-{i}": CodeFileInfo(file_path=f"app/events/e{i}.py", referenced_names=())
                for i in range(2)}
