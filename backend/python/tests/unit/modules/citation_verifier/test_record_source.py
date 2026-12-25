"""MEM-V2-CIT-3: the verifier's reads of a record through `IGraphDBProvider` and the record artifact reader."""

from __future__ import annotations

import hashlib
import inspect
from typing import TYPE_CHECKING

from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.citation_verifier.record_source import GraphRecordSource
from app.modules.citation_verifier.verifier import verify_citations
from app.modules.reconciliation.block_identity import BlockIdentity
from app.modules.reconciliation.service import ReconciliationService
from app.utils.citation_fields import block_hash

if TYPE_CHECKING:
    from collections.abc import Callable

TEXT = "The quarterly budget review moved to the third week of March for every team."
SHA = hashlib.sha256(TEXT.encode()).hexdigest()


class FakeGraph:
    """`get_document` as the providers behave: a failed read answers None unless `raise_on_error`."""

    def __init__(self, nodes: dict[str, dict], *, down: bool = False) -> None:
        self.nodes = nodes
        self.down = down

    async def get_document(
        self, document_key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> dict | None:
        assert collection == "records"
        if self.down:
            if raise_on_error:
                raise ConnectionError("graph down")
            return None
        return self.nodes.get(document_key)


class FakeReader:
    def __init__(
        self, stored: dict[str, dict | None], *, down: bool = False, mappings: dict[str, dict] | None = None,
        on_read: Callable[[], None] | None = None,
    ) -> None:
        self.stored = stored
        self.down = down
        self.mappings = mappings or {}
        self.on_read = on_read
        self.reads: list[tuple[str, str]] = []

    async def read_record(self, virtual_record_id: str, org_id: str, **_kw: object) -> dict | None:
        self.reads.append((virtual_record_id, org_id))
        if self.down:
            raise TimeoutError("storage down")
        if self.on_read is not None:
            self.on_read()
        return self.stored.get(virtual_record_id)

    async def lookup_many(self, virtual_record_ids: list[str]) -> dict[str, dict]:
        return {v: self.mappings[v] for v in virtual_record_ids if v in self.mappings}


def node(**fields) -> dict:
    return {
        "id": "rec-1", "orgId": "org-a", "virtualRecordId": "vr-1", "externalRecordId": "ext-1",
        "indexingStatus": "COMPLETED", "isDeleted": False, "externalRevisionId": "etag-1",
        "connectorName": "DRIVE", **fields,
    }


def stored(*blocks: dict) -> dict:
    return {"block_containers": {"blocks": list(blocks), "block_groups": []}}


CITATION = {"citationId": "c1", "recordId": "rec-1", "blockId": "b1", "blockHash": block_hash(SHA), "quote": {"exact": TEXT}}


async def test_the_state_is_read_from_the_record_node() -> None:
    source = GraphRecordSource(FakeGraph({"rec-1": node()}), FakeReader({}), "org-a")
    state = await source.state("rec-1")
    assert state is not None
    assert (state.indexing_status, state.deleted, state.revision, state.connector) == (
        "COMPLETED", False, "etag-1", "DRIVE",
    )
    assert state.placeholders == frozenset({"rec-1", "vr-1", "ext-1"})


async def test_another_orgs_record_is_not_this_orgs() -> None:
    source = GraphRecordSource(FakeGraph({"rec-1": node(orgId="org-b")}), FakeReader({}), "org-a")
    assert await source.state("rec-1") is None


async def test_a_graph_outage_is_unreachable_not_gone() -> None:
    source = GraphRecordSource(FakeGraph({"rec-1": node()}, down=True), FakeReader({}), "org-a")
    [result] = await verify_citations([CITATION], source)
    assert result.status == "unreachable"


async def test_the_blocks_are_the_stored_records() -> None:
    reader = FakeReader({"vr-1": stored(
        {"id": "b1", "type": "text", "data": TEXT, "content_hash": f"{SHA}:{'0' * 32}"},
        {"id": "k1", "type": "code", "data": {"text": "def f(): pass"}, "content_hash": None},
        {"id": "t1", "type": "table_row", "data": {"row_natural_language_text": "x"}},
        {"type": "text", "data": "no id"},
    )})
    source = GraphRecordSource(FakeGraph({"rec-1": node()}), reader, "org-a")
    await source.state("rec-1")
    blocks = await source.blocks("rec-1")
    assert [(b.id, b.type, b.hash, b.text) for b in blocks] == [
        ("b1", "text", block_hash(SHA), TEXT), ("k1", "code", None, "def f(): pass"), ("t1", "table_row", None, None),
    ]
    assert reader.reads == [("vr-1", "org-a")]


async def test_a_record_end_to_end_through_both_reads() -> None:
    reader = FakeReader({"vr-1": stored({"id": "b9", "type": "text", "data": f"New intro. {TEXT}", "content_hash": SHA})})
    source = GraphRecordSource(FakeGraph({"rec-1": node(externalRevisionId="etag-2")}), reader, "org-a")
    [result] = await verify_citations([CITATION], source)
    assert (result.status, result.verified_revision) == ("moved", "etag-2")


async def test_missing_stored_content_is_unreachable_not_changed() -> None:
    source = GraphRecordSource(FakeGraph({"rec-1": node()}), FakeReader({"vr-1": None}), "org-a")
    [result] = await verify_citations([CITATION], source)
    assert result.status == "unreachable"


async def test_a_record_without_a_virtual_id_is_unreachable() -> None:
    reader = FakeReader({})
    source = GraphRecordSource(FakeGraph({"rec-1": node(virtualRecordId=None)}), reader, "org-a")
    [result] = await verify_citations([CITATION], source)
    assert result.status == "unreachable"
    assert reader.reads == []


async def test_a_storage_outage_is_unreachable() -> None:
    source = GraphRecordSource(FakeGraph({"rec-1": node()}), FakeReader({}, down=True), "org-a")
    [result] = await verify_citations([CITATION], source)
    assert result.status == "unreachable"


async def test_a_deleted_node_is_gone() -> None:
    source = GraphRecordSource(FakeGraph({"rec-1": node(isDeleted=True)}), FakeReader({}), "org-a")
    [result] = await verify_citations([CITATION], source)
    assert result.status == "source_gone"


async def test_a_stored_record_of_another_shape_is_unreachable_not_changed() -> None:
    # QA-CIT3-4: a head-only read, or a format this version cannot parse, is not an empty record.
    for shape in ({"record": {"id": "x"}}, {"block_containers": None}, {"block_containers": {"blocks": None}}):
        source = GraphRecordSource(FakeGraph({"rec-1": node(externalRevisionId="etag-2")}), FakeReader({"vr-1": shape}), "org-a")
        [result] = await verify_citations([CITATION], source)
        assert result.status == "unreachable", shape


async def test_a_sentence_edited_away_is_never_verified_on_the_blocks_of_the_new_run() -> None:
    """QA-CIT3-r2-1 S1/S2: the record is COMPLETED with the new blocks while its reconciliation metadata may still be
    the previous run's (the indexer saves it after COMPLETED, and a failed save is never redone). The verifier reads
    the stored blocks, never that metadata, so the old block's hash cannot verify the deleted sentence."""
    old = BlocksContainer(blocks=[
        Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Intro paragraph that stays the same."),
        Block(index=1, type=BlockType.TEXT, format=DataFormat.TXT, data="The launch is approved for the fifth of May by the board."),
    ])
    BlockIdentity.assign(old, "org-a", "vr-1")
    ReconciliationService().build_metadata(old)
    cited = old.model_dump(mode="json")["blocks"][1]
    new = BlocksContainer(blocks=[
        Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Intro paragraph that stays the same."),
        Block(index=1, type=BlockType.TEXT, format=DataFormat.TXT, data="The launch is cancelled."),
    ])
    BlockIdentity.assign(new, "org-a", "vr-1")
    ReconciliationService().build_metadata(new)
    reader = FakeReader({"vr-1": {"block_containers": new.model_dump(mode="json")}})
    citation = {"citationId": "c1", "recordId": "rec-1", "blockId": cited["id"], "blockHash": block_hash(cited["content_hash"]),
                "externalRevisionId": "etag-1", "quote": {"exact": cited["data"]}}
    for token in ("etag-2", "etag-1"):
        source = GraphRecordSource(FakeGraph({"rec-1": node(externalRevisionId=token)}), reader, "org-a")
        [result] = await verify_citations([citation], source)
        assert result.status == "changed", token
    assert "metadata" not in inspect.signature(GraphRecordSource).parameters


async def test_a_block_group_is_citable_by_its_hash() -> None:
    reader = FakeReader({"vr-1": {"block_containers": {
        "blocks": [], "block_groups": [{"id": "g1", "type": "table", "content_hash": SHA}],
    }}})
    source = GraphRecordSource(FakeGraph({"rec-1": node(externalRevisionId="etag-2")}), reader, "org-a")
    [result] = await verify_citations([{**CITATION, "blockId": "g1"}], source)
    assert result.status == "verified"


async def test_cit5_each_block_carries_its_position_and_a_backfill_finds_it_end_to_end() -> None:
    from app.modules.citation_verifier.backfill import locate_blocks

    reader = FakeReader({"vr-1": stored(
        {"id": "b0", "index": 0, "type": "text", "data": "First.", "content_hash": None},
        {"id": "b1", "index": 1, "type": "text", "data": TEXT, "content_hash": f"{SHA}:{'0' * 32}"},
        {"id": "b2", "index": True, "type": "text", "data": "A flag is not a position."},
    )})
    source = GraphRecordSource(FakeGraph({"rec-1": node()}), reader, "org-a")
    await source.state("rec-1")
    assert [b.index for b in await source.blocks("rec-1")] == [0, 1, None]
    legacy = {"citationId": "c1", "recordId": "rec-1", "blockNum": [2], "blockType": "text", "blockText": TEXT}
    fresh = GraphRecordSource(FakeGraph({"rec-1": node()}), reader, "org-a")
    assert await locate_blocks([legacy], fresh) == [{"citationId": "c1", "blockId": "b1", "blockHash": block_hash(SHA)}]


class TestTheBlocksAreOfTheRevisionTheStateNamed:
    """Storage and the graph are written apart: an index run stores its blocks under the same virtual record id
    before the graph says COMPLETED at its revision. A check that read the old state must not label the new blocks'
    decision with the old token."""

    OLD = stored({"id": "b1", "type": "text", "data": TEXT, "content_hash": SHA})
    NEW = stored({"id": "b2", "type": "text", "data": "The review is cancelled.", "content_hash": None})

    async def test_content_replaced_between_the_state_and_the_block_read_is_checked_again_later(self) -> None:
        graph = FakeGraph({"rec-1": node(contentRev="rev-1")})
        reader = FakeReader({"vr-1": self.OLD}, mappings={"vr-1": {"storedRev": "rev-1"}})

        def reindexed() -> None:
            # A sync names etag-2 and an index run stores its blocks; its graph update lands at once or later.
            reader.stored["vr-1"] = self.NEW
            reader.mappings["vr-1"] = {"storedRev": "rev-2"}
            graph.nodes["rec-1"] = node(externalRevisionId="etag-2", contentRev="rev-2")

        reader.on_read = reindexed
        [result] = await verify_citations([{**CITATION, "externalRevisionId": "etag-1"}], GraphRecordSource(graph, reader, "org-a"))
        assert (result.status, result.verified_revision) == ("unreachable", None)

    async def test_blocks_of_another_revision_under_a_completed_state_are_not_checked(self) -> None:
        # The run has stored its blocks; the graph still says COMPLETED at the old revision and token.
        graph = FakeGraph({"rec-1": node(contentRev="rev-1")})
        reader = FakeReader({"vr-1": self.NEW}, mappings={"vr-1": {"storedRev": "rev-2"}})
        [result] = await verify_citations([CITATION], GraphRecordSource(graph, reader, "org-a"))
        assert result.status == "unreachable"

    async def test_a_state_that_moved_while_the_blocks_were_read_is_checked_again_later(self) -> None:
        # An older indexing member writes in place without stored revisions: only the graph shows the run.
        graph = FakeGraph({"rec-1": node()})
        reader = FakeReader({"vr-1": self.OLD})
        reader.on_read = lambda: graph.nodes.update({"rec-1": node(indexingStatus="IN_PROGRESS")})
        [result] = await verify_citations([CITATION], GraphRecordSource(graph, reader, "org-a"))
        assert result.status == "unreachable"

    async def test_blocks_of_the_revision_the_state_named_are_checked(self) -> None:
        graph = FakeGraph({"rec-1": node(contentRev="rev-1")})
        reader = FakeReader({"vr-1": self.OLD}, mappings={"vr-1": {"storedRev": "rev-1"}})
        [result] = await verify_citations([CITATION], GraphRecordSource(graph, reader, "org-a"))
        assert (result.status, result.verified_revision) == ("verified", "etag-1")
