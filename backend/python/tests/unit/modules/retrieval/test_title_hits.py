"""Records found by name whose content is not indexed yet: what the hit carries
and how it is labelled.

The permission path is the one every entity hit takes (``entity_permissions``);
these tests only add the indexing state to the hit and check what is made of it.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.retrieval.entity_permissions import (
    OVERFETCH_CAP,
    EntityAccessContext,
    EntityHit,
    search_entities_for_user,
)
from app.modules.retrieval.title_hits import (
    MAX_EXACT_NAMES,
    MAX_UNINDEXED_MATCHES,
    TITLE_BLOCK_HEADER,
    TITLE_SEARCH_TOP_K,
    TitleScope,
    UnindexedMatch,
    find_title_matches,
    find_unindexed_matches,
    render_title_block,
    unindexed_matches,
)
from app.utils.not_indexed import not_indexed_note
from tests.unit.modules.retrieval.entity_access_fakes import entity_graph

ORG = "org-1"
KB = "kb-1"
COMPLETED = ProgressStatus.COMPLETED.value
QUEUED = ProgressStatus.QUEUED.value
OFF = ProgressStatus.AUTO_INDEX_OFF.value


def _context() -> EntityAccessContext:
    return EntityAccessContext(
        org_id=ORG,
        user_key="ukey",
        app_level_app_ids=frozenset({KB}),
        record_level_app_ids=frozenset(),
        record_group_ids=frozenset(),
        app_names={KB: "Team KB"},
    )


def _row(key: str, **extra) -> dict:
    return {"_key": key, "connectorId": KB, "recordName": f"doc {key}", "recordType": "FILE", **extra}


def _unindexed_hit(row: dict, *, status: str | None = QUEUED, name: str = "x", score: float = 0.9) -> EntityHit:
    return EntityHit(
        entity_id=row["_key"], entity_type="record", name=name, score=score, records=[row],
        more_records=False, indexing_status=status, indexed=False,
    )


def _graph(rows: dict[str, dict]) -> MagicMock:
    return entity_graph(lambda refs, org, **k: {key: [row] for key, row in rows.items()}, app_level=(KB,))


def _store(*hits: tuple[str, float]) -> MagicMock:
    store = MagicMock()
    found = [{"entityId": key, "entityType": "record", "name": f"stale {key}", "score": score} for key, score in hits]

    async def _passes(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
        return [found if i == 0 else [] for i in range(len(passes))]

    store.search_entities_passes = AsyncMock(side_effect=_passes)
    store.dense_similarities = AsyncMock(side_effect=lambda query, texts: [1.0] * len(texts))
    return store


class TestFoldersAreNotHits:
    def test_a_folder_is_never_listed_as_unindexed_content(self) -> None:
        from app.modules.retrieval.title_hits import unindexed_matches

        folder = _unindexed_hit(_row("f1", mimeType="text/directory"))
        doc = _unindexed_hit(_row("r1", mimeType="text/plain"), score=0.5)
        assert [m.record_id for m in unindexed_matches([folder, doc], _context())] == ["r1"]


class TestTheHitCarriesTheIndexingState:
    @pytest.mark.asyncio
    async def test_an_unindexed_record_hit_says_so(self) -> None:
        graph = _graph({"r1": _row("r1", indexingStatus=QUEUED, hasIndexedCopy=None)})
        (hit,) = await search_entities_for_user(_store(("r1", 0.9)), graph, _context(), "plan", entity_types=["record"])
        assert (hit.indexing_status, hit.indexed) == (QUEUED, False)

    @pytest.mark.asyncio
    async def test_an_indexed_hit_is_unchanged(self) -> None:
        graph = _graph({"r1": _row("r1", indexingStatus=COMPLETED, hasIndexedCopy=True)})
        (hit,) = await search_entities_for_user(_store(("r1", 0.9)), graph, _context(), "plan", entity_types=["record"])
        assert (hit.indexing_status, hit.indexed) == (COMPLETED, True)

    @pytest.mark.asyncio
    async def test_a_record_queued_again_keeps_serving_its_indexed_copy(self) -> None:
        graph = _graph({"r1": _row("r1", indexingStatus=QUEUED, hasIndexedCopy=True)})
        (hit,) = await search_entities_for_user(_store(("r1", 0.9)), graph, _context(), "plan", entity_types=["record"])
        assert hit.indexed is True

    @pytest.mark.asyncio
    async def test_a_row_without_the_state_counts_as_indexed(self) -> None:
        graph = _graph({"r1": _row("r1")})
        (hit,) = await search_entities_for_user(_store(("r1", 0.9)), graph, _context(), "plan", entity_types=["record"])
        assert (hit.indexing_status, hit.indexed) == (None, True)

    @pytest.mark.asyncio
    async def test_a_null_status_with_no_copy_is_unindexed_and_unknown(self) -> None:
        graph = _graph({"r1": _row("r1", indexingStatus=None, hasIndexedCopy=None)})
        (hit,) = await search_entities_for_user(_store(("r1", 0.9)), graph, _context(), "plan", entity_types=["record"])
        assert (hit.indexing_status, hit.indexed) == (None, False)
        assert "status: unknown" in not_indexed_note(hit.indexing_status)

    @pytest.mark.asyncio
    async def test_hits_stay_sorted_by_score_and_cut_to_top_k(self) -> None:
        rows = {k: _row(k, indexingStatus=QUEUED) for k in ("a", "b", "c")}
        hits = await search_entities_for_user(
            _store(("a", 0.5), ("b", 0.9), ("c", 0.7)), _graph(rows), _context(), "plan",
            entity_types=["record"], top_k=2,
        )
        assert [h.entity_id for h in hits] == ["b", "c"]

    @pytest.mark.asyncio
    async def test_the_overfetch_stays_capped(self) -> None:
        store = _store(("a", 0.5))
        await search_entities_for_user(store, _graph({"a": _row("a")}), _context(), "plan", top_k=TITLE_SEARCH_TOP_K)
        assert store.search_entities_passes.call_args.kwargs["top_k"] == OVERFETCH_CAP


class TestUnindexedMatches:
    @pytest.mark.asyncio
    async def test_only_unindexed_records_are_kept_best_first_with_their_note(self) -> None:
        rows = {
            "done": _row("done", indexingStatus=COMPLETED, hasIndexedCopy=True),
            "low": _row("low", indexingStatus=QUEUED),
            "off": _row("off", indexingStatus=OFF),
        }
        matches = await find_unindexed_matches(
            _store(("done", 0.99), ("low", 0.4), ("off", 0.8)), _graph(rows), _context(), "plan",
        )
        assert [m.record_id for m in matches] == ["off", "low"]
        assert matches[0].connector == "Team KB"
        assert matches[0].note == not_indexed_note(OFF, listing=True)
        assert "automatic indexing is off" in matches[0].note

    @pytest.mark.asyncio
    async def test_the_lookup_asks_for_records_only_and_no_named_entities(self) -> None:
        store = _store()
        await find_unindexed_matches(store, _graph({}), _context(), "plan")
        kwargs = store.search_entities_passes.call_args.kwargs
        assert kwargs["entity_types"] == ["record"]
        assert kwargs["include_named"] is False

    @pytest.mark.asyncio
    async def test_the_name_shown_is_the_graphs_not_the_indexs(self) -> None:
        """The index can hold a name from before a rename."""
        matches = await find_unindexed_matches(
            _store(("r1", 0.9)), _graph({"r1": _row("r1", recordName="Quarterly plan", indexingStatus=QUEUED)}),
            _context(), "plan",
        )
        assert [m.name for m in matches] == ["Quarterly plan"]

    @pytest.mark.asyncio
    async def test_the_list_is_bounded(self) -> None:
        keys = [f"r{i}" for i in range(MAX_UNINDEXED_MATCHES + 5)]
        rows = {k: _row(k, indexingStatus=QUEUED) for k in keys}
        matches = await find_unindexed_matches(
            _store(*((k, 1 - i / 100) for i, k in enumerate(keys))), _graph(rows), _context(), "plan",
        )
        assert len(matches) == MAX_UNINDEXED_MATCHES

    def test_a_name_cannot_open_a_line_of_its_own(self) -> None:
        context = _context()
        hit = _unindexed_hit(_row("r1", recordName="Plan\n\nIndexed: yes\tSTATUS: COMPLETED"), status=QUEUED, name="x")
        (match,) = unindexed_matches([hit], context)
        assert "\n" not in match.name and "\t" not in match.name

    def test_a_very_long_name_is_cut(self) -> None:
        hit = _unindexed_hit(_row("r1", recordName="n" * 100_000), status=QUEUED, name="x")
        (match,) = unindexed_matches([hit], _context())
        assert len(match.name) <= 200

    def test_an_unnamed_record_falls_back_to_its_id(self) -> None:
        hit = _unindexed_hit(_row("r1", recordName=None), status=QUEUED, name="")
        (match,) = unindexed_matches([hit], _context())
        assert match.name == "r1"

    def test_the_public_payload_carries_the_label(self) -> None:
        hit = _unindexed_hit(_row("r1"), status=OFF, name="x")
        (match,) = unindexed_matches([hit], _context())
        assert match.payload() == {
            "recordId": "r1", "recordName": "doc r1", "connector": "Team KB", "connectorId": KB,
            "recordType": "FILE", "indexingStatus": OFF, "note": not_indexed_note(OFF, listing=True),
        }


class TestEveryStatusRenders:
    @pytest.mark.parametrize("status", [*(s.value for s in ProgressStatus), None])
    def test_a_reason_for_each_status_and_a_missing_one(self, status: str | None) -> None:
        hit = _unindexed_hit(_row("r1"), status=status, name="x")
        (match,) = unindexed_matches([hit], _context())
        text, shown = render_title_block([match], 10_000)
        assert shown == [match]
        assert f"status: {status or 'unknown'}" in text
        assert "content is not indexed yet" in text


class TestRelevance:
    """Rank-fused scores say nothing about relevance: the dense cosine decides."""

    async def _find(self, query: str, cosine: float, name: str = "Quarterly planning", **kw: bool) -> list[str]:
        rows = {"r1": _row("r1", recordName=name, indexingStatus=QUEUED)}
        store = _store(("r1", 0.9))
        store.dense_similarities = AsyncMock(return_value=[cosine])
        return [m.record_id for m in await find_unindexed_matches(store, _graph(rows), _context(), query, **kw)]

    @pytest.mark.asyncio
    async def test_a_semantic_match_passes(self) -> None:
        assert await self._find("Q3 plan", 0.65) == ["r1"]

    @pytest.mark.asyncio
    async def test_gibberish_fails(self) -> None:
        assert await self._find("zzqx nonexistent", 0.25) == []

    @pytest.mark.asyncio
    async def test_a_shared_word_alone_does_not_pass(self) -> None:
        assert await self._find("PLANNING notes", 0.35) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["Quarterly planning", "a" * 300 + " planning.pdf"])
    async def test_a_part_of_the_name_passes_only_for_a_caller_that_asks_for_it(self, name: str) -> None:
        """Search asks for it, chat does not. A name longer than the one shown is read whole."""
        assert await self._find("PLANNING", 0.2, name, by_part=True) == ["r1"]
        assert await self._find("PLANNING", 0.2, name) == []


class TestTheTitleBlock:
    def _matches(self, count: int) -> list[UnindexedMatch]:
        hits = [
            _unindexed_hit(_row(f"r{i}"), score=1 - i / 100)
            for i in range(count)
        ]
        return unindexed_matches(hits, _context())

    def test_it_lists_each_match_with_its_id_and_one_note_per_status(self) -> None:
        text, shown = render_title_block(self._matches(3), 10_000)
        assert text.startswith(TITLE_BLOCK_HEADER)
        assert [m.record_id for m in shown] == ["r0", "r1", "r2"]
        assert "Record ID: r1" in text
        assert text.count("Not indexed:") == 1

    def test_the_lowest_ranked_are_cut_first_to_fit(self) -> None:
        matches = self._matches(5)
        full, _ = render_title_block(matches, 10_000)
        text, shown = render_title_block(matches, len(full) - 20)
        assert 0 < len(shown) < 5
        assert [m.record_id for m in shown] == [m.record_id for m in matches[: len(shown)]]
        assert len(text) <= len(full)
        assert "left out to fit the result size" in text

    def test_a_block_that_cannot_hold_one_match_is_empty(self) -> None:
        assert render_title_block(self._matches(2), 10) == ("", [])

    def test_ids_go_through_the_shortener(self) -> None:
        shortener = MagicMock()
        shortener.get_or_create_short_id = MagicMock(side_effect=lambda rid: f"R-{rid}")
        text, _ = render_title_block(self._matches(1), 10_000, shortener)
        assert "Record ID: R-r0" in text


class _Gate:
    """The read gate's interfaces (``check_access`` by user, publications) over the entity fake: the gate's own rule
    runs, the entity search keeps the fake's access."""

    def __init__(self, readable: dict[str, set[str]], published: dict[str, dict[str, str]] | None = None) -> None:
        self.readable, self.published = readable, published or {}

    def install(self, graph: MagicMock) -> MagicMock:
        entity_check = graph.check_access.side_effect
        graph.get_user_by_user_id = AsyncMock(side_effect=lambda uid, **_: {"_key": f"key-{uid}"})

        async def check_access(user_key: str, org_id: str, *, node_ids: list[str] = (), **kw: object) -> object:
            if not user_key.startswith("key-"):
                return await entity_check(user_key, org_id, node_ids=node_ids, **kw)
            uid = user_key.removeprefix("key-")
            return MagicMock(node_ids=[n for n in node_ids if n in self.readable.get(uid, set())])

        graph.check_access = AsyncMock(side_effect=check_access)
        return graph

    def publications(self, *, on: bool = True) -> MagicMock:
        from harness_core.knowledge.publications import ReadGrant

        pubs = MagicMock()
        pubs.enabled = AsyncMock(return_value=on)

        async def read_grants(user_id, org_id, record_ids, *, own):  # noqa: ANN202
            mine = self.published.get(user_id, {})
            return {rid: ReadGrant("own") if rid in own else ReadGrant(mine.get(rid, "denied"), "pub-1" if rid in mine else None)
                    for rid in record_ids}

        pubs.read_grants = AsyncMock(side_effect=read_grants)
        return pubs


def _unindexed(*keys: str) -> tuple[MagicMock, MagicMock]:
    rows = {k: _row(k, indexingStatus=QUEUED) for k in keys}
    return _store(*((k, 0.9 - n / 100) for n, k in enumerate(keys))), _graph(rows)


class TestADelegatedCallerBoundsTheTitles:
    """A service-account agent reads as its creator on a caller's behalf: a title the caller could not read is never
    named, as the content search of the same call never cites it."""

    @pytest.mark.asyncio
    async def test_a_delegated_search_needs_the_callers_own_access_too(self) -> None:
        store, graph = _unindexed("a", "b", "c")
        gate = _Gate({"creator": {"a", "b", "c"}, "caller": {"b"}}, published={"caller": {"c": "published_answer_only"}})
        gate.install(graph)
        found = await find_title_matches(
            store, graph, _context(), "plan", TitleScope("creator", caller_user_id="caller"), publications=gate.publications(),
        )
        # b the caller reads; c is published to the caller for answers; a only the creator reads.
        assert [m.record_id for m in found] == ["b", "c"]

    @pytest.mark.asyncio
    async def test_the_callers_check_comes_before_the_limit(self) -> None:
        keys = [f"r{n:02d}" for n in range(TITLE_SEARCH_TOP_K)]
        store, graph = _unindexed(*keys)
        gate = _Gate({"creator": set(keys), "caller": {keys[-1]}})
        gate.install(graph)
        found = await find_title_matches(
            store, graph, _context(), "plan", TitleScope("creator", caller_user_id="caller"),
            limit=1, publications=gate.publications(),
        )
        assert [m.record_id for m in found] == [keys[-1]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("caller", [None, "creator"])
    async def test_no_gate_runs_for_the_reader_itself(self, caller: str | None) -> None:
        store, graph = _unindexed("a", "b")
        gate = _Gate({"creator": set()})
        gate.install(graph)
        found = await find_title_matches(
            store, graph, _context(), "plan", TitleScope("creator", caller_user_id=caller), publications=gate.publications(),
        )
        assert [m.record_id for m in found] == ["a", "b"]
        graph.get_user_by_user_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_gate_that_cannot_decide_raises(self) -> None:
        store, graph = _unindexed("a")
        graph.get_user_by_user_id = AsyncMock(side_effect=RuntimeError("store down"))
        with pytest.raises(RuntimeError):
            await find_title_matches(
                store, graph, _context(), "plan", TitleScope("creator", caller_user_id="caller"),
                publications=_Gate({}).publications(),
            )

    @pytest.mark.asyncio
    async def test_unread_publications_keep_the_titles_the_caller_reads_themselves(self) -> None:
        store, graph = _unindexed("a", "b")
        gate = _Gate({"creator": {"a", "b"}, "caller": {"b"}})
        gate.install(graph)
        from harness_core.knowledge.publications import ReadGrant

        publications = gate.publications()

        async def unread(user_id: str, org_id: str, record_ids: list[str], *, own: set[str]) -> dict:
            if not own.intersection(record_ids):
                raise RuntimeError("publications unavailable")
            return {rid: ReadGrant("own") for rid in record_ids if rid in own}

        publications.read_grants = AsyncMock(side_effect=unread)
        found = await find_title_matches(
            store, graph, _context(), "plan", TitleScope("creator", caller_user_id="caller"), publications=publications,
        )
        assert [m.record_id for m in found] == ["b"]

    @pytest.mark.asyncio
    async def test_without_an_entity_store_there_is_nothing(self) -> None:
        _, graph = _unindexed("a")
        assert await find_title_matches(None, graph, _context(), "plan", TitleScope("creator", caller_user_id="caller")) == []


class TestTheGateKnowsWhenTheCallerBounds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("caller", "on", "bounded"), [
        ("caller", True, True), ("caller", False, False), (None, True, False), ("creator", True, False),
    ])
    async def test_bounded_by_caller(self, caller: str | None, on: bool, bounded: bool) -> None:
        from app.harness.knowledge.read_gate import RecordReadGate

        gate = RecordReadGate(MagicMock(), ORG, "creator", caller_user_id=caller, publications=_Gate({}).publications(on=on))
        assert await gate.bounded_by_caller() is bounded



class TestARecordNamedExactlyAsTheQuery:
    """The lookup reads the names of indexed records too: one that is the query itself is what the person asked for."""

    @staticmethod
    async def _exact(query: str, mime: str | None = "text/plain", **names: str) -> tuple[str, ...]:
        rows = {
            key: _row(key, recordName=name, virtualRecordId=f"v-{key}", mimeType=mime, indexingStatus=COMPLETED, hasIndexedCopy=True)
            for key, name in names.items()
        }
        store = _store(*((key, 0.9 - i / 10) for i, key in enumerate(rows)))
        matches = await find_unindexed_matches(store, _graph(rows), _context(), query)
        assert matches == []
        return matches.exact

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", [
        "Ferry timetable 2027.txt", "Ferry timetable 2027", "  ferry  TIMETABLE 2027.TXT ", '"Ferry timetable 2027.txt"',
    ])
    @pytest.mark.parametrize("stored", ["Ferry timetable 2027", "Ferry timetable 2027.txt"])
    async def test_case_spaces_quotes_and_a_missing_extension_do_not_matter(self, query: str, stored: str) -> None:
        """An upload is stored without its extension, a synced file with it."""
        assert await self._exact(query, other="Bus timetable", r1=stored) == ("v-r1",)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("query", "stored"), [
        ("Ferry timetable for May", "Ferry timetable"), ("ferr", "Ferry timetable"), ("क", "किताब 2027"), ("timetable ferry", "Ferry timetable"),
        ("report.pdf", "report.docx"), ("release 1.2", "release 1"), ("", ""),
        ("report v1.2b", "report v1"), ("report v1", "report v1.2b"), ("node", "node.js"),
        (".pdf", ""), ("", ".pdf"), (".pdf", ".docx"),
    ])
    async def test_a_name_that_only_resembles_the_query_is_left_to_the_ranking(self, query: str, stored: str) -> None:
        assert await self._exact(query, r1=stored) == ()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("query", "stored", "mime", "same"), [
        ("node.js", "node", "text/plain", False), ("node.js", "node", "application/javascript", True),
        ("budget.xlsx", "budget", "application/pdf", False), ("budget.xlsx", "budget", None, False),
        ("budget.PDF", "budget", "application/pdf; charset=binary", True), ("plan.jpg", "plan", "image/jpeg", True),
        ("node.js", "node.js", "application/pdf", True),
    ])
    async def test_a_typed_extension_is_the_records_own_type(
        self, query: str, stored: str, mime: str | None, same: bool,
    ) -> None:
        assert await self._exact(query, mime, r1=stored) == (("v-r1",) if same else ())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["harbor", "HARBOR 77", "protocol harbor", "77", "protocol harbor 77", "Protocol_Harbor", "protocol-harbor"])
    @pytest.mark.parametrize("stored", ["Protocol_Harbor_77", "Protocol Harbor (77).pdf", "protocol-harbor.77"])
    async def test_a_part_of_a_name_finds_it_however_the_name_joins_its_words(self, query: str, stored: str) -> None:
        assert await self._exact(query, other="Bus timetable", r1=stored) == ("v-r1",)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("stored", "mime"), [("my_script.py", "text/plain"), ("my_script", "text/x-python")])
    async def test_a_source_file_is_not_found_by_a_part_of_its_name(self, stored: str, mime: str) -> None:
        assert await self._exact("script", mime, r1=stored) == ()
        assert await self._exact("script", r1="my_script") == ("v-r1",)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("query", "stored"), [("किताब", "किताब_2027.pdf"), ("perché", "Perche\u0301_no"), ("1.2", "report_1.2_final")])
    async def test_accents_vowel_signs_and_decimal_points_belong_to_their_word(self, query: str, stored: str) -> None:
        assert await self._exact(query, r1=stored) == ("v-r1",)

    @pytest.mark.asyncio
    async def test_a_part_that_many_names_have_is_left_to_the_ranking_and_a_whole_name_goes_before_a_part(self) -> None:
        few = {f"r{n}": f"contract_{n}" for n in range(MAX_EXACT_NAMES)}
        assert await self._exact("contract", **few) == tuple(f"v-r{n}" for n in range(MAX_EXACT_NAMES))
        assert await self._exact("contract", **few, one_more="Contract Harbor") == ()
        assert await self._exact("contract", **few, one_more="Contract Harbor", whole="contract") == ("v-whole",)

    @pytest.mark.asyncio
    async def test_the_list_is_bounded_and_in_a_fixed_order(self) -> None:
        names = {f"r{n}": "readme" for n in range(9)}
        assert await self._exact("readme", **names) == tuple(f"v-r{n}" for n in range(MAX_EXACT_NAMES))

    @pytest.mark.asyncio
    async def test_a_record_the_person_cannot_read_a_folder_or_one_without_text_is_not_among_them(self) -> None:
        done = {"indexingStatus": COMPLETED, "hasIndexedCopy": True, "recordName": "plan"}
        rows = {
            "folder": _row("folder", virtualRecordId="v1", mimeType="text/directory", **done),
            "waiting": _row("waiting", virtualRecordId="v2", recordName="plan", indexingStatus=QUEUED, hasIndexedCopy=None),
            "secret": _row("secret", virtualRecordId="v3", **done),
        }
        graph = entity_graph(
            lambda refs, org, **k: {key: [row] for key, row in rows.items()}, app_level=(KB,), denied=("secret",),
        )
        matches = await find_unindexed_matches(_store(*((k, 0.9) for k in rows)), graph, _context(), "plan")
        assert matches.exact == ()
        assert [m.record_id for m in matches] == ["waiting"]
