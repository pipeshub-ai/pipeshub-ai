# pyright: ignore-file

"""Slack Workspace connector fixtures: the slack_sim suite against the connectors-simulator (sim_world.py)."""

from connectors.slack.sim_world import (  # noqa: F401 - fixtures of the slack_sim suite
    slack_sim,
    slack_sim_people,
    slack_world,
)
