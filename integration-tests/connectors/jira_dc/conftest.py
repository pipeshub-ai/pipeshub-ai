# pyright: ignore-file

"""Jira Data Center connector fixtures: the jira_dc_sim suite against the connectors-simulator's Jira Data Center
simulator (JIRA_DC_SIM_ITS.md). The fixtures live in ``jdc_sim_world.py``."""

import pytest
from connectors.jira_dc.jdc_sim_world import (  # noqa: F401 - fixtures of the jira_dc_sim suite
    jira_dc_sim,
    jira_dc_sim_people,
    jira_dc_sim_world,
)


@pytest.fixture(autouse=True)
def _known_bugs_of_this_test(request: pytest.FixtureRequest) -> None:
    """Each test reports only the known bugs its own checks met."""
    if "jira_dc_sim_world" in request.fixturenames:
        request.getfixturevalue("jira_dc_sim_world").known_seen = []
