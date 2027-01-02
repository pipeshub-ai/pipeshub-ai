"""GitHub issue labels as catalog attributes: the map, the paged definitions pass, values from the issue listing, the
personal connector's wiring, the declaration, and a guard that the engine names no GitHub.

The adapter's shared checks (complete definitions, renames, coverage, hidden twin on the catalog and index documents)
run in ``tests/unit/connectors/attributes`` through its conformance case.
"""

from __future__ import annotations

import ast
import inspect
import logging
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsUnreadable,
    source_field_id,
)
from app.connectors.core.attributes.visibility import hidden_from
from app.connectors.core.base.content_cache.source_choice import AccountWindow
from app.connectors.core.interfaces.connector.declaration import ConnectorDeclaration
from app.connectors.sources.github import issue_labels, label_attributes
from app.connectors.sources.github.connector import (
    GithubConnector,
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
from app.connectors.sources.github.label_attributes import (
    LabelAttributes,
    LabelValuesIssuesSync,
    LabelValuesUnwrittenError,
)
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.github_teams.git_sync import GitSync
from app.connectors.sources.github_teams.projects import ProjectsSync
from app.models import entities
from app.models.entities import TicketRecord
from app.modules.attributes import coverage as cov
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.services.graph_db import attr_rev
from app.sources.client.github.github import GitHubClient, GitHubClientViaToken
from app.sources.external.github.github_async import GitHubAsyncDataSource
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import logged_line
from tests.unit.connectors.core.test_data_processor import (
    _make_processor,
    _make_tx_store,
)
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


@pytest.mark.parametrize("shown", [True, False, None])
def test_a_label_field_has_no_audience_of_its_own(shown: object) -> None:
    """GitHub has no per-label visibility: whoever can read an issue sees its labels (Managing labels,
    docs.github.com/en/issues/using-labels-and-milestones-to-track-work/managing-labels, checked 2027-01-01). So a label
    field is shown to exactly the record's readers or, when the repository is not said to be shown to every reader, to no
    one; never to a subset the store would have to keep per field."""
    raw = {**repository_definition(901, "acme/api", [_label(11, "bug")], shown_to_every_reader=True),
           "shown_to_every_reader": shown}
    source = issue_labels.GitHubLabelsSource()
    spec = source.field_spec(raw)
    assert spec is not None and spec.audiences in (source.record_audiences, None)
    assert hidden_from(spec, source.record_audiences) in (frozenset(), source.record_audiences)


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
    c.repos.git = None  # no calls owed on the account (``test_the_label_pass_waits_...`` sets some)
    return c


#: The repositories the label pages below are given for, by the numeric id the pass reads them with.
_REPO_NAMES = {901: "api", 902: "web"}


def _labels_by_repo(by_repo: dict[str, Any]) -> AsyncMock:
    async def ds_call(method: object, repo_id: int, **kwargs: Any) -> MagicMock:  # noqa: ANN401
        return by_repo[_REPO_NAMES[repo_id]] if kwargs["page"] == 1 else ok_response([])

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

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    assert labels.values(repo, payload) is None
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    assert labels.values(repo, payload) == {f"{CONNECTOR}/{KIND}:901": ["11"]}
    # A repository whose labels were not read this run leaves what its issues hold.
    assert labels.values(make_repo(repo_id=999, name="other"), payload) is None
    # A label given only by name (the issue schema allows a string) leaves what the issue holds.
    assert labels.values(repo, {"labels": [_label(11, "bug"), "bug"]}) is None
    assert SOURCE.plain_value("bug") is None
    labels.reset()
    assert labels.values(repo, payload) is None


async def test_every_other_connector_on_the_writers_list_leaves_github_labels_unwritten(
        monkeypatch: pytest.MonkeyPatch) -> None:
    c = _connector()
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})
    labels = LabelAttributes(c)
    repo = make_repo(repo_id=901, name="api")
    await labels.load([repo], complete=True)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset(Connectors) - {Connectors.GITHUB})
    assert labels.values(repo, {"labels": [_label(11, "bug")]}) is None
    assert not labels.values_owed(repo, {"labels": ["bug"]})


async def test_the_team_connector_writes_label_values_under_restricted_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub Teams mirrors each repository's grants, so its catalog never names a repository or label to a reader who
    cannot open it: every key is restricted, while each issue still stores its values for whoever can read it."""
    c = _connector()
    c.connector_name = Connectors.GITHUB_TEAMS.value
    c.repo_scope.hides_by_grants = True
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})
    labels = LabelAttributes(c)
    repo = make_repo(repo_id=901, name="api")
    payload = {"labels": [_label(11, "bug")]}
    await labels.load([repo], complete=True)

    (d,) = await GenerationalCatalogStore(c.config_service).load("org-1")
    assert (d.visibility, d.connector_name) == (Visibility.RESTRICTED, Connectors.GITHUB_TEAMS.value)
    assert labels.values(repo, payload) == {f"{CONNECTOR}/{KIND}:901": ["11"]}
    # Off the writers list the team connector writes nothing, whatever the personal one does.
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    assert labels.values(repo, payload) is None
    assert not labels.values_owed(repo, {"labels": ["bug"]})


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


def _sets_hides_by_grants_false(tree: ast.AST) -> list[str]:
    """The classes whose code sets ``<...>.hides_by_grants = False``."""
    def sets(node: ast.AST) -> bool:
        return isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value is False \
            and any(isinstance(t, ast.Attribute) and t.attr == "hides_by_grants" for t in node.targets)

    return [cls.name for cls in ast.walk(tree) if isinstance(cls, ast.ClassDef) for node in ast.walk(cls) if sets(node)]


async def test_an_open_label_key_has_no_holder_hidden_from_a_reader_of_the_connector() -> None:
    """A label key is open (``shown_to_every_reader``) only where ``repo_scope.hides_by_grants`` is False. That must mean
    every reader of the connector opens every one of its issues, so an open key has no holder any reader cannot open, and
    a probe of whether a record holds it tells nobody of a record hidden from them. Only the personal connector sets it:
    app-level permissions, personal scope only, no grant on a repository of any visibility, and issues that inherit.
    A connector that mirrors grants (the team one) keeps it True, and its keys stay restricted."""
    app = Path(inspect.getfile(GithubConnector)).parents[2]
    setters = {str(f.relative_to(app)): names for f in app.rglob("*.py")
               if "hides_by_grants" in (text := f.read_text()) and (names := _sets_hides_by_grants_false(ast.parse(text)))}
    assert setters == {"sources/github/connector.py": ["GithubConnector"]}

    declared = GithubConnector._connector_metadata
    assert (declared["config"]["permissionModel"], declared["connectorScopes"]) == ("APP_LEVEL", ["personal"])

    c = make_mock_connector()
    c.scope = "personal"
    sync = GitHubPersonalProjectsSync(c)
    for owner_type, private, visibility in (("User", True, "private"), ("Organization", True, "internal"),
                                            ("Organization", False, "public")):
        repo = make_repo(repo_id=901, name="r", owner_type=owner_type)
        repo.private, repo.visibility = private, visibility
        assert await sync._repo_permissions("acme", "r", repo) == [], (owner_type, visibility)
        assert sync._visibility_permissions(repo) == []

    teams = GitHubTeamsConnector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), "t-1", "team", "user-1")
    assert teams.repo_scope.hides_by_grants is True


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
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    repos = [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]
    c.projects.last_scope = (repos, True)
    c.label_attributes = LabelAttributes(c)
    c.label_attributes.load = AsyncMock(wraps=c.label_attributes.load)
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([]), "web": ok_response([])})
    parent = AsyncMock(return_value=True)
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched", parent)
    sync = LabelValuesIssuesSync(c)

    for repo in repos:
        assert await sync.fetch_issues_batched(repo) is True

    c.label_attributes.load.assert_awaited_once_with(repos, complete=True)
    assert parent.await_count == 2
    c.label_attributes.reset()
    await sync.fetch_issues_batched(repos[0])
    assert c.label_attributes.load.await_count == 2


async def test_a_label_pass_that_raises_does_not_stop_the_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    c.projects.last_scope = ([make_repo(repo_id=901, name="api")], True)
    c.label_attributes = LabelAttributes(c)
    c.runtime.ds_call = AsyncMock(side_effect=RuntimeError("network"))
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched",
                        AsyncMock(return_value=True))

    assert await LabelValuesIssuesSync(c).fetch_issues_batched(make_repo(repo_id=901, name="api")) is True
    assert c.label_attributes.found is None


async def test_an_issue_record_carries_its_label_values_with_no_extra_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug"), _label(12, "P1")])})
    c.label_attributes = LabelAttributes(c)
    await c.label_attributes.load([repo], complete=True)
    c.runtime.ds_call.reset_mock()
    sync = LabelValuesIssuesSync(c)

    update = await sync._process_issue_to_ticket(repo, _listed_issue(5, [_label(12, "P1")]))

    assert isinstance(update.record, TicketRecord)
    assert update.record.labels == ["P1"]
    assert update.record.source_attributes == {f"{CONNECTOR}/{KIND}:901": ["12"]}
    c.runtime.ds_call.assert_not_awaited()


@pytest.mark.parametrize(("clock", "held"), [
    # The upsert writes the map: None leaves what is stored.
    (False, None),
    # The claim writer owns the map: the upsert records this read's version and no claim follows, so the values read
    # as unknown until a pass writes them.
    (True, {}),
])
async def test_without_a_pass_an_issue_keeps_what_it_holds(
    monkeypatch: pytest.MonkeyPatch, clock: bool, held: dict | None,
) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", clock)
    c = _connector()
    c.label_attributes = LabelAttributes(c)
    update = await LabelValuesIssuesSync(c)._process_issue_to_ticket(
        make_repo(repo_id=901, name="api"), _listed_issue(5, [_label(12, "P1")]))
    assert update.record.source_attributes == held


@pytest.mark.parametrize("projects_class", [GitHubPersonalProjectsSync, ProjectsSync])
async def test_the_scope_a_run_resolved_is_kept_for_the_label_pass(
    monkeypatch: pytest.MonkeyPatch, projects_class: type,
) -> None:
    c = make_mock_connector()
    c.sync_filters = None
    c.label_attributes = LabelAttributes(c)
    c.run_state.raise_if_rejected = MagicMock()
    repos = [make_repo(repo_id=1, name="a")]
    sync = projects_class(c)
    c.projects = sync
    monkeypatch.setattr(sync, "resolve_repo_scope", AsyncMock(return_value=(repos, False)))
    monkeypatch.setattr(sync, "_sync_repo", AsyncMock(return_value=True))

    await sync.sync_all_repos()

    assert sync.last_scope == (repos, False)


def test_the_personal_connector_wires_the_label_sync() -> None:
    c = GithubConnector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), CONNECTOR, "personal", "user-1")
    assert isinstance(c.issues, LabelValuesIssuesSync)
    assert isinstance(c.label_attributes, LabelAttributes)
    assert c.connector_declaration() is GITHUB_DECLARATION


def test_the_team_connector_wires_the_same_label_sync() -> None:
    c = GitHubTeamsConnector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), "t-1", "team", "user-1")
    assert type(c.issues) is LabelValuesIssuesSync
    assert isinstance(c.label_attributes, LabelAttributes)
    assert c.label_attributes.kit().connector_name == Connectors.GITHUB_TEAMS.value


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
    (LabelValuesIssuesSync, "fetch_issues_batched"),
    (LabelValuesIssuesSync, "_process_issue_to_ticket"),
    (LabelValuesIssuesSync, "_build_issue_records"),
    (LabelValuesIssuesSync, "process_new_records"),
    (LabelValuesIssuesSync, "_read_checkpoint"),
    (LabelValuesIssuesSync, "_write_checkpoint"),
    (LabelValuesIssuesSync, "check_and_fetch_updated_ticket_for_reindex"),
    (GitHubPersonalProjectsSync, "resolve_repo_scope"),
])
def test_each_override_still_overrides_a_base_method_of_the_same_shape(subclass: type, name: str) -> None:
    base = subclass.__mro__[1]
    assert name in vars(base), f"{base.__name__}.{name} is gone: the override is never called"
    assert [p.name for p in inspect.signature(getattr(base, name)).parameters.values()] == \
        [p.name for p in inspect.signature(getattr(subclass, name)).parameters.values()]


async def test_the_base_issue_page_builds_its_tickets_through_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug"), _label(12, "P1")])})
    c.label_attributes = LabelAttributes(c)
    await c.label_attributes.load([repo], complete=True)
    c.comments.clean_github_content = AsyncMock(return_value=("", []))
    c.issues._issues_indexing_enabled = lambda: True

    sync = LabelValuesIssuesSync(c)
    sync._issues_indexing_enabled = lambda: True
    updates, _ = await sync._build_issue_records(repo, [_listed_issue(5, [_label(12, "P1")])])

    assert [u.record.source_attributes for u in updates] == [{f"{CONNECTOR}/{KIND}:901": ["12"]}]


async def test_a_run_reads_the_labels_of_the_scope_it_resolved_before_its_first_issue_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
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
    c.issues = LabelValuesIssuesSync(c)
    c.repos.run = AsyncMock(return_value=True)
    c.pull_requests.fetch_prs_batched = AsyncMock(return_value=True)
    projects = GitHubPersonalProjectsSync(c)
    c.projects = projects
    monkeypatch.setattr(projects, "resolve_repo_scope", AsyncMock(return_value=(repos, True)))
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
    res = await ds.list_labels(9, per_page=LABELS_PAGE_SIZE, page=2)

    assert res.success is True and res.has_next_page is more
    assert (seen["path"], seen["per_page"], seen["page"]) == ("/repositories/9/labels", "100", "2")
    assert res.data[0]._rawData == _label(11, "bug")


async def test_a_labels_page_that_is_not_a_list_is_a_failed_read_not_an_empty_one() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "not a list"})

    ds = GitHubAsyncDataSource(_github_client(), transport=httpx.MockTransport(handler))
    res = await ds.list_labels(9, per_page=LABELS_PAGE_SIZE, page=1)

    assert res.success is False
    with pytest.raises(LabelsUnread):
        await read_repository_labels(lambda _page: ds.list_labels(9, per_page=LABELS_PAGE_SIZE, page=1))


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
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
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
    monkeypatch.setattr(projects, "resolve_repo_scope", AsyncMock(return_value=([], complete)))

    await projects.sync_all_repos()

    assert c.label_attributes.attempted
    assert await _catalog_keys(c) == ([f"{CONNECTOR}/{KIND}:901"] if kept else [])


# ---------------------------------------------------------------- what the pass costs, and the values it owes


async def test_the_label_pass_spends_no_call_while_values_are_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    c = _connector()
    c.projects.last_scope = ([make_repo(repo_id=901, name="api")], True)
    c.label_attributes = LabelAttributes(c)
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([_label(11, "bug")])})
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched",
                        AsyncMock(return_value=True))

    assert await LabelValuesIssuesSync(c).fetch_issues_batched(make_repo(repo_id=901, name="api")) is True

    c.runtime.ds_call.assert_not_awaited()
    assert c.label_attributes.attempted and c.label_attributes.found is None


@pytest.mark.parametrize(("outstanding", "runs"), [(4, False), (3, True)])
async def test_the_label_pass_waits_when_the_account_cannot_pay_for_it_beside_what_sync_owes(
    monkeypatch: pytest.MonkeyPatch, outstanding: int, runs: bool,
) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    repos = [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]
    c.projects.last_scope = (repos, True)
    # Five calls left before the reserve; the content sync already owes ``outstanding`` of them.
    window = AccountWindow(limit=100, remaining=5, reset_in_s=600.0, window_s=3600.0)
    c.repos.git = SimpleNamespace(_account_window=lambda: window, _outstanding=AsyncMock(return_value=outstanding))
    c.label_attributes = LabelAttributes(c)
    c.runtime.ds_call = _labels_by_repo({"api": ok_response([]), "web": ok_response([])})
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.IssuesSync.fetch_issues_batched",
                        AsyncMock(return_value=True))

    await LabelValuesIssuesSync(c).fetch_issues_batched(repos[0])

    assert c.label_attributes.attempted
    assert (c.runtime.ds_call.await_count == 2) is runs
    assert (c.label_attributes.found is not None) is runs


def _sweep(c: MagicMock, repo: Any, issues: list[Any], labels: Any, *, checkpoint: dict | None = None,  # noqa: ANN401
           ) -> LabelValuesIssuesSync:
    """The base issue sweep of one repository, through the personal sync, against a listing and a labels page."""
    listing = ok_response(issues)

    async def ds_call(method: object, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if method is c.data_source.list_labels:
            return labels if kwargs.get("page") == 1 else ok_response([])
        if method is c.data_source.list_issues:
            return listing
        raise AssertionError(f"unmocked ds_call for {method!r}")

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    c.projects.last_scope = ([repo], True)
    c.label_attributes = LabelAttributes(c)
    c.comments.clean_github_content = AsyncMock(return_value=("", []))
    c.indexing_filters = None
    c.issue_reconciler.source_total = AsyncMock(return_value=len(issues))
    c.issue_reconciler.reconcile = AsyncMock(return_value=(len(issues), max(i.number for i in issues)))
    sync = LabelValuesIssuesSync(c)
    sync._issues_indexing_enabled = lambda: True
    c.record_sync_point.read_sync_point = AsyncMock(return_value=dict(checkpoint or {}))
    c.record_sync_point.update_sync_point = AsyncMock()
    c.issues = sync
    return sync


def _watermark_moved(sync: LabelValuesIssuesSync) -> bool:
    return any("last_sync_time" in call.args[1] for call in sync.c.record_sync_point.update_sync_point.await_args_list)


def _stored(c: MagicMock) -> dict[str, Any]:
    return {r.external_record_id: r.source_attributes
            for call in c.data_entities_processor.on_new_records.await_args_list for r, _ in call.args[0]}


@pytest.mark.parametrize(("writes", "labels_page", "held"), [
    # Records are written with values and the pass failed: every issue's values are owed.
    (True, failed_response("boom", 502), True),
    # Nothing is written with values: nothing is owed.
    (False, failed_response("boom", 502), False),
    (True, ok_response([_label(11, "bug")]), False),
])
@pytest.mark.parametrize("clock", [False, True], ids=["map_written_by_the_upsert", "claims"])
async def test_an_issue_stored_without_the_values_it_owes_keeps_the_watermark(
    monkeypatch: pytest.MonkeyPatch, writes: bool, labels_page: Any, held: bool, clock: bool,  # noqa: ANN401
) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB} if writes else ()))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", clock)
    c = _connector()
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(11, "bug")])], labels_page)

    assert await sync.fetch_issues_batched(repo) is (not held)

    # The issue itself is stored either way; only the watermark waits for its values.
    assert "901/issues/5" in _stored(c)
    assert _watermark_moved(sync) is (not held)


async def test_an_issue_whose_labels_cannot_be_read_keeps_the_watermark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    issue = _listed_issue(5, [_label(11, "bug")])
    issue._rawData = {"labels": [_label(11, "bug"), "bug"]}  # a label given only by its name
    sync = _sweep(c, repo, [issue], ok_response([_label(11, "bug")]))

    assert await sync.fetch_issues_batched(repo) is False
    assert not _watermark_moved(sync)


async def test_a_repository_past_the_fetched_window_owes_no_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(11, "bug")])], ok_response([_label(11, "bug")]))
    real_kit = c.label_attributes.kit

    def narrow_kit() -> AttributeKit:
        kit = real_kit()
        definitions = kit.definitions

        def none_fetched(fields: Any, **bounds: int) -> Any:  # noqa: ANN401
            return definitions(fields, **{**bounds, "max_fetched": 0})

        object.__setattr__(kit, "definitions", none_fetched)
        return kit

    c.label_attributes.kit = narrow_kit

    assert await sync.fetch_issues_batched(repo) is True
    assert c.label_attributes.found is not None and "901" not in c.label_attributes.found.fetched
    assert _watermark_moved(sync)


@pytest.mark.parametrize(("deferred", "held"), [
    # Holding every watermark would re-list every repository on the next run, spending more of the budget the pass
    # was waiting for: the issues are stored with their values unknown instead.
    (True, False),
    # A pass that ran and failed still holds it.
    (False, True),
])
async def test_a_pass_waiting_for_budget_moves_the_watermark_and_a_failed_one_holds_it(
    claims_on: None, deferred: bool, held: bool,
) -> None:
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(11, "bug")])],
                  ok_response([_label(11, "bug")]) if deferred else failed_response("boom", 502))
    window = AccountWindow(limit=100, remaining=5, reset_in_s=600.0, window_s=3600.0)
    c.repos.git = SimpleNamespace(_account_window=lambda: window,
                                  _outstanding=AsyncMock(return_value=5 if deferred else 0))
    write = c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    assert await sync.fetch_issues_batched(repo) is (not held)

    assert _watermark_moved(sync) is (not held)
    assert _stored(c)["901/issues/5"] == {}
    write.assert_not_awaited()
    labels_reads = [call for call in c.runtime.ds_call.await_args_list if call.args[0] is c.data_source.list_labels]
    assert bool(labels_reads) is (not deferred)
    assert c.label_attributes.deferred is deferred


async def test_a_deferred_pass_is_logged_once_per_run_with_its_counts(
    claims_on: None, caplog: pytest.LogCaptureFixture,
) -> None:
    c = _connector()
    repos = [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]
    sync = _sweep(c, repos[0], [_listed_issue(5, [_label(11, "bug")])], ok_response([]))
    c.projects.last_scope = (repos, True)
    window = AccountWindow(limit=100, remaining=5, reset_in_s=600.0, window_s=3600.0)
    c.repos.git = SimpleNamespace(_account_window=lambda: window, _outstanding=AsyncMock(return_value=4))
    c.logger = logging.getLogger("test.github.labels")

    with caplog.at_level(logging.INFO, logger="test.github.labels"):
        await sync.fetch_issues_batched(repos[0])
        await sync.fetch_issues_batched(repos[1])

    line = logged_line(caplog.records, logging.WARNING, "github.labels.pass_deferred")
    assert (line.repos, line.calls, line.spare) == (2, 2, 1)


# ---------------------------------------------------------------- the claim writer


@pytest.fixture()
def claims_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GITHUB}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


def test_the_personal_connector_writes_its_values_as_claims(claims_on: None) -> None:
    assert entities.writes_claims(Connectors.GITHUB)
    assert not entities.writes_claims(Connectors.GITHUB_TEAMS)


async def test_each_batch_writes_chunk_one_after_its_upsert_and_an_issue_without_values_stores_none(
    claims_on: None,
) -> None:
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    unreadable = _listed_issue(6, [_label(11, "bug")])
    unreadable._rawData = {"labels": ["bug"]}
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")]), unreadable],
                  ok_response([_label(11, "bug"), _label(12, "P1")]))
    write = c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    await sync.fetch_issues_batched(repo)

    # The upsert of the issue whose values cannot be told records its version with no values: they read as unknown.
    assert _stored(c)["901/issues/6"] == {}
    (connector_id, chunk, keys, reads), _ = write.await_args
    assert (connector_id, chunk, keys) == (CONNECTOR, 1, [f"{CONNECTOR}/{KIND}:901"])
    assert [r.values for r in reads] == [{f"{CONNECTOR}/{KIND}:901": ["12"]}]
    assert reads[0].read_at == int(datetime(2024, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)


async def test_a_claim_write_that_fails_reads_the_batch_again(claims_on: None) -> None:
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")])], ok_response([_label(12, "P1")]))
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=RuntimeError("store"))

    assert await sync.fetch_issues_batched(repo) is False

    assert not _watermark_moved(sync)
    assert c.label_attributes.claims_unwritten


@pytest.mark.parametrize(("checkpoint", "paced", "state"), [
    ({}, True, cov.INDEXED),
    # A sweep from a watermark reads only the issues changed since: the older ones' values were never read.
    ({"last_sync_time": 1}, False, cov.BUILDING),
    ({"last_sync_time": 1, "listing_resume_page": 3}, False, cov.BUILDING),
    # Unless the run's paced re-reads reach it: it is then listed from the first issue.
    ({"last_sync_time": 1}, True, cov.INDEXED),
    ({"last_sync_time": 1, "listing_resume_page": 3}, True, cov.INDEXED),
    # Reading on from a place a sweep with no watermark saved still lists every issue.
    ({"listing_resume_page": 3}, True, cov.INDEXED),
    # Under a sync window no listing reaches the issues updated before it: never ``indexed``, however it starts.
    ({"window": True}, True, cov.BUILDING),
    ({"window": True, "last_sync_time": 1}, True, cov.BUILDING),
])
async def test_the_keys_are_indexed_only_after_every_fetched_repository_was_listed_whole(
    claims_on: None, monkeypatch: pytest.MonkeyPatch, checkpoint: dict, paced: bool, state: str,
) -> None:
    if not paced:  # a run whose paced re-reads are spent
        monkeypatch.setattr(LabelAttributes, "_paced", lambda *_a: False)
    c = _connector()
    c.scope = "personal"
    c.sync_filters = None
    checkpoint = dict(checkpoint)
    if checkpoint.pop("window", False):
        c.sync_filters = MagicMock()
        monkeypatch.setattr(label_attributes, "sync_window_start", lambda filters: filters)
    c.run_state.raise_if_rejected = MagicMock()
    repo = make_repo(repo_id=901, name="api", owner_type="User")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")])], ok_response([_label(12, "P1")]),
                  checkpoint=checkpoint)
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    c.repos.run = AsyncMock(return_value=True)
    c.milestones.sync_milestones = AsyncMock(return_value=True)
    c.pull_requests.fetch_prs_batched = AsyncMock(return_value=True)
    projects = GitHubPersonalProjectsSync(c)
    c.projects = projects
    monkeypatch.setattr(projects, "resolve_repo_scope", AsyncMock(return_value=([repo], True)))
    monkeypatch.setattr(projects, "_create_record_group_hierarchy", AsyncMock())
    monkeypatch.setattr(projects, "_repo_permissions", AsyncMock(return_value=[]))
    c.issues = sync

    await projects.sync_all_repos()

    stored = await cov.CoverageStore(c.config_service).load("org-1", CONNECTOR)
    assert stored == {f"{CONNECTOR}/{KIND}:901": state}


async def test_no_coverage_is_recorded_without_this_run_s_definitions(claims_on: None) -> None:
    c = _connector()
    labels = LabelAttributes(c)
    labels.attempted = True
    await labels.record_coverage()
    assert await cov.CoverageStore(c.config_service).load("org-1", CONNECTOR) == {}


# ---------------------------------------------------------------- one checkpoint read decides what a sweep listed


@pytest.mark.parametrize(("reads", "whole"), [
    # The store fails once: the sweep then starts from the first issue, whatever a later read would say.
    ([RuntimeError("store"), {"last_sync_time": 1}], True),
    ([{"last_sync_time": 1}, RuntimeError("store")], False),
])
async def test_a_sweep_counts_as_whole_by_the_checkpoint_it_started_from(
    claims_on: None, monkeypatch: pytest.MonkeyPatch, reads: list[Any], whole: bool,
) -> None:
    monkeypatch.setattr(LabelAttributes, "_paced", lambda *_a: False)  # a run whose paced re-reads are spent
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")])], ok_response([_label(12, "P1")]))
    c.record_sync_point.read_sync_point = AsyncMock(side_effect=reads)
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    assert await sync.fetch_issues_batched(repo) is True

    c.record_sync_point.read_sync_point.assert_awaited_once()
    assert ("901" in c.label_attributes.listed_whole) is whole


# ---------------------------------------------------------------- an interrupted sweep keeps what it owes


class _SyncPoints:
    """A sync-point store whose writes merge, as the graph's do."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.data.get(key, {}))

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.data.setdefault(key, {}).update(data)


def _day(day: int) -> int:
    return int(datetime(2024, 3, day, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.mark.parametrize("owes", [True, False])
async def test_a_sweep_that_resumes_past_an_owed_issue_lists_it_again(claims_on: None, owes: bool,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Page 1 holds an issue whose labels cannot be read, page 2 is stored, page 3 fails. The next sync reads on from
    page 3 and owes nothing itself; its watermark must still stay behind the owed issue."""
    monkeypatch.setattr("app.connectors.sources.github_teams.issues.ISSUE_PAGE_SIZE", 1)
    c = _connector()
    repo = make_repo(repo_id=901, name="api")

    def issue(number: int, day: int, labels: list[Any]) -> SimpleNamespace:
        made = _listed_issue(number, [])
        made._rawData = {"labels": labels}
        made.updated_at = datetime(2024, 3, day, tzinfo=timezone.utc)
        return made

    newest = issue(9, 9, ["bug"] if owes else [_label(11, "bug")])
    pages: dict[str | None, Any] = {None: newest, "c2": issue(8, 8, []), "c3": issue(7, 7, [])}
    follows = {None: "c2", "c2": "c3", "c3": None}
    broken = {"c3"}
    sync = _sweep(c, repo, [newest], ok_response([_label(11, "bug")]))
    c.record_sync_point = store = _SyncPoints()
    c.issue_reconciler.reconcile = AsyncMock(return_value=(3, 9))
    c.issue_reconciler.source_total = AsyncMock(return_value=3)
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    async def ds_call(method: object, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if method is c.data_source.list_labels:
            return ok_response([_label(11, "bug")])
        after = kwargs["after"]
        if after in broken:
            return failed_response("boom", 502)
        res = ok_response([pages[after]])
        res.next_cursor = follows[after]
        return res

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)

    assert await sync.fetch_issues_batched(repo) is False
    (saved,) = store.data.values()
    assert saved["listing_resume_page"] == 3 and saved["listing_resume_cursor"] == "c3"
    assert saved["listing_resume_watermark"] == (None if owes else _day(9))

    broken.clear()
    c.label_attributes.reset()
    assert await sync.fetch_issues_batched(repo) is True
    (saved,) = store.data.values()
    # From here the next listing starts: at the older issue, so the owed one is on it; or past everything listed.
    assert saved["last_sync_time"] == (_day(7) if owes else _day(9))
    assert saved["listing_resume_page"] is None


# ---------------------------------------------------------------- a reindex writes the values it read


def _reindexing(c: MagicMock, *, stored: Any = None) -> tuple[GithubConnector, MagicMock]:  # noqa: ANN401
    """The personal connector with a reindex that finds issue 5 changed at the source."""
    connector = GithubConnector(c.logger, c.data_entities_processor, MagicMock(), c.config_service, CONNECTOR,
                                "personal", "user-1")
    repo = make_repo(repo_id=901, name="api")
    issue = _listed_issue(5, [_label(12, "P1")])
    connector.data_source = MagicMock()
    connector.runtime = MagicMock()
    connector.runtime.refresh_token_if_needed = AsyncMock()
    connector.runtime.get_repo_by_id = AsyncMock(return_value=ok_response(repo))
    connector.runtime.ds_call = AsyncMock(return_value=ok_response(issue))
    connector.issues._confirmed_here = AsyncMock(return_value=(repo, issue))
    c.data_entities_processor.on_new_records = AsyncMock(side_effect=stored)
    c.data_entities_processor.reindex_existing_records = AsyncMock()
    record = MagicMock(spec=TicketRecord)
    record.id, record.record_type, record.external_record_id = "r5", "TICKET", "901/issues/5"
    record.external_record_group_id, record.external_revision_id = "901-work-items", "old"
    return connector, record


async def _with_labels(connector: GithubConnector) -> None:
    connector.label_attributes.found = await _kit().register(connector.config_service, "org-1", [
        repository_definition(901, "acme/api", [_label(12, "P1")], shown_to_every_reader=True)])


async def test_a_reindexed_issue_gets_its_label_values_after_its_upsert(claims_on: None) -> None:
    c = _connector()
    connector, record = _reindexing(c)
    await _with_labels(connector)
    order: list[str] = []
    c.data_entities_processor.on_new_records = AsyncMock(side_effect=lambda _: order.append("upsert"))
    write = c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(
        side_effect=lambda *_: order.append("claims"))

    await connector.reindex_records([record])

    assert order == ["upsert", "claims"]
    (_, chunk, keys, reads), _ = write.await_args
    assert (chunk, keys) == (1, [f"{CONNECTOR}/{KIND}:901"])
    assert [r.values for r in reads] == [{f"{CONNECTOR}/{KIND}:901": ["12"]}]


async def test_a_reindexed_issue_is_stamped_with_the_pass_it_was_read_under_not_one_a_sync_saved_since(
    claims_on: None,
) -> None:
    c = _connector()
    connector, record = _reindexing(c)
    await _with_labels(connector)
    read_under = connector.label_attributes.found
    assert read_under is not None

    def sync_starts(_: object) -> None:
        # A sync that starts during the upsert resets the pass and saves a catalog that raised the generation.
        connector.label_attributes.reset()
        connector.label_attributes.found = replace(read_under, read_gen=read_under.read_gen + 7, fetched={})

    c.data_entities_processor.on_new_records = AsyncMock(side_effect=sync_starts)
    write = c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    await connector.reindex_records([record])

    (_, chunk, keys, reads), _ = write.await_args
    assert (chunk, keys) == (1, [f"{CONNECTOR}/{KIND}:901"])
    assert [(r.values, r.read_gen) for r in reads] == [({f"{CONNECTOR}/{KIND}:901": ["12"]}, read_under.read_gen)]


async def test_a_reindex_whose_values_cannot_be_written_reports_it(claims_on: None) -> None:
    c = _connector()
    connector, record = _reindexing(c)
    await _with_labels(connector)
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=RuntimeError("store"))

    with pytest.raises(LabelValuesUnwrittenError):
        await connector.reindex_records([record])


async def test_a_reindex_that_stored_nothing_writes_no_values_and_keeps_none(claims_on: None) -> None:
    c = _connector()
    connector, record = _reindexing(c, stored=RuntimeError("graph"))
    await _with_labels(connector)
    write = c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    with pytest.raises(RuntimeError, match="graph"):
        await connector.reindex_records([record])

    write.assert_not_awaited()
    assert connector.label_attributes.take_reindexed([record]) == []


# ---------------------------------------------------------------- the budget the pass is measured by


@pytest.mark.parametrize(("outstanding", "reads", "deferred"), [(3, 2, True), (2, 3, False)])
async def test_a_further_label_page_never_spends_a_call_sync_owes(
    claims_on: None, outstanding: int, reads: int, deferred: bool,
) -> None:
    """Two repositories, the first with two pages of labels, five calls left: owing three leaves two, one page each."""
    c = _connector()
    repos = [make_repo(repo_id=901, name="api"), make_repo(repo_id=902, name="web")]
    window = AccountWindow(limit=100, remaining=5, reset_in_s=600.0, window_s=3600.0)
    c.repos.git = SimpleNamespace(_account_window=lambda: window, _outstanding=AsyncMock(return_value=outstanding))
    first, second = ok_response([_label(11, "bug")]), ok_response([_label(12, "P1")])
    first.has_next_page = True
    asked: list[tuple[int, int]] = []

    async def ds_call(_method: object, repo_id: int, *, per_page: int, page: int) -> Any:  # noqa: ANN401
        asked.append((repo_id, page))
        return {(901, 1): first, (901, 2): second}.get((repo_id, page), ok_response([]))

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    labels = LabelAttributes(c)

    assert await labels.affordable(repos) is True
    await labels.load(repos, complete=True)

    assert len(asked) == (1 if deferred else reads)
    assert labels.deferred is deferred and (labels.found is None) is deferred
    assert await _catalog_keys(c) == ([] if deferred else [f"{CONNECTOR}/{KIND}:901", f"{CONNECTOR}/{KIND}:902"])


async def test_the_account_window_is_the_one_github_last_reported() -> None:
    reset = int(time.time()) + 600

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[], headers={
            "x-ratelimit-resource": "core", "x-ratelimit-limit": "5000", "x-ratelimit-remaining": "40",
            "x-ratelimit-reset": str(reset)})

    ds = GitHubAsyncDataSource(_github_client(), transport=httpx.MockTransport(handler))
    window = GitSync._account_window(SimpleNamespace(c=SimpleNamespace(data_source=ds)))
    assert (window.limit, window.remaining, window.reserve_percent) == (5000, 5000, ds._rest._reserve_percent)

    await ds.list_labels(9, per_page=1, page=1)

    window = GitSync._account_window(SimpleNamespace(c=SimpleNamespace(data_source=ds)))
    assert (window.limit, window.remaining) == (5000, 40)
    assert window.reserve_percent == ds._rest._reserve_percent > 0


@pytest.mark.parametrize("bad_page", [1, 2])
async def test_a_repository_listing_that_is_not_a_list_is_a_failed_read(bad_page: int) -> None:
    """Discovery reads every page; a short list called complete would drop the catalog of the repositories missing."""
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"message": "odd"} if page == bad_page else [{"id": i} for i in range(100)])

    ds = GitHubAsyncDataSource(_github_client(), transport=httpx.MockTransport(handler))
    res = await ds.list_user_repos(None, "all")
    assert res.success is False and not res.data


async def test_listing_an_unchanged_issue_again_starts_no_indexing(claims_on: None) -> None:
    """An issue listed again with the same ``updated_at`` (a sweep from the first issue, as a re-read owed after a retype
    or a deleted label lists every issue) is saved with its values and a claim write, and no indexing event: the
    revision it is saved with is its ``updated_at``, and its claims are no part of what indexing reads."""
    c = _connector()
    repo = make_repo(repo_id=901, name="api")
    sync = _sweep(c, repo, [_listed_issue(5, [_label(12, "P1")])], ok_response([_label(12, "P1")]))
    c.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    await sync.fetch_issues_batched(repo)
    (listed, _), = [x for call in c.data_entities_processor.on_new_records.await_args_list for x in call.args[0]]
    assert listed.source_attributes == {f"{CONNECTOR}/{KIND}:901": ["12"]}

    stored = listed.model_copy(update={"id": "stored-id", "version": 1, "source_attributes": None,
                                       "indexing_status": ProgressStatus.COMPLETED.value})
    proc, tx = _make_processor(), _make_tx_store()
    tx.get_record_by_external_id.return_value = stored
    ctx = AsyncMock()
    ctx.__aenter__, ctx.__aexit__ = AsyncMock(return_value=tx), AsyncMock(return_value=False)
    proc.data_store_provider.transaction.return_value = ctx

    await proc.on_new_records([(listed, [])])

    proc.messaging_producer.send_messages.assert_not_awaited()
    assert listed.indexing_status == ProgressStatus.COMPLETED.value

    moved = listed.model_copy(update={"external_revision_id": str(int(listed.external_revision_id) + 1)})
    await proc.on_new_records([(moved, [])])
    proc.messaging_producer.send_messages.assert_awaited_once()
