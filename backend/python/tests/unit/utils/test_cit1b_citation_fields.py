"""MEM-V2-CIT-1b: the answer path fills a citation's verification fields (slice MEM-V2-CIT, CIT-02 and CIT-08)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from app.agents.actions.util.live_record import _tool_record, live_file_record
from app.config.constants.arangodb import Connectors
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.utils import attachment_utils, chat_helpers
from app.utils.chat_helpers import (
    _merge_graph_into_blob_record,
    as_blob_record,
    create_record_from_vector_metadata,
    get_enhanced_metadata,
)
from app.utils.citation_fields import block_hash, citation_fields, quote_hash
from app.utils.citations import (
    normalize_citations_and_chunks,
    normalize_citations_and_chunks_for_agent,
)
from app.utils.streaming import handle_simple_mode

SHA = "a" * 64
RECON = f"{SHA}:{'b' * 32}"
MD5 = "d41d8cd98f00b204e9800998ecf8427e"
TEXT = "The plan  ships\nin May."
NORMALISED = "The plan ships in May."
TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
SECRET = "SECRET A: the private plan"


def _sri(alg: str, digest: bytes) -> str:
    return f"{alg}-{base64.b64encode(digest).decode('ascii')}"


def _quote_hash_of(text: str) -> str:
    return _sri("sha256", hashlib.sha256(" ".join(text.split()).encode("utf-8")).digest())


def _stored_record(record_id: str, *, connector: str = "GOOGLE_DRIVE", **extra: object) -> dict[str, Any]:
    """A record as the blob stores it (``Record.model_dump``) and the answer path reads it."""
    return {
        "id": record_id,
        "org_id": "org-1",
        "virtual_record_id": f"vr-{record_id}",
        "record_name": "Plan",
        "record_type": "FILE",
        "origin": "CONNECTOR",
        "connector_name": connector,
        "mime_type": "text/plain",
        "weburl": "https://docs.example/plan",
        "block_containers": {
            "blocks": [{"id": "blk-1", "index": 0, "type": "text", "data": TEXT, "content_hash": RECON}],
            "block_groups": [],
        },
        **extra,
    }


def _answer(records: list[dict[str, Any]]) -> str:
    return "".join(f"Fact [{i + 1}](https://app.example/record/{r['id']}/preview#blockIndex=0) " for i, r in enumerate(records))


def _cite(records: list[dict[str, Any]], *, agent: bool = False) -> list[dict[str, Any]]:
    if agent:
        _, citations = normalize_citations_and_chunks_for_agent(_answer(records), [], records=records)
    else:
        _, citations = normalize_citations_and_chunks(_answer(records), [], records=records)
    assert len(citations) == len(records)
    return citations


def _with_block(record: dict[str, Any], **block: object) -> dict[str, Any]:
    record["block_containers"]["blocks"][0].update(block)
    return record


QUOTE_FIELDS = {"quote", "quoteHash", "span"}


class TestFieldsOnTheAnswerPath:
    """CIT-02: an indexed record, an attachment and a live read each get revision, block, span, quote, hashes, times."""

    @pytest.mark.parametrize("agent", [False, True])
    def test_indexed_record(self, agent: bool) -> None:
        record = _stored_record(
            "rec-1", external_revision_id="etag-7", md5_hash=MD5,
            fetched_at="2026-12-17T10:00:00.000Z", indexed_at="2026-12-16T09:00:00.000Z",
        )
        [citation] = _cite([record], agent=agent)
        meta = citation["metadata"]
        assert citation["content"] == TEXT
        assert meta["externalRevisionId"] == "etag-7"
        assert meta["blockId"] == "blk-1"
        assert meta["blockHash"] == _sri("sha256", bytes.fromhex(SHA))
        assert meta["quote"] == {"exact": NORMALISED}
        assert meta["quoteHash"] == _quote_hash_of(TEXT)
        assert meta["recordHash"] == _sri("md5", bytes.fromhex(MD5))
        assert meta["fetchedAt"] == "2026-12-17T10:00:00.000Z"
        assert meta["indexedAt"] == "2026-12-16T09:00:00.000Z"

    def test_the_text_at_the_span_is_the_quote(self) -> None:
        # QA-CIT1b-7: offsets and quote count the same (normalised) text, in code points.
        text = "Ünïcode  😀 plan\n\nships"
        [citation] = _cite([_with_block(_stored_record("rec-1"), data=text)])
        meta = citation["metadata"]
        span, exact = meta["span"], meta["quote"]["exact"]
        assert " ".join(text.split())[span["start"]:span["end"]] == exact
        assert span == {"start": 0, "end": len(exact)}

    def test_a_search_hit_carries_no_quote_until_the_answer_cites_it(self) -> None:
        # QA-CIT1b-3: the quote is a cited block's, never every search hit's; the hit's metadata is not changed.
        record = _stored_record("rec-1")
        block = record["block_containers"]["blocks"][0]
        url = "https://app.example/record/rec-1/preview#blockIndex=0"
        hit_meta = get_enhanced_metadata(record, block, {})
        assert not QUOTE_FIELDS & hit_meta.keys()
        assert hit_meta["blockId"] == "blk-1"
        hit = {"block_type": "text", "block_web_url": url, "content": TEXT, "metadata": hit_meta, "virtual_record_id": "vr"}
        _, [citation] = normalize_citations_and_chunks(f"Fact [1]({url})", [hit], records=[record])
        assert citation["metadata"]["quote"] == {"exact": NORMALISED}
        assert not QUOTE_FIELDS & hit_meta.keys()

    def test_attachment(self) -> None:
        record = _stored_record("att-1", connector="ATTACHMENTS", fetched_at="2026-12-17T10:00:00.000Z")
        [citation] = _cite([record])
        meta = citation["metadata"]
        assert meta["connector"] == "ATTACHMENTS"
        assert {"blockId", "blockHash", "quote", "quoteHash", "span", "fetchedAt"} <= meta.keys()
        assert "externalRevisionId" not in meta, "an upload names no revision"

    def test_live_read_carries_the_revision_its_tool_read_and_when(self) -> None:
        record = live_file_record(
            {"tool_to_toolset_map": {"drive.get_file_content": "inst-1"}},
            tool="drive.get_file_content", connector=Connectors.GOOGLE_DRIVE, external_record_id="file-9",
            record_name="plan.txt", mime_type="text/plain", extension="txt", revision="rev-42",
        )
        record.block_containers = BlocksContainer(
            blocks=[Block(id="blk-1", index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=TEXT, content_hash=RECON)],
            block_groups=[],
        )
        [citation] = _cite([_tool_record(record)])
        meta = citation["metadata"]
        assert meta["sourceKind"] == "live"
        assert meta["externalRevisionId"] == "rev-42"
        assert meta["blockId"] == "blk-1"
        assert meta["quoteHash"] == _quote_hash_of(TEXT)
        assert TIME.match(meta["fetchedAt"])

    def test_a_live_read_without_a_revision_names_none(self) -> None:
        record = live_file_record(
            {}, tool="t", connector=Connectors.GOOGLE_DRIVE, external_record_id="f",
            record_name="n", mime_type="text/plain", extension="txt",
        )
        assert "external_revision_id" not in _tool_record(record)

    def test_unknown_values_are_absent(self) -> None:
        record = _with_block(_stored_record("rec-1"), content_hash="not-a-reconciliation-hash")
        [citation] = _cite([record])
        meta = citation["metadata"]
        for field in ("externalRevisionId", "blockHash", "recordHash", "fetchedAt", "indexedAt"):
            assert field not in meta, field

    @pytest.mark.parametrize(("length", "kept"), [(1024, True), (1025, False)])
    def test_a_revision_past_the_contract_bound_is_absent(self, length: int, kept: bool) -> None:
        [citation] = _cite([_stored_record("rec-1", external_revision_id="r" * length)])
        assert ("externalRevisionId" in citation["metadata"]) is kept

    @pytest.mark.parametrize(("length", "kept"), [(8192, True), (8193, False)])
    def test_a_quote_past_the_contract_bound_is_left_out_and_still_hashed(self, length: int, kept: bool) -> None:
        text = "x" * length
        [citation] = _cite([_with_block(_stored_record("rec-1"), data=text)])
        meta = citation["metadata"]
        assert ("quote" in meta) is kept
        assert meta["quoteHash"] == _quote_hash_of(text)
        assert meta["span"] == {"start": 0, "end": length}

    def test_an_image_has_no_quote(self) -> None:
        record = _with_block(_stored_record("rec-1"), type="image", data={"uri": "https://img.example/a.png"})
        [citation] = _cite([record])
        assert not QUOTE_FIELDS & citation["metadata"].keys()
        assert citation["metadata"]["blockId"] == "blk-1"

    def test_a_table_row_has_references_and_no_quote(self) -> None:
        # QA-CIT1b-2: a row's sentence is written by a model, not the source's words.
        record = _with_block(
            _stored_record("rec-1", external_revision_id="etag-7"), type="table_row",
            data={"row_natural_language_text": "Revenue for Q1 was 10 million", "row_number": 2},
        )
        [citation] = _cite([record])
        meta = citation["metadata"]
        assert not QUOTE_FIELDS & meta.keys()
        assert (meta["blockId"], meta["blockHash"], meta["externalRevisionId"]) == (
            "blk-1", _sri("sha256", bytes.fromhex(SHA)), "etag-7",
        )

    def test_a_table_summary_has_references_and_no_quote(self) -> None:
        record = _stored_record("rec-1")
        group = {"id": "g1", "index": 0, "type": "table", "content_hash": RECON,
                 "data": {"table_summary": "This table summarises revenue.", "table_markdown": "|Q1|10M|"}}
        url = "https://app.example/record/rec-1/preview#blockIndex=0"
        hit = {"block_type": "text", "block_web_url": url, "content": "summary",
               "metadata": get_enhanced_metadata(record, group, {}), "virtual_record_id": "vr"}
        _, [citation] = normalize_citations_and_chunks(f"Fact [1]({url})", [hit], records=[record])
        assert not QUOTE_FIELDS & citation["metadata"].keys()
        assert citation["metadata"]["blockId"] == "g1"


class TestNoStandInRevision:
    """A missing revision is absent: the virtual record id is never written in its place."""

    def test_a_copy_of_another_records_content_carries_not_its_revision_but_its_content_hash(self) -> None:
        blob = _stored_record("other", external_revision_id="etag-of-other", md5_hash=MD5)
        merged = _merge_graph_into_blob_record(blob, {"id": "rec-1", "recordName": "Plan", "lastIndexTimestamp": 1765900800000})
        assert "external_revision_id" not in merged
        assert merged["indexed_at"] == "2025-12-16T16:00:00.000Z"
        [citation] = _cite([merged])
        assert "externalRevisionId" not in citation["metadata"]
        # QA-CIT1b-10: the md5 is of the shared bytes, true of the copy too.
        assert citation["metadata"]["recordHash"] == _sri("md5", bytes.fromhex(MD5))

    def test_a_file_changed_but_not_indexed_again_is_cited_at_the_revision_its_text_is_of(self) -> None:
        """The graph's revision moves on at the sync, before the new text is stored: the quote is not from that one."""
        merged = _merge_graph_into_blob_record(
            _stored_record("rec-1", external_revision_id="etag-7"), {"id": "rec-1", "externalRevisionId": "etag-8"},
        )
        assert merged["external_revision_id"] == "etag-8", "the version time is read for the graph's revision"
        again = _merge_graph_into_blob_record(merged, {"id": "rec-1", "externalRevisionId": "etag-9"})
        for record in (merged, again):
            [citation] = _cite([record])
            assert citation["metadata"]["externalRevisionId"] == "etag-7"

    def test_text_stored_with_no_revision_is_not_cited_at_the_graphs(self) -> None:
        merged = _merge_graph_into_blob_record(_stored_record("rec-1"), {"id": "rec-1", "externalRevisionId": "etag-8"})
        [citation] = _cite([merged])
        assert "externalRevisionId" not in citation["metadata"]

    def test_a_copy_of_another_records_content_is_not_cited_at_this_records_graph_revision(self) -> None:
        merged = _merge_graph_into_blob_record(
            _stored_record("other", external_revision_id="etag-of-other"), {"id": "rec-1", "externalRevisionId": "etag-1"},
        )
        [citation] = _cite([merged])
        assert "externalRevisionId" not in citation["metadata"]

    def test_a_record_known_only_from_the_graph_names_no_revision(self) -> None:
        record = as_blob_record({"id": "rec-1", "recordName": "Plan", "externalRevisionId": "etag-8"})
        assert record["external_revision_id"] == "etag-8"
        assert "externalRevisionId" not in citation_fields(record, None, record_id="rec-1")

    def test_a_citation_naming_another_record_than_the_one_read_takes_none_of_its_revision(self) -> None:
        # A search hit's metadata names the record that indexed the shared content, which may not be the one read.
        record = _stored_record("rec-1", external_revision_id="etag-7", md5_hash=MD5)
        meta = get_enhanced_metadata(record, record["block_containers"]["blocks"][0], {"recordId": "rec-2"})
        assert meta["recordId"] == "rec-2"
        assert "externalRevisionId" not in meta
        assert meta["recordHash"] == _sri("md5", bytes.fromhex(MD5)), "the stored bytes' hash holds for every record"
        assert meta["blockId"] == "blk-1"

    def test_its_own_stored_record_keeps_them(self) -> None:
        blob = _stored_record("rec-1", external_revision_id="etag-7")
        assert _merge_graph_into_blob_record(blob, {"id": "rec-1"})["external_revision_id"] == "etag-7"

    @pytest.mark.asyncio
    async def test_a_record_rebuilt_from_vector_metadata_has_no_revision_when_none_was_stored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Points:
            points: list = []
            next_offset = None

        class VectorDb:
            async def filter_collection(self, must: dict) -> dict:
                return must

            async def scroll(self, **_: object) -> Points:
                return Points()

        class Registry:
            async def resolve_for_query(self, _: object) -> list[str]:
                return ["records"]

        class Containers:
            async def get_vector_db_service(self, _: object) -> VectorDb:
                return VectorDb()

            async def create_collection_registry(self, **_: object) -> Registry:
                return Registry()

        fake = ModuleType("app.containers.utils.utils")
        fake.ContainerUtils = Containers  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "app.containers.utils.utils", fake)

        class Blobs:
            config_service = None

        record, _ = await create_record_from_vector_metadata(
            {"recordId": "rec-1", "recordName": "Plan", "mimeType": "text/plain"}, "org-1", "vr-1", Blobs(),
        )
        assert record["external_revision_id"] is None


def _chat_record(**extra: object) -> dict[str, Any]:
    record = _stored_record(
        "chat:sess-a", connector="", record_type="CHAT", external_revision_id="crev-3",
        fetched_at="2026-12-17T10:00:00.000Z", **extra,
    )
    record["record_name"] = "Private A"
    record["weburl"] = "https://app.example/chat/sess-a"
    return _with_block(record, id="pv-1", data=SECRET)


def _split_chat_record() -> dict[str, Any]:
    # The image-split shape: an empty container block whose text is in its child fragments.
    record = _chat_record()
    record["block_containers"]["blocks"] = [
        {"id": "pv-1", "index": 0, "type": "text", "data": ""},
        {"id": "pv-1a", "index": 1, "type": "text", "data": SECRET, "parent_block_index": 0, "format": "txt"},
    ]
    return record


def _assert_text_free(citation: dict[str, Any]) -> None:
    meta = citation["metadata"]
    assert citation["content"] == ""
    assert not {"blockText", "webUrl", "recordName", "quote"} & meta.keys()
    assert (meta["sourceKind"], meta["mimeType"], meta["origin"]) == ("chat", "text/plain", "chat")
    dumped = json.dumps(citation)
    for words in ("SECRET", "private plan", "Private A", "#:~:"):
        assert words not in dumped, words


class TestRebuiltBlocks:
    """A record rebuilt from its vector points (its stored copy unread) names a block only by the point's own id."""

    def test_a_rebuilt_block_is_the_points_block(self) -> None:
        from app.utils.chat_helpers import create_block_from_metadata

        meta = {"blockType": "text", "blockNum": [2], "blockText": TEXT, "blockId": "blk-7"}
        block = create_block_from_metadata(meta, TEXT)
        assert block["id"] == "blk-7"
        assert create_block_from_metadata(meta, TEXT)["id"] == "blk-7", "the same block, cited again, is the same block"

    def test_a_point_without_a_block_id_names_no_block(self) -> None:
        from app.utils.chat_helpers import create_block_from_metadata

        record = _stored_record("rec-1")
        block = create_block_from_metadata({"blockType": "text", "blockNum": [1], "blockText": TEXT}, TEXT)
        assert "blockId" not in get_enhanced_metadata(record, block, {})


class TestChatCitation:
    """CIT-08: a chat citation on an answer holds recordId, blockId, span and quoteHash, and none of the chat's words."""

    @pytest.mark.parametrize("agent", [False, True])
    def test_holds_references_and_hashes_and_no_text(self, agent: bool) -> None:
        [citation] = _cite([_chat_record()], agent=agent)
        _assert_text_free(citation)
        meta = citation["metadata"]
        assert meta["recordId"] == "chat:sess-a"
        assert meta["blockId"] == "pv-1"
        assert meta["span"] == {"start": 0, "end": len(SECRET)}
        assert meta["quoteHash"] == _quote_hash_of(SECRET)
        assert meta["externalRevisionId"] == "crev-3"

    @pytest.mark.parametrize("agent", [False, True])
    def test_a_container_whose_text_is_in_its_fragments_stays_text_free(self, agent: bool) -> None:
        # QA-CIT1b-1: the fragment enrichment runs after the metadata is built and wrote the words back.
        [citation] = _cite([_split_chat_record()], agent=agent)
        _assert_text_free(citation)
        # Text joined from children is no quote (QA r2-1), so not hashed either; the block is still named.
        assert "quoteHash" not in citation["metadata"] and citation["metadata"]["blockId"] == "pv-1"

    @pytest.mark.asyncio
    async def test_the_streamed_chunks_carry_none_of_its_words(self) -> None:
        record = _split_chat_record()
        events = [
            event async for event in handle_simple_mode(
                None, [AIMessage(content=_answer([record]))], [], [record], chat_helpers.logger,  # type: ignore[arg-type]
            )
        ]
        assert {e["event"] for e in events} >= {"answer_chunk", "complete"}
        for event in events:
            for citation in event["data"]["citations"]:
                _assert_text_free(citation)

    def test_a_chat_record_is_known_by_its_kind_whatever_its_id(self) -> None:
        record = _chat_record(source_kind="chat")
        record["id"] = "rec-chat"
        [citation] = _cite([record])
        _assert_text_free(citation)

    def test_a_record_citation_beside_it_keeps_its_text(self) -> None:
        cited = {c["metadata"]["recordId"]: c for c in _cite([_chat_record(), _stored_record("rec-1")])}
        assert cited["chat:sess-a"]["content"] == ""
        assert cited["rec-1"]["content"] == TEXT


class TestReadTimes:
    """`fetchedAt` is stamped where an answer reads a record: each read site."""

    @staticmethod
    def _reader(monkeypatch: pytest.MonkeyPatch, *targets: object) -> None:
        class Reader:
            async def read_record(self, vrid: str, _org: str, **_: object) -> dict[str, Any]:
                return _stored_record(vrid.removeprefix("vr-"))

        for target in targets:
            monkeypatch.setattr(target, "record_artifact_reader", lambda _blobs: Reader())

    @staticmethod
    async def _readable(*_: object, **__: object) -> bool:
        return True

    @pytest.mark.asyncio
    async def test_get_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reader(monkeypatch, chat_helpers)
        results: dict[str, Any] = {}
        await chat_helpers.get_record("vr-rec-1", results, object(), "org-1")
        assert TIME.match(results["vr-rec-1"]["fetched_at"])

    @pytest.mark.asyncio
    async def test_fk_enrichment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reader(monkeypatch, chat_helpers)

        async def same(_g: object, ids: set[str], *_: object, **__: object) -> set[str]:
            return set(ids)

        for name in ("accessible_node_ids_for_enrichment", "accessible_node_ids", "live_record_ids"):
            monkeypatch.setattr(chat_helpers, name, same)

        class Graph:
            async def get_child_record_ids_by_relation_type(self, rid: str, _rel: str) -> list[dict[str, str]]:
                return [{"record_id": "rec-2"}] if rid == "rec-1" else []

            async def get_parent_record_ids_by_relation_type(self, _rid: str, _rel: str) -> list[dict[str, str]]:
                return []

            async def get_virtual_record_ids_for_record_ids(self, ids: list[str]) -> dict[str, str]:
                return {i: f"vr-{i}" for i in ids}

            async def get_document(self, _key: str, _collection: str) -> None:
                return None

        results: dict[str, Any] = {"vr-rec-1": {"record_type": "SQL_TABLE", "id": "rec-1"}}
        await chat_helpers.enrich_virtual_record_id_to_result_with_fk_children(results, object(), "org-1", Graph(), [], user_id="u")
        assert TIME.match(results["vr-rec-2"]["fetched_at"])

    @pytest.mark.asyncio
    async def test_a_current_attachment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reader(monkeypatch, attachment_utils)
        monkeypatch.setattr(attachment_utils, "caller_can_read_virtual_record", self._readable)
        records: dict[str, Any] = {}
        await attachment_utils._resolve_attachment_content(
            blob_store=object(), virtual_record_id="vr-att-1", org_id="org-1", record_name="a.txt",
            is_multimodal_llm=False, ref_mapper=None, out_records=records, logger=chat_helpers.logger,
            unavailable_log_msg="%s", fallback_block={}, user_id="u",
        )
        assert TIME.match(records["vr-att-1"]["fetched_at"])

    @pytest.mark.asyncio
    async def test_a_rehydrated_attachment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.agent_loop.hooks import attachment_resolver
        from app.modules.artifacts import reader
        from app.utils import record_access

        self._reader(monkeypatch, reader)
        monkeypatch.setattr(record_access, "caller_can_read_virtual_record", self._readable)
        context = SimpleNamespace(
            tool_state={}, user_id="u", user_info={}, org_id="org-1", graph_provider=object(),
            is_service_account=False, conversation_id="c", acl_version=None,
        )
        await attachment_resolver._rehydrate_citation_maps(context, [{"virtualRecordId": "vr-att-1"}], object())
        assert TIME.match(context.tool_state["virtual_record_id_to_result"]["vr-att-1"]["fetched_at"])

    @pytest.mark.asyncio
    async def test_a_history_attachment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.agent_loop.hooks.attachment_resolver import (
            resolve_history_attachments,
        )
        from app.modules.artifacts import reader
        from app.utils import record_access
        from app.utils.chat_helpers import CitationRefMapper

        self._reader(monkeypatch, reader)
        monkeypatch.setattr(record_access, "caller_can_read_virtual_record", self._readable)
        vrmap: dict[str, Any] = {}
        await resolve_history_attachments(
            [{"virtualRecordId": "vr-att-1", "mimeType": "text/plain", "recordName": "a.txt"}],
            object(), "org-1", CitationRefMapper(), vrmap, user_id="u", graph_provider=object(),
        )
        assert TIME.match(vrmap["vr-att-1"]["fetched_at"])

    async def test_a_history_image(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.agent_loop.hooks.attachment_resolver import (
            resolve_history_attachments,
        )
        from app.modules.artifacts import reader
        from app.utils import record_access
        from app.utils.chat_helpers import CitationRefMapper

        self._reader(monkeypatch, reader)
        monkeypatch.setattr(record_access, "caller_can_read_virtual_record", self._readable)
        vrmap: dict[str, Any] = {}
        await resolve_history_attachments(
            [{"virtualRecordId": "vr-att-1", "mimeType": "image/png", "recordName": "a.png"}],
            object(), "org-1", CitationRefMapper(), vrmap, is_multimodal_llm=True, user_id="u", graph_provider=object(),
        )
        assert TIME.match(vrmap["vr-att-1"]["fetched_at"])


class TestHashes:
    def test_block_hash_is_the_reconciliation_hash_sha256(self) -> None:
        assert block_hash(RECON) == _sri("sha256", bytes.fromhex(SHA))
        assert block_hash(SHA) == _sri("sha256", bytes.fromhex(SHA))
        for other in (None, "", "pos:3", SHA.upper(), f"{SHA}:short"):
            assert block_hash(other) is None, other

    def test_one_encoding_per_label(self) -> None:
        # QA-CIT1b-8: every `<alg>-` digest is base64 (SRI).
        for value in (block_hash(RECON), quote_hash("x")):
            alg, digest = value.split("-", 1)
            assert alg == "sha256" and len(base64.b64decode(digest, validate=True)) == 32

    def test_quote_hash_ignores_whitespace_alone(self) -> None:
        assert quote_hash("ships  in\nMay") == quote_hash(" ships in May ")
        assert quote_hash("ships in May") != quote_hash("ships in June")


class TestQuoteOncePerAnswer:
    """A streamed answer resolves its citations again on every chunk; each cited block's quote is worked out once."""

    CHUNKS = 30

    @staticmethod
    def _count(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
        from app.utils import citation_fields

        counts: dict[str, int] = {}
        real = citation_fields._quote_of

        def counting(text: str) -> dict[str, Any]:
            counts[text] = counts.get(text, 0) + 1
            return real(text)

        monkeypatch.setattr(citation_fields, "_quote_of", counting)
        return counts

    @staticmethod
    def _pieces(record: dict[str, Any], n: int) -> list[str]:
        return [_answer([record]), *(f" w{i}" for i in range(n))]

    @pytest.mark.asyncio
    async def test_the_simple_stream_quotes_each_block_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.utils import streaming

        counts = self._count(monkeypatch)
        record = _stored_record("rec-1")
        pieces = self._pieces(record, self.CHUNKS)

        async def tokens(_llm: object, _messages: object, _parts: object = None):  # noqa: ANN202
            for piece in pieces:
                yield piece

        monkeypatch.setattr(streaming, "aiter_llm_stream", tokens)
        events = [e async for e in streaming.call_aiter_llm_stream_simple(None, [], [], records=[record])]  # type: ignore[arg-type]
        chunks = [e for e in events if e["event"] == "answer_chunk" and e["data"]["citations"]]
        assert len(chunks) >= self.CHUNKS
        assert all(c["data"]["citations"][0]["metadata"]["quote"] == {"exact": NORMALISED} for c in chunks)
        assert counts == {TEXT: 1}

    @pytest.mark.asyncio
    async def test_the_agent_stream_quotes_each_block_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agent_loop_lib.events.base import AgentEvent, EventType, RunContext
        from app.agents.agent_loop.answer_streamer import TerminalAnswerStreamer
        from app.agents.agent_loop.hooks.citations import CitationCollector
        from tests.unit.agents.adapter.conftest import make_context

        counts = self._count(monkeypatch)
        record = _stored_record("rec-1")
        context = make_context()
        context.tool_state["tool_records"] = [record]

        class Sink:
            def __init__(self) -> None:
                self.events: list[dict[str, Any]] = []

            async def write(self, event: dict[str, Any]) -> bool:
                self.events.append(event)
                return True

        sink = Sink()
        streamer = TerminalAnswerStreamer(context, CitationCollector(context), sink)  # type: ignore[arg-type]
        streamer._emit_interval = 0.0
        run = RunContext(role_name="pipeshub-agent", model="m")
        await streamer.on_event(AgentEvent(event_type=EventType.TEXT_MESSAGE_START, run_context=run, payload={}))
        for piece in self._pieces(record, self.CHUNKS):
            await streamer.on_event(AgentEvent(event_type=EventType.TEXT_MESSAGE_CONTENT, run_context=run, payload={"delta": piece}))
        cited = [e for e in sink.events if (e.get("data") or {}).get("citations")]
        assert len(cited) >= self.CHUNKS
        assert counts == {TEXT: 1}

    @pytest.mark.asyncio
    async def test_the_durable_runs_live_frames_quote_each_block_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.harness.live_citations import CitedLiveSink
        from harness_core.journal.types import LiveFrame
        from tests.unit.agents.adapter.conftest import make_context

        counts = self._count(monkeypatch)
        record = _stored_record("rec-1")
        context = make_context()
        context.tool_state["tool_records"] = [record]

        class Bus:
            def __init__(self) -> None:
                self.frames: list[LiveFrame] = []

            async def publish(self, frame: LiveFrame) -> None:
                self.frames.append(frame)

        bus = Bus()
        sink = CitedLiveSink(bus, context, interval_s=0.0, clock=lambda: 100.0)  # type: ignore[arg-type]
        for n, piece in enumerate(self._pieces(record, self.CHUNKS), start=1):
            await sink.publish(LiveFrame("run_1", 1, 1, n, "text_delta", {"text": piece}))  # type: ignore[arg-type]
        assert sum(1 for f in bus.frames if "answer" in f.data) >= self.CHUNKS
        assert counts == {TEXT: 1}

    def test_a_block_read_again_with_other_words_gets_its_new_quote(self) -> None:
        memo: dict[tuple[Any, ...], dict[str, Any]] = {}
        first = _stored_record("rec-1")
        _, [before] = normalize_citations_and_chunks(_answer([first]), [], records=[first], quote_memo=memo)
        changed = _with_block(_stored_record("rec-1"), data="Now it ships in June.")
        _, [after] = normalize_citations_and_chunks(_answer([changed]), [], records=[changed], quote_memo=memo)
        assert before["metadata"]["quote"] == {"exact": NORMALISED}
        assert after["metadata"]["quote"] == {"exact": "Now it ships in June."}


class TestQuoteBasis:
    """QA r2: the stored hash is `quote_hash` of the block's own text, the bound is on the normalised text, code is quoted."""

    @pytest.mark.parametrize("text", ["Cafe­́ plan", "e​́t", "ᄀ​ᅡ 한"])
    def test_the_stored_hash_is_the_hash_of_the_block_text(self, text: str) -> None:
        [citation] = _cite([_with_block(_stored_record("rec-1"), data=text)])
        meta = citation["metadata"]
        assert meta["quoteHash"] == quote_hash(text)
        assert meta["quoteHash"] == quote_hash(meta["quote"]["exact"])

    def test_the_bound_is_on_the_normalised_text(self) -> None:
        text = "x " * 4095 + "xy"  # 8192 code points normalised, longer raw once spaces are doubled
        raw = text.replace(" ", "  ")
        assert len(" ".join(raw.split())) == 8192 < len(raw)
        [citation] = _cite([_with_block(_stored_record("rec-1"), data=raw)])
        assert citation["metadata"]["quote"] == {"exact": text}

    def test_a_code_block_is_quoted(self) -> None:
        record = _with_block(_stored_record("rec-1"), type="code", data={"text": "def plan():\n    return 'May'"})
        [citation] = _cite([record])
        assert citation["metadata"]["quote"] == {"exact": "def plan(): return 'May'"}

    @pytest.mark.parametrize("agent", [False, True])
    def test_a_container_whose_words_are_in_its_children_has_no_quote(self, agent: bool) -> None:
        # QA r2-1: an inline-image paragraph is an empty container with text and image children; their joined text
        # (with an "Image" placeholder) is not the source's words, so it is no quote.
        record = _stored_record("rec-1", external_revision_id="etag-7")
        record["block_containers"]["blocks"] = [
            {"id": "blk-1", "index": 0, "type": "text", "data": "", "content_hash": RECON},
            {"id": "blk-1a", "index": 1, "type": "text", "data": "Click Save", "parent_block_index": 0, "format": "txt"},
            {"id": "blk-1b", "index": 2, "type": "image", "data": {"uri": "https://img.example/s.png"}, "parent_block_index": 0},
            {"id": "blk-1c", "index": 3, "type": "text", "data": "then Close", "parent_block_index": 0, "format": "txt"},
        ]
        [citation] = _cite([record], agent=agent)
        meta = citation["metadata"]
        assert "Image" in citation["content"], "the displayed text still shows where the image was"
        assert not QUOTE_FIELDS & meta.keys()
        assert (meta["blockId"], meta["blockHash"], meta["externalRevisionId"]) == (
            "blk-1", _sri("sha256", bytes.fromhex(SHA)), "etag-7",
        )
        assert "Image" not in json.dumps({k: meta[k] for k in meta if k not in ("blockText", "webUrl")})
        assert "_assembledText" not in meta, "the internal mark never leaves the answer path"

    @pytest.mark.parametrize("shape", ["image-only", "upload", "no-weburl"])
    @pytest.mark.parametrize("agent", [False, True])
    def test_a_container_without_a_fragment_link_has_no_quote_either(self, shape: str, agent: bool) -> None:
        # QA r3-1: the mark is set before the enrichment returns early for want of a link.
        record = _stored_record("rec-1")
        children = [
            {"id": "blk-1a", "index": 1, "type": "text", "data": "Click Save", "parent_block_index": 0, "format": "txt"},
            {"id": "blk-1b", "index": 2, "type": "image", "data": {"uri": "https://img.example/s.png"}, "parent_block_index": 0},
        ]
        if shape == "image-only":
            children = children[1:]
        elif shape == "upload":
            record["origin"] = "UPLOAD"
        else:
            record["weburl"] = ""
        record["block_containers"]["blocks"] = [
            {"id": "blk-1", "index": 0, "type": "text", "data": "", "content_hash": RECON}, *children,
        ]
        [citation] = _cite([record], agent=agent)
        meta = citation["metadata"]
        assert not QUOTE_FIELDS & meta.keys(), (shape, meta.get("quote"))
        assert "_assembledText" not in meta
        assert meta["blockId"] == "blk-1"

    def test_a_chat_id_alone_makes_a_citation_text_free(self) -> None:
        # QA r2-5: metadata built without `get_enhanced_metadata` (no kind) but naming a chat record.
        from app.utils.citation_fields import finish_answer_citations

        [citation] = finish_answer_citations([{
            "content": SECRET, "chunkIndex": 1, "citationType": "vectordb|document",
            "metadata": {"recordId": "chat:sess-a", "blockId": "pv-1", "blockType": "text", "blockText": SECRET,
                         "recordName": "Private A", "webUrl": "https://x.example/#:~:text=SECRET"},
        }])
        _assert_text_free(citation)
        assert citation["metadata"]["quoteHash"] == quote_hash(SECRET)
