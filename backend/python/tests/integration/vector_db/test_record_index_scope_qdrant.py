# ruff: noqa: ANN201, E731
"""The record index scope part on a real Qdrant server: the conditional writes, the three sets of one predicate builder, and the
permission parity of `tests/permissions/test_record_index_parity.py` with the documents and the points in Qdrant (the graph is the world of
the permission kit). Qdrant is the only store with a record index today (`IVectorDBService.record_index`).

  docker run -d --name cc-sp-qdrant -p 127.0.0.1:16533:6333 qdrant/qdrant:v1.20.2
  QDRANT_HOST=localhost QDRANT_PORT=16533 QDRANT_PREFER_GRPC=false pytest tests/integration/vector_db/test_record_index_scope_qdrant.py -m integration
"""

from __future__ import annotations

import random

import pytest

from app.services.vector_db import scope_expr as sx
from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.qdrant.record_index import QdrantRecordIndex
from app.services.vector_db.record_index import (
    RecordIndexDocument,
    RecordIndexQuery,
    ScopeArm,
    TooManyMatches,
)
from tests.integration.vector_db.conftest import make_collection
from tests.permissions import test_record_index_parity as parity
from tests.permissions.rewrite_kit import Env
from tests.permissions.scenario import WorldStore

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800), pytest.mark.asyncio(loop_scope="module")]

ORG = "ab" * 12
W = WorldStore()


@pytest.fixture(autouse=True)
def _writers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)


@pytest.fixture
async def index(qdrant_service, monkeypatch: pytest.MonkeyPatch):
    """A record index of its own on the shared server, served by the vector service for this test only, and dropped after."""
    idx = QdrantRecordIndex(qdrant_service, make_collection("cc_sp_ri"))
    monkeypatch.setattr(qdrant_service, "record_index", lambda: idx)
    yield idx
    if await idx.exists():
        await qdrant_service.get_service_client().delete_collection(idx._collection)


@pytest.fixture
async def make_env(qdrant_service, index):
    envs: list[Env] = []

    async def make(name: str = "golden/confluence_hr") -> Env:
        env = await Env.make(W.world(name), qdrant_service, collection=make_collection("cc_sp_pts"), settle_seconds=60.0)
        envs.append(env)
        return env

    yield make
    for env in envs:
        env.close()
        await qdrant_service.delete_collection(env.loaded.collection)


def _doc(rid: str, **access) -> RecordIndexDocument:
    return RecordIndexDocument(ORG, rid, 1, "c1", "TEST", "TICKET", attr_kw=[f"status={rid}"], access={"connectorIds": ["c1"], **access})


async def test_an_insert_carries_its_scope_and_a_rewrite_of_an_existing_document_takes_only_its_attributes(index) -> None:
    await index.ensure_collection()
    first = {"scopeStamp": "container", "scopeFieldsVersion": 6, "scopeGeneration": 1, "recordGroupIds": ["g1"]}
    assert (await index.upsert([_doc("r1", **first)], fence=100)).completed
    later = {"scopeStamp": "legacy", "scopeFieldsVersion": 0, "scopeGeneration": 0, "recordGroupIds": ["g9"]}
    doc = _doc("r1", **later)
    doc.attr_kw = ["status=new"]
    assert (await index.upsert([doc], fence=200)).completed
    held = (await index.read_scope(ORG, ["r1"]))["r1"]
    assert held["scopeStamp"] == "container" and held["recordGroupIds"] == ["g1"] and held["scopeFence"] == 100
    points = await index._client.retrieve(collection_name=index._collection, ids=[_point("r1")], with_payload=True)
    assert points[0].payload["attr_kw"] == ["status=new"]


@pytest.mark.parametrize("their_fence", [100, 200], ids=["older_fence", "same_fence"])
async def test_a_document_another_writer_inserted_after_this_writers_probe_takes_this_writers_attributes(index, monkeypatch,
                                                                                                         their_fence) -> None:
    """Both writers found the document absent; the other one's insert lands first, under an older fence or the very same one. `insert_only`
    keeps its scope part and fence, and this write's attributes still land before the write says completed."""
    await index.ensure_collection()
    other = _doc("r1", scopeStamp="container", scopeFieldsVersion=6, scopeGeneration=1, recordGroupIds=["g1"])
    client, real = index._client, index._client.retrieve
    probes = []

    async def probe_then_race(**kw) -> list:
        if not probes:
            probes.append(kw)
            found = await real(**kw)
            assert (await QdrantRecordIndex.upsert(index, [other], fence=their_fence)).completed      # the other writer, after this one's probe
            return found
        return await real(**kw)

    monkeypatch.setattr(client, "retrieve", probe_then_race)
    mine = _doc("r1", scopeStamp="legacy", scopeFieldsVersion=0, scopeGeneration=0, recordGroupIds=["g9"])
    mine.attr_kw, mine.record_version = ["status=mine"], 2
    outcome = await index.upsert([mine], fence=200)
    assert outcome.completed and outcome.inserted == frozenset()
    monkeypatch.setattr(client, "retrieve", real)
    alone = _doc("r2", scopeStamp="legacy", scopeFieldsVersion=0, scopeGeneration=0, recordGroupIds=["g9"])
    assert (await index.upsert([alone], fence=300)).inserted == {"r2"}
    held = (await index.read_scope(ORG, ["r1"]))["r1"]
    assert held["scopeStamp"] == "container" and held["recordGroupIds"] == ["g1"] and held["scopeFence"] == their_fence
    point = (await real(collection_name=index._collection, ids=[_point("r1")], with_payload=True))[0]
    assert point.payload["attr_kw"] == ["status=mine"] and point.payload["recordVersion"] == 2


def _point(rid: str) -> str:
    from app.services.vector_db.qdrant.record_index import point_id

    return point_id(ORG, rid)


async def test_a_scope_write_lands_only_above_the_stored_fence_and_the_marker_lands_over_any(index) -> None:
    await index.ensure_collection()
    await index.upsert([_doc("r1", scopeStamp="container", scopeFieldsVersion=6, scopeGeneration=1)], fence=500)
    assert (await index.write_scope(ORG, {"r1": {"scopeStamp": "override", "aclScope": ["x"]}}, fence=400)).completed
    assert (await index.read_scope(ORG, ["r1"]))["r1"]["scopeStamp"] == "container"      # an older writer is refused
    await index.write_scope(ORG, {"r1": {"scopeStamp": "override", "aclScope": ["x"]}}, fence=600)
    held = (await index.read_scope(ORG, ["r1"]))["r1"]
    assert held["scopeStamp"] == "override" and held["aclScope"] == ["x"] and held["scopeFence"] == 600
    await index.write_scope(ORG, {"r1": {"scopeStamp": "legacy", "scopeFieldsVersion": 0}}, fence=None)
    held = (await index.read_scope(ORG, ["r1"]))["r1"]
    assert held["scopeStamp"] == "legacy" and held["scopeFieldsVersion"] == 0 and held["scopeFence"] == 600
    await index.write_scope("cd" * 12, {"r1": {"scopeStamp": "container"}}, fence=None)      # another organisation's write matches nothing
    assert (await index.read_scope(ORG, ["r1"]))["r1"]["scopeStamp"] == "legacy"


async def test_a_settle_matches_its_own_insert_and_not_a_replacement_another_writer_inserted_at_a_lower_fence(index) -> None:
    await index.ensure_collection()
    mine = await index.upsert([_doc("r1", scopeStamp="container", scopeFieldsVersion=0)], fence=200)
    assert mine.inserted == {"r1"} and mine.insert_id
    assert (await index.delete(ORG, ["r1"])).completed
    theirs = await index.upsert([_doc("r1", scopeStamp="container", scopeFieldsVersion=0, aclScope=["old"])], fence=100)
    assert theirs.inserted == {"r1"} and theirs.insert_id != mine.insert_id
    assert (await index.write_scope(ORG, {"r1": {"scopeFieldsVersion": 6}}, fence=201, insert_id=mine.insert_id)).completed
    assert (await index.read_scope(ORG, ["r1"]))["r1"]["scopeFieldsVersion"] == 0      # not this write's insert: left alone
    await index.write_scope(ORG, {"r1": {"scopeFieldsVersion": 6}}, fence=201, insert_id=theirs.insert_id)
    held = (await index.read_scope(ORG, ["r1"]))["r1"]
    assert held["scopeFieldsVersion"] == 6 and held["scopeFence"] == 201


async def test_the_unstamped_listing_holds_what_carries_no_stamp_of_this_version_and_generation(index) -> None:
    await index.ensure_collection()
    await index.upsert([_doc("ok", scopeStamp="container", scopeFieldsVersion=6, scopeGeneration=2),
                        _doc("refused", scopeStamp="legacy", scopeFieldsVersion=6, scopeGeneration=2),
                        _doc("stale", scopeStamp="legacy", scopeFieldsVersion=0, scopeGeneration=0),
                        _doc("old", scopeStamp="container", scopeFieldsVersion=6, scopeGeneration=1),
                        _doc("never")], fence=1)
    got = await index.unstamped_ids(ORG, "c1", version=6, generation=2, limit=100)
    assert sorted(got) == ["never", "old", "stale"]


STAMPS = ("container", "union", "intersection", "override", "legacy")


def _random_access(rng: random.Random) -> dict:
    ids = ["a", "b", "c"]
    out = {"connectorIds": rng.sample(["c1", "c2"], rng.randint(0, 2)), "recordGroupIds": rng.sample(ids, rng.randint(0, 2)),
           "rootRecordGroupIds": rng.sample(ids, rng.randint(0, 1)), "pathIds": rng.sample(ids, rng.randint(0, 2)),
           "aclScope": rng.sample(ids, rng.randint(0, 2))}
    if rng.random() < 0.8:
        out["scopeStamp"] = rng.choice(STAMPS)
    if rng.random() < 0.8:
        out["scopeFieldsVersion"] = rng.choice([6, 5])
    if rng.random() < 0.8:
        out["scopeGeneration"] = rng.choice([3, 4])
    return out


async def test_the_three_sets_partition_every_document_on_the_server(index) -> None:
    rng = random.Random(5)
    await index.ensure_collection()
    docs = {f"d{i:03d}": _random_access(rng) for i in range(300)}
    await index.upsert([_doc(r, **a) for r, a in docs.items()], fence=1)
    payloads = {r: {"orgId": ORG, **a} for r, a in docs.items()}
    for _ in range(40):
        pick = lambda xs: frozenset(rng.sample(xs, rng.randint(0, len(xs))))
        flt = ScopeFilter(current=pick(["c1", "c2"]), open_apps=pick(["c1", "c2"]), readable_groups=pick(["a", "b", "c"]),
                          readable_scopes=pick(["a", "b", "c"]), excluded=pick(["a", "b", "c"]), version=6, generation=3,
                          pending=pick(["a", "b", "c"]), blocked=pick(["c1", "c2"]))
        sets = {arm: set(await index.record_ids(RecordIndexQuery(ORG, flt, arm=arm), limit=1000)) for arm in ScopeArm}
        hidden = {r for r, p in payloads.items() if sx.evaluate(sx.stamp_hides(flt), p)}
        assert not sets[ScopeArm.ADMITTED] & sets[ScopeArm.UNDECIDED] and not hidden & (sets[ScopeArm.ADMITTED] | sets[ScopeArm.UNDECIDED])
        assert sets[ScopeArm.ADMITTED] | sets[ScopeArm.UNDECIDED] | hidden == set(docs)
        assert sets[ScopeArm.CANDIDATES] == sets[ScopeArm.ADMITTED] | sets[ScopeArm.UNDECIDED]
        for arm, node in ((ScopeArm.ADMITTED, sx.stamp_admits(flt)), (ScopeArm.UNDECIDED, sx.undecided(flt))):
            assert sets[arm] == {r for r, p in payloads.items() if sx.evaluate(node, p)}, (arm, flt)
        assert await index.count(RecordIndexQuery(ORG, flt, arm=ScopeArm.UNDECIDED)) == len(sets[ScopeArm.UNDECIDED])
    with pytest.raises(TooManyMatches):
        await index.record_ids(RecordIndexQuery(ORG, ScopeFilter(current=frozenset({"c1"}), version=6, generation=-1), arm=ScopeArm.UNDECIDED), limit=10)


@pytest.mark.parametrize("name", ["golden/confluence_hr", "golden/drive_q4", "golden/sharepoint_tree", "golden/linear_teams"])
async def test_settled_parity(make_env, name: str) -> None:
    await parity.check_settled(make_env, name)


@pytest.mark.parametrize("name", ["golden/confluence_hr", "golden/sharepoint_tree"])
async def test_every_step_of_a_rewrite_keeps_parity(make_env, name: str) -> None:
    await parity.check_rewrite_steps(make_env, name)


async def test_a_whole_connector_change_during_the_full_back_fill_keeps_parity(make_env) -> None:
    await parity.check_whole_backfill(make_env, "golden/confluence_hr")


async def test_a_running_sync_keeps_parity(make_env) -> None:
    await parity.check_sync_running(make_env, "golden/confluence_hr")


@pytest.mark.parametrize("seed", [0, 3])
async def test_random_sequences_committed_mid_write_keep_parity(make_env, seed: int) -> None:
    await parity.check_random_midflight(make_env, seed)
