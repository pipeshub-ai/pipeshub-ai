# pyright: ignore-file

"""Zoom connector fixtures: the zoom_sim suite, against the connectors-simulator's Zoom simulator (sim_world.py)."""

from connectors.zoom.sim_world import (  # noqa: F401 - fixtures of the zoom_sim suite
    zoom_oauth_config,
    zoom_sim,
    zoom_sim_people,
    zoom_world,
)
