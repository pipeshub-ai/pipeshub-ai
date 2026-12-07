"""Unit tests for text_splitting helpers."""

import time
from unittest.mock import MagicMock, patch

import pysbd
import pytest

from app.modules.parsers.text_splitting import (
    MAX_TEXT_BLOCK_CHARS,
    _cut_at_script_terminators,
    _split_at_sentence_punctuation,
    detect_language,
    split_into_sentences,
    split_long_text,
)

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

    def test_natively_supported_language_hindi(self):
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

    def test_aliased_language_bengali_uses_hindi_rules(self):
        result = split_into_sentences("এটি প্রথম বাক্য। এটি দ্বিতীয় বাক্য।", "bn")
        assert result == ["এটি প্রথম বাক্য। ", "এটি দ্বিতীয় বাক্য।"]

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

    def test_double_danda_is_cut_under_hindi_rules(self) -> None:
        """pysbd's Hindi rules know only the single danda."""
        assert split_into_sentences("पहला दोहा यहाँ है॥ दूसरा दोहा यहाँ है॥", "hi") == [
            "पहला दोहा यहाँ है॥ ", "दूसरा दोहा यहाँ है॥",
        ]

    def test_verse_number_stays_whole(self) -> None:
        assert split_into_sentences("श्लोक एक ॥१॥ श्लोक दो ॥२॥ अंत।", "en") == [
            "श्लोक एक ॥१॥ ", "श्लोक दो ॥२॥ ", "अंत।",
        ]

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
