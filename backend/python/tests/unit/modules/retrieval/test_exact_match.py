"""The exact-match pin: which queries carry a lookup token, and which hit it puts first."""

from __future__ import annotations

import time

import pytest

from app.modules.retrieval.exact_match import (
    MAX_QUERY_CHARS,
    PIN_DEPTH,
    lookup_tokens,
    pin_exact_matches,
)
from app.services.vector_db.models import SearchResult


def _hit(pid: str, score: float, text: object = None) -> SearchResult:
    return SearchResult(id=pid, score=score, payload={"page_content": pid if text is None else text})


def _batch(n: int, holder_at: int | None = None, text: str = "isIdValue = 1") -> list[SearchResult]:
    return [_hit(f"p{i}", 1.0 - i / 1000, text if i == holder_at else None) for i in range(n)]


def _ids(batch: list[SearchResult]) -> list[str]:
    return [h.id for h in batch]


class TestLookupTokens:
    @pytest.mark.parametrize(("query", "tokens"), [
        ("where is isIdValue defined", ["isIdValue"]),
        ("where is _check_connector_not_locked defined", ["_check_connector_not_locked"]),
        ("where is RunUnlabelledListener implemented", ["RunUnlabelledListener"]),
        ("where is RECORD_CONTENT defined", ["RECORD_CONTENT"]),
        ("how does app.utils.fusion order ties", ["app.utils.fusion"]),
        ("connectors/oauth/callback/Notion", ["connectors/oauth/callback/Notion"]),
        ("593e948d-cb87-4e8f-8225-8514fd9ac1fb", ["593e948d-cb87-4e8f-8225-8514fd9ac1fb"]),
        ("When is invoice INV-2026-0789 due?", ["INV-2026-0789"]),
        ("what does E1234 mean", ["E1234"]),
        ('Kde je definován text "Akce se nepodařilo načíst."', ["Akce se nepodařilo načíst."]),
        ("請問「複製詳細資料給管理員」是在哪裡定義的？", ["複製詳細資料給管理員"]),
        ("Wo ist „Alle Datensätze neu indexieren?“ definiert", ["Alle Datensätze neu indexieren?"]),
        ("where is `feed_urls` read", ["feed_urls"]),
        ("T3-034", ["T3-034"]),
        ("citation-chips", ["citation-chips"]),
    ])
    def test_a_lookup_yields_its_tokens(self, query: str, tokens: list[str]) -> None:
        assert lookup_tokens(query) == tokens

    @pytest.mark.parametrize("query", [
        "How does the service validate repository path segments?",
        "What does the Spanish UI say for the option to unpin a project?",
        "List the documents written in Hindi.",
        "notice period for the agreement?",
        "payment terms and/or delivery terms here",
        "is the support desk open 24/7",
        "how did the A/B test go",
        "the client/server setup we use",
        "an example here, e.g. a refund",
        "at 10 a.m. on Monday morning",
        "the U.S. office address please",
        "",
    ])
    def test_a_question_is_not_a_lookup(self, query: str) -> None:
        assert lookup_tokens(query) == []

    def test_a_token_inside_a_longer_one_is_dropped(self) -> None:
        assert lookup_tokens("UI3-SCH-7") == ["UI3-SCH-7"]
        assert lookup_tokens("compare SUP-3 and SUP-34") == ["SUP-3", "SUP-34"]
        assert lookup_tokens("notice period for LMS-MSA-2025-024") == ["LMS-MSA-2025-024"]
        assert lookup_tokens('where is "wp23-agent-data.test.tsx" referenced') == ["wp23-agent-data.test.tsx"]

    def test_a_quoted_token_is_kept_beside_a_longer_one(self) -> None:
        query = 'where is "fooBar" or fooBarBaz used'
        assert lookup_tokens(query) == ["fooBar", "fooBarBaz"]
        (pinned,) = pin_exact_matches([query], [[_hit("a", 1.0), _hit("b", 0.9, "x = fooBarElse()")]])
        assert pinned[0].id == "b"

    def test_an_unquoted_token_inside_a_longer_one_still_goes(self) -> None:
        assert lookup_tokens("where is UI3-SCH-7 checked") == ["UI3-SCH-7"]
        batches = [[_hit("a", 1.0), _hit("b", 0.9, "SCH-7 only")]]
        assert pin_exact_matches(["where is UI3-SCH-7 checked"], batches) is batches

    def test_a_query_past_the_length_cap_is_not_a_lookup(self) -> None:
        query = "where is isIdValue defined " + "x" * MAX_QUERY_CHARS
        assert lookup_tokens(query) == []

    def test_more_than_five_tokens_is_a_paste_not_a_lookup(self) -> None:
        assert lookup_tokens("a_b c_d e_f g_h i_j") == ["a_b", "c_d", "e_f", "g_h", "i_j"]
        assert lookup_tokens("a_b c_d e_f g_h i_j k_l") == []

    def test_a_quoted_span_never_crosses_a_line(self) -> None:
        assert lookup_tokens('say "hello\nthere" now') == []

    def test_a_quoted_span_is_capped(self) -> None:
        assert lookup_tokens('find "' + "a" * 201 + '" in the docs') == []
        assert lookup_tokens('find "' + "a" * 200 + '" in the docs') == ["a" * 200]

    @pytest.mark.parametrize("opener", ["«", "„", "「", "『", '"', "`", "“"])
    def test_a_huge_query_is_never_scanned(self, opener: str) -> None:
        batches = [_batch(PIN_DEPTH, holder_at=3)]
        assert lookup_tokens(opener * 40_000) == []
        assert pin_exact_matches([opener * 40_000 + " isIdValue"], batches) is batches

    def test_adversarial_queries_under_the_cap_stay_cheap(self) -> None:
        """Every pattern's repeat is anchored by a separator, so no input under the cap can backtrack for long.

        Timed against ordinary queries of the same length in this test, not a fixed number: today the adversarial set
        takes about 4 times as long, and catastrophic backtracking would take thousands of times as long.
        """
        n = MAX_QUERY_CHARS
        adversarial = [
            *(opener * n for opener in ("«", "„", "「", "『", '"', "`", "“")),
            ("«„「『\"`“" * n)[:n], ("AB-" * n)[:n], ("「複" * n)[:n], ("a/" * n)[:n], ("/a" * n)[:n],
            ("a." * n)[:n], ("a_" * n)[:n], ("aB" * n)[:n], ("Ab" * n)[:n], ("A-1" * n)[:n], "x" * n,
        ]
        phrases = [
            "where is isIdValue defined in the record cut module ",
            "how does the service validate repository path segments ",
            'Kde je definován text "Akce se nepodařilo načíst." v projektu ',
            "When is invoice INV-2026-0789 due and who approved it ",
            "請問「複製詳細資料給管理員」是在哪裡定義的？ ",
            "see src/app.py and app.utils.fusion for the ranking ",
        ]
        ordinary = [(phrases[i % len(phrases)] * n)[:n] for i in range(len(adversarial))]

        def cost(queries: list[str]) -> float:
            def once() -> float:
                started = time.perf_counter()
                for query in queries:
                    lookup_tokens(query)
                    pin_exact_matches([query], [_batch(PIN_DEPTH)])
                return time.perf_counter() - started

            return min(once() for _ in range(3))

        control = cost(ordinary)
        assert cost(adversarial) < 50 * control

    @pytest.mark.parametrize("query", ["«" * MAX_QUERY_CHARS, ("AB-" * MAX_QUERY_CHARS)[:MAX_QUERY_CHARS],
                                       ("a_" * MAX_QUERY_CHARS)[:MAX_QUERY_CHARS], ("「複" * MAX_QUERY_CHARS)[:MAX_QUERY_CHARS]])
    def test_an_adversarial_query_pins_nothing_no_hit_holds(self, query: str) -> None:
        batches = [_batch(PIN_DEPTH, holder_at=3)]
        assert pin_exact_matches([query], batches) is batches


class TestPin:
    def test_the_holder_moves_first_above_every_score(self) -> None:
        batch = _batch(10, holder_at=3)

        (pinned,) = pin_exact_matches(["where is isIdValue defined"], [batch])

        assert _ids(pinned) == ["p3", "p0", "p1", "p2", "p4", "p5", "p6", "p7", "p8", "p9"]
        assert pinned[0].score > max(h.score for h in batch)
        assert batch[3].score == pytest.approx(1.0 - 3 / 1000)  # the input is not changed
        assert pinned[0].payload is batch[3].payload

    def test_a_question_comes_back_untouched(self) -> None:
        batches = [_batch(10, holder_at=3)]
        assert pin_exact_matches(["how are ids validated"], batches) is batches

    def test_no_holder_leaves_the_batch_as_it_was(self) -> None:
        batches = [_batch(10)]
        assert pin_exact_matches(["where is isIdValue defined"], batches) is batches

    def test_a_holder_already_first_keeps_its_place_and_tops_the_call(self) -> None:
        typed, rewrite = _batch(5, holder_at=0), [_hit("r0", 5.0), _hit("r1", 4.0)]

        pinned_typed, pinned_rewrite = pin_exact_matches(["where is isIdValue defined", "id checks"], [typed, rewrite])

        assert _ids(pinned_typed) == _ids(typed)
        assert pinned_typed[0].score > 5.0
        assert pinned_rewrite is rewrite

    def test_only_the_first_hits_are_looked_at(self) -> None:
        query = "where is isIdValue defined"
        (deep,) = pin_exact_matches([query], [_batch(300, holder_at=PIN_DEPTH + 5)])
        (near,) = pin_exact_matches([query], [_batch(300, holder_at=5)])

        assert deep[0].id == "p0"
        assert near[0].id == "p5"

    def test_the_merged_lists_first_hit_need_not_hold_the_top_score(self) -> None:
        # Merged by rank across collections, each hit keeps its own collection's score.
        merged = [_hit("a1", 0.01), _hit("b1", 0.99), _hit("a2", 0.009, "x isIdValue y")]

        (pinned,) = pin_exact_matches(["where is isIdValue defined"], [merged])

        assert pinned[0].id == "a2"
        assert pinned[0].score > 0.99

    def test_an_identifier_matches_only_whole(self) -> None:
        query = "who handled SUP-34"
        (longer,) = pin_exact_matches([query], [[_hit("a", 1.0), _hit("b", 0.9, "ticket SUP-346 closed")]])
        (exact,) = pin_exact_matches([query], [[_hit("a", 1.0), _hit("b", 0.9, "ticket SUP-34, closed")]])

        assert longer[0].id == "a"
        assert exact[0].id == "b"

    def test_quoted_and_cjk_text_match_inside_text(self) -> None:
        cjk = "請問「複製詳細資料給管理員」是在哪裡定義的？"
        (pinned,) = pin_exact_matches([cjk], [[_hit("a", 1.0), _hit("b", 0.9, "按鈕：複製詳細資料給管理員。")]])
        assert pinned[0].id == "b"

    def test_quoted_ascii_text_matches_inside_a_longer_word(self) -> None:
        (pinned,) = pin_exact_matches(['where is "fooBar" used'], [[_hit("a", 1.0), _hit("b", 0.9, "x = fooBarBaz()")]])
        assert pinned[0].id == "b"

    def test_the_same_identifier_unquoted_must_match_whole(self) -> None:
        batches = [[_hit("a", 1.0), _hit("b", 0.9, "x = fooBarBaz()")]]
        assert pin_exact_matches(["where is fooBar used"], batches) is batches
        (pinned,) = pin_exact_matches(["where is fooBar used"], [[_hit("a", 1.0), _hit("b", 0.9, "x = fooBar()")]])
        assert pinned[0].id == "b"

    def test_the_match_is_case_sensitive(self) -> None:
        (pinned,) = pin_exact_matches(["where is isIdValue defined"], [[_hit("a", 1.0), _hit("b", 0.9, "isidvalue")]])
        assert pinned[0].id == "a"

    @pytest.mark.parametrize("payload", [{}, {"page_content": None}, {"page_content": 7}, None])
    def test_a_hit_without_text_is_skipped(self, payload: object) -> None:
        odd = SearchResult(id="odd", score=0.9)
        odd.payload = payload  # type: ignore[assignment]
        batches = [[_hit("a", 1.0), odd]]
        assert pin_exact_matches(["where is isIdValue defined"], batches) is batches

    def test_several_tokens_pin_the_first_holder_of_any(self) -> None:
        batch = [_hit("a", 1.0), _hit("b", 0.9, "uses keepSaved"), _hit("c", 0.8, "isIdValue")]
        (pinned,) = pin_exact_matches(["isIdValue or keepSaved"], [batch])
        assert _ids(pinned) == ["b", "a", "c"]

    def test_only_the_typed_query_is_pinned(self) -> None:
        typed = [_hit("a", 0.5), _hit("b", 0.4, "isIdValue")]
        rewrite = [_hit("c", 1.0), _hit("d", 0.9, "keepSaved")]

        out = pin_exact_matches(["where is isIdValue defined", "where is keepSaved defined"], [typed, rewrite])

        assert [_ids(b) for b in out] == [["b", "a"], ["c", "d"]]
        assert out[1] is rewrite
        assert out[0][0].score > 1.0

    def test_a_token_only_a_rewrite_carries_pins_nothing(self) -> None:
        batches = [[_hit("a", 0.5), _hit("b", 0.4, "keepSaved")], [_hit("c", 1.0), _hit("d", 0.9, "keepSaved")]]
        assert pin_exact_matches(["how are values kept", "where is keepSaved defined"], batches) is batches

    def test_a_pascal_case_name_pins_only_when_few_hits_hold_it(self) -> None:
        query = "what is the OpenAI model key"
        common = [_hit(f"p{i}", 1.0 - i / 100, "OpenAI" if i in (2, 4, 6, 8) else None) for i in range(10)]
        rare = [_hit(f"p{i}", 1.0 - i / 100, "OpenAI" if i in (2, 4, 6) else None) for i in range(10)]

        assert pin_exact_matches([query], [common])[0][0].id == "p0"
        assert pin_exact_matches([query], [rare])[0][0].id == "p2"

    def test_a_quoted_or_mixed_identifier_is_not_held_back(self) -> None:
        batch = [_hit(f"p{i}", 1.0 - i / 100, "OpenAI isIdValue" if i > 1 else None) for i in range(10)]
        assert pin_exact_matches(['where is "OpenAI" set'], [batch])[0][0].id == "p2"
        assert pin_exact_matches(["where is isIdValue set"], [batch])[0][0].id == "p2"

    def test_a_missing_score_counts_as_zero(self) -> None:
        batch = [_hit("a", 0.5), _hit("b", 0.4, "isIdValue")]
        batch[0].score = None  # type: ignore[assignment]
        (pinned,) = pin_exact_matches(["where is isIdValue defined"], [batch])
        assert pinned[0].id == "b"
        assert pinned[0].score > 0.4

    def test_empty_batches(self) -> None:
        assert pin_exact_matches([], []) == []
        assert pin_exact_matches(["where is isIdValue defined"], [[]]) == [[]]
