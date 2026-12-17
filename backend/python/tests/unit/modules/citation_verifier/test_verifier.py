"""MEM-V2-CIT-3: the citation verifier's steps (design 3.14), CIT-04 to CIT-07b, with their negative controls."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.registry import revision as registry
from app.connectors.core.registry.revision import REVISION, Revision, revision_of
from app.modules.citation_verifier import verifier as v
from app.modules.citation_verifier.verifier import (
    MIN_CONTEXT_FREE_QUOTE,
    RecordState,
    SourceBlock,
    verify_citations,
)
from app.utils.citation_fields import block_hash
from tests.support.log_capture import failure_line

SECRET = "driver said: host db-7 query MATCH (n) secret-value"
LONG = "The quarterly budget review moved to the third week of March for every team."
OTHER = "Nothing in this paragraph repeats the words the memory rests on at all."


def _hash(text: str) -> str:
    return block_hash(hashlib.sha256(text.encode()).hexdigest())


def block(block_id: str, text: str, *, kind: str = "text", hashed: str | None = None) -> SourceBlock:
    return SourceBlock(id=block_id, type=kind, hash=_hash(hashed if hashed is not None else text), text=text)


class FakeSource:
    """A record source with one record per id; a read can be set to fail. Counts reads."""

    def __init__(self) -> None:
        self.records: dict[str, RecordState] = {}
        self.contents: dict[str, list[SourceBlock]] = {}
        self.fail_state = False
        self.fail_blocks = False
        self.state_reads = 0
        self.block_reads = 0

    def put(self, record_id: str, blocks: list[SourceBlock], *, revision: str | None = "etag-2",
            status: str = "COMPLETED", connector: str | None = "DRIVE", deleted: bool = False,
            placeholders: frozenset[str] = frozenset({"rec-1", "vr-1"})) -> None:
        self.records[record_id] = RecordState(status, deleted, revision, connector, placeholders)
        self.contents[record_id] = blocks

    async def state(self, record_id: str) -> RecordState | None:
        self.state_reads += 1
        if self.fail_state:
            raise ConnectionError(SECRET)
        return self.records.get(record_id)

    async def blocks(self, record_id: str) -> list[SourceBlock]:
        self.block_reads += 1
        if self.fail_blocks:
            raise TimeoutError(SECRET)
        return self.contents[record_id]


def cite(**fields: object) -> dict[str, object]:
    base: dict[str, object] = {
        "citationId": "c1", "recordId": "rec-1", "externalRevisionId": "etag-2", "blockId": "b1",
        "blockHash": _hash(LONG), "quote": {"exact": LONG},
    }
    return {**base, **fields}


def content(_connector: str | None) -> Revision:
    return Revision.CONTENT


def none(_connector: str | None) -> Revision:
    return Revision.NONE


async def one(citation: dict, source: FakeSource, revision=content) -> v.Verification:
    [result] = await verify_citations([citation], source, revision)
    return result


def steps(result: v.Verification) -> list[tuple[str, bool]]:
    return list(result.checks)


class TestRevision:
    """CIT-04."""

    @pytest.mark.parametrize("declared", [Revision.CONTENT, Revision.SUPERSET])
    async def test_an_unchanged_token_and_a_resolving_block_verify_without_reading_text(self, declared: Revision) -> None:
        # The block's words and hash are both other than cited: only the token can say verified here.
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)], revision="etag-1")
        result = await one(cite(externalRevisionId="etag-1"), source, lambda _c: declared)
        assert (result.status, result.verified_revision) == ("verified", "etag-1")
        assert steps(result)[-1] == ("revision", True)

    @pytest.mark.parametrize(("cited", "current"), [
        (None, None),  # the negative control: None == None
        ("", ""),
        ("   ", "   "),
        ("vr-1", "vr-1"),  # the stand-in a missing revision used to copy: the virtual record id
        ("rec-1", "rec-1"),
    ])
    async def test_absent_or_placeholder_tokens_do_not_stop_at_the_revision(self, cited, current) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)], revision=current)
        result = await one(cite(externalRevisionId=cited), source)
        assert result.status == "changed"
        assert ("revision", False) in steps(result)

    async def test_a_connector_declared_none_never_stops_at_an_equal_token(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)], revision="etag-1")
        assert (await one(cite(externalRevisionId="etag-1"), source, none)).status == "changed"

    async def test_an_equal_token_whose_block_no_longer_resolves_does_not_stop(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b9", OTHER)], revision="etag-1")
        assert (await one(cite(externalRevisionId="etag-1"), source)).status == "changed"

    async def test_a_citation_without_a_block_does_not_stop_at_the_revision(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)], revision="etag-1")
        citation = cite(externalRevisionId="etag-1")
        del citation["blockId"]
        assert (await one(citation, source)).status == "changed"


class TestRelocate:
    """CIT-05."""

    async def test_a_reindex_at_an_unchanged_token_after_a_parser_change_is_moved(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("n1", OTHER), block("n2", f"Intro. {LONG} Outro.")], revision="etag-1")
        result = await one(cite(externalRevisionId="etag-1"), source)
        assert (result.status, result.verified_revision) == ("moved", "etag-1")
        assert steps(result)[-3:] == [("revision", False), ("block_hash", False), ("quote", True)]

    async def test_a_quote_spanning_two_blocks_is_found(self) -> None:
        words = LONG.split(" ")
        first, second = " ".join(words[:5]), " ".join(words[5:])
        source = FakeSource()
        source.put("rec-1", [block("n1", f"Lead in. {first}"), block("n2", f"{second} After.")])
        assert (await one(cite(), source)).status == "moved"

    async def test_the_quote_is_found_in_normalised_text(self) -> None:
        source = FakeSource()
        spaced = LONG.replace(" ", " \n\t ", 3)
        source.put("rec-1", [block("n1", f"x {spaced} y")])
        assert (await one(cite(), source)).status == "moved"

    async def test_a_short_quote_matching_without_its_context_is_not_accepted(self) -> None:
        short = "the deadline is March"
        assert len(short) < MIN_CONTEXT_FREE_QUOTE
        source = FakeSource()
        source.put("rec-1", [block("n1", f"For the launch {short} third.")])
        bare = cite(quote={"exact": short})
        assert (await one(bare, source)).status == "unverifiable"
        wrong = cite(quote={"exact": short, "prefix": "For the budget", "suffix": "first"})
        assert (await one(wrong, source)).status == "unverifiable"
        right = cite(quote={"exact": short, "prefix": "For the launch", "suffix": "third"})
        assert (await one(right, source)).status == "moved"

    async def test_a_short_quote_that_is_gone_is_changed(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("n1", OTHER)])
        assert (await one(cite(quote={"exact": "the deadline is March"}), source)).status == "changed"

    async def test_a_long_quote_is_accepted_without_context(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("n1", f"A. {LONG}")])
        assert (await one(cite(quote={"exact": LONG, "prefix": "Not there", "suffix": "Nor here"}), source)).status == "moved"

    async def test_the_context_picks_among_matches(self) -> None:
        # Both blocks hold the quote; only b1's occurrence has the cited prefix. b1 was re-saved (new hash).
        source = FakeSource()
        source.put("rec-1", [block("b0", f"Elsewhere: {LONG}"), block("b1", f"Minutes: {LONG}", hashed="re-saved")])
        result = await one(cite(externalRevisionId="etag-1", quote={"exact": LONG, "prefix": "Minutes:"}), source)
        assert result.status == "verified"
        assert steps(result)[-1] == ("quote", True)

    async def test_whitespace_alone_in_the_cited_block_is_still_verified(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", "  " + LONG.replace(" ", "  ") + "\n")], revision="etag-9")
        result = await one(cite(), source)
        assert (result.status, result.verified_revision) == ("verified", "etag-9")

    async def test_only_text_and_code_blocks_are_searched(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("t1", LONG, kind="table_row"), block("i1", LONG, kind="image")])
        assert (await one(cite(), source)).status == "changed"

    async def test_a_code_block_is_searched(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("k1", f"def f():\n    return '{LONG}'", kind="code")])
        assert (await one(cite(), source)).status == "moved"

    @pytest.mark.parametrize("quote", [None, {}, {"exact": ""}, {"exact": "  "}, {"exact": "​"}, "text"])
    async def test_without_a_quote_to_look_for_it_is_unverifiable(self, quote) -> None:
        source = FakeSource()
        source.put("rec-1", [block("n1", LONG)])
        assert (await one(cite(quote=quote), source)).status == "unverifiable"


class TestChanged:
    """CIT-06."""

    async def test_the_quote_removed_is_changed(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)], revision="etag-3")
        result = await one(cite(), source)
        assert (result.status, result.verified_revision) == ("changed", "etag-3")
        assert steps(result) == [
            ("exists", True), ("ready", True), ("revision", False), ("block_hash", False), ("quote", False),
        ]

    async def test_a_new_revision_alone_is_not_a_change(self) -> None:
        # The negative control: the token moved on, the cited block did not.
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], revision="etag-3")
        result = await one(cite(externalRevisionId="etag-2"), source)
        assert (result.status, result.verified_revision) == ("verified", "etag-3")
        assert steps(result)[-1] == ("block_hash", True)

    async def test_a_new_revision_with_the_quote_in_another_block_is_moved(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER), block("b2", LONG)], revision="etag-3")
        assert (await one(cite(), source)).status == "moved"


class TestGone:
    async def test_a_missing_record_is_gone(self) -> None:
        result = await one(cite(), FakeSource())
        assert (result.status, steps(result)) == ("source_gone", [("exists", False)])

    async def test_a_deleted_record_is_gone(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], deleted=True)
        assert (await one(cite(), source)).status == "source_gone"


class TestUnreachable:
    """CIT-07."""

    async def test_a_failed_graph_read_is_unreachable_not_gone(self, caplog: pytest.LogCaptureFixture) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        source.fail_state = True
        with caplog.at_level(logging.DEBUG):
            result = await one(cite(), source)
        assert (result.status, result.verified_revision) == ("unreachable", None)
        fields = failure_line(caplog.records, "citation_verify.state_read_failed", "unavailable", logging.WARNING,
                              SECRET, "secret-value")
        assert fields["record_id"] == "rec-1"

    async def test_a_failed_block_read_is_unreachable_not_changed(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)])
        source.fail_blocks = True
        assert (await one(cite(), source)).status == "unreachable"

    async def test_the_next_successful_check_clears_it(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        source.fail_state = True
        assert (await one(cite(), source)).status == "unreachable"
        source.fail_state = False
        assert (await one(cite(), source)).status == "verified"


class TestReady:
    """CIT-07b."""

    async def test_an_update_before_indexing_completes_is_not_verified(self) -> None:
        # The connector wrote the new token; the stored blocks are still the old ones, which hold the quote.
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], revision="etag-new", status="IN_PROGRESS")
        result = await one(cite(externalRevisionId="etag-new"), source)
        assert result.status == "unreachable"
        assert steps(result) == [("exists", True), ("ready", False)]
        assert source.block_reads == 0

        source.put("rec-1", [block("b1", OTHER)], revision="etag-new")
        assert (await one(cite(externalRevisionId="etag-old"), source)).status == "changed"

    @pytest.mark.parametrize("status", ["QUEUED", "NOT_STARTED", "FAILED", "AUTO_INDEX_OFF", None])
    async def test_a_record_not_indexed_to_the_end_is_unreachable(self, status) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], status=status)
        assert (await one(cite(), source)).status == "unreachable"

    async def test_an_empty_record_is_read(self) -> None:
        source = FakeSource()
        source.put("rec-1", [], status="EMPTY")
        assert (await one(cite(), source)).status == "changed"


class TestScope:
    async def test_each_record_is_read_once_per_call(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)])
        source.put("rec-2", [block("b1", LONG)], placeholders=frozenset({"rec-2"}))
        citations = [cite(citationId=f"c{i}", recordId=f"rec-{1 + i % 2}") for i in range(10)]
        results = await verify_citations(citations, source, content)
        assert [r.citation_id for r in results] == [f"c{i}" for i in range(10)]
        assert (source.state_reads, source.block_reads) == (2, 2)

    async def test_a_failed_read_is_not_retried_within_the_call(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        source.fail_state = True
        results = await verify_citations([cite(citationId="a"), cite(citationId="b")], source, content)
        assert [r.status for r in results] == ["unreachable", "unreachable"]
        assert source.state_reads == 1

    @pytest.mark.parametrize("kind", ["chat", "live", "web", "generated"])
    async def test_only_indexed_and_attachment_sources_are_checked_here(self, kind: str) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        assert await verify_citations([cite(sourceKind=kind)], source, content) == []
        assert source.state_reads == 0

    @pytest.mark.parametrize("record_id", ["chat:s1", "live:x"])
    async def test_a_chat_or_live_id_is_not_an_indexed_record(self, record_id: str) -> None:
        assert await verify_citations([cite(recordId=record_id)], FakeSource(), content) == []

    async def test_the_policy_follows_the_kind(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        indexed, attached = await verify_citations([cite(), cite(sourceKind="attachment")], source, content)
        assert (indexed.policy_mode, attached.policy_mode) == ("on_event", "immutable")

    async def test_a_citation_without_a_record_is_unverifiable(self) -> None:
        assert (await one(cite(recordId=None), FakeSource())).status == "unverifiable"

    async def test_the_result_is_the_rows_shape(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        assert (await one(cite(), source)).as_result() == {
            "citationId": "c1",
            "status": "verified",
            "verifiedRevision": "etag-2",
            "checks": [
                {"step": "exists", "passed": True}, {"step": "ready", "passed": True},
                {"step": "revision", "passed": True},
            ],
            "policy": {"mode": "on_event", "maxAgeMs": None},
        }


_NODE_TYPES = (
    Path(__file__).resolve().parents[5]
    / "nodejs/apps/src/libs/repositories/citation-verification/types.ts"
)


def _ts_list(name: str) -> set[str]:
    body = re.search(rf"export const {name} = \[(.*?)\] as const", _NODE_TYPES.read_text(), re.S)
    assert body, name
    return set(re.findall(r"'([a-z_]+)'", body.group(1)))


def test_statuses_steps_and_modes_are_the_rows() -> None:
    assert v.STATUSES == _ts_list("CITATION_VERIFICATION_STATUSES") - {"unverified"}
    assert set(v.STEPS) == _ts_list("VERIFICATION_STEPS")
    assert set(v.POLICY_BY_KIND.values()) <= _ts_list("VERIFICATION_POLICY_MODES")


class TestRegistry:
    def test_every_connector_declares_its_revision(self) -> None:
        assert set(REVISION) == set(Connectors)
        assert not set(registry._DECLARED) & registry._NONE
        assert all(isinstance(declared, Revision) for declared in REVISION.values())

    @pytest.mark.parametrize(("name", "declared"), [
        ("DRIVE", Revision.SUPERSET), ("DROPBOX", Revision.CONTENT), ("CONFLUENCE", Revision.NONE),
        ("S3", Revision.NONE), ("JIRA", Revision.NONE),
    ])
    def test_a_records_connector_name_finds_its_declaration(self, name, declared) -> None:
        assert revision_of(name) is declared

    @pytest.mark.parametrize("name", [None, "", "NOT A CONNECTOR"])
    def test_an_unknown_connector_is_none(self, name) -> None:
        assert revision_of(name) is Revision.NONE
