"""Code tools give a file's or a pull request's link by the record-link rule: a GitLab link spells the group path, so
it is the record's own page; a link the record hides is not given; a GitHub link is kept, with its line anchor."""
import pytest

from app.agents.actions.code_graph.history import history_impl
from app.agents.actions.code_graph.read import read_code_impl

from .conftest import CONN, ORG, USER, FakeGraphProvider
from .test_history import _graph as _pr_graph
from .test_read_code import _blob

pytestmark = pytest.mark.asyncio

GITLAB_FILE = "https://gitlab.example/hidden-group/sub/shop/-/blob/abc123/src/b.py"
GITHUB_FILE = "https://github.com/acme/shop/blob/abc123/src/b.py"


def _file_graph(connector: str, link: str, hide: object = None) -> FakeGraphProvider:
    graph = FakeGraphProvider()
    graph.records["rec-b"].update(connectorName=connector, webUrl=link, hideWeburl=hide)
    return graph


async def _read(graph: FakeGraphProvider, **kwargs) -> dict:
    return await read_code_impl(graph_provider=graph, connector_id=CONN, blob_store=_blob(), org_id=ORG,
                                user_id=USER, file_path="src/b.py", **kwargs)


@pytest.mark.parametrize("kwargs", [{"qualified_name": "function:target"}, {"lines": "1-2"}])
@pytest.mark.parametrize(("connector", "link", "hide", "expected"), [
    ("GITLAB", GITLAB_FILE, None, "/record/rec-b"),
    ("NEW_CONNECTOR", GITLAB_FILE, None, "/record/rec-b"),
    ("GITLAB", GITLAB_FILE, True, None),
    ("GITHUB", GITHUB_FILE, True, None),
])
async def test_a_read_gives_the_files_link_as_its_reader_may_see_it(kwargs, connector, link, hide, expected) -> None:
    out = await _read(_file_graph(connector, link, hide), **kwargs)
    assert "error" not in out
    assert out.get("web_url") == expected
    assert "hidden-group" not in str(out)


async def test_a_kept_github_link_still_cites_the_lines_read() -> None:
    graph = _file_graph("GITHUB", GITHUB_FILE)
    graph.app_types[CONN] = "GitHub"
    out = await _read(graph, qualified_name="function:target")
    assert out["web_url"].startswith(f"{GITHUB_FILE}#L1-L")


async def _history(graph) -> dict:
    return await history_impl(graph_provider=graph, connector_id=CONN, org_id=ORG, user_id=USER, file_path="src/b.py")


async def test_a_gitlab_merge_request_and_a_hidden_ticket_link_follow_the_rule() -> None:
    graph = _pr_graph()
    graph.records["pr-old"].update(connectorName="GITLAB", webUrl="https://gitlab.example/hidden-group/shop/-/merge_requests/1")
    graph.records["PA-7"]["hideWeburl"] = True
    out = await _history(graph)
    rows = {r["title"]: r for r in out["pull_requests"]}
    assert rows["Fix target"]["url"] == "/record/pr-old"
    assert rows["PA-7: speed up target"]["tickets"][0]["url"] is None
    assert "hidden-group" not in str(out)


async def test_a_gitlab_file_of_a_gitlab_app_still_gives_the_records_page() -> None:
    """The record's name matches its app, so only the source allowlists decide (the cases above use another app, which
    the name check alone refuses)."""
    graph = _file_graph("GITLAB", GITLAB_FILE)
    graph.app_types[CONN] = "GitLab"
    out = await _read(graph, lines="1-2")
    assert out.get("web_url") == "/record/rec-b" and "hidden-group" not in str(out)
