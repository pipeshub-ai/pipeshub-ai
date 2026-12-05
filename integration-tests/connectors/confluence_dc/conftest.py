# pyright: ignore-file

"""Confluence Data Center connector fixtures: the confluence_dc_sim suite against the connectors-simulator's Confluence
Data Center simulator (CONFLUENCE_DC_SIM_ITS.md). The fixtures live in ``cdc_sim_world.py``."""

import pytest
from connectors.confluence_dc.cdc_sim_world import (  # noqa: F401 - fixtures of the confluence_dc_sim suite
    confluence_dc_sim,
    confluence_dc_sim_people,
    confluence_dc_sim_world,
)


@pytest.fixture(autouse=True)
def _known_bugs_of_this_test(request: pytest.FixtureRequest) -> None:
    """Each test reports only the known bugs its own checks met."""
    if "confluence_dc_sim_world" in request.fixturenames:
        request.getfixturevalue("confluence_dc_sim_world").known_seen = []
