"""Text layers drawn in a legacy Hindi font: Devanagari glyphs at Latin-1 codes, so the layer reads as Latin garbage.

Kruti Dev, DevLys, Chanakya, Shusha and the like predate Unicode Devanagari and are still common in Indian government
and print PDFs. Their text layer holds the font's codes ("Hkkjr ljdkj }kjk" for "भारत सरकार द्वारा"), so it must be
read from the page's image instead. Two signals, either one enough:

- **The font's name**: the page draws its letters in a font named after one of them (``LEGACY_FONT_NAME``), or in a
  Devanagari font whose words are garbled by symbols and digits between letters (``DEVANAGARI_FONT_NAME``,
  ``garbled_share``): a Unicode font whose ToUnicode map was rewritten to legacy codes. English in such a font,
  invoices and reference blocks included, has none.
- **The text converts** (``legacy_line``): read with the Kruti Dev code table, most words of a line are well-formed
  Devanagari while as Latin they are not words (no vowel, a symbol between letters, a capital after a small letter),
  and the line holds one of Hindi's commonest words in Kruti codes (``ds`` के, ``esa`` में, ``gS`` है ...). Shell
  listings, abbreviations and Welsh pass the first test but not the second. Judged per line, so a few Kruti lines on
  a Unicode Hindi or English page are caught too.

Run in a parse worker: imports stay light.
"""

from __future__ import annotations

import re
from typing import Final

# Fonts that draw Devanagari at Latin-1 codes. Matched in the font's base name, case ignored.
LEGACY_FONT_NAME: Final = re.compile(r"kruti|devlys|chanakya|walkman|shusha|shivaji|akruti|kundli", re.IGNORECASE)

# Unicode Devanagari fonts: Latin letters drawn in one are its glyphs read through a broken ToUnicode map, unless the
# letters read as Latin words (a font that also draws the page's English).
DEVANAGARI_FONT_NAME: Final = re.compile(r"devanagari|mangal|kokila|aparajita|utsaah|kalimati", re.IGNORECASE)
# Words (not IDs or abbreviations) with a symbol or digit between two letters, other than - . / ': the eval kit's
# rewritten-ToUnicode pages 0.58-0.84; an English GST invoice and a reference block with Ref/Dt/Encl/CC lines 0.
GARBLED_SHARE: Final = 0.25
# An underscore joins an identifier's parts ("my_file"); in a Kruti layer it is ऋ, which starts a word.
_GARBLED: Final = re.compile(r"[A-Za-z][^A-Za-z\s\-./'\u2019_]+[A-Za-z]")
# A listing or a command line: these tokens are shell or code, never Kruti words.
_CODE_TOKEN: Final = re.compile(r"^(&&|\|\||\||\$|;|-{1,2}[A-Za-z][\w-]*)$|/$|\./|~/")
# A command line without a flag ("tar czf ds.tgz ds dh dk"): it starts with a command and names a file by its
# extension. Neither is how a Kruti line reads: its "." is ण inside a word, never before a known extension.
_COMMANDS: Final = frozenset({"tar", "cd", "ls", "cp", "mv", "rm", "cat", "grep", "mkdir", "chmod", "chown", "zip",
                              "unzip", "gzip", "scp", "rsync", "git", "make", "find", "du", "df", "ln", "touch", "echo"})
_FILE_NAME: Final = re.compile(r"^[\w-]+\.(tgz|tar|gz|zip|txt|csv|log|sh|py|json|ya?ml|conf|cfg|bak|tmp|md|pdf)$")

# Kruti Dev 010's codes, longest first where one is the start of another. Half forms end in a virama.
_CODES: Final[dict[str, str]] = {
    # conjuncts and full consonants written as half form + the vertical bar "k"
    "{k": "क्ष", "[k": "ख", "?k": "घ", ".k": "ण", "Fk": "थ", "/k": "ध", "Hk": "भ", "'k": "श", '"k': "ष",
    "Ùk": "त्त", "Uu": "न्न", "=": "त्र", "K": "ज्ञ", "J": "श्र", ")": "द्ध", "}": "द्व", "|": "द्य", "Ø": "क्र",
    "à": "ह्म", "ê": "ट्ट",
    # full consonants
    "d": "क", "x": "ग", "³": "ङ", "p": "च", "N": "छ", "t": "ज", ">": "झ", "¥": "ञ", "V": "ट", "B": "ठ", "M": "ड",
    "<": "ढ", "r": "त", "n": "द", "u": "न", "i": "प", "Q": "फ", "c": "ब", "e": "म", ";": "य", "j": "र", "y": "ल",
    "o": "व", "l": "स", "g": "ह", "G": "ळ",
    # half forms
    "D": "क्", "[": "ख्", "X": "ग्", "?": "घ्", "P": "च्", "T": "ज्", ".": "ण्", "R": "त्", "F": "थ्", "/": "ध्",
    "U": "न्", "I": "प्", "¶": "फ्", "C": "ब्", "H": "भ्", "E": "म्", "¸": "य्", "Y": "ल्", "O": "व्", "'": "श्",
    '"': "ष्", "L": "स्", "Ù": "त्त्",
    # vowels
    "vkS": "औ", "vks": "ओ", "vk": "आ", "v": "अ", "bZ": "ई", "b": "इ", "m": "उ", "Å": "ऊ", "_": "ऋ", ",s": "ऐ", ",": "ए",
    # vowel signs and marks
    "kS": "ौ", "ks": "ो", "k": "ा", "h": "ी", "q": "ु", "w": "ू", "`": "ृ", "s": "े", "S": "ै", "a": "ं", "¡": "ँ",
    "%": "ः", "+": "़", "~": "्", "z": "्र",
    # punctuation
    "AA": "॥", "A": "।",
}
_LONGEST: Final = max(len(code) for code in _CODES)
_I_SIGN: Final = "f"  # ि, written before the consonant it follows
_REPH: Final = "Z"  # र्, written after the syllable it precedes
_SYLLABLE_CODES: Final = 8  # the most codes a reph's syllable spans (र्त्स्न्य with its signs)

_CONSONANT: Final = re.compile("[क-हळ]")
_SIGN: Final = frozenset("ािीुूृेैोौ")
_MARK: Final = frozenset("ंँः")
_VIRAMA: Final = "्"
_NUKTA: Final = "़"
_VOWEL: Final = frozenset("अआइईउऊऋएऐओऔ")

# A line is judged over at least this many words of two letters or more, and is a legacy-font line when at least
# this share of them convert to well-formed Devanagari and are not Latin words, and one is a common Hindi word. Kruti
# Dev lines: 0.43-1.0 of their words (median 0.78), and 39 of 40 have a common word.
MIN_LINE_WORDS: Final = 3
LEGACY_WORD_SHARE: Final = 0.4
# Hindi's commonest words as Kruti Dev writes them (के की का में है हैं और को पर कि भी इस एक तथा लिए नहीं जो किया गया
# गई हो था थी कर करें होगी होगा तक यह द्वारा अपने अपना). Not से (``ls``) or ने (``us``): those are shell and English.
_COMMON_WORDS: Final = frozenset({
    "ds", "dh", "dk", "esa", "gS", "gSa", "vkSj", "dks", "ij", "fd", "Hkh", "bl", ",d", "rFkk", "fy,", "ugha",
    "tks", "fd;k", "x;k", "xbZ", "gks", "Fkk", "Fkh", "dj", "djsa", "gksxh", "gksxk", "rd", ";g", "}kjk", "vius",
    "viuk",
})
_LATIN_VOWEL: Final = re.compile("[aeiouAEIOU]")
_INNER_SYMBOL: Final = re.compile(r"[A-Za-z][~;`\"'/\[{|=}):]+[A-Za-z]")
_CASE_SWITCH: Final = re.compile("[a-z][A-Z]")
# Stripped with str.strip, not a regex: a regex for the trailing run retries from each of its characters (quadratic)
_LEADING: Final = "(\"'«"
_TRAILING: Final = ")\"'»,.:!?"


def to_devanagari(code: str) -> str | None:
    """``code`` (one word of a Kruti Dev layer) as Unicode Devanagari, or None when a character has no Kruti code."""
    out: list[str] = []
    pending_i = False
    i = 0
    while i < len(code):
        if code[i] == _I_SIGN:
            pending_i = True
            i += 1
            continue
        if code[i] == _REPH:
            if i > 0 and code[i - 1] == _REPH:
                return None  # a syllable takes one reph: a run of them is not Kruti Dev text (and would cost a rescan each)
            # र् goes before the syllable just written: its consonant cluster (half forms and the full consonant).
            # A syllable is a few codes long: a scan further back, or a syllable that has its reph, is no Kruti text
            # (and each such reph would rescan the whole word).
            start = len(out)
            while start > 0 and not (_CONSONANT.match(out[start - 1][:1]) and not out[start - 1].endswith(_VIRAMA)):
                start -= 1
                if len(out) - start > _SYLLABLE_CODES:
                    return None
            start = max(0, start - 1)
            while start > 0 and out[start - 1].endswith(_VIRAMA):
                start -= 1
                if len(out) - start > _SYLLABLE_CODES:
                    return None
            if out[start:start + 1] == ["र्"]:
                return None
            out.insert(start, "र्")
            i += 1
            continue
        for size in range(min(_LONGEST, len(code) - i), 0, -1):
            piece = code[i:i + size]
            if piece in _CODES:
                break
        else:
            if code[i].isdigit() or code[i] == "-":
                out.append(code[i])
                i += 1
                continue
            return None
        out.append(_CODES[piece])
        i += size
        if pending_i and _CONSONANT.match(_CODES[piece][:1]) and not _CODES[piece].endswith(_VIRAMA):
            if code[i:i + 1] == "+":  # a nukta belongs to the consonant, before its sign: ft+ is ज़ि
                out.append(_NUKTA)
                i += 1
            out.append("ि")
            pending_i = False
    return None if pending_i else "".join(out)


def well_formed(word: str) -> bool:
    """Whether ``word`` is spelled as Devanagari is written: every sign, mark, virama and nukta after what it can
    follow, no word starting with one, none ending on a virama."""
    before = ""
    for char in word:
        if char in _SIGN or char == _VIRAMA:
            ok = bool(_CONSONANT.match(before) or before == _NUKTA)
        elif char == _NUKTA:
            ok = bool(_CONSONANT.match(before))
        elif char in _MARK:
            ok = bool(_CONSONANT.match(before) or before in _SIGN or before in _VOWEL or before == _NUKTA)
        elif char in _VOWEL:
            ok = before != _VIRAMA
        elif char in "।॥":
            ok = bool(before)  # a danda closes a sentence: never inside a word ("A/c" is not "।ध्ब")
        elif _CONSONANT.match(char) or char.isdigit() or char == "-":
            ok = True
        else:
            ok = False
        if not ok:
            return False
        before = char
    return bool(word) and before != _VIRAMA and not any(c in "।॥" for c in word.rstrip("।॥"))


def _legacy_word(token: str) -> bool:
    """A word of a Kruti Dev layer: not a Latin word, and well-formed Devanagari once converted."""
    word = token.lstrip(_LEADING).rstrip(_TRAILING)
    if sum(c.isalpha() for c in word) < 2:
        return False
    if _LATIN_VOWEL.search(word) and not _INNER_SYMBOL.search(word) and not _CASE_SWITCH.search(word):
        return False  # reads as a Latin word
    converted = to_devanagari(word)
    return converted is not None and well_formed(converted)


def _common_word(token: str) -> bool:
    """A common Hindi word's codes, as written or with the punctuation after it ("ds," is ds and a comma)."""
    bare = token.lstrip(_LEADING).rstrip(_TRAILING)
    return any(word.strip("\"'()").removesuffix("A").removesuffix("A") in _COMMON_WORDS for word in (token, bare))


def _capitals(token: str) -> bool:
    letters = [c for c in token if c.isalpha()]
    return len(letters) >= 2 and all(c.isupper() for c in letters)


def _id_like(token: str) -> bool:
    """An ID or abbreviation (09AAACN1234F1Z5, PO-8812, GSTIN, SDM): letters with digits, or capitals only."""
    return any(c.isdigit() for c in token) or _capitals(token)


def _words(text: str) -> list[str]:
    """The words of ``text`` judged for a legacy font: two letters or more, not IDs or abbreviations."""
    return [t for t in text.split() if sum(c.isalpha() for c in t) >= 2 and not _id_like(t)]


def legacy_line(line: str) -> bool:
    """Whether ``line`` reads as a legacy Hindi font's codes (see the module docstring)."""
    tokens = line.split()
    words = _words(line)
    if len(words) < MIN_LINE_WORDS or "=" in tokens or not any(_common_word(t) for t in tokens):
        return False  # an "=" on its own is an assignment ("fd = open(...)"): Kruti's = (त्र) is never a word alone
    if any(_CODE_TOKEN.search(t) for t in tokens) or (
        tokens[0] in _COMMANDS and any(_FILE_NAME.match(t) for t in tokens)
    ):
        return False  # a command line ("cd ds && ls -l ds/"): ds, dk, dh are directory names there
    return sum(_legacy_word(w) for w in words) >= LEGACY_WORD_SHARE * len(words)


def garbled_share(text: str) -> float:
    """The share of ``text``'s words with a symbol or digit between two letters (see ``GARBLED_SHARE``). Words with
    digits are judged too ("x1jk" is a rewritten map's digit); IDs and abbreviations in capitals are not."""
    words = [t for t in text.split() if sum(c.isalpha() for c in t) >= 2 and not _capitals(t)]
    return sum(_garbled(w) for w in words) / len(words) if words else 0.0


def _garbled(word: str) -> bool:
    """A symbol between two letters; or a digit there in a word of three letters or more (a rewritten map's "x1jk"),
    not a short ID ("a1b")."""
    found = _GARBLED.search(word)
    if found is None:
        return False
    return not found.group()[1:-1].isdigit() or sum(c.isalpha() for c in word) >= 3


def legacy_lines(text: str) -> int:
    """How many lines of ``text`` read as a legacy Hindi font's codes."""
    return sum(legacy_line(line) for line in text.splitlines())
