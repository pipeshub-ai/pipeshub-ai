"""Unit tests for text_splitting helpers."""

import random
import time
from unittest.mock import MagicMock, patch

import pysbd
import pytest

from app.modules.parsers.text_splitting import (
    MAX_TEXT_BLOCK_CHARS,
    _cut_at_script_terminators,
    _Segmenter,
    _split_at_sentence_punctuation,
    detect_language,
    split_into_sentences,
    split_long_text,
)
from tests.support.cpu_budget import thread_cpu

# Prose a record's language detection routes to English rules: Punjabi and Hindi mixed with English are detected
# as en, and Amharic, Burmese, Armenian and Khmer are not in the detector's list at all.
PUNJABI = "ਇਹ ਪੰਨਾ ਉਪਲਬਧ ਹੈ। ਕਿਰਪਾ ਕਰਕੇ ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ। ਸਿੰਕ ਪੂਰਾ ਹੋ ਗਿਆ ਹੈ।"
HINDI_ENGLISH = "Deploy से पहले config file check करें। फिर API key को rotate करें। अंत में logs देखें।"
AMHARIC = "ይህ የመጀመሪያ ዓረፍተ ነገር ነው። ሁለተኛው ዓረፍተ ነገር ነው። ሦስተኛ ዓረፍተ ነገር።"


class TestSplitLongText:
    def test_short_text_unchanged(self):
        text = "Hello world. Second sentence."
        assert split_long_text(text) == [text]

    def test_empty_text(self):
        assert split_long_text("") == []

    def test_splits_at_sentence_boundaries(self):
        sentence = "A" * 300_000 + "."
        text = " ".join([sentence] * 4)
        chunks = split_long_text(text, max_chars=500_000)
        assert len(chunks) >= 2
        assert all(len(chunk) <= 500_000 for chunk in chunks)
        assert "".join(chunks).replace(" ", "") == text.replace(" ", "")

    def test_hard_splits_sentence_without_boundaries(self):
        text = "x" * (MAX_TEXT_BLOCK_CHARS + 1)
        chunks = split_long_text(text)
        assert len(chunks) == 2
        assert len(chunks[0]) == MAX_TEXT_BLOCK_CHARS
        assert len(chunks[1]) == 1

    def test_respects_custom_max_chars(self):
        text = "word " * 200
        chunks = split_long_text(text, max_chars=50)
        assert len(chunks) > 1
        assert all(len(chunk) <= 50 for chunk in chunks)


class TestSplitIntoSentences:
    """Tests for the pysbd-based multilingual sentence splitter."""

    def test_empty_text_returns_empty_list(self):
        assert split_into_sentences("", "en") == []
        assert split_into_sentences("   ", "en") == []

    def test_english_multi_sentence(self):
        result = split_into_sentences("First sentence. Second sentence.", "en")
        assert len(result) == 2

    def test_english_abbreviation_not_split(self):
        result = split_into_sentences("Dr. Smith went home.", "en")
        assert len(result) == 1

    def test_natively_supported_language_spanish(self):
        result = split_into_sentences("Hola mundo. Esta es otra frase.", "es")
        assert len(result) == 2

    def test_hindi_danda_sentences(self):
        result = split_into_sentences("यह पहला वाक्य है। यह दूसरा वाक्य है।", "hi")
        assert result == ["यह पहला वाक्य है। ", "यह दूसरा वाक्य है।"]

    def test_natively_supported_language_chinese(self):
        result = split_into_sentences("这是第一句。这是第二句。", "zh")
        assert len(result) >= 1

    def test_unaliased_unsupported_language_falls_back_to_english_rules(self):
        """A language with no native rule set and no alias defaults to English rules."""
        result = split_into_sentences("First sentence. Second sentence.", "sw")
        assert len(result) == 2

    def test_aliased_language_portuguese_uses_spanish_rules(self):
        result = split_into_sentences("Ola mundo. Esta e outra frase.", "pt")
        assert len(result) == 2

    def test_bengali_danda_sentences(self):
        result = split_into_sentences("এটি প্রথম বাক্য। এটি দ্বিতীয় বাক্য।", "bn")
        assert result == ["এটি প্রথম বাক্য। ", "এটি দ্বিতীয় বাক্য।"]


class TestHindiRecordsTakeEnglishRules:
    """pysbd's Hindi rules end a sentence only at । | ! ?, so a Hindi or Bengali record is split with English rules."""

    def test_hindi_written_with_full_stops(self) -> None:
        assert split_into_sentences("यह पहला वाक्य है. यह दूसरा वाक्य है. यह तीसरा है.", "hi") == [
            "यह पहला वाक्य है. ", "यह दूसरा वाक्य है. ", "यह तीसरा है.",
        ]

    def test_english_sentences_in_a_hindi_record(self) -> None:
        assert split_into_sentences("Install the agent first. फिर सेवा शुरू करें। Check the logs.", "hi") == [
            "Install the agent first. ", "फिर सेवा शुरू करें। ", "Check the logs.",
        ]

    def test_bengali_written_with_full_stops(self) -> None:
        assert split_into_sentences("এটি প্রথম বাক্য. এটি দ্বিতীয় বাক্য.", "bn") == ["এটি প্রথম বাক্য. ", "এটি দ্বিতীয় বাক্য."]

    def test_marathi_detected_as_hindi_splits_at_full_stops(self) -> None:
        assert split_into_sentences("हे पहिले वाक्य आहे. हे दुसरे वाक्य आहे.", "hi") == [
            "हे पहिले वाक्य आहे. ", "हे दुसरे वाक्य आहे.",
        ]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("भारत सरकार के मंत्री डॉ. राजेश शर्मा ने भाषण दिया। सब खुश थे।",
             ["भारत सरकार के मंत्री डॉ. राजेश शर्मा ने भाषण दिया। ", "सब खुश थे।"]),
            ("राष्ट्रपति जॉन एफ. कैनेडी की भतीजी है। अगला वाक्य।", ["राष्ट्रपति जॉन एफ. कैनेडी की भतीजी है। ", "अगला वाक्य।"]),
            ("पत्राचार से बी.ए. किया, जहां उन्होंने पढ़ा। फिर लौटे।", ["पत्राचार से बी.ए. किया, जहां उन्होंने पढ़ा। ", "फिर लौटे।"]),
            ("करीब 1350 ई. पू. में साम्राज्य बना। अंत।", ["करीब 1350 ई. पू. में साम्राज्य बना। ", "अंत।"]),
            ("पं. जवाहरलाल नेहरू आए. अंत.", ["पं. जवाहरलाल नेहरू आए. ", "अंत."]),
            ("उसने पीएच.डी. किया. अंत.", ["उसने पीएच.डी. किया. ", "अंत."]),
            ("उ. प्र. में चुनाव हुए. अंत.", ["उ. प्र. में चुनाव हुए. ", "अंत."]),
            # After a label separator or opening bracket, with no space.
            ("नाम:डॉ. शर्मा आए। अगला वाक्य।", ["नाम:डॉ. शर्मा आए। ", "अगला वाक्य।"]),
            ("लेखक (डॉ. वर्मा) आए। अगला वाक्य।", ["लेखक (डॉ. वर्मा) आए। ", "अगला वाक्य।"]),
            # Everyday words that are also letter names or units, inside a dotted run or after a number.
            ("इसे जी.आई. डायट कहते हैं.", ["इसे जी.आई. डायट कहते हैं."]),
            ("लेखक डी. के. गुप्ता हैं. अंत.", ["लेखक डी. के. गुप्ता हैं. ", "अंत."]),
            ("वज़न १८० कि. तक होता है. अंत.", ["वज़न १८० कि. तक होता है. ", "अंत."]),
            ("लंबाई २० से. मी. होती है. अंत.", ["लंबाई २० से. मी. होती है. ", "अंत."]),
        ],
    )
    def test_devanagari_initial_or_abbreviation_does_not_end_a_sentence(self, text: str, expected: list[str]) -> None:
        """Guard (passes on main, whose Hindi rules never cut at "."): English rules cut after डॉ. or एफ., and the half
        sentences outranked the right paragraph for Hindi questions."""
        assert split_into_sentences(text, "hi") == expected

    @pytest.mark.parametrize(
        "text",
        [
            "उत्पादन में कमी आई. बाद में सुधार हुआ.",
            "वह आया दिल्ली से. फिर वह चला गया.",
            "हे काम केले मी. उद्या पुन्हा येईन.",
            "ध्यान में रखते हुए कि. यथासाध्य काम करें.",
            "मैंने चाय पी. फिर सो गया.",
            "उसने कहा हाँ जी. फिर चला गया.",
            # A hyphenated word suffix is not an initial ("माँ-सी" is "mother-like").
            "उसका व्यवहार माँ-सी. अगला वाक्य यहाँ है।",
        ],
    )
    def test_sentence_ending_in_an_everyday_word_that_is_also_a_letter_name_is_cut(self, text: str) -> None:
        """आई ("came"), से, कि and Marathi मी ("I") end sentences; they are kept whole only in a dotted run or after a number."""
        assert len(split_into_sentences(text, "hi")) == 2

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("মো. আব্দুল করিম ঢাকায় থাকেন। তিনি শিক্ষক।", ["মো. আব্দুল করিম ঢাকায় থাকেন। ", "তিনি শিক্ষক।"]),
            ("ডা. রহমান এসেছেন। ভালো।", ["ডা. রহমান এসেছেন। ", "ভালো।"]),
            ("জন এফ. কেনেডি এসেছিলেন. শেষ.", ["জন এফ. কেনেডি এসেছিলেন. ", "শেষ."]),
            # আর ("and") is an everyday word: after a plain word it ends the sentence.
            ("আমি বাড়ি যাব আর. তারপর ঘুমাব.", ["আমি বাড়ি যাব আর. ", "তারপর ঘুমাব."]),
        ],
    )
    def test_bengali_initial_or_title_does_not_end_a_sentence(self, text: str, expected: list[str]) -> None:
        assert split_into_sentences(text, "bn") == expected

    def test_bengali_initials_after_a_leading_everyday_letter_name(self) -> None:
        """A known limit: a leading এ. ("this") is cut off; the rest of the name stays with its sentence."""
        assert split_into_sentences("এ. কে. ফজলুল হক নেতা ছিলেন। শেষ।", "bn") == [
            "এ. ", "কে. ফজলুল হক নেতা ছিলেন। ", "শেষ।",
        ]

    def test_text_without_devanagari_or_bengali_skips_the_rejoin(self) -> None:
        """Guard: non-Indic records pay nothing for the abbreviation check."""
        text = "Dr. Smith went home. He said: \"Fine!\" Then (maybe) left? Yes."
        expected = [s for s in pysbd.Segmenter(language="en", clean=False).segment(text) if s.strip()]
        with patch(
            "app.modules.parsers.text_splitting._rejoin_after_abbreviations", side_effect=AssertionError("entered"),
        ):
            assert split_into_sentences(text, "en") == expected

    def test_a_chain_of_rejoins_takes_linear_time(self) -> None:
        # Rebuilding the joined piece at every join made a chain of initials quadratic: 600 KB took 6.95 s.
        def best_seconds(repeats: int) -> float:
            text = "ए. " * repeats
            best = float("inf")
            for _ in range(2):
                started = time.perf_counter()
                pieces = split_into_sentences(text, "hi")
                best = min(best, time.perf_counter() - started)
            assert pieces == [text.rstrip()]  # the long-text path drops the whitespace after the last "."
            return best

        control, ten_times_longer = best_seconds(20_000), best_seconds(200_000)
        assert ten_times_longer < 30 * control + 0.05

    def test_abbreviation_rejoin_keeps_the_text_on_the_long_text_path(self) -> None:
        text = "जॉन एफ. कैनेडी आए.  फिर गए. " * (MAX_TEXT_BLOCK_CHARS // 28 + 1)
        assert len(text) > MAX_TEXT_BLOCK_CHARS
        result = split_into_sentences(text, "hi")
        assert result[:2] == ["जॉन एफ. कैनेडी आए.", "फिर गए."]
        assert len(result) == 2 * text.count("फिर")

    def test_abbreviation_check_takes_linear_time_on_a_long_word(self) -> None:
        # Guard: the check reads only a piece's tail; a $-anchored search over 200,000 letters would be quadratic.
        def best_seconds(letters: int) -> float:
            text = "क" * letters + ". अंत."
            best = float("inf")
            for _ in range(2):
                started = time.perf_counter()
                pieces = split_into_sentences(text, "hi")
                best = min(best, time.perf_counter() - started)
            # The long-text path (the 200,000-letter case) drops the whitespace after a piece; the short one keeps it.
            assert [piece.rstrip() for piece in pieces] == ["क" * letters + ".", "अंत."]
            return best

        control, ten_times_longer = best_seconds(20_000), best_seconds(200_000)
        assert ten_times_longer < 30 * control + 0.05

    def test_pipe_no_longer_ends_a_sentence(self) -> None:
        """Hindi rules read | as a danda, which cut table text into cells; a | typed for a danda is lost with it."""
        assert split_into_sentences("पहला वाक्य | दूसरा वाक्य | तीसरा वाक्य |", "hi") == [
            "पहला वाक्य | दूसरा वाक्य | तीसरा वाक्य |",
        ]

    def test_portuguese_still_takes_spanish_rules(self) -> None:
        assert split_into_sentences("Ele chegou às 10 a.m. de hoje. Depois saiu.", "pt") == [
            s for s in pysbd.Segmenter(language="es", clean=False).segment("Ele chegou às 10 a.m. de hoje. Depois saiu.")
            if s.strip()
        ]

    def test_segmenter_failure_falls_back_to_regex(self):
        with patch(
            "app.modules.parsers.text_splitting._get_segmenter",
            side_effect=RuntimeError("boom"),
        ):
            result = split_into_sentences("First sentence. Second sentence.", "en")
        assert len(result) == 2

    def test_text_at_block_cap_uses_pysbd(self) -> None:
        text = ("Dr. Smith went home. " * (MAX_TEXT_BLOCK_CHARS // 21))[:MAX_TEXT_BLOCK_CHARS]
        segmenter = MagicMock()
        segmenter.segment.return_value = [text]
        with patch(
            "app.modules.parsers.text_splitting._get_segmenter",
            return_value=segmenter,
        ):
            split_into_sentences(text, "en")
        segmenter.segment.assert_called_once_with(text)

    def test_text_over_block_cap_skips_pysbd(self) -> None:
        text = "First sentence. Second sentence. " * (MAX_TEXT_BLOCK_CHARS // 33 + 1)
        assert len(text) > MAX_TEXT_BLOCK_CHARS
        segmenter = MagicMock()
        with patch(
            "app.modules.parsers.text_splitting._get_segmenter",
            return_value=segmenter,
        ):
            result = split_into_sentences(text, "en")
        segmenter.segment.assert_not_called()
        assert result[:2] == ["First sentence.", "Second sentence."]
        assert len(result) == text.count("sentence.")

    def test_large_flattened_json_returns_quickly(self) -> None:
        # The JSON parser renders an object's scalar fields as one
        # "key: value, key: value" block. pysbd runs one substitution over the
        # whole text for every word that starts like one of its abbreviations
        # (keys such as "ALC-", "COR-", "DRS-"), so its cost grows with the
        # square of the length: on about 1 MB it runs past pytest's 30 s timeout.
        def key(i: int) -> str:
            return "".join(chr(65 + (i // 26**n) % 26) for n in range(3)) + "-AGP"

        fields = (f"{key(i)}.median_duration: {i}.0, {key(i)}.flag: True" for i in range(26_000))
        text = ", ".join(fields)
        assert len(text) > 1_000_000
        result = split_into_sentences(text, "en")
        assert "".join(result) == text


class TestScriptTerminators:
    """Script sentence terminators end a sentence whatever language the record was detected as."""

    @pytest.mark.parametrize(
        ("text", "language", "expected"),
        [
            (PUNJABI, "en", ["ਇਹ ਪੰਨਾ ਉਪਲਬਧ ਹੈ। ", "ਕਿਰਪਾ ਕਰਕੇ ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ। ", "ਸਿੰਕ ਪੂਰਾ ਹੋ ਗਿਆ ਹੈ।"]),
            (PUNJABI, "pa", ["ਇਹ ਪੰਨਾ ਉਪਲਬਧ ਹੈ। ", "ਕਿਰਪਾ ਕਰਕੇ ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ। ", "ਸਿੰਕ ਪੂਰਾ ਹੋ ਗਿਆ ਹੈ।"]),
            (HINDI_ENGLISH, "en", [
                "Deploy से पहले config file check करें। ", "फिर API key को rotate करें। ", "अंत में logs देखें।",
            ]),
            (AMHARIC, "en", ["ይህ የመጀመሪያ ዓረፍተ ነገር ነው። ", "ሁለተኛው ዓረፍተ ነገር ነው። ", "ሦስተኛ ዓረፍተ ነገር።"]),
            ("ዛሬ ይመጣል፧ አዎ ይመጣል።", "sw", ["ዛሬ ይመጣል፧ ", "አዎ ይመጣል።"]),
            ("ဒါကပထမဝါကျပါ။ဒါကဒုတိယဝါကျပါ။ တတိယဝါကျ။", "en", ["ဒါကပထမဝါကျပါ။", "ဒါကဒုတိယဝါကျပါ။ ", "တတိယဝါကျ။"]),
            ("Սա առաջին նախադասությունն է։ Սա երկրորդն է։", "en", ["Սա առաջին նախադասությունն է։ ", "Սա երկրորդն է։"]),
            ("នេះជាប្រយោគទីមួយ។ នេះជាប្រយោគទីពីរ។", "en", ["នេះជាប្រយោគទីមួយ។ ", "នេះជាប្រយោគទីពីរ។"]),
            ("یہ صفحہ دستیاب ہے۔ دوبارہ کوشش کریں۔", "en", ["یہ صفحہ دستیاب ہے۔ ", "دوبارہ کوشش کریں۔"]),
            ("هل أنت متأكد؟ نعم", "en", ["هل أنت متأكد؟ ", "نعم"]),
        ],
    )
    def test_terminator_ends_a_sentence_under_rules_that_miss_it(
        self, text: str, language: str, expected: list[str]
    ) -> None:
        assert split_into_sentences(text, language) == expected

    def test_double_danda_ends_a_sentence_in_a_hindi_record(self) -> None:
        """Hindi records take English rules, which know no danda; the cut after them ends it."""
        assert split_into_sentences("पहला दोहा यहाँ है॥ दूसरा दोहा यहाँ है॥", "hi") == [
            "पहला दोहा यहाँ है॥ ", "दूसरा दोहा यहाँ है॥",
        ]

    def test_verse_number_stays_whole(self) -> None:
        assert split_into_sentences("श्लोक एक ॥१॥ श्लोक दो ॥२॥ अंत।", "en") == [
            "श्लोक एक ॥१॥ ", "श्लोक दो ॥२॥ ", "अंत।",
        ]

    def test_verse_number_after_two_single_dandas_stays_whole(self) -> None:
        """।। is how ॥ is often typed."""
        assert split_into_sentences("श्लोक एक ।।१।। श्लोक दो ।।२।। अंत।", "hi") == [
            "श्लोक एक ।।१।। ", "श्लोक दो ।।२।। ", "अंत।",
        ]

    def test_verse_number_after_a_closing_bracket_stays_whole(self) -> None:
        assert split_into_sentences("(श्लोक एक ॥)1 अगला। अंत।", "en") == ["(श्लोक एक ॥)1 अगला। ", "अंत।"]

    @pytest.mark.parametrize("language", ["hi", "en"])
    def test_single_danda_before_a_digit_ends_a_sentence(self, language: str) -> None:
        """Hindi Wikipedia leaves no space after a danda before a year."""
        assert split_into_sentences("यह बात सही है।1990 में यह बदला।", language) == ["यह बात सही है।", "1990 में यह बदला।"]

    def test_armenian_full_stop_before_a_digit_is_not_cut(self) -> None:
        assert split_into_sentences("Ժամը 12։30 է։ Հաջորդը։", "en") == ["Ժամը 12։30 է։ ", "Հաջորդը։"]

    def test_repeated_terminator_is_one_boundary(self) -> None:
        assert split_into_sentences("पहला वाक्य।। दूसरा वाक्य।", "en") == ["पहला वाक्य।। ", "दूसरा वाक्य।"]

    def test_repeated_terminator_before_a_digit_is_not_cut_between(self) -> None:
        """Without the possessive quantifier the regex backtracks and cuts between the two dandas."""
        assert split_into_sentences("पहला।।२ दूसरा।", "en") == ["पहला।।२ दूसरा।"]

    def test_long_terminator_run_before_a_digit_takes_linear_time(self) -> None:
        # A match tried at every character of the run was quadratic: 200,000 dandas and a digit took 69 s.
        def best_seconds(run: int) -> float:
            text = "।" * run + "1"
            best = float("inf")
            for _ in range(3):
                started = time.perf_counter()
                pieces = _cut_at_script_terminators([text])
                best = min(best, time.perf_counter() - started)
            assert pieces == [text]
            return best

        control, ten_times_longer = best_seconds(4_000), best_seconds(40_000)
        # Linear is about 10x the control and quadratic about 100x; the 10 ms floor absorbs timer noise on
        # the microsecond timings of the linear case.
        assert ten_times_longer < 30 * control + 0.01

    def test_cjk_closing_quote_stays_with_its_sentence(self) -> None:
        assert split_into_sentences("「पहला वाक्य।」 अगला वाक्य।", "en") == ["「पहला वाक्य।」 ", "अगला वाक्य।"]

    def test_cjk_closing_quote_stays_with_its_sentence_when_the_segmenter_fails(self) -> None:
        with patch("app.modules.parsers.text_splitting._get_segmenter", side_effect=RuntimeError("boom")):
            result = split_into_sentences("「पहला वाक्य।」 अगला वाक्य।", "hi")
        assert result == ["「पहला वाक्य।」 ", "अगला वाक्य।"]

    def test_closing_quote_stays_with_its_sentence(self) -> None:
        assert split_into_sentences("ठीक है।”, a.b: नया", "en") == ["ठीक है।”", ", a.b: नया"]

    def test_pieces_join_back_to_the_text(self) -> None:
        text = f"{HINDI_ENGLISH} Then restart. {PUNJABI}"
        assert "".join(split_into_sentences(text, "en")) == text

    def test_terminators_cut_on_the_long_text_path(self) -> None:
        text = "यह एक वाक्य है। " * (MAX_TEXT_BLOCK_CHARS // 16 + 1)
        assert len(text) > MAX_TEXT_BLOCK_CHARS
        result = split_into_sentences(text, "hi")
        assert len(result) == text.count("।")
        assert "".join(result) == text

    def test_terminators_cut_when_the_segmenter_fails(self) -> None:
        with patch("app.modules.parsers.text_splitting._get_segmenter", side_effect=RuntimeError("boom")):
            result = split_into_sentences(PUNJABI, "pa")
        assert len(result) == 3

    @pytest.mark.parametrize(
        ("text", "language", "rules"),
        [
            ("Dr. Smith went home. He said: \"Fine!\" Then (maybe) left? Yes.", "en", "en"),
            ("Hola mundo. ¿Cómo estás? Bien, gracias.", "es", "es"),
            ("Das ist z.B. ein Satz. Noch einer!", "de", "de"),
            ("Это первое предложение. Это второе? Да.", "ru", "ru"),
            ("这是第一句。这是第二句！对吗？", "zh", "zh"),
            ("これは最初の文です。「本当？」はい。", "ja", "ja"),
            ("이 페이지를 사용할 수 있습니다. 다시 시도하세요!", "ko", "en"),
            ("def f(x):\n    return x.y()  # done.\nprint(f(1))", "en", "en"),
            ("a.b.title: Sync, a.b.body: Are you sure? This syncs all records., a.c: Done", "en", "en"),
        ],
    )
    def test_text_without_script_terminators_is_split_exactly_as_pysbd_does(
        self, text: str, language: str, rules: str
    ) -> None:
        expected = [s for s in pysbd.Segmenter(language=rules, clean=False).segment(text) if s.strip()]
        assert split_into_sentences(text, language) == expected

    def test_long_text_without_script_terminators_is_unchanged(self) -> None:
        text = "First sentence. Second sentence? " * (MAX_TEXT_BLOCK_CHARS // 33 + 1)
        assert split_into_sentences(text, "en") == _split_at_sentence_punctuation(text)

    def test_segmenter_failure_without_script_terminators_is_unchanged(self) -> None:
        text = "First sentence. Second one! Third?"
        with patch("app.modules.parsers.text_splitting._get_segmenter", side_effect=RuntimeError("boom")):
            assert split_into_sentences(text, "en") == _split_at_sentence_punctuation(text)


class TestDetectLanguage:
    """Tests for the lingua-based language detector."""

    def test_empty_text_returns_default(self):
        assert detect_language("") == "en"
        assert detect_language("   ") == "en"

    def test_detects_english(self):
        text = "This is a perfectly ordinary English sentence about the weather today."
        assert detect_language(text) == "en"

    def test_punjabi_and_mixed_hindi_english_prose_are_detected_as_english(self) -> None:
        """Why script terminators cannot rely on the detected language (TestScriptTerminators).

        Pins a detector weakness, not wanted behaviour: if detection learns Punjabi or mixed prose, delete this
        test; the splitter tests do not depend on it.
        """
        assert detect_language(PUNJABI) == "en"
        assert detect_language(HINDI_ENGLISH) == "en"

    def test_marathi_prose_is_detected_as_hindi(self) -> None:
        """Why Marathi takes the Hindi records' rules (TestHindiRecordsTakeEnglishRules). Pins a detector limit:
        Marathi is not in its list. Delete this test if it learns Marathi."""
        assert detect_language("आज सकाळी आम्ही बाजारात गेलो. तिथे खूप गर्दी होती. आम्ही भाज्या आणि फळे विकत घेतली.") == "hi"

    def test_detects_spanish(self):
        text = "Este es un texto en espanol sobre el clima de hoy en la ciudad."
        assert detect_language(text) == "es"

    def test_custom_default_used_on_failure(self):
        with patch(
            "app.modules.parsers.text_splitting._get_detector",
            side_effect=RuntimeError("boom"),
        ):
            assert detect_language("some text", default="fr") == "fr"

    def test_none_detection_result_falls_back_to_default(self):
        mock_detector = type(
            "MockDetector", (), {"detect_language_of": staticmethod(lambda _: None)}
        )()
        with patch(
            "app.modules.parsers.text_splitting._get_detector",
            return_value=mock_detector,
        ):
            assert detect_language("gibberish", default="en") == "en"


def test_the_segmenter_gives_the_librarys_sentences() -> None:
    theirs, ours = pysbd.Segmenter(language="en", clean=False), _Segmenter(language="en", clean=False)
    pick = random.Random(1)
    for _ in range(2_000):
        text = "".join(pick.choices(["!", "!!", "?", ". ", "Hi! ", "Hi. ", "Dr. ", " ", "\n", "a", '"', "(", ")", "<![CDATA["], k=20))
        assert ours.segment(text * 2) == theirs.segment(text * 2), text


def test_a_block_of_equal_sentences_is_searched_in_linear_time() -> None:
    def cost(count: int) -> float:
        segmenter = _Segmenter(language="en", clean=False)
        segmenter.original_text = "Hi! " * count
        with thread_cpu() as spent:
            spans = segmenter.sentences_with_char_spans(["Hi!"] * count)
        assert len(spans) == count
        return spent.seconds

    # Eight times the sentences cost about eight times the work; searching from the top for each cost sixty-four.
    assert min(cost(8_000), cost(8_000)) < 24 * min(cost(1_000), cost(1_000))
