"""One spec gives one manifest: same seed, same sha256, in this process and in another with a different hash seed."""
from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
import sys
from pathlib import Path

from tests.worldgen import Stores, WorldSpec, build

ROOT = Path(__file__).resolve().parents[3]
SPEC = WorldSpec(records=1500, seed=41, points_per_record=2, dim=8)


def plan(spec: WorldSpec) -> str:
    return asyncio.run(build(spec, Stores(None), sample_records=200, sample_chunks=6)).sha256


def test_the_same_seed_gives_the_same_manifest() -> None:
    assert plan(SPEC) == plan(SPEC)


def test_the_hash_does_not_depend_on_the_interpreter_hash_seed() -> None:
    code = ("import asyncio; from tests.worldgen import Stores, WorldSpec, build; "
            "print(asyncio.run(build(WorldSpec(records=1500, seed=41, points_per_record=2, dim=8), Stores(None), sample_records=200, sample_chunks=6)).sha256)")
    out = {subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**os.environ, "PYTHONHASHSEED": h}, capture_output=True, text=True,
                          check=True).stdout.strip() for h in ("1", "2")}
    assert out == {plan(SPEC)}


def test_a_change_to_the_seed_size_org_or_shape_changes_the_manifest() -> None:
    base = plan(SPEC)
    changed = [dataclasses.replace(SPEC, seed=42), dataclasses.replace(SPEC, records=1600), dataclasses.replace(SPEC, org_id="org-under-test"),
               dataclasses.replace(SPEC, shape=dataclasses.replace(SPEC.shape, item_acl=0.2)), dataclasses.replace(SPEC, vectors=False)]
    hashes = [plan(s) for s in changed]
    assert base not in hashes and len(set(hashes)) == len(hashes)


def test_every_row_carries_the_world_org() -> None:
    from tests.worldgen.world import World, gen_chunk, struct_rows

    w = World(dataclasses.replace(SPEC, org_id="org-under-test"))
    nodes, _ = struct_rows(w)
    docs = [d for rows in nodes.values() for d in rows if "orgId" in d]
    for c in w.chunks:
        g = gen_chunk(w, c)
        docs += [d for rows in g["nodes"].values() for d in rows] + g["links"]
    assert docs and {d["orgId"] for d in docs} == {"org-under-test"}
    assert nodes["organizations"][0]["id"] == "org-under-test"
