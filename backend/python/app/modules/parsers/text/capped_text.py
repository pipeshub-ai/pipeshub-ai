"""Log and configuration files read as text, kept to a size the index can hold.

A log grows without bound and its newest lines matter most, so an oversized one keeps its first
and last lines, at most ``TEXT_LOG_MAX_BYTES`` of decoded UTF-8 text in all, each part cut at a
line break, with a line saying how much was left out. Config and log files come from any system, so the charset is found per file (UTF-16 without
a byte-order mark is common from Windows services) and the result is UTF-8. A file holding NUL
bytes that are not UTF-16 is binary and is not read at all.
"""
from __future__ import annotations

import codecs
import re
import string
import unicodedata
from dataclasses import dataclass

from app.config.file_types import TEXT_LOG_MAX_BYTES
from app.modules.parsers.text_decoding import decode_text

# Room in the cap for the line that says what was left out.
_SNIFF_BYTES = 8 * 1024
# Each end keeps at least this many bytes of text beside the marker.
_MIN_PART_BYTES = 16
_CHARSET_SAMPLE_BYTES = 64 * 1024
_NEWLINE_SEARCH_BYTES = 64 * 1024
_UTF16_NUL_SHARE = 0.9
_UTF16_ONE_SCRIPT_SHARE = 0.9
_UTF16_CONTROL_SHARE = 0.01
_UTF16_ASCII_PAIR_SHARE = 0.5
_LEGACY_GUESS_CONFIDENCE = 0.5
_CHARDET_MIN_CONFIDENCE = 0.8
_CHARDET_FALLBACK_CONFIDENCE = 0.5
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


@dataclass(frozen=True, slots=True)
class CappedText:
    text: str
    total_bytes: int
    omitted_bytes: int  # of the file's bytes, how many the text leaves out (0 when it is whole)

    @property
    def truncated(self) -> bool:
        return self.omitted_bytes > 0


@dataclass(frozen=True, slots=True)
class BinaryFile:
    """Content that is not text."""


def _bom(content: bytes) -> tuple[str, int] | None:
    for bom, codec in _BOMS:
        if content.startswith(bom):
            return codec, len(bom)
    return None


def _decodes(sample: bytes, codec: str) -> bool:
    try:
        codecs.getincrementaldecoder(codec)("strict").decode(sample, final=False)
    except UnicodeDecodeError:
        return False
    return True


def _utf16_without_bom(sample: bytes) -> str | None:
    """'utf-16-le' or 'utf-16-be' when a sample reads as UTF-16 text without a byte-order mark.

    Text mostly in ASCII (any line length) has NULs at nearly every high byte and nearly none at
    the low ones, and decodes. Text in other scripts leaves fewer NULs, or none (Thai, Arabic or
    Han alone): it is UTF-16 when it reads as text in one byte order (see `_reads_as_text`). A
    sample without NULs is only tried when it is not plain UTF-8: its bytes hold control codes,
    or do not decode as UTF-8.
    """
    pairs = len(sample) // 2
    if pairs == 0:
        return None
    if b"\x00" not in sample:
        controls = sum(1 for b in sample if b < 0x20 and b not in (0x09, 0x0A, 0x0D))
        if controls <= _UTF16_CONTROL_SHARE * len(sample) and _decodes(sample, "utf-8"):
            return None
        if _legacy_encoding(sample) is not None:
            return None  # an 8-bit or multibyte legacy encoding reads it (Shift-JIS, GBK, ...)
        sample = sample[:pairs * 2]
        if _mostly_ascii_byte_pairs(sample):
            return None
        scores = {codec: _one_script_share(sample, codec) for codec in ("utf-16-le", "utf-16-be")}
        best = max(scores, key=lambda codec: scores[codec] or 0.0)
        return best if (scores[best] or 0.0) >= _UTF16_ONE_SCRIPT_SHARE else None
    sample = sample[:pairs * 2]
    odd_nul = sample[1::2].count(0)
    even_nul = sample[0::2].count(0)
    if odd_nul >= _UTF16_NUL_SHARE * pairs and even_nul <= (1 - _UTF16_NUL_SHARE) * pairs:
        return "utf-16-le" if _decodes(sample, "utf-16-le") else None
    if even_nul >= _UTF16_NUL_SHARE * pairs and odd_nul <= (1 - _UTF16_NUL_SHARE) * pairs:
        return "utf-16-be" if _decodes(sample, "utf-16-be") else None
    order = ("utf-16-le", "utf-16-be") if odd_nul >= even_nul else ("utf-16-be", "utf-16-le")
    return next((codec for codec in order if _reads_as_text(sample, codec)), None)


def _mostly_ascii_byte_pairs(sample: bytes) -> bool:
    """Whether most two-byte units of a NUL-free *sample* are two printable ASCII bytes.

    8-bit text read two bytes at a time gives such units (they decode as ideographs). Only a
    sample without NULs is asked: a NUL proves the bytes are not 8-bit text, and many ideographs
    in UTF-16 are two printable ASCII bytes themselves (U+6C49 is ``lI``).
    """
    units = len(sample) // 2
    both_ascii = sum(
        1 for k in range(0, units * 2, 2) if 0x20 <= sample[k] <= 0x7E and 0x20 <= sample[k + 1] <= 0x7E
    )
    return both_ascii > _UTF16_ASCII_PAIR_SHARE * units


def _legacy_encoding(sample: bytes) -> str | None:
    """The legacy encoding chardet finds for *sample* with some confidence, when it decodes."""
    import chardet

    guess = chardet.detect(sample)
    encoding, confidence = guess.get("encoding"), guess.get("confidence") or 0
    if not encoding or confidence < _LEGACY_GUESS_CONFIDENCE or encoding.lower().startswith("utf-16"):
        return None
    try:
        sample.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        return None
    return encoding


def _reads_as_text(sample: bytes, codec: str) -> bool:
    share = _one_script_share(sample, codec)
    return share is not None and share >= _UTF16_ONE_SCRIPT_SHARE


def _one_script_share(sample: bytes, codec: str) -> float | None:
    """The share of *sample*'s non-ASCII letters and symbols, read as *codec*, in its main script;
    None when it does not read as text at all. Line length and spacing play no part.

    It must decode strictly (no unpaired surrogate) to characters that are assigned, printable
    and not controls (tab, CR and LF aside); and, apart from ASCII, nearly all of its letters
    and symbols must come from one script. A binary that happens to decode reads as an
    assortment of scripts and symbol blocks (Latin letters beside ideographs, Yi beside Hangul),
    which text does not.
    """
    try:
        text = codecs.getincrementaldecoder(codec)("strict").decode(sample, final=False)
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    groups: dict[str, int] = {}
    counted = bad = 0
    for c in text:
        if c in "\t\r\n" or " " <= c <= "~":
            continue
        category = unicodedata.category(c)
        if category in ("Cc", "Cn", "Co", "Cs"):
            bad += 1
            continue
        if category[0] in "MZ" or category == "Cf":
            continue  # combining marks, spaces, joiners and selectors go with their neighbours
        counted += 1
        group = _script_group(c, category)
        groups[group] = groups.get(group, 0) + 1
    # Text holds next to no NUL or other control characters; a binary that decodes holds many.
    if bad > _UTF16_CONTROL_SHARE * len(text):
        return None
    return 1.0 if counted == 0 else max(groups.values()) / counted


# Scripts that are written together count as one.
_SCRIPT_FAMILIES = {"HIRAGANA": "CJK", "KATAKANA": "CJK", "HANGUL": "CJK", "BOPOMOFO": "CJK",
                    "IDEOGRAPHIC": "CJK", "FULLWIDTH": "CJK", "HALFWIDTH": "CJK"}


def _script_group(c: str, category: str) -> str:
    code = ord(c)
    if 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
        return "CJK"  # ideographic punctuation, full- and half-width forms
    if code >= 0x1F000:
        return "EMOJI"
    if category[0] != "L":
        return "SYMBOL"
    word = unicodedata.name(c, "").split(" ", 1)[0].split("-", 1)[0]
    return _SCRIPT_FAMILIES.get(word, word)


def _codec(content: bytes) -> tuple[str | None, int]:
    """The codec to read *content* with and the length of its byte-order mark.

    None means no codec stood out, and each part is decoded on its own by ``decode_text``.
    """
    bom = _bom(content)
    if bom is not None:
        return bom
    utf16 = _utf16_without_bom(content[:_SNIFF_BYTES])
    if utf16 is not None:
        return utf16, 0
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        decoder.decode(content[:_CHARSET_SAMPLE_BYTES], final=len(content) <= _CHARSET_SAMPLE_BYTES)
    except UnicodeDecodeError:
        pass
    else:
        return "utf-8", 0
    import chardet

    sample = content[:_CHARSET_SAMPLE_BYTES]
    guess = chardet.detect(sample)
    encoding, confidence = guess.get("encoding"), guess.get("confidence") or 0
    if not encoding or confidence < _CHARDET_FALLBACK_CONFIDENCE:
        return None, 0
    try:
        codec = codecs.lookup(encoding).name
    except LookupError:
        return None, 0
    if confidence >= _CHARDET_MIN_CONFIDENCE:
        return codec, 0
    # chardet is modest about short CJK samples (Shift-JIS at ~0.75); a guess the sample
    # decodes under without a single error is taken all the same.
    try:
        codecs.getincrementaldecoder(codec)("strict").decode(sample, final=len(content) <= len(sample))
    except UnicodeDecodeError:
        return None, 0
    return codec, 0


def _line_break(codec: str | None) -> bytes:
    if codec == "utf-16-le":
        return b"\n\x00"
    if codec == "utf-16-be":
        return b"\x00\n"
    if codec in ("utf-32-le", "utf-32-be"):
        return "\n".encode(codec)
    return b"\n"


def _aligned(content: bytes, position: int, codec: str | None, bom_length: int, *, forward: bool) -> int:
    """*position* moved to a character boundary: back for the end of the head, *forward* for the
    start of the tail, so neither part begins or ends inside a character (a UTF-16 surrogate pair,
    a UTF-8 sequence)."""
    unit = 4 if codec in ("utf-32-le", "utf-32-be") else 2 if codec in ("utf-16-le", "utf-16-be") else 1
    position -= (position - bom_length) % unit
    if position <= bom_length or position >= len(content):
        return position
    if unit == 2:
        if position + 1 >= len(content):
            return position  # a trailing odd byte: there is no unit to look at
        high = content[position] if codec == "utf-16-be" else content[position + 1]
        if 0xDC <= high <= 0xDF:  # a low surrogate: the pair starts one unit earlier
            position += 2 if forward else -2
    elif unit == 1 and codec in (None, "utf-8"):
        step = 1 if forward else -1
        for _ in range(3):
            if not bom_length < position < len(content) or not 0x80 <= content[position] <= 0xBF:
                break
            position += step
    return position


def _head_end(content: bytes, limit: int, newline: bytes) -> int:
    """Just after the last line break before *limit*, if one is near enough; else *limit*."""
    found = content.rfind(newline, max(0, limit - _NEWLINE_SEARCH_BYTES), limit)
    return found + len(newline) if found >= 0 else limit


def _tail_start(content: bytes, start: int, newline: bytes) -> int:
    """Just after the first line break at or after *start*, if one is near enough; else *start*."""
    found = content.find(newline, start, start + _NEWLINE_SEARCH_BYTES)
    return found + len(newline) if found >= 0 else start


def _decode(part: bytes, codec: str | None) -> str:
    if codec is None:
        return decode_text(part)
    return part.decode(codec, errors="replace")


def is_binary(content: bytes) -> bool:
    sample = content[:_SNIFF_BYTES]
    if b"\x00" not in sample:
        return False
    bom = _bom(sample)
    if bom is not None:
        # A byte-order mark makes it text only if what follows decodes under it.
        return not _decodes(sample[bom[1]:], bom[0])
    return _utf16_without_bom(sample) is None


def _trim_head(text: str, budget: int) -> str:
    """*text*'s first lines that fit in *budget* UTF-8 bytes (a whole line where one is near)."""
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    cut = encoded[:budget]
    newline = cut.rfind(b"\n", max(0, budget - _NEWLINE_SEARCH_BYTES))
    return cut[: newline + 1 if newline >= 0 else budget].decode("utf-8", errors="ignore")


def _trim_tail(text: str, budget: int) -> str:
    """*text*'s last lines that fit in *budget* UTF-8 bytes (a whole line where one is near)."""
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    cut = encoded[-budget:]
    newline = cut.find(b"\n", 0, _NEWLINE_SEARCH_BYTES)
    return cut[newline + 1 if newline >= 0 else 0:].decode("utf-8", errors="ignore")


def _marker(head: str, omitted: int, total: int) -> str:
    return (
        f"{'' if not head or head.endswith(chr(10)) else chr(10)}[... {omitted:,} bytes omitted from "
        f"this {total:,}-byte file; its first and last lines are kept ...]\n"
    )


def _longest_marker(total: int) -> int:
    return len(_marker("x", total, total).encode("utf-8"))


def minimum_cap() -> int:
    """The smallest *max_bytes* that keeps a line at each end of any file whose size fits in 63 bits."""
    return _longest_marker(2**63 - 1) + 2 * _MIN_PART_BYTES


def _raw_length(text: str, codec: str | None) -> int:
    try:
        return len(text.encode(codec or "utf-8"))
    except (UnicodeEncodeError, LookupError):
        return len(text.encode("utf-8"))


def prepare_capped_text(
    content: bytes, *, max_bytes: int = TEXT_LOG_MAX_BYTES, refuse_binary: bool = True,
) -> CappedText | BinaryFile:
    """*content* decoded: whole when it fits in *max_bytes* of UTF-8, else its first and last lines
    with a marker, all within *max_bytes*. *refuse_binary* False reads a binary as text anyway (a
    reader that always read it so)."""
    if refuse_binary and is_binary(content):
        return BinaryFile()
    codec, bom_length = _codec(content)
    total = len(content)
    # The marker's longest form for this size, so head + marker + tail stay within max_bytes.
    budget = (max_bytes - _longest_marker(total)) // 2
    if max_bytes < minimum_cap() or budget < _MIN_PART_BYTES:
        raise ValueError(f"max_bytes {max_bytes} is too small for the omission marker (minimum {minimum_cap()})")
    if total <= max_bytes:
        text = _decode(content[bom_length:], codec)
        if len(text.encode("utf-8")) <= max_bytes:
            return CappedText(text, total, 0)
        head_text = tail_text = text  # longer than both budgets together, so they cannot overlap
    else:
        # Only the ends are decoded: the middle of a large file is never read into a string.
        newline = _line_break(codec)
        half = max(1, max_bytes // 2)
        head_end = _aligned(content, _head_end(content, half, newline), codec, bom_length, forward=False)
        tail_start = _aligned(content, _tail_start(content, total - half, newline), codec, bom_length, forward=True)
        head_text = _decode(content[bom_length:head_end], codec)
        tail_text = _decode(content[tail_start:], codec)
    head = _trim_head(head_text, budget)
    tail = _trim_tail(tail_text, budget)
    omitted = max(0, total - bom_length - _raw_length(head, codec) - _raw_length(tail, codec))
    marker = _marker(head, omitted, total)
    return CappedText(f"{head}{marker}{tail}", total, omitted)


# Text holds next to no control characters other than tab, line breaks and form feed.
_WHOLE_FILE_CONTROL_SHARE = 0.01
# C0 controls but tab, line feed, vertical tab, form feed and carriage return, then DEL and the C1 controls.
_CONTROL_CHARS = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f]")
# Invalid bytes read as U+FFFD, in absolute terms: a share alone lets a binary tail through on a large file (5 KB of
# random bytes in 1 MB of text is 0.3 %). 128 is below what any 512-byte region of random bytes gives (at least 185 in
# 200 samples; 213 on average), so a binary block of a sector's size is refused whatever the file's size, and above
# the handful of stray legacy bytes a text file carries.
_WHOLE_FILE_MAX_REPLACED = 128


_LEGACY_PLAIN_SHARE = 0.9


def _plain_share(text: str) -> float:
    """The share of *text* that is letters, digits, spaces or ASCII punctuation, whatever the script."""
    plain = sum(1 for c in text if c.isalnum() or c.isspace() or c in string.punctuation)
    return plain / len(text)


def _checked(text: str, *, legacy: bool) -> str | None:
    """*text* when it reads as text, else None.

    A NUL anywhere refuses it (PostgreSQL ``text`` cannot hold U+0000, and a NUL is never in prose). U+FFFD stays at
    or under ``_WHOLE_FILE_MAX_REPLACED`` characters, and with the other control characters under 1 % of the text:
    random bytes give about 55 % (measured over 200 KB of NUL-free random bytes), a text file with a few damaged
    bytes a tiny fraction. Text read through a legacy 8-bit codec must also be mostly letters.
    """
    if "\x00" in text:
        return None
    if not text.strip():
        return text
    replaced = text.count("\ufffd")
    if replaced > _WHOLE_FILE_MAX_REPLACED:
        return None
    bad = sum(1 for _ in _CONTROL_CHARS.finditer(text)) + replaced
    if bad > _WHOLE_FILE_CONTROL_SHARE * len(text):
        return None
    if legacy and _plain_share(text) < _LEGACY_PLAIN_SHARE:
        return None  # 8-bit bytes read as Latin letters and symbols: noise, not prose
    return text


def _is_single_byte_codec(codec: str) -> bool:
    """A detected 8-bit code page (Windows-125x, ISO 8859-x, KOI8, Mac): any byte reads as some character, so the
    decode proves nothing and the text must be mostly letters. UTF and the multi-byte CJK codecs are exempt."""
    try:
        name = codecs.lookup(codec).name
    except LookupError:
        return False
    return name.startswith(("cp125", "iso8859", "latin", "koi8", "mac", "cp437", "cp850", "cp866", "cp874"))


# Code pages tried, in this order, for text that is not UTF-8 and that no detector named. A byte reads as some character
# in every 8-bit page, so each reading is judged on what it reads as (see ``_legacy_score``).
_LEGACY_CODECS = ("cp1252", "cp1250", "cp1251", "koi8-r", "iso8859-7", "cp932", "gbk", "big5", "euc-kr")
_LEGACY_SAMPLE_BYTES = 1024 * 1024
_LEGACY_SAMPLE_LEAD_BYTES = 4096
_NON_ASCII_BYTE = re.compile(rb"[\x80-\xff]")
_LEGACY_MIN_SCORE = 0.9
_LEGACY_MAX_ODD_SHARE = 0.10
_LEGACY_LATIN_MAX_ACCENTED = 0.5
_LEGACY_RUN_SHARE = 0.5


def _script_of(c: str) -> str:
    name = unicodedata.name(c, "")
    return name.split(" ", 1)[0] if name else "?"


def _legacy_score(text: str) -> float:
    """How much *text* reads as prose or code in one script, from 0 (noise, or the wrong page) to 1.

    Three checks. Non-ASCII symbols and controls stay a small share of the characters (the wrong page turns letters
    into symbols). The non-ASCII letters belong to one script. And the letters fit the script: in Latin text accented
    letters are a minority and stand alone (café, über); in Cyrillic, Greek and CJK they come in runs, and in a cased
    script a word is all lower case, all upper case or capitalised, which the wrong Cyrillic page (a Windows-1251
    text read as KOI8-R) turns into mixed case. The result is the share of words cased as such.
    """
    if not text:
        return 0.0
    letters = [c for c in text if c.isalpha()]
    non_ascii = [c for c in letters if ord(c) > 127]
    odd = sum(1 for c in text if ord(c) > 127 and not c.isalpha() and not c.isspace() and unicodedata.category(c)[0] in "CSM")
    if not non_ascii or odd > _LEGACY_MAX_ODD_SHARE * len(text):
        return 0.0
    scripts: dict[str, int] = {}
    for c in non_ascii:
        key = _script_of(c)
        key = "CJK" if key in ("CJK", "HIRAGANA", "KATAKANA", "HANGUL", "BOPOMOFO") else key
        scripts[key] = scripts.get(key, 0) + 1
    script, count = max(scripts.items(), key=lambda kv: kv[1])
    if count < 0.95 * len(non_ascii):
        return 0.0
    wide = [ord(c) > 127 and c.isalpha() for c in text]
    in_run = sum(1 for i, w in enumerate(wide) if w and ((i > 0 and wide[i - 1]) or (i + 1 < len(wide) and wide[i + 1])))
    run_share = in_run / len(non_ascii)
    if script == "LATIN":
        if len(non_ascii) > _LEGACY_LATIN_MAX_ACCENTED * len(letters) or run_share > _LEGACY_RUN_SHARE:
            return 0.0
    elif run_share < _LEGACY_RUN_SHARE:
        return 0.0
    if script == "CJK":
        return 1.0
    words = [w for w in re.findall(r"[^\W\d_]+", text) if len(w) > 1]
    if not words:
        return 0.0
    regular = sum(1 for w in words if w.islower() or w.isupper() or (w[0].isupper() and w[1:].islower()))
    return regular / len(words)


def _decode_sample(sample: bytes, codec: str) -> str | None:
    """*sample* strictly decoded under *codec*, allowing it to start or end inside a multi-byte character, else None."""
    for skip in range(4):
        decoder = codecs.getincrementaldecoder(codec)("strict")
        try:
            return decoder.decode(sample[skip:], final=False)
        except UnicodeDecodeError:
            continue
    return None


def _legacy_text(body: bytes) -> str | None:
    """*body* read through the one legacy code page whose reading looks like text, or None when none does.

    The choice is judged on a MiB that starts just before the first non-ASCII byte, and the whole body must then decode
    under it."""
    # The sample starts where the first non-ASCII byte is (a little before it), not at the start of the file: an ASCII
    # prefix of a MiB or more says nothing about the page.
    first = _NON_ASCII_BYTE.search(body)
    start = 0 if first is None else max(0, first.start() - _LEGACY_SAMPLE_LEAD_BYTES)
    sample = body[start:start + _LEGACY_SAMPLE_BYTES]
    scored: list[tuple[float, int, str]] = []
    for order, codec in enumerate(_LEGACY_CODECS):
        reading = _decode_sample(sample, codec)
        if reading is not None:
            scored.append((_legacy_score(reading), -order, codec))
    # Best reading first (the earlier page on a tie); the whole body must decode under it.
    for score, _, codec in sorted(scored, reverse=True):
        if score < _LEGACY_MIN_SCORE:
            break
        try:
            return body.decode(codec)
        except UnicodeDecodeError:
            continue
    return None


def decode_whole_text_with_codec(content: bytes) -> tuple[str, bool] | None:
    """``decode_whole_text`` and whether the bytes were read as UTF-8 (or its ASCII subset), so that a caller may cut
    them at a line break and decode each piece alone with the same result. None when it is not text."""
    if is_binary(content):
        return None
    codec, bom_length = _codec(content)
    body = content[bom_length:]
    legacy = codec is None or _is_single_byte_codec(codec)
    as_utf8 = False
    try:
        if codec == "utf-8" or codec is None:
            try:
                text = body.decode("utf-8")
                legacy = False
                as_utf8 = bom_length == 0
            except UnicodeDecodeError:
                if codec == "utf-8":
                    # The start read as UTF-8 and the rest does not. A stray legacy byte (one é in Windows-1252 among
                    # UTF-8 text) is the file's, not binary: read it with U+FFFD for the bad byte; the share check
                    # below refuses a file with more than ``_WHOLE_FILE_MAX_REPLACED`` such bytes, or a share over the control bound.
                    text = body.decode("utf-8", errors="replace")
                    checked = _checked(text, legacy=False)
                    if checked is not None:
                        return checked, bom_length == 0
                    # More than a few stray bytes: not UTF-8 with a blemish, but a legacy page after an ASCII head.
                    legacy_text = _legacy_text(body)
                    checked = None if legacy_text is None else _checked(legacy_text, legacy=True)
                    return None if checked is None else (checked, False)
                # No encoding stood out: the legacy page whose reading looks like text, else not text.
                legacy_text = _legacy_text(body)
                if legacy_text is None:
                    return None
                text = legacy_text
        else:
            text = body.decode(codec)
    except (UnicodeDecodeError, LookupError):
        return None
    checked = _checked(text, legacy=legacy)
    return None if checked is None else (checked, as_utf8)


def decode_whole_text(content: bytes) -> str | None:
    """*content* as text, all of it, or None when it is not text.

    Decided over the whole file, not its first 8 KiB: the bytes must decode strictly as UTF-8 or as the one
    encoding detected for them (a byte-order mark, UTF-16 without one, a legacy code page chardet is sure of),
    and control characters must stay a small share of the text. Random bytes, a text head followed by binary,
    and a file with a NUL anywhere are refused. A stray invalid byte among UTF-8 text is read as U+FFFD.
    """
    decoded = decode_whole_text_with_codec(content)
    return None if decoded is None else decoded[0]
