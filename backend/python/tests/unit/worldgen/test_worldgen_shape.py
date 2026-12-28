"""The generated world holds the distributions its ``Shape`` declares, within tolerance, at a size where they are measurable."""
from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from tests.worldgen import Manifest, Stores, World, WorldSpec, build

SPEC = WorldSpec(records=40_000, seed=20261222, vectors=False)
S = SPEC.shape


@pytest.fixture(scope="module")
def manifest() -> Manifest:
    return asyncio.run(build(SPEC, Stores(None), sample_records=200, sample_chunks=6))


def by_kind(m: Manifest, key: str) -> Counter:
    out: Counter = Counter()
    for c in m.chunks.values():
        out[c["kind"]] += c["info"][key] if key in c["info"] else 0
    return out


@pytest.mark.timeout(120)
def test_the_connector_mix_holds(manifest: Manifest) -> None:
    records, attachments = by_kind(manifest, "records"), by_kind(manifest, "attachments")
    for kind, share, _ in S.mix:
        assert (records[kind] - attachments[kind]) / SPEC.records == pytest.approx(share, abs=0.005), kind
    assert records["kb"] / SPEC.records == pytest.approx(S.kb_share, abs=0.005)
    assert attachments["wiki"] / (records["wiki"] - attachments["wiki"]) == pytest.approx(S.attachment, abs=0.02)


def test_folders_trash_and_acl_hold(manifest: Manifest) -> None:
    records, folders, deleted = by_kind(manifest, "records"), by_kind(manifest, "folders"), by_kind(manifest, "deleted")
    for kind, share in S.folder_share:
        assert folders[kind] / records[kind] == pytest.approx(share, abs=0.02), kind
    connector = sum(records[k] for k, _, _ in S.mix)
    assert sum(deleted.values()) / connector == pytest.approx(1 / S.trash_every, abs=0.005)
    assert deleted["kb"] == 0                                  # uploads are never in the trash here
    acl = manifest.counts["acl_records"] / connector
    assert S.item_acl * 0.85 <= acl <= S.item_acl + S.break_folder + S.restricted_page   # item ACLs plus the breaks and restricted pages
    assert manifest.counts["breaks"] > 0 and manifest.counts["restricted_pages"] > 0


def test_depth_and_fan_out_hold(manifest: Manifest) -> None:
    depth = {k: 0 for k, _ in S.max_depth}
    for c in manifest.chunks.values():
        depth[c["kind"]] = max(depth[c["kind"]], c["info"]["max_depth"] - (1 if c["kind"] == "wiki" else 0))   # an attachment sits one below its page
    assert all(depth[k] <= d for k, d in S.max_depth), depth
    assert depth["drive"] == S.depth("drive") and depth["kb"] == S.depth("kb") and depth["ticket"] == 3   # the deep chains are reached
    hist = {int(k): v for k, v in manifest.shape["depth_hist"].items()}
    assert hist[1] > hist[2] > hist[4]                         # most records sit near the top
    top = manifest.shape["fanout_top"]
    assert top[0] >= 20 * (manifest.counts["records"] / max(1, sum(c["info"].get("folders", 0) for c in manifest.chunks.values())))   # a few huge folders


def test_principals_and_sharing_hold(manifest: Manifest) -> None:
    w = World(SPEC)
    assert manifest.counts["users"] == max(S.min_users, min(S.max_users, SPEC.records // S.records_per_user))
    rgs = [c for c in w.chunks if c.kind != "kb"]
    assert manifest.shape["org_wide_record_groups"] == sum(1 for c in rgs if c.j % S.org_wide_every == 7)
    assert manifest.shape["private_record_groups"] > 10 * manifest.shape["org_wide_record_groups"]
    for v in manifest.viewers:
        groups = w.user_groups(int(v["key"][1:]))
        assert len(groups) <= 3 if v["restricted"] else len(groups) > 3     # one group and its ancestors, or eight and theirs
    readable = [len(v["readable_record_groups"]) for v in manifest.viewers]
    narrow = [len(v["readable_record_groups"]) for v in manifest.viewers if v["restricted"]]
    assert max(narrow) < max(readable)                         # restricted viewers read less than the widest normal one


def test_the_oracle_sample_mixes_shapes_and_verdicts(manifest: Manifest) -> None:
    tags = Counter(t for r in manifest.access["records"] for t in r[3])
    assert {"break", "restricted", "acl", "deleted", "folder", "deep"} <= set(tags)
    admitted = [len(a) for a in manifest.access["admitted"].values()]
    n = len(manifest.access["records"])
    assert 0 < min(admitted) and max(admitted) < n            # every viewer reads something and none reads everything
    deleted = {r[0] for r in manifest.access["records"] if "deleted" in r[3]}
    assert not deleted & {x for a in manifest.access["admitted"].values() for x in a}   # nobody reads the trash
