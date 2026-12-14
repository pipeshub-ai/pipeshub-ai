"""The search query of a Private-mode follow-up, which no model rewrites: this question first, then what the turn
before it named (in its question and the first sentence of its answer), where a "that" or a "she" is named."""

from __future__ import annotations

from app.agents.chat_modes.setup import contextual_query

_LINK = "https://app.example.com/record/R1x9/preview#blockIndex=11"


def _turn(question: str, answer: str | None) -> list[dict[str, str]]:
    rows = [{"role": "user_query", "content": question}]
    return rows if answer is None else [*rows, {"role": "bot_response", "content": answer}]


class TestContextualQuery:
    def test_a_first_turn_searches_with_its_question(self) -> None:
        assert contextual_query("What does E-22 mean?", None) == "What does E-22 mean?"
        assert contextual_query("What does E-22 mean?", []) == "What does E-22 mean?"

    def test_the_part_the_answer_named_is_searched_for_after_this_question(self) -> None:
        history = _turn(
            "What does error code E-22 mean on a Kelpie sensor?",
            "Error code E-22 on a Kelpie sensor means the battery voltage is below 3.3 V, and the action to take is "
            f"to replace the BP-9 battery pack [1]({_LINK}).\n\nCheck the GW-2 gateway as well.",
        )
        query = contextual_query("How much does that replacement part cost?", history)
        assert query == "How much does that replacement part cost?\nE-22 BP-9"

    def test_a_person_the_answer_named_is_searched_for(self) -> None:
        history = _turn(
            "Who was the incident commander for INC-2291?",
            f"Priya Nandakumar from Site Reliability Engineering was the incident commander [source]({_LINK}).",
        )
        query = contextual_query("Which of the action items does she own?", history)
        assert query == (
            "Which of the action items does she own?\nINC-2291 Priya Nandakumar Site Reliability Engineering"
        )

    def test_a_quoted_term_and_an_acronym_are_carried_and_a_link_target_is_not(self) -> None:
        history = _turn(
            "What does the indexing status 'Password protected' mean?",
            f"It means the file needs a password; see the [FAQ]({_LINK}).",
        )
        query = contextual_query("Which action does the menu offer in that state?", history)
        assert query == "Which action does the menu offer in that state?\nPassword protected FAQ"
        assert "R1x9" not in query and "http" not in query

    def test_a_turn_that_named_nothing_carries_its_whole_question(self) -> None:
        history = _turn("Which expiry is preselected when I create a token?", "30 days is selected.")
        query = contextual_query("What other options are there?", history)
        assert query == "What other options are there?\nWhich expiry is preselected when I create a token?"

    def test_only_the_answer_to_the_last_question_is_used(self) -> None:
        # The last question was never answered (its turn failed): an older answer is about something else.
        history = [*_turn("Q1 about the MSA?", "The MSA says 99.7% for Harbourline Utilities."),
                   *_turn("Who signed INC-2291?", None)]
        assert contextual_query("When?", history) == "When?\nINC-2291"

    def test_an_answer_withheld_from_this_viewer_adds_nothing(self) -> None:
        # Node empties an answer the viewer may not read; only what the question named is carried.
        history = _turn("What are the 2027 salary bands for EMEA?", "")
        assert contextual_query("Who runs it?", history) == "Who runs it?\nEMEA"

    def test_names_are_carried_once(self) -> None:
        history = _turn("What does E-22 mean?", "E-22 means a low battery: replace the BP-9 pack, then reset E-22.")
        assert contextual_query("Cost?", history) == "Cost?\nE-22 BP-9"


class TestWhatCountsAsNamed:
    def test_an_apostrophe_is_no_quote_and_a_turn_that_named_nothing_carries_its_question(self) -> None:
        for question, answer in (
            ("Why didn't the build pass?", "It didn't pass because the linter wasn't run and the tests weren't green."),
            ("What's the team's on-call rota?", "The team's on-call rota is in the wiki."),
            # An apostrophe in a word, then one ending a word: no quote between them.
            ("What did O'Brien say about the vendors' report?", "He approved it."),
            # A mark that opens a quote but is followed by a letter where it would close: no quote.
            ("Is the 'night shift's rota ready?", "Yes, it is."),
        ):
            assert contextual_query("And what about that?", _turn(question, answer)) == (
                f"And what about that?\n{question}"
            )

    def test_a_name_with_an_apostrophe_is_one_name(self) -> None:
        history = _turn("What did Sean O'Brien approve?", "He approved the budget.")
        assert contextual_query("When?", history) == "When?\nSean O'Brien"

    def test_names_and_codes_in_any_script(self) -> None:
        history = _turn("Which venue?", "Café Müller is the venue for ÉCOLE-3.")
        assert contextual_query("When?", history) == "When?\nCafé Müller ÉCOLE-3"

    def test_a_quoted_term_in_a_script_without_capitals(self) -> None:
        history = _turn("'हार्बरलाइन अनुबंध' में अपटाइम कितना है?", "अपटाइम 99.7% है।")
        assert contextual_query("और क्रेडिट?", history) == "और क्रेडिट?\nहार्बरलाइन अनुबंध"

    def test_a_sentence_start_word_does_not_join_a_name(self) -> None:
        history = _turn("Which region has the highest churn?", "The North Region has the highest churn at 12%.")
        assert contextual_query("Why?", history) == "Why?\nNorth Region"

    def test_only_the_answers_first_three_hundred_characters_are_read(self) -> None:
        listing = "Vendors: " + ", ".join(f"vendor {i}" for i in range(40))
        early = _turn("Which vendors?", f"{listing[:280]} ZX-1 {listing[280:]} and QY-9 last.")
        assert contextual_query("Which is cheapest?", early) == "Which is cheapest?\nZX-1"
