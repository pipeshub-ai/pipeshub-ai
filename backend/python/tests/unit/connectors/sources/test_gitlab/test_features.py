"""What a project payload says about its features, and what that makes the sync do."""

from types import SimpleNamespace

import pytest

from app.connectors.sources.gitlab.features import FeatureStates


@pytest.mark.parametrize(("payload", "expected"), [
    ({}, set()),
    ({"repository_access_level": "enabled", "issues_access_level": "private",
      "merge_requests_access_level": "enabled"}, set()),
    ({"repository_access_level": "disabled"}, {"repository"}),
    ({"issues_access_level": "Disabled"}, {"issues"}),
    ({"merge_requests_access_level": "disabled", "issues_access_level": "disabled"}, {"issues", "merge requests"}),
    ({"repository_access_level": None, "issues_access_level": 0, "merge_requests_access_level": ""}, set()),
])
def test_only_a_feature_that_reads_disabled_is_turned_off(payload, expected) -> None:
    assert FeatureStates(SimpleNamespace(**payload)).disabled() == expected


def test_a_missing_level_is_never_read_as_disabled() -> None:
    states = FeatureStates(SimpleNamespace())
    assert (states.repository, states.issues, states.merge_requests) == (None, None, None)
    assert states.disabled() == set()
