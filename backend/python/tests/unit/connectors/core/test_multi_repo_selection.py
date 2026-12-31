"""Many repositories in one GitHub or GitLab connector instance: the repository field, the save and enable
check, the branch rule, and which saves owe a full sync."""

from __future__ import annotations

import pytest

from app.connectors.core.registry.code_indexing_flags import (
    branch_filter_field,
    code_branch,
    code_filters_need_full_sync,
    repository_filter_field,
)
from app.connectors.core.registry.filters import (
    MAX_REPOS_PER_INSTANCE,
    FilterCollection,
    sync_filter_selection_problems,
)
from app.connectors.sources.github.connector import GithubConnector
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.gitlab.connector import GitLabConnector
from app.connectors.sources.gitlab_personal.connector import GitLabPersonalConnector

REPO_KEYS = {GitHubTeamsConnector: "repo_ids", GithubConnector: "repo_ids",
             GitLabConnector: "project_ids", GitLabPersonalConnector: "project_ids"}


def _schema(key: str) -> list[dict]:
    return [repository_filter_field(key).to_schema_dict(), branch_filter_field().to_schema_dict()]


def _repos(key: str, n: int, *, operator: str = "in", row_type: str = "multiselect") -> dict:
    return {key: {"operator": operator, "type": row_type, "value": [f"acme/r{i}" for i in range(n)]}}


def _config(sync: dict) -> dict:
    return {"filters": {"sync": {"values": sync}, "indexing": {}}}


@pytest.mark.parametrize("connector", list(REPO_KEYS))
def test_every_variant_offers_a_capped_multiselect_of_repositories(connector: type) -> None:
    fields = {f["name"]: f for f in connector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]}
    field = fields[REPO_KEYS[connector]]
    assert field["filterType"] == "multiselect"
    assert field["required"] is True
    assert field["maxSelections"] == MAX_REPOS_PER_INSTANCE == 50
    assert field["operators"] == ["in"]


@pytest.mark.parametrize("key", ["repo_ids", "project_ids"])
@pytest.mark.parametrize("n", [1, 2, 50])
def test_one_to_fifty_repositories_are_accepted(key: str, n: int) -> None:
    assert sync_filter_selection_problems(_schema(key), _repos(key, n)) == []


@pytest.mark.parametrize("key", ["repo_ids", "project_ids"])
def test_a_single_repository_saved_as_a_select_row_stays_valid(key: str) -> None:
    """No config migration: a row written while the field was a single select is read as it is."""
    assert sync_filter_selection_problems(_schema(key), _repos(key, 1, row_type="select")) == []
    parsed = FilterCollection.from_dict(_repos(key, 1, row_type="select"))
    assert parsed.get_value(key) == ["acme/r0"]


@pytest.mark.parametrize("key", ["repo_ids", "project_ids"])
def test_more_than_fifty_is_refused_with_the_count_and_the_cap(key: str) -> None:
    (problem,) = sync_filter_selection_problems(_schema(key), _repos(key, 51))
    assert problem == (
        "Repositories has 51 selections; one connector instance syncs at most 50. "
        "Remove 1, or add another connector instance for the rest."
    )


def test_no_repository_is_refused() -> None:
    (problem,) = sync_filter_selection_problems(_schema("repo_ids"), {}, action="saving")
    assert problem == "Select at least one entry in Repositories before saving."


def test_a_not_in_rule_is_refused() -> None:
    """``not_in`` would sync every other repository the token sees."""
    (problem,) = sync_filter_selection_problems(_schema("repo_ids"), _repos("repo_ids", 2, operator="not_in"))
    assert "unsupported 'not_in' rule" in problem


def test_a_branch_with_several_repositories_is_refused() -> None:
    values = {**_repos("project_ids", 2), "branch": {"operator": "in", "type": "select", "value": ["main"]}}
    (problem,) = sync_filter_selection_problems(_schema("project_ids"), values)
    assert problem.startswith("Branch applies only when one repository is selected (2 are).")


def test_a_branch_with_one_repository_is_accepted() -> None:
    values = {**_repos("repo_ids", 1), "branch": {"operator": "in", "type": "select", "value": ["main"]}}
    assert sync_filter_selection_problems(_schema("repo_ids"), values) == []


def test_a_branch_applies_to_none_of_several_repositories() -> None:
    """A config written around the save check never applies one repository's branch to the others."""
    branch = {"branch": {"operator": "in", "type": "select", "value": ["release/1"]}}
    assert code_branch(FilterCollection.from_dict({**_repos("repo_ids", 1), **branch})) == "release/1"
    assert code_branch(FilterCollection.from_dict({**_repos("repo_ids", 2), **branch})) is None
    assert code_branch(FilterCollection.from_dict({**_repos("project_ids", 3), **branch})) is None
    # A blank entry is no repository, as the save check counts: the one real repository keeps its branch.
    blank = {"repo_ids": {"operator": "in", "type": "multiselect", "value": ["acme/r0", ""]}}
    assert sync_filter_selection_problems(_schema("repo_ids"), {**blank, **branch}) == []
    assert code_branch(FilterCollection.from_dict({**blank, **branch})) == "release/1"


@pytest.mark.parametrize("key", ["repo_ids", "project_ids"])
@pytest.mark.parametrize(("before", "after"), [(1, 2), (3, 2), (2, 50)])
def test_adding_or_removing_repositories_owes_no_full_sync(key: str, before: int, after: int) -> None:
    """An added repository syncs in full on its own; the run's scope reconciliation removes a dropped one."""
    assert not code_filters_need_full_sync(_config(_repos(key, before)), _config(_repos(key, after)))


def test_another_sync_filter_change_still_owes_a_full_sync() -> None:
    old = _repos("repo_ids", 2)
    new = {**old, "exclude_paths": {"operator": "in", "type": "list", "value": ["vendor/"]}}
    assert code_filters_need_full_sync(_config(old), _config(new))


def test_a_first_save_still_owes_a_full_sync() -> None:
    assert code_filters_need_full_sync({"filters": {}}, _config(_repos("repo_ids", 2)))
