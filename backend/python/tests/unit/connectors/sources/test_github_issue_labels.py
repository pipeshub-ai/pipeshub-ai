"""GitHub issue labels as catalog attributes: the map, the paged definitions pass, values from the issue listing, the
personal connector's wiring, the declaration, and a guard that the engine names no GitHub.

The adapter's shared checks (complete definitions, renames, coverage, hidden twin on the catalog and index documents)
run in ``tests/unit/connectors/attributes`` through its conformance case.
"""

from __future__ import annotations

import ast
import inspect
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsUnreadable,
    source_field_id,
)
from app.connectors.core.interfaces.connector.declaration import ConnectorDeclaration
from app.connectors.sources.github import issue_labels
from app.connectors.sources.github.connector import (
    GithubConnector,
    GitHubPersonalIssuesSync,
    GitHubPersonalProjectsSync,
)
from app.connectors.sources.github.declaration import GITHUB_DECLARATION
from app.connectors.sources.github.issue_labels import (
    ALIAS,
    KIND,
    LABELS_PAGE_SIZE,
    SOURCE,
    LabelsUnread,
    issue_record,
    read_repository_labels,
    repository_definition,
)
from app.connectors.sources.github.label_attributes import LabelAttributes
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.models import entities
from app.models.entities import TicketRecord
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.sources.client.github.github import GitHubClient, GitHubClientViaToken
from app.sources.external.github.github_async import GitHubAsyncDataSource
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    make_repo,
    ok_response,
)

pytestmark = pytest.mark.anyio

CONNECTOR = "github-personal-1"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _label(label_id: int, name: str) -> dict[str, Any]:
    return {"id": label_id, "node_id": f"LA_{label_id}", "name": name, "color": "ededed", "default": False}


def _kit() -> AttributeKit:
    return issue_labels.attribute_kit_for(CONNECTOR, "GITHUB")


# ---------------------------------------------------------------- the map


def test_a_repository_s_labels_are_one_many_valued_enum_keyed_by_the_repository_id() -> None:
    found = _kit().definitions([repository_definition(
        901, "acme/api", [_label(12, "needs triage"), _label(11, "bug")], shown_to_every_reader=True)])
    (d,) = found.definitions
    assert d.key == f"{CONNECTOR}/{KIND}:901"
    assert source_field_id(d) == "901"
    assert d.type is AttributeType.ENUM and d.cardinality is Cardinality.MANY
    assert d.label == "Labels (acme/api)" and d.aliases == (ALIAS,)
    # The label's id is stored; its name is shown, in the source's order.
    assert d.enum_values == (("12", "needs triage"), ("11", "bug"))
    assert d.enum_options_named("bug") == ["11"]
    assert d.visibility is Visibility.RECORD


def test_a_repository_and_label_rename_keeps_the_key_and_the_stored_option() -> None:
    before = _kit().definitions([repository_definition(901, "acme/api", [_label(11, "bug")], shown_to_every_reader=True)])
    after = _kit().definitions([repository_definition(901, "acme/api-v2", [_label(11, "defect")],
                                                      shown_to_every_reader=True)])
    assert [d.key for d in before.definitions] == [d.key for d in after.definitions]
    assert after.definitions[0].enum_values == (("11", "defect"),)
    assert after.definitions[0].enum_options_named("defect") == ["11"]


@pytest.mark.parametrize("shown", [False, None, "true", 1])
def test_a_repository_not_said_to_be_shown_to_every_reader_fails_closed(shown: object) -> None:
    raw = {**repository_definition(901, "acme/api", [_label(11, "bug")], shown_to_every_reader=True),
           "shown_to_every_reader": shown}
    (d,) = _kit().definitions([raw]).definitions
    assert d.visibility is Visibility.RESTRICTED and d.fails_closed


def test_a_removed_label_leaves_the_options_and_the_issue_keeps_its_id() -> None:
    """The kit on main has no deprecation: a removed label is dropped from the options, and an issue that still holds
    it keeps the id it holds until the issue changes."""
    before = _kit().definitions([repository_definition(901, "a/b", [_label(11, "bug"), _label(12, "old")],
                                                       shown_to_every_reader=True)])
    after = _kit().definitions([repository_definition(901, "a/b", [_label(11, "bug")], shown_to_every_reader=True)])
    assert [d.key for d in before.definitions] == [d.key for d in after.definitions]
    assert after.definitions[0].enum_values == (("11", "bug"),)
    values = _kit().values(issue_record(901, {"labels": [_label(12, "old")]}), after.fetched)
    assert values == {f"{CONNECTOR}/{KIND}:901": ["12"]}


def test_repositories_are_ordered_by_id_so_a_new_one_never_pushes_out_a_kept_one() -> None:
    defs = [repository_definition(i, f"o/r{i}", [], shown_to_every_reader=True) for i in (30, 4, 200)]
    found = _kit().definitions(defs, max_fetched=2)
    assert list(found.fetched) == ["4", "30"]
    later = _kit().definitions([*defs, repository_definition(999, "o/new", [], shown_to_every_reader=True)],
                               max_fetched=2)
    assert list(later.fetched) == ["4", "30"]


def test_more_repositories_than_the_bound_are_counted_not_dropped_silently() -> None:
    defs = [repository_definition(i, f"o/r{i}", [], shown_to_every_reader=True) for i in range(1, 6)]
    found = _kit().definitions(defs, max_definitions=3)
    assert len(found.definitions) == 3 and found.left_out == 2


# ---------------------------------------------------------------- values


def test_values_come_from_the_issue_listing_payload() -> None:
    found = _kit().definitions([repository_definition(901, "a/b", [_label(11, "bug"), _label(13, "P1")],
                                                      shown_to_every_reader=True)])
    key = f"{CONNECTOR}/{KIND}:901"
    assert _kit().values(issue_record(901, {"labels": [_label(11, "bug"), _label(13, "P1")]}), found.fetched) == {
        key: ["11", "13"]}
    # No labels clears what the record held; another repository's issue holds nothing of this one.
    assert _kit().values(issue_record(901, {"labels": []}), found.fetched) == {}
    assert _kit().values(issue_record(901, {}), found.fetched) == {}
    assert _kit().values(issue_record(902, {"labels": [_label(11, "bug")]}), found.fetched) == {}


# ---------------------------------------------------------------- the paged definitions pass


def _page(items: list[Any], *, more: bool) -> MagicMock:
    res = ok_response(items)
    res.has_next_page = more
    return res


async def test_every_page_of_labels_is_read_with_no_cap() -> None:
    pages = {1: [_label(i, f"l{i}") for i in range(LABELS_PAGE_SIZE)],
             2: [_label(1000 + i, f"m{i}") for i in range(LABELS_PAGE_SIZE)],
             3: [_label(5000, "last")]}
    asked: list[int] = []

    async def page(n: int) -> MagicMock:
        asked.append(n)
        return _page([SimpleNamespace(_rawData=x) for x in pages[n]], more=n < 3)

    labels = await read_repository_labels(page)
    assert asked == [1, 2, 3]
    assert len(labels) == 2 * LABELS_PAGE_SIZE + 1 and labels[-1]["name"] == "last"


async def test_the_next_link_not_the_page_size_decides_whether_to_read_on() -> None:
    """GitHub documents ``Link: rel="next"`` as the sign of a further page, so a short page that links one is read on
    and a full page that links none is the last."""
    asked: list[int] = []

    async def page(n: int) -> MagicMock:
        asked.append(n)
        if n == 1:
            return _page([_label(1, "a")], more=True)
        return _page([_label(i, f"l{i}") for i in range(10, 10 + LABELS_PAGE_SIZE)], more=False)

    assert len(await read_repository_labels(page)) == 1 + LABELS_PAGE_SIZE
    assert asked == [1, 2]


async def test_a_page_that_failed_refuses_the_whole_list() -> None:
    async def page(n: int) -> MagicMock:
        return _page([_label(i, "x") for i in range(LABELS_PAGE_SIZE)], more=True) if n == 1 else failed_response("boom", 502)

    with pytest.raises(LabelsUnread):
        await read_repository_labels(page)


async def test_a_page_of_non_objects_refuses_the_whole_list() -> None:
    async def page(_: int) -> MagicMock:
        return ok_response([_label(1, "x"), "not a label"])

    with pytest.raises(DefinitionsUnreadable):
        await read_repository_labels(page)


# ---------------------------------------------------------------- one run's pass in the connector


def _connector() -> MagicMock:
    c = make_mock_connector()
    c.connector_id = CONNECTOR
    c.connector_name = "GITHUB"
    c.config_service = InMemoryConfigService()
    c.repo_scope.hides_by_grants = False  # as the personal connector sets it
    return c


def _labels_by_repo(by_repo: dict[str, Any]) -> AsyncMock:
    async def ds_call(method: object, owner: str, name: str, **kwargs: Any) -> MagicMock:  # noqa: ANN401
        return by_repo[name] if kwargs["page"] == 1 else ok_response([])

    return AsyncMock(side_effect=ds_call)


async def _catalog_keys(c: MagicMock) -> list[str]:
    return sorted(d.key for d in await GenerationalCatalogStore(c.config_service).load("org-1"))


async def test_one_pass_reads_every_repository_and_saves_the_catalog_once() -> None:
    c = _connector()
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")]), "web": ok_response([])})
    labels = LabelAttributes(c)

    await labels.load([make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")], complete=True)

    assert labels.attempted and labels.found is not None
    assert await _catalog_keys(c) == [f"{CONNECTOR}/{KIND}:901", f"{CONNECTOR}/{KIND}:902"]
    assert c.runtime.ds_call.await_count == 2
    assert all(call.args[0] is c.data_source.list_labels for call in c.runtime.ds_call.await_args_list)


async def test_a_repository_with_issues_off_is_not_read() -> None:
    c = _connector()
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})
    off = make_repo(repo_id=903, name="off")
    off.has_issues = False

    await LabelAttributes(c).load([make_repo(repo_id=901, name="api"), off], complete=True)

    assert await _catalog_keys(c) == [f"{CONNECTOR}/{KIND}:901"]


@pytest.mark.parametrize("why", ["scope_incomplete", "repo_failed", "repo_malformed"])
async def test_a_short_pass_saves_nothing_and_leaves_the_stored_catalog(why: str) -> None:
    c = _connector()
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")]), "web": ok_response([])})
    repos = [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]
    await LabelAttributes(c).load(repos, complete=True)
    before = await _catalog_keys(c)

    web = {"repo_failed": failed_response("boom", 502), "repo_malformed": ok_response([_label(1, "x"), 7])}
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([]), "web": web.get(why, ok_response([]))})
    labels = LabelAttributes(c)
    await labels.load(repos[:1] if why == "scope_incomplete" else repos, complete=why != "scope_incomplete")

    assert labels.attempted and labels.found is None
    assert await _catalog_keys(c) == before


async def test_values_wait_for_the_record_schema_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _connector()
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})
    labels = LabelAttributes(c)
    repo = make_repo(repo_id=901, name="api")
    await labels.load([repo], complete=True)
    payload = {"labels": [_label(11, "bug")]}

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", False)
    assert labels.values(repo, payload) is None
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    assert labels.values(repo, payload) == {f"{CONNECTOR}/{KIND}:901": ["11"]}
    # A repository whose labels were not read this run leaves what its issues hold.
    assert labels.values(make_repo(repo_id=999, name="other"), payload) is None
    # A label given only by name (the issue schema allows a string) leaves what the issue holds.
    assert labels.values(repo, {"labels": [_label(11, "bug"), "bug"]}) is None
    assert SOURCE.plain_value("bug") is None
    labels.reset()
    assert labels.values(repo, payload) is None


@pytest.mark.parametrize(("hides_by_grants", "visibility"), [
    (False, Visibility.RECORD), (True, Visibility.RESTRICTED), (None, Visibility.RESTRICTED), ("no", Visibility.RESTRICTED),
])
async def test_a_repository_is_open_only_where_the_connector_says_every_record_is_readable(
    hides_by_grants: object, visibility: Visibility,
) -> None:
    c = _connector()
    if hides_by_grants is None:
        c.repo_scope = SimpleNamespace()
    else:
        c.repo_scope.hides_by_grants = hides_by_grants
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})

    await LabelAttributes(c).load([make_repo(repo_id=901, name="api")], complete=True)

    (d,) = await GenerationalCatalogStore(c.config_service).load("org-1")
    assert d.visibility is visibility


async def test_every_record_of_the_personal_connector_is_readable_by_every_user_of_the_connector() -> None:
    """What makes the labels open: a private repository gets no grants of its own and hangs off the app, which
    every user of the connector reaches; the connector says so through ``hides_by_grants``."""
    connector = GithubConnector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), CONNECTOR, "personal", "user-1")
    assert connector.repo_scope.hides_by_grants is False

    c = make_mock_connector()
    c.scope = "personal"
    sync = GitHubPersonalProjectsSync(c)
    private = make_repo(repo_id=901, name="secret", owner_type="User")
    private.private, private.visibility = True, "private"
    assert await sync._repo_permissions("acme", "secret", private) == []

    await sync._create_record_group_hierarchy(private, [])
    groups = [g for call in c.data_entities_processor.on_new_record_groups.await_args_list for g, _ in call.args[0]]
    repo_group = next(g for g in groups if g.external_group_id == "901")
    assert repo_group.parent_external_group_id is None and repo_group.inherit_permissions is True
    assert all(g.inherit_permissions for g in groups)


# ---------------------------------------------------------------- the personal connector's wiring


def _listed_issue(number: int, labels: list[dict[str, Any]]) -> SimpleNamespace:
    return SimpleNamespace(
        number=number, title=f"Issue {number}", state="open", state_reason=None, body="",
        _rawData={"labels": labels}, user=SimpleNamespace(login="bob", id=7),
        labels=[SimpleNamespace(**x) for x in labels], assignees=[],
        html_url=f"https://github.com/acme/api/issues/{number}",
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc), updated_at=datetime(2024, 1, 2, tzinfo=timezone.utc),
        closed_at=None, pull_request=None,
    )


async def test_the_first_issue_page_of_a_run_reads_the_labels_once(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _connector()
    repos = [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]
    c.projects.last_scope = (repos, True)
    c.label_attributes = LabelAttributes(c)
    c.label_attributes.load = AsyncMock(wraps=c.label_attributes.load)
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([]), "web": ok_response([])})
    parent = AsyncMock(return_value=True)
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched", parent)
    sync = GitHubPersonalIssuesSync(c)

    for repo in repos:
        assert await sync.fetch_issues_batched(repo) is True

    c.label_attributes.load.assert_awaited_once_with(repos, complete=True)
    assert parent.await_count == 2
    c.label_attributes.reset()
    await sync.fetch_issues_batched(repos[0])
    assert c.label_attributes.load.await_count == 2


async def test_a_label_pass_that_raises_does_not_stop_the_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _connector()
    c.projects.last_scope = ([make_repo(repo_id=901, name="api")], True)
    c.label_attributes = LabelAttributes(c)
    c.runtime.ds_call = AsyncMock(side_effect=RuntimeError("network"))
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched",
                        AsyncMock(return_value=True))

    assert await GitHubPersonalIssuesSync(c).fetch_issues_batched(make_repo(repo_id=901, name="api")) is True
    assert c.label_attributes.found is None


async def test_an_issue_record_carries_its_label_values_with_no_extra_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug"), _label(12, "P1")])})
    c.label_attributes = LabelAttributes(c)
    await c.label_attributes.load([repo], complete=True)
    c.runtime.ds_call.reset_mock()
    sync = GitHubPersonalIssuesSync(c)

    update = await sync._process_issue_to_ticket(repo, _listed_issue(5, [_label(12, "P1")]))

    assert isinstance(update.record, TicketRecord)
    assert update.record.labels == ["P1"]
    assert update.record.source_attributes == {f"{CONNECTOR}/{KIND}:901": ["12"]}
    c.runtime.ds_call.assert_not_awaited()


async def test_without_a_pass_an_issue_keeps_what_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    c = _connector()
    c.label_attributes = LabelAttributes(c)
    update = await GitHubPersonalIssuesSync(c)._process_issue_to_ticket(
        make_repo(repo_id=901, name="api"), _listed_issue(5, [_label(12, "P1")]))
    assert update.record.source_attributes is None


async def test_the_personal_scope_is_kept_for_the_label_pass() -> None:
    c = make_mock_connector()
    c.sync_filters = None
    repos = [make_repo(repo_id=1, name="a")]
    c.runtime.ds_call.return_value = ok_response(repos)
    sync = GitHubPersonalProjectsSync(c)

    assert await sync.resolve_repo_scope() == (repos, True)
    assert sync.last_scope == (repos, True)


def test_the_personal_connector_wires_the_label_sync() -> None:
    c = GithubConnector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), CONNECTOR, "personal", "user-1")
    assert isinstance(c.issues, GitHubPersonalIssuesSync)
    assert isinstance(c.label_attributes, LabelAttributes)
    assert c.connector_declaration() is GITHUB_DECLARATION
    # The team connector is unchanged.
    assert GitHubTeamsConnector.connector_declaration is not GithubConnector.connector_declaration


# ---------------------------------------------------------------- the declaration


def test_the_declaration_validates_and_names_no_repository_or_label() -> None:
    assert isinstance(GITHUB_DECLARATION, ConnectorDeclaration) and GITHUB_DECLARATION.version >= 1
    text = GITHUB_DECLARATION.validate()
    assert SOURCE.declaration() is GITHUB_DECLARATION
    assert "repository_id" not in text and KIND + ":" not in text


# ---------------------------------------------------------------- the engine gains no GitHub branch


_APP = Path(__file__).resolve().parents[4] / "app"
#: The engine: the kit, the attribute modules, the record index, the record query and the stores' shared query code.
_ENGINE = ("connectors/core/attributes", "modules/attributes", "modules/record_index", "modules/retrieval/record_query",
           "services/graph_db/common")


def _github_mentions(text: str) -> set[str]:
    out = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Attribute) and node.attr.startswith("GITHUB"):
            out.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "github" in node.value.lower():
            out.add(node.value)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            out.update(n for n in names if "github" in n.lower())
    return out


def test_the_engine_gained_no_github_branch() -> None:
    offenders = {str(p.relative_to(_APP)): sorted(found) for root in _ENGINE for p in sorted((_APP / root).rglob("*.py"))
                 if (found := _github_mentions(p.read_text(encoding="utf-8")))}
    assert not offenders


def test_the_github_guard_catches_a_planted_branch() -> None:
    planted = "import app.connectors.sources.github\nif c == Connectors.GITHUB or c == 'github':\n    pass\n"
    assert _github_mentions(planted) == {"GITHUB", "github", "app.connectors.sources.github"}


# ---------------------------------------------------------------- what the subclasses rely on in github_teams


@pytest.mark.parametrize(("subclass", "name"), [
    (GitHubPersonalProjectsSync, "sync_all_repos"),
    (GitHubPersonalIssuesSync, "fetch_issues_batched"),
    (GitHubPersonalIssuesSync, "_process_issue_to_ticket"),
    (GitHubPersonalProjectsSync, "resolve_repo_scope"),
])
def test_each_override_still_overrides_a_base_method_of_the_same_shape(subclass: type, name: str) -> None:
    base = subclass.__mro__[1]
    assert name in vars(base), f"{base.__name__}.{name} is gone: the override is never called"
    assert [p.name for p in inspect.signature(getattr(base, name)).parameters.values()] == \
        [p.name for p in inspect.signature(getattr(subclass, name)).parameters.values()]


async def test_the_base_issue_page_builds_its_tickets_through_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug"), _label(12, "P1")])})
    c.label_attributes = LabelAttributes(c)
    await c.label_attributes.load([repo], complete=True)
    c.comments.clean_github_content = AsyncMock(return_value=("", []))
    c.issues._issues_indexing_enabled = lambda: True

    sync = GitHubPersonalIssuesSync(c)
    sync._issues_indexing_enabled = lambda: True
    updates, _ = await sync._build_issue_records(repo, [_listed_issue(5, [_label(12, "P1")])])

    assert [u.record.source_attributes for u in updates] == [{f"{CONNECTOR}/{KIND}:901": ["12"]}]


async def test_a_run_reads_the_labels_of_the_scope_it_resolved_before_its_first_issue_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _connector()
    c.scope = "personal"
    c.sync_filters = None
    repos = [make_repo(repo_id=901, name="api", owner_type="User"), make_repo(repo_id=902, name="web", owner_type="User")]
    c.label_attributes = LabelAttributes(c)
    seen: list[object] = []

    async def load(scope: list[object], *, complete: bool) -> None:
        c.label_attributes.attempted = True
        seen.append(([r.id for r in scope], complete))

    c.label_attributes.load = load
    parent = AsyncMock(return_value=True)
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched", parent)
    c.issues = GitHubPersonalIssuesSync(c)
    c.repos.run = AsyncMock(return_value=True)
    c.pull_requests.fetch_prs_batched = AsyncMock(return_value=True)
    projects = GitHubPersonalProjectsSync(c)
    c.projects = projects
    monkeypatch.setattr(projects, "_resolve_repo_scope", AsyncMock(return_value=(repos, True)))
    monkeypatch.setattr(projects, "_create_record_group_hierarchy", AsyncMock())

    await projects.sync_all_repos()

    assert seen == [([901, 902], True)]
    assert [call.args[0].id for call in parent.await_args_list] == [901, 902]
    # The next run reads them again.
    await projects.sync_all_repos()
    assert seen == [([901, 902], True), ([901, 902], True)]


# ---------------------------------------------------------------- the labels page on the wire


def _github_client() -> GitHubClient:
    inner = GitHubClientViaToken(token="dummy-token", per_page=90)
    inner.create_client()
    return GitHubClient(inner)


@pytest.mark.parametrize(("link", "more"), [
    ('<https://api.github.com/repositories/9/labels?per_page=100&page=2>; rel="next", '
     '<https://api.github.com/repositories/9/labels?per_page=100&page=4>; rel="last"', True),
    ('<https://api.github.com/repositories/9/labels?per_page=100&page=1>; rel="prev"', False),
    (None, False),
])
async def test_a_labels_page_has_a_next_page_only_when_github_links_one(link: str | None, more: bool) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        seen["path"] = request.url.path
        return httpx.Response(200, json=[_label(11, "bug")], headers={"link": link} if link else {})

    ds = GitHubAsyncDataSource(_github_client(), transport=httpx.MockTransport(handler))
    res = await ds.list_labels("acme", "api", per_page=LABELS_PAGE_SIZE, page=2)

    assert res.success is True and res.has_next_page is more
    assert (seen["path"], seen["per_page"], seen["page"]) == ("/repos/acme/api/labels", "100", "2")
    assert res.data[0]._rawData == _label(11, "bug")


async def test_a_labels_page_that_is_not_a_list_is_a_failed_read_not_an_empty_one() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "not a list"})

    ds = GitHubAsyncDataSource(_github_client(), transport=httpx.MockTransport(handler))
    res = await ds.list_labels("acme", "api", per_page=LABELS_PAGE_SIZE, page=1)

    assert res.success is False
    with pytest.raises(LabelsUnread):
        await read_repository_labels(lambda _page: ds.list_labels("acme", "api", per_page=LABELS_PAGE_SIZE, page=1))


async def test_an_empty_page_with_a_next_link_reads_on() -> None:
    pages = {1: _page([], more=True), 2: _page([_label(11, "bug")], more=False)}
    asked: list[int] = []

    async def page(n: int) -> MagicMock:
        asked.append(n)
        return pages[n]

    labels = await read_repository_labels(page)

    assert asked == [1, 2] and [x["id"] for x in labels] == [11]


@pytest.mark.parametrize(("complete", "kept"), [(True, False), (False, True)])
async def test_a_run_whose_scope_is_empty_replaces_the_catalog_only_when_the_scope_is_complete(
    monkeypatch: pytest.MonkeyPatch, complete: bool, kept: bool,
) -> None:
    c = _connector()
    c.scope = "personal"
    c.sync_filters = None
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})
    c.label_attributes = LabelAttributes(c)
    await c.label_attributes.load([make_repo(repo_id=901, name="api")], complete=True)
    assert await _catalog_keys(c) == [f"{CONNECTOR}/{KIND}:901"]
    c.run_state.raise_if_rejected = MagicMock()
    projects = GitHubPersonalProjectsSync(c)
    c.projects = projects
    monkeypatch.setattr(projects, "_resolve_repo_scope", AsyncMock(return_value=([], complete)))

    await projects.sync_all_repos()

    assert c.label_attributes.attempted
    assert await _catalog_keys(c) == ([f"{CONNECTOR}/{KIND}:901"] if kept else [])
