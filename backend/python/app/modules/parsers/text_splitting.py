"""Shared helpers for splitting oversized text during block parsing.

Also hosts the sentence-boundary and language-detection helpers used by the
indexing pipeline (``app.modules.transformers.vectorstore``) so that block
splitting and sentence sub-chunking share one dependency-light implementation
instead of pulling in a full NLP pipeline (spaCy) for what is fundamentally
rule-based text segmentation.
"""

from __future__ import annotations

import re
import threading

import pysbd
import pysbd.languages
from lingua import Language as LinguaLanguage
from lingua import LanguageDetector, LanguageDetectorBuilder

# Rule-based sentence segmentation (pysbd) has a soft practical limit far below
# spaCy's 1M-char max_length; keep blocks well under what any downstream
# sentence splitter can process in bounded time.
MAX_TEXT_BLOCK_CHARS = 50_000

_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?])\s+")
_WHITESPACE_RE = re.compile(r"\s")

# Sentence terminators that the rules a misdetected or undetectable language falls back to (English) do not know:
# danda and double danda (Devanagari, Bengali, Gurmukhi), Urdu full stop, Arabic question mark, Ethiopic full stop and
# question mark, Myanmar section, Armenian full stop, Khmer khan. Every pysbd rule set that knows one cuts at it
# unconditionally, so cutting at them whatever the language changes only text whose rules missed them. CJK 。！？ are
# left out (English rules already cut them), and so is the Greek question mark, which NFC turns into an ASCII ";".
_SCRIPT_TERMINATORS = "।॥۔؟።፧။։។"
_SCRIPT_TERMINATOR_RE = re.compile(f"[{_SCRIPT_TERMINATORS}]")
# A run of terminators and any closing quotes or brackets (CJK ones too: 「…।」) end a sentence, unless a digit
# follows: verse numbers (॥१॥) and times written with the Armenian full stop as a colon (12։30) stay whole.
# Possessive, so ।।२ cannot backtrack into a cut between the two dandas; anchored at the start of a run, so a run
# followed by a digit is tried once, not once per character (quadratic: 200,000 dandas and a digit took 69 s).
_SCRIPT_BOUNDARY_RE = re.compile(
    f"(?<![{_SCRIPT_TERMINATORS}])[{_SCRIPT_TERMINATORS}]++[\"'”’»)\\]」』〉》】）]*+(?!\\d)\\s*"
)


def _split_between_words(text: str, max_chars: int) -> list[str]:
    """Cut text that has no sentence boundary into pieces of at most *max_chars*,
    at the last whitespace in each window so no word is split across blocks.
    Only a single run of more than *max_chars* non-space characters is cut mid-way."""
    pieces: list[str] = []
    while len(text) > max_chars:
        window = text[: max_chars + 1]
        last_space = max((m.start() for m in _WHITESPACE_RE.finditer(window)), default=-1)
        if last_space >= 0:
            head, text = text[:last_space], text[last_space + 1 :]
        else:
            head, text = text[:max_chars], text[max_chars:]
        if head.strip():
            pieces.append(head)
    if text.strip():
        pieces.append(text)
    return pieces


def split_long_text(
    text: str,
    max_chars: int = MAX_TEXT_BLOCK_CHARS,
) -> list[str]:
    """Split *text* into chunks at sentence boundaries, each at most *max_chars*."""
    if max_chars <= 0:
        raise ValueError(f"max_chars must be positive, got {max_chars}")
    if not text or len(text) <= max_chars:
        return [text] if text else []

    sentences = _SENTENCE_BOUNDARY_RE.split(text)
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for sentence in sentences:
        if not sentence:
            continue
        if len(sentence) > max_chars:
            if current:
                chunks.append(" ".join(current))
                current, current_len = [], 0
            chunks.extend(_split_between_words(sentence, max_chars))
            continue

        added_len = len(sentence) + (1 if current else 0)
        if current_len + added_len > max_chars:
            chunks.append(" ".join(current))
            current, current_len = [sentence], len(sentence)
        else:
            current.append(sentence)
            current_len += added_len

    if current:
        chunks.append(" ".join(current))

    return chunks or [text]


# ---------------------------------------------------------------------------
# Sentence boundary detection (multilingual, rule-based)
# ---------------------------------------------------------------------------

# pysbd's native rule sets. Languages we route to a real rule set (not just
# the "fall back to en" catch-all) live here for clarity/extension.
_PYSBD_SUPPORTED = frozenset(pysbd.languages.LANGUAGE_CODES.keys())

# Common languages pysbd does not natively support, mapped to the closest
# available rule set (script / punctuation conventions are similar enough
# that boundary detection stays reasonable — far better than defaulting
# straight to English rules for e.g. Bengali's Devanagari-style danda).
_LANGUAGE_ALIASES = {
    "pt": "es",  # Portuguese -> Spanish
    "bn": "hi",  # Bengali -> Hindi (shares the danda sentence terminator)
    "id": "en",  # Indonesian -> English (Latin script, standard `.!?`)
    "ko": "en",  # Korean -> English (Latin-style punctuation in practice)
    "vi": "en",  # Vietnamese -> English
    "tr": "en",  # Turkish -> English
}

_SEGMENTER_CACHE = threading.local()


def _get_segmenter(language: str) -> "pysbd.Segmenter":
    lang = _LANGUAGE_ALIASES.get(language, language)
    if lang not in _PYSBD_SUPPORTED:
        lang = "en"
    if not hasattr(_SEGMENTER_CACHE, "cache"):
        _SEGMENTER_CACHE.cache = {}
    segmenter = _SEGMENTER_CACHE.cache.get(lang)
    if segmenter is None:
        # clean=False preserves the original text verbatim so embedded
        # sentences match the source block exactly (no whitespace mangling).
        segmenter = pysbd.Segmenter(language=lang, clean=False)
        _SEGMENTER_CACHE.cache[lang] = segmenter
    return segmenter


def split_into_sentences(text: str, language: str = "en") -> list[str]:
    """Split *text* into sentences using rule-based segmentation.

    Text longer than ``MAX_TEXT_BLOCK_CHARS`` goes to a regex splitter instead,
    as does text pysbd raises on — indexing must never fail or stall solely
    because sentence sub-chunking did.

    The script terminators in ``_SCRIPT_TERMINATORS`` (danda, Urdu full stop, …)
    end a sentence whatever *language* is: the record's language is a guess, and
    a wrong or unsupported one falls back to English rules, which ignore them.
    """
    if not text or not text.strip():
        return []
    # pysbd runs one substitution over the whole text for each word that starts
    # like one of its abbreviations, so its time grows with the square of the
    # length: a 14 MB block of flattened JSON took hours, in a thread the
    # caller's timeout cannot stop. Text this long only reaches the indexer's
    # oversized-block path, which packs sentences into windows, so a missed
    # abbreviation there just moves a window boundary.
    if len(text) > MAX_TEXT_BLOCK_CHARS:
        return _cut_at_script_terminators(_split_at_sentence_punctuation(text))
    try:
        segmenter = _get_segmenter(language)
        segments = [s for s in segmenter.segment(text) if s and s.strip()]
    except Exception:
        segments = _split_at_sentence_punctuation(text)
    return _cut_at_script_terminators(segments)


def _split_at_sentence_punctuation(text: str) -> list[str]:
    return [s for s in _SENTENCE_BOUNDARY_RE.split(text) if s and s.strip()]


def _cut_at_script_terminators(segments: list[str]) -> list[str]:
    """*segments* cut after each script sentence terminator, as contiguous slices, so no text is lost or moved."""
    pieces: list[str] = []
    for segment in segments:
        if not _SCRIPT_TERMINATOR_RE.search(segment):
            pieces.append(segment)
            continue
        at = 0
        for match in _SCRIPT_BOUNDARY_RE.finditer(segment):
            pieces.append(segment[at : match.end()])
            at = match.end()
        pieces.append(segment[at:])
    return [p for p in pieces if p.strip()]


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

# Restrict the detector to languages we can actually route to a sentence-
# boundary rule set (native pysbd support or an alias above). A smaller
# candidate set is both faster and more accurate than the full 75-language
# model, since implausible languages can't be selected.
_DETECTABLE_LANGUAGES = [
    LinguaLanguage.ENGLISH,
    LinguaLanguage.CHINESE,
    LinguaLanguage.HINDI,
    LinguaLanguage.SPANISH,
    LinguaLanguage.FRENCH,
    LinguaLanguage.ARABIC,
    LinguaLanguage.RUSSIAN,
    LinguaLanguage.URDU,
    LinguaLanguage.JAPANESE,
    LinguaLanguage.GERMAN,
    LinguaLanguage.PORTUGUESE,
    LinguaLanguage.ITALIAN,
    LinguaLanguage.DUTCH,
    LinguaLanguage.POLISH,
    LinguaLanguage.BENGALI,
]

_DETECTION_SAMPLE_CHARS = 2000

_detector_cache: dict[str, LanguageDetector] = {}


def _get_detector() -> LanguageDetector:
    detector = _detector_cache.get("detector")
    if detector is None:
        detector = (
            LanguageDetectorBuilder.from_languages(*_DETECTABLE_LANGUAGES)
            # Detection runs on multi-sentence samples, not single words/short
            # chat messages, so the low-accuracy (n-gram-light) mode is a safe
            # speed/accuracy trade-off here.
            .with_low_accuracy_mode()
            .build()
        )
        _detector_cache["detector"] = detector
    return detector


def detect_language(text: str, default: str = "en") -> str:
    """Best-effort ISO 639-1 language code for *text*, defaulting to *default*.

    Never raises: any detector failure or ambiguous/mixed input falls back to
    *default* so indexing is never blocked on language detection.
    """
    sample = (text or "").strip()[:_DETECTION_SAMPLE_CHARS]
    if not sample:
        return default
    try:
        detected = _get_detector().detect_language_of(sample)
    except Exception:
        return default
    if detected is None:
        return default
    return detected.iso_code_639_1.name.lower()
