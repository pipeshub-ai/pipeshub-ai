"""``loopback_fakes.admitted``: a fake vendor of the test's own on loopback is reachable, and only while it is open.

A Jira toolset saved with an API token sends it to its site URL, which must be an Atlassian Cloud site
(``atlassian_cloud_site_root``). A fake Jira on ``127.0.0.1`` is no such site: the engine lanes' Jira toolset failed
to load (``ToolsetMisconfiguredError``) and their runs waited for tools that never came. Admitting the fake's origin
admits its host as a site too, the way an operator allows a simulator.
"""

from __future__ import annotations

import os

import pytest

from app.agents.tools.factories.base import ToolsetMisconfiguredError
from app.agents.tools.factories.jira import JiraClientFactory
from app.sources.external.common.atlassian import (
    ALLOWED_SITE_HOSTS_ENV,
    atlassian_cloud_site_root,
)
from tests.support import loopback_fakes

FAKE = "http://127.0.0.1:18431"


def test_an_admitted_fake_jira_is_a_site_the_token_may_reach() -> None:
    with loopback_fakes.admitted(FAKE):
        assert atlassian_cloud_site_root(FAKE) == FAKE
        JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": FAKE})


def test_a_fake_jira_is_refused_outside_the_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ALLOWED_SITE_HOSTS_ENV, raising=False)
    with pytest.raises(ValueError, match=r"."):
        atlassian_cloud_site_root(FAKE)
    with pytest.raises(ToolsetMisconfiguredError):
        JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": FAKE})


def test_only_the_admitted_host_becomes_a_site(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ALLOWED_SITE_HOSTS_ENV, raising=False)
    with loopback_fakes.admitted(FAKE), pytest.raises(ValueError, match=r"."):
        atlassian_cloud_site_root("http://10.0.0.7:18431")


def test_the_operator_setting_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ALLOWED_SITE_HOSTS_ENV, "jira-sim.internal")
    with loopback_fakes.admitted(FAKE):
        assert atlassian_cloud_site_root("http://jira-sim.internal") == "http://jira-sim.internal"
    assert os.environ[ALLOWED_SITE_HOSTS_ENV] == "jira-sim.internal"
    monkeypatch.delenv(ALLOWED_SITE_HOSTS_ENV)
    with loopback_fakes.admitted(FAKE):
        pass
    assert ALLOWED_SITE_HOSTS_ENV not in os.environ
