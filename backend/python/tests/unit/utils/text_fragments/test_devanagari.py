"""Citation links into Hindi text: the fragment's terms are whole words, never cut inside a written syllable."""

from __future__ import annotations

import pytest

from app.utils.text_fragments.codec import parse_fragment_directive
from app.utils.text_fragments.facade import build_text_fragment_url
from app.utils.text_fragments.url import split_fragment_directive

SNIPPETS = [
    "आवेदन पत्र के साथ पहचान पत्र की स्वप्रमाणित प्रति संलग्न करना अनिवार्य है और कार्यालय का समय सुबह दस बजे से शाम पाँच बजे तक रहेगा",
    "जिला अधिकारी ने बाढ़ प्रभावित क्षेत्रों का निरीक्षण किया। राज्य सरकार ने ग्रामीण सड़कों के विकास के लिए बजट बढ़ाया।",
    "नाम / Name: रमेश कुमार शर्मा, वार्षिक आय / Annual Income ₹ 4,80,000",
]


@pytest.mark.parametrize("snippet", SNIPPETS)
def test_a_hindi_snippet_becomes_a_fragment_of_whole_words(snippet: str) -> None:
    _, directive = split_fragment_directive(build_text_fragment_url("https://example.invalid/d.pdf", snippet))
    assert directive is not None
    (text,) = parse_fragment_directive(directive)
    for term in (t for t in (text.start, text.end) if t):
        at = snippet.find(term)
        assert at >= 0, term
        before, after = snippet[at - 1 : at] if at else " ", snippet[at + len(term) : at + len(term) + 1] or " "
        # A cut inside a word would leave a letter or a vowel sign on the other side of it.
        assert not before.isalnum() and not _mark(before) and not after.isalnum() and not _mark(after), (term, before, after)


def _mark(char: str) -> bool:
    import unicodedata

    return unicodedata.category(char).startswith("M")
