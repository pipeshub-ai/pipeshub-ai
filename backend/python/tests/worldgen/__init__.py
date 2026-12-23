"""Synthetic world generator: one organisation's records, users, groups, connectors, grants, hierarchies and vectors, built through the
product's own write paths, deterministic per seed. ``WorldSpec`` -> ``build`` -> ``Manifest`` (counts, measured shape, oracle facts);
``verify`` checks a store against a manifest. README.md in this folder says how to run it.
"""
from .load import Stores, build, passed, verify
from .manifest import Manifest
from .world import Shape, World, WorldSpec

__all__ = ["Manifest", "Shape", "Stores", "World", "WorldSpec", "build", "passed", "verify"]
