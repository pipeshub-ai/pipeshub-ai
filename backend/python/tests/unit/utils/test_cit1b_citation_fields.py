"""MEM-V2-CIT-1b: the answer path fills a citation's verification fields (slice MEM-V2-CIT, CIT-02 and CIT-08)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
from types import ModuleType
from typing import Any

import pytest

from app.agents.actions.util.live_record import _tool_record, live_file_record
from app.config.constants.arangodb import Connectors
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.utils.chat_helpers import (
    _merge_graph_into_blob_record,
    create_record_from_vector_metadata,
    get_enhanced_metadata,
)
from app.utils.citation_fields import block_hash, quote_hash
from app.utils.citations import (
    normalize_citations_and_chunks,
    normalize_citations_and_chunks_for_agent,
)

SHA = "a" * 64
RECON = f"{SHA}:{'b' * 32}"
MD5 = "d41d8cd98f00b204e9800998ecf8427e"
TEXT = "The plan  ships in May."
TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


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


def _cite(records: list[dict[str, Any]], *, agent: bool = False) -> list[dict[str, Any]]:
    answer = "".join(f"Fact [{i + 1}](https://app.example/record/{r['id']}/preview#blockIndex=0) " for i, r in enumerate(records))
    if agent:
        _, citations = normalize_citations_and_chunks_for_agent(answer, [], records=records)
    else:
        _, citations = normalize_citations_and_chunks(answer, [], records=records)
    assert len(citations) == len(records)
    return citations


def _expected_quote_hash(text: str) -> str:
    digest = hashlib.sha256(" ".join(text.split()).encode("utf-8")).digest()
    return "sha256-" + base64.b64encode(digest).decode("ascii")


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
        assert meta["blockHash"] == f"sha256-{SHA}"
        assert meta["quote"] == {"exact": TEXT}
        assert meta["quoteHash"] == _expected_quote_hash(TEXT)
        assert meta["span"] == {"start": 0, "end": len("The plan ships in May.")}
        assert meta["recordHash"] == "md5-" + base64.b64encode(bytes.fromhex(MD5)).decode("ascii")
        assert meta["fetchedAt"] == "2026-12-17T10:00:00.000Z"
        assert meta["indexedAt"] == "2026-12-16T09:00:00.000Z"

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
        tool_record = _tool_record(record)
        [citation] = _cite([tool_record])
        meta = citation["metadata"]
        assert meta["sourceKind"] == "live"
        assert meta["externalRevisionId"] == "rev-42"
        assert meta["blockId"] == "blk-1"
        assert meta["quoteHash"] == _expected_quote_hash(TEXT)
        assert TIME.match(meta["fetchedAt"])

    def test_a_live_read_without_a_revision_names_none(self) -> None:
        record = live_file_record(
            {}, tool="t", connector=Connectors.GOOGLE_DRIVE, external_record_id="f",
            record_name="n", mime_type="text/plain", extension="txt",
        )
        assert "external_revision_id" not in _tool_record(record)

    def test_unknown_values_are_absent(self) -> None:
        record = _stored_record("rec-1")
        record["block_containers"]["blocks"][0]["content_hash"] = "not-a-reconciliation-hash"
        [citation] = _cite([record])
        meta = citation["metadata"]
        for field in ("externalRevisionId", "blockHash", "recordHash", "fetchedAt", "indexedAt"):
            assert field not in meta, field

    def test_a_quote_past_the_contract_bound_is_left_out_and_still_hashed(self) -> None:
        long_text = "word " * 2000
        record = _stored_record("rec-1")
        record["block_containers"]["blocks"][0]["data"] = long_text
        [citation] = _cite([record])
        meta = citation["metadata"]
        assert "quote" not in meta
        assert meta["quoteHash"] == _expected_quote_hash(long_text)

    def test_an_image_has_no_quote(self) -> None:
        record = _stored_record("rec-1")
        record["block_containers"]["blocks"][0].update(type="image", data={"uri": "https://img.example/a.png"})
        [citation] = _cite([record])
        assert not {"quote", "quoteHash", "span"} & citation["metadata"].keys()
        assert citation["metadata"]["blockId"] == "blk-1"


class TestNoStandInRevision:
    """A missing revision is absent: the virtual record id is never written in its place."""

    def test_copy_of_another_records_content_carries_neither_its_revision_nor_its_hash(self) -> None:
        blob = _stored_record("other", external_revision_id="etag-of-other", md5_hash=MD5)
        merged = _merge_graph_into_blob_record(blob, {"id": "rec-1", "recordName": "Plan", "lastIndexTimestamp": 1765900800000})
        assert "external_revision_id" not in merged and "md5_hash" not in merged
        assert merged["indexed_at"] == "2025-12-16T16:00:00.000Z"
        [citation] = _cite([merged])
        assert "externalRevisionId" not in citation["metadata"]
        assert "recordHash" not in citation["metadata"]

    def test_a_citation_naming_another_record_than_the_one_read_takes_none_of_its_revision(self) -> None:
        # A search hit's metadata names the record that indexed the shared content, which may not be the one read.
        record = _stored_record("rec-1", external_revision_id="etag-7", md5_hash=MD5)
        block = record["block_containers"]["blocks"][0]
        meta = get_enhanced_metadata(record, block, {"recordId": "rec-2"})
        assert meta["recordId"] == "rec-2"
        assert "externalRevisionId" not in meta and "recordHash" not in meta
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


class TestChatCitation:
    """CIT-08: a chat citation on an answer holds recordId, blockId, span and quoteHash, and none of the chat's words."""

    @pytest.mark.parametrize("agent", [False, True])
    def test_holds_references_and_hashes_and_no_text(self, agent: bool) -> None:
        secret = "SECRET A: the private plan"
        record = _stored_record(
            "chat:sess-a", connector="", record_type="CHAT", external_revision_id="crev-3",
            fetched_at="2026-12-17T10:00:00.000Z",
        )
        record["record_name"] = "Private A"
        record["block_containers"]["blocks"][0].update(id="pv-1", data=secret)
        [citation] = _cite([record], agent=agent)
        meta = citation["metadata"]
        assert citation["content"] == ""
        assert meta["recordId"] == "chat:sess-a"
        assert meta["blockId"] == "pv-1"
        assert meta["span"] == {"start": 0, "end": len(secret)}
        assert meta["quoteHash"] == _expected_quote_hash(secret)
        assert meta["externalRevisionId"] == "crev-3"
        assert (meta["sourceKind"], meta["mimeType"], meta["origin"]) == ("chat", "text/plain", "chat")
        dumped = json.dumps(citation)
        for words in ("SECRET", "private plan", "Private A", "#:~:"):
            assert words not in dumped, words

    def test_a_record_citation_beside_it_keeps_its_text(self) -> None:
        chat = _stored_record("chat:sess-a")
        doc = _stored_record("rec-1")
        cited = {c["metadata"]["recordId"]: c for c in _cite([chat, doc])}
        assert cited["chat:sess-a"]["content"] == ""
        assert cited["rec-1"]["content"] == TEXT


class TestHashes:
    def test_block_hash_is_the_reconciliation_hash_sha256(self) -> None:
        assert block_hash(RECON) == f"sha256-{SHA}"
        assert block_hash(SHA) == f"sha256-{SHA}"
        for other in (None, "", "pos:3", SHA.upper(), f"{SHA}:short"):
            assert block_hash(other) is None, other

    def test_quote_hash_ignores_whitespace_alone(self) -> None:
        assert quote_hash("ships  in\nMay") == quote_hash(" ships in May ")
        assert quote_hash("ships in May") != quote_hash("ships in June")
        assert re.fullmatch(r"sha256-[A-Za-z0-9+/=]{44}", quote_hash("x"))
