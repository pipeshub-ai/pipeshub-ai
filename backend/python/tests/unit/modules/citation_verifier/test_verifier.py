"""MEM-V2-CIT-3: the citation verifier's steps (design 3.14), CIT-04 to CIT-07b, with their negative controls."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import logging
import re
import weakref
from pathlib import Path

import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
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
        self.handed: dict[str, weakref.ref] = {}
        self.fail_state = False
        self.fail_blocks = False
        self.missing_content = False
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
        if self.missing_content:
            raise v.ContentUnavailable
        handed = Blocks(self.contents[record_id])
        self.handed[record_id] = weakref.ref(handed)
        return handed


class Blocks(list):
    """A list a test can hold a weak reference to: has the verifier let go of a record's blocks?"""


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

    @pytest.mark.parametrize("status", ["QUEUED", "NOT_STARTED", "IN_PROGRESS", "PAUSED", None, "SOMETHING_NEW"])
    async def test_indexing_still_pending_is_unreachable(self, status) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], status=status)
        result = await one(cite(), source)
        assert (result.status, steps(result)[-1]) == ("unreachable", ("ready", False))
        assert source.block_reads == 0

    @pytest.mark.parametrize("status", sorted(v.TERMINAL))
    async def test_a_terminal_status_cannot_be_checked(self, status: str) -> None:
        # Nothing re-indexes it until the source changes: not "try again later".
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], status=status)
        result = await one(cite(), source)
        assert (result.status, result.verified_revision, steps(result)) == (
            "unverifiable", None, [("exists", True), ("ready", False)],
        )
        assert source.block_reads == 0

    async def test_an_empty_record_says_nothing_now_and_its_stored_blocks_are_not_read(self) -> None:
        # The node may still name the stored copy from before the record was emptied, which holds the quote.
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)], status="EMPTY", revision="etag-1")
        result = await one(cite(externalRevisionId="etag-1"), source)
        assert (result.status, result.verified_revision) == ("changed", "etag-1")
        assert steps(result) == [("exists", True), ("ready", True), ("quote", False)]
        assert source.block_reads == 0
        assert (await one(cite(quote=None), source)).status == "unverifiable"


def test_every_indexing_status_is_classified() -> None:
    sets = [v.PENDING, v.READY, v.EMPTY, v.TERMINAL]
    members = {status.value for status in ProgressStatus}
    assert set().union(*sets) == members
    assert sum(len(s) for s in sets) == len(members)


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
    async def test_only_indexed_and_attachment_sources_are_checked_here(self, kind: str, caplog: pytest.LogCaptureFixture) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        with caplog.at_level(logging.DEBUG):
            assert await verify_citations([cite(sourceKind=kind)], source, content) == []
        assert source.state_reads == 0
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize("record_id", ["chat:s1", "live:x"])
    async def test_a_chat_or_live_id_is_not_an_indexed_record(self, record_id: str) -> None:
        assert await verify_citations([cite(recordId=record_id)], FakeSource(), content) == []

    async def test_the_policy_follows_the_kind(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        indexed, attached = await verify_citations([cite(), cite(sourceKind="attachment")], source, content)
        assert (indexed.policy_mode, attached.policy_mode) == ("on_event", "immutable")

    @pytest.mark.parametrize("record_id", [None, ""])
    async def test_a_citation_without_a_record_gets_no_result(self, record_id) -> None:
        assert await verify_citations([cite(recordId=record_id)], FakeSource(), content) == []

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
            "basis": {"version": 0, "status": "unverified", "verifiedRevision": None, "lastVerifiedAt": None},
        }

    async def test_the_result_carries_back_the_row_the_check_started_from(self) -> None:
        """Node writes a result only on the row its caller read before the check: a newer check's result that landed
        while this one ran is never replaced (`recordVerificationResults`)."""
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        basis = {"version": 3, "status": "changed", "verifiedRevision": "etag-1", "lastVerifiedAt": "2026-12-24T10:00:00.000Z"}
        malformed_quote = cite(citationId="c2", quote="text", verificationBasis=basis)
        results = await verify_citations([cite(verificationBasis=basis), malformed_quote], source, content)
        assert [r.as_result()["basis"] for r in results] == [basis, basis]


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
        ("S3", Revision.NONE), ("JIRA", Revision.NONE), ("SERVICENOW", Revision.NONE),
        ("CONFLUENCE DATA CENTER", Revision.NONE), ("SNOWFLAKE", Revision.NONE),
    ])
    def test_a_records_connector_name_finds_its_declaration(self, name, declared) -> None:
        assert revision_of(name) is declared

    @pytest.mark.parametrize("name", [None, "", "NOT A CONNECTOR"])
    def test_an_unknown_connector_is_none(self, name) -> None:
        assert revision_of(name) is Revision.NONE


_VECTORS = Path(__file__).resolve().parents[6] / "contracts/harness/vectors/citation-graph-record.json"


class TestWhatNamesARecord:
    """QA-CIT3-1: the rule is Node's `namesGraphRecord`, over vectors both languages read."""

    @pytest.mark.parametrize("case", json.loads(_VECTORS.read_text())["cases"], ids=lambda c: c["name"])
    def test_the_shared_vectors(self, case: dict) -> None:
        citation = {**case["metadata"], **({"citationType": case["citationType"]} if "citationType" in case else {})}
        assert v.names_graph_record(citation) is case["namesGraphRecord"]
        # MEM-V2-CIT-3b: Node's on-view budget counts only the citations this verifier gives a result.
        assert (v.source_kind(citation) in v.CHECKED_KINDS) is case["verifierChecks"]

    @pytest.mark.parametrize("citation", [
        {"citationType": "web|search", "origin": "WEB_SEARCH"},
        {"citationType": "web|url"},
        {"origin": "WEB_SEARCH"},
        {"origin": "REPOSITORY"},
    ])
    async def test_a_web_citation_gets_no_result_and_no_graph_read(self, citation: dict, caplog: pytest.LogCaptureFixture) -> None:
        source = FakeSource()
        with caplog.at_level(logging.DEBUG):
            found = await verify_citations([cite(recordId="https://example.com/page", **citation)], source, content)
        assert found == []
        assert source.state_reads == 0
        # Skipped on purpose, not a check that failed.
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


class TestReads:
    """QA-CIT3-5 and QA-CIT3-r2-1: one blocks read per record and call, shared by every step and citation."""

    async def test_the_blocks_are_read_once_for_every_step(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("n1", f"x {LONG}")])
        results = await verify_citations(
            [cite(citationId="a", externalRevisionId="etag-2", blockId="n1"), cite(citationId="b")], source, content,
        )
        assert [r.status for r in results] == ["verified", "moved"]
        assert (source.state_reads, source.block_reads) == (1, 1)

    async def test_a_record_is_normalised_once_however_many_citations_quote_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        source = FakeSource()
        source.put("rec-1", [block(f"n{i}", f"{i} {LONG}") for i in range(20)])
        calls = 0
        real = v._normalizer.normalize

        def counted(text: str) -> str:
            nonlocal calls
            calls += 1
            return real(text)

        monkeypatch.setattr(v._normalizer, "normalize", counted)
        results = await verify_citations([cite(citationId=f"c{i}") for i in range(10)], source, content)
        assert {r.status for r in results} == {"moved"}
        # 20 blocks once, plus the quote, prefix and suffix of each citation
        assert calls == 20 + 10 * 3

    async def test_records_are_read_four_at_a_time(self) -> None:
        release = asyncio.Event()
        in_flight = 0

        class Held(FakeSource):
            async def state(self, record_id: str) -> RecordState | None:
                nonlocal in_flight
                in_flight += 1
                await release.wait()
                in_flight -= 1
                return await super().state(record_id)

        source = Held()
        for i in range(10):
            source.put(f"rec-{i}", [block("b1", LONG)], placeholders=frozenset({f"rec-{i}"}))
        task = asyncio.create_task(
            verify_citations([cite(citationId=f"c{i}", recordId=f"rec-{i}") for i in range(10)], source, content),
        )
        for _ in range(20):
            await asyncio.sleep(0)
        assert in_flight == 4 == v.READ_CONCURRENCY
        release.set()
        results = await task
        assert [r.citation_id for r in results] == [f"c{i}" for i in range(10)]

    async def test_missing_content_is_one_warning_without_a_stack(self, caplog: pytest.LogCaptureFixture) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        source.missing_content = True
        with caplog.at_level(logging.DEBUG):
            results = await verify_citations([cite(citationId="a", blockHash="x"), cite(citationId="b", blockHash="x")],
                                             source, content)
        assert [r.status for r in results] == ["unreachable", "unreachable"]
        failure_line(caplog.records, "citation_verify.blocks_read_failed", "unavailable", logging.WARNING)
        assert not any(r.exc_text or r.exc_info for r in caplog.records)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == ["citation_verify.blocks_read_failed"]


class TestEdges:
    """QA-CIT3-6 and QA-CIT3-8."""

    async def test_a_short_whole_block_is_its_own_context(self) -> None:
        short = "Revenue grew 12% in Q3."
        source = FakeSource()
        source.put("rec-1", [block("new", short), block("n2", OTHER)])
        assert (await one(cite(quote={"exact": short}), source)).status == "moved"

    async def test_a_short_part_of_a_block_still_needs_its_context(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("new", "Revenue grew 12% in Q3. Costs fell.")])
        assert (await one(cite(quote={"exact": "Revenue grew 12% in Q3."}), source)).status == "unverifiable"

    async def test_a_quote_running_past_the_cited_block_is_moved(self) -> None:
        words = LONG.split(" ")
        source = FakeSource()
        source.put("rec-1", [block("b1", " ".join(words[:5])), block("b2", " ".join(words[5:]))])
        assert (await one(cite(externalRevisionId="etag-1"), source)).status == "moved"

    async def test_the_suffix_picks_among_matches(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b0", f"{LONG} Elsewhere."), block("b1", f"{LONG} Minutes.", hashed="re-saved")])
        assert (await one(cite(externalRevisionId="etag-1", quote={"exact": LONG, "suffix": "Minutes."}), source)).status == "verified"
        assert (await one(cite(externalRevisionId="etag-1", quote={"exact": LONG, "suffix": "Elsewhere."}), source)).status == "moved"

    async def test_among_matches_the_context_cannot_tell_apart_the_cited_block_wins(self) -> None:
        # No usable token or hash: whole-block quotes in b0 and in the cited b1 are both in context.
        short = "Revenue grew 12% in Q3."
        source = FakeSource()
        source.put("rec-1", [block("b0", short), block("b1", short)])
        result = await one(cite(externalRevisionId=None, blockHash=None, quote={"exact": short}), source)
        assert (result.status, steps(result)[-1]) == ("verified", ("quote", True))
        # A long quote found with no context anywhere: the cited block's occurrence still wins.
        source.put("rec-1", [block("b0", f"A. {LONG}"), block("b1", f"B. {LONG}")])
        assert (await one(cite(externalRevisionId=None, blockHash=None), source)).status == "verified"
        # The negative control: with the quote only in another block, it moved.
        source.put("rec-1", [block("b0", short), block("b1", OTHER)])
        assert (await one(cite(externalRevisionId=None, blockHash=None, quote={"exact": short}), source)).status == "moved"

    async def test_a_context_that_picks_another_block_still_wins_over_the_cited_one(self) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b0", f"{LONG} Elsewhere."), block("b1", f"{LONG} Minutes.", hashed="re-saved")])
        cited = cite(externalRevisionId=None, blockHash=None, quote={"exact": LONG, "suffix": "Elsewhere."})
        assert (await one(cited, source)).status == "moved"

    @pytest.mark.parametrize(("length", "status"), [(39, "unverifiable"), (40, "moved"), (41, "moved")])
    async def test_the_context_free_bound(self, length: int, status: str) -> None:
        quote = ("abcdefghij" * 5)[:length]
        assert len(quote) == length
        source = FakeSource()
        source.put("rec-1", [block("n1", f"lead {quote} tail")])
        assert (await one(cite(quote={"exact": quote}), source)).status == status

    @pytest.mark.parametrize(("length", "verified"), [(1024, True), (1025, False)])
    async def test_a_token_is_at_most_1024_characters(self, length: int, verified: bool) -> None:
        token = "t" * length
        source = FakeSource()
        source.put("rec-1", [block("b1", OTHER)], revision=token)
        result = await one(cite(externalRevisionId=token), source)
        assert (result.status == "verified") is verified

    async def test_no_hash_on_either_side_never_verifies(self) -> None:
        source = FakeSource()
        source.contents["rec-1"] = [SourceBlock(id="b1", type="text", hash=None, text=OTHER)]
        source.records["rec-1"] = RecordState("COMPLETED", False, None, "DRIVE", frozenset())
        result = await one(cite(blockHash=None), source)
        assert (result.status, ("block_hash", False) in steps(result)) == ("changed", True)


def test_every_declaration_is_pinned() -> None:
    """A flip of any declaration fails here (QA-CIT3-8): content and superset are claims, each reviewed."""
    c, s = Revision.CONTENT, Revision.SUPERSET
    claims = {
        Connectors.DROPBOX: c, Connectors.DROPBOX_PERSONAL: c, Connectors.RSS: c, Connectors.LOCAL_FS: c,
        Connectors.DEMO: c,
        Connectors.GOOGLE_DRIVE: s, Connectors.GOOGLE_DRIVE_WORKSPACE: s, Connectors.ONEDRIVE: s,
        Connectors.SLACK_WORKSPACE: s, Connectors.KNOWLEDGE_BASE: s, Connectors.BOX: s, Connectors.BOX_PERSONAL: s, Connectors.NEXTCLOUD: s,
        Connectors.DRUPAL_WIKI: s, Connectors.GCS: s, Connectors.AZURE_BLOB: s, Connectors.AZURE_FILES: s,
        Connectors.ZENDESK: s, Connectors.POSTGRESQL: s, Connectors.LOCAL_REPO: s,
        Connectors.SMB: s, Connectors.CIFS: s,
    }
    assert {k: d for k, d in REVISION.items() if d is not Revision.NONE} == claims


def test_snowflake_views_index_more_than_their_token_covers() -> None:
    """Snowflake is `none` because a view's token is its own LAST_ALTERED while its indexed text also holds its source
    tables' DDL. If the view record's token comes to cover its sources, this fails and the declaration can be revisited."""
    import inspect

    from app.connectors.sources.snowflake.connector import SnowflakeConnector

    view_record = inspect.getsource(SnowflakeConnector._process_views_generator)
    assert "external_revision_id=view.last_altered" in view_record
    assert "source_table_ddls" in inspect.getsource(SnowflakeConnector._stream_view)
    assert revision_of(Connectors.SNOWFLAKE.value) is Revision.NONE


def test_box_personal_writes_the_box_token() -> None:
    """Box Personal's superset claim rests on its records carrying Box's own token."""
    from app.connectors.sources.box import connector as box
    from app.connectors.sources.box_personal import entries

    assert entries.content_revision is box.content_revision


class TestOneCitationAtATime:
    """QA-CIT3-r2-2: a malformed citation, or a fault in one check, costs no other citation its result."""

    @pytest.mark.parametrize(("bad", "reason"), [
        ({"quote": {"exact": LONG, "prefix": 7}}, "quote"),
        ({"quote": {"exact": LONG, "suffix": ["x"]}}, "quote"),
        ({"quote": "text"}, "quote"),
        ({"recordId": ["rec-1"]}, "record_id"),
        ({"recordId": {"id": "rec-1"}}, "record_id"),
        ({"blockId": 3}, "reference"),
        ({"sourceKind": ["web"]}, "reference"),
        ({"externalRevisionId": {"etag": 1}}, "reference"),
        ({"verificationBasis": "v3"}, "basis"),
        ({"verificationBasis": {"version": "3"}}, "basis"),
        ({"verificationBasis": {"version": True}}, "basis"),
    ])
    async def test_a_malformed_citation_is_unverifiable_alone(
        self, bad: dict, reason: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        source.put("rec-2", [block("b1", OTHER)], placeholders=frozenset({"rec-2"}))
        batch = [cite(citationId="bad", **bad), cite(citationId="good"), cite(citationId="other", recordId="rec-2", externalRevisionId="etag-1")]
        with caplog.at_level(logging.WARNING):
            results = await verify_citations(batch, source, content)
        assert [(r.citation_id, r.status, r.checks) for r in results] == [
            ("bad", "unverifiable", ()), ("good", "verified", (("exists", True), ("ready", True), ("revision", True))),
            ("other", "changed", ((("exists", True), ("ready", True), ("revision", False), ("block_hash", False),
                                  ("quote", False)))),
        ]
        [line] = [r for r in caplog.records if r.getMessage() == "citation_verify.citation_malformed"]
        assert (line.reason, line.citation_id) == (reason, "bad")

    @pytest.mark.parametrize("bad", ["not a citation", None, {"recordId": "rec-1"}, {"citationId": 5, "recordId": "rec-1"}])
    async def test_a_citation_without_an_id_gets_no_result(self, bad: object) -> None:
        source = FakeSource()
        source.put("rec-1", [block("b1", LONG)])
        results = await verify_citations([bad, cite(citationId="good")], source, content)
        assert [(r.citation_id, r.status) for r in results] == [("good", "verified")]

    async def test_a_fault_in_one_check_costs_no_other_its_result_and_leaves_no_read_running(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        in_flight = 0

        class Slow(FakeSource):
            async def state(self, record_id: str) -> RecordState | None:
                nonlocal in_flight
                in_flight += 1
                for _ in range(5):
                    await asyncio.sleep(0)
                in_flight -= 1
                return await super().state(record_id)

        def declared(connector: str | None) -> Revision:
            if connector == "BROKEN":
                raise RuntimeError(SECRET)
            return Revision.CONTENT

        source = Slow()
        source.put("rec-0", [block("b1", LONG)], connector="BROKEN", placeholders=frozenset())
        for i in range(1, 6):
            source.put(f"rec-{i}", [block("b1", LONG)], placeholders=frozenset())
        batch = [cite(citationId=f"c{i}", recordId=f"rec-{i}") for i in range(6)]
        with caplog.at_level(logging.DEBUG):
            results = await verify_citations(batch, source, declared)
        assert in_flight == 0
        assert [(r.citation_id, r.status) for r in results] == [(f"c{i}", "verified") for i in range(1, 6)]
        fields = failure_line(caplog.records, "citation_verify.check_failed", "internal", logging.ERROR, SECRET)
        assert (fields["citation_id"], fields["record_id"]) == ("c0", "rec-0")


async def test_a_records_blocks_are_let_go_once_its_citations_are_checked() -> None:
    """QA-CIT3-r2-5: a call holds only the records it is still checking."""
    release = asyncio.Event()

    class Held(FakeSource):
        async def state(self, record_id: str) -> RecordState | None:
            if record_id == "rec-2":
                await release.wait()
            return await super().state(record_id)

    source = Held()
    source.put("rec-1", [block("n1", f"x {LONG}")])
    source.put("rec-2", [block("b1", LONG)], placeholders=frozenset({"rec-2"}))
    task = asyncio.create_task(verify_citations(
        [cite(citationId="a", externalRevisionId="etag-1"), cite(citationId="b", recordId="rec-2")], source, content,
    ))
    for _ in range(20):
        await asyncio.sleep(0)
    assert "rec-1" in source.handed and "rec-2" not in source.handed
    gc.collect()
    assert source.handed["rec-1"]() is None
    release.set()
    assert [r.status for r in await task] == ["moved", "verified"]
