"""Reading a Kruti Dev layer's codes as Devanagari: the conversion the legacy-font check relies on."""

from __future__ import annotations

import pytest

from app.modules.ocr.legacy_hindi import legacy_line, to_devanagari, well_formed
from tests.unit.modules.ocr.kruti import HINDI, to_kruti


@pytest.mark.parametrize(("code", "hindi"), [
    ("Hkkjr", "भारत"), ("ljdkj", "सरकार"), ("dk;Z", "कार्य"), ("fo|kfFkZ;ksa", "विद्यार्थियों"), ("vkSj", "और"),
    ("esa", "में"), ("gSA", "है।"), ("iz.kke", "प्रणाम"), ("fLFkfr", "स्थिति"), ("{ks=", "क्षेत्र"),
])
def test_kruti_codes_convert_to_the_devanagari_they_draw(code: str, hindi: str) -> None:
    assert to_devanagari(code) == hindi


def test_every_word_of_kruti_text_converts_to_well_formed_devanagari() -> None:
    words = [w for line in HINDI for w in to_kruti(line).split() if any(c.isalpha() for c in w)]
    converted = [to_devanagari(w) for w in words]
    assert sum(c is not None and well_formed(c) for c in converted) >= 0.9 * len(words)


@pytest.mark.parametrize("word", ["ि", "ाक", "क्", "काी", "ंक"])
def test_misspelled_devanagari_is_not_well_formed(word: str) -> None:
    """A sign at the start, two vowel signs in a row, a final virama: what Latin junk converts to."""
    assert not well_formed(word)


@pytest.mark.parametrize("line", [
    "Hkkjr ljdkj ds foÙk ea=ky; us ubZ vf/klwpuk tkjh dh gSA",
    "lHkh foHkkxksa dks lwfpr fd;k tkrk gS",
])
def test_a_line_of_kruti_codes_is_a_legacy_line(line: str) -> None:
    assert legacy_line(line)


@pytest.mark.parametrize("line", [
    "The office opens at ten and closes at five on weekdays",
    "x=`pwd`;cd bld;ls -l && dst;rm -rf dst",
    "fd = open(path, flags); ds = load(fd)",
    "Mae'r cwm yn dawel heddiw ac mae'r dwr yn llifo'n gyflym",
    # English words that happen to convert to well-formed Devanagari ("the" जीम) are still Latin words.
    "Set ds to the one that you like, or fd for the other",
    # Acronyms without vowels are not Latin words, but their codes are not Devanagari as written (a final virama).
    "dh HTTP PDF CSV XML SQL",
])
def test_english_shell_code_and_welsh_lines_are_not_legacy_lines(line: str) -> None:
    assert not legacy_line(line)


def test_a_kruti_line_with_under_two_thirds_of_its_words_in_kruti_codes_is_a_legacy_line() -> None:
    """Measured: real Kruti lines hold 0.43-1.0 of such words (Latin-looking codes like "viuk" count as Latin)."""
    assert legacy_line("d`i;k viuk LFkk;h irk vkSj eksckby uacj Li\"V v{kjksa esa fy[ksaA")  # 0.55


def test_a_line_with_a_kruti_common_word_and_a_third_of_vowelless_words_is_not() -> None:
    assert not legacy_line("dk and the bld rows of the dst file")  # 0.33


@pytest.mark.parametrize("line", [
    "cd ds && ls -l ds/ | grep fd",
    "cp -r ds dk && rm -rf bld",
    "mv ds dh; ls dh | wc -l",
], ids=["and-pipe", "flags", "semicolon-pipe"])
def test_a_command_line_with_ds_dk_dh_directories_is_not_a_legacy_line(line: str) -> None:
    assert not legacy_line(line)


def test_ids_and_abbreviations_are_not_counted_as_kruti_words() -> None:
    from app.modules.ocr.legacy_hindi import garbled_share

    assert not legacy_line("Bank dk A/c 30012345678 IFSC SBIN0004521 GSTIN 09AAACN1234F1Z5 PAN BQRPV4821K")
    assert garbled_share("TAX INVOICE GSTIN 09AAACN1234F1Z5 PAN BQRPV4821K Inv No. 4471 A/c 30012345678") == 0.0


def test_a_digit_between_letters_is_garble_and_ids_in_capitals_are_not() -> None:
    from app.modules.ocr.legacy_hindi import garbled_share

    assert garbled_share("x1jk dx2jk lj3dj nk4dj qk5dh") == 1.0
    assert garbled_share("TAX INVOICE GSTIN 09AAACN1234F1Z5 PAN BQRPV4821K Inv No. 4471 A/c 30012345678") == 0.0
    assert garbled_share("File names use my_file, new_file, and old_file.") == 0.0


def test_a_nukta_goes_on_its_consonant_before_the_i_sign() -> None:
    from app.modules.ocr.legacy_hindi import to_devanagari

    assert to_devanagari("ft+") == "ज़ि" and well_formed("ज़ि")
    assert to_devanagari("fLFkfr") == "स्थिति"


def test_a_danda_inside_a_word_is_not_well_formed() -> None:
    assert well_formed("है।") and not well_formed("।धब") and not well_formed("क।ब")


def test_a_run_of_reph_codes_is_not_converted() -> None:
    """A syllable takes one reph. A long run of them (a hostile text layer) is refused at the second one, instead of
    each rescanning everything converted so far."""
    from app.modules.ocr.legacy_hindi import to_devanagari

    assert to_devanagari("d" + "Z" * 2) is None
    assert to_devanagari("ds" + "Z" * 200_000 + "ds") is None
    assert to_devanagari("dk;Z") == "कार्य"


@pytest.mark.parametrize("token", ["d" + "Zs" * 4000, "kZ" * 10000], ids=["reph-and-sign", "reph-after-sign"])
def test_a_run_of_rephs_is_refused_without_rescanning_the_word(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    """Each reph scans back to its syllable: a token of thousands is refused at once, not after a scan per reph of
    everything written before it (a hundred million steps for these). Counted in scan steps (consonant tests), not
    timed: the token sixteen times longer takes no more of them."""
    from app.modules.ocr import legacy_hindi

    consonant = legacy_hindi._CONSONANT

    class Counted:
        def __init__(self) -> None:
            self.steps = 0

        def match(self, text: str) -> object:
            self.steps += 1
            return consonant.match(text)

    def steps(code: str) -> int:
        counted = Counted()
        monkeypatch.setattr(legacy_hindi, "_CONSONANT", counted)
        assert to_devanagari(code) is None
        legacy_line(f"ds dk {code}")  # the detector's path: its two common words decide, the long token is refused
        return counted.steps

    assert steps(token) == steps(token[: len(token) // 16])


def test_a_reph_still_goes_before_its_whole_syllable() -> None:
    assert to_devanagari("dk;Z") == "कार्य"


def test_a_common_word_followed_by_a_comma_is_still_common() -> None:
    assert legacy_line("Hkkjr ljdkj ds,")


def test_short_lowercase_ids_in_a_devanagari_font_are_not_garble() -> None:
    from app.modules.ocr.legacy_hindi import garbled_share

    assert garbled_share("Register asset a1b c2d e3f g4h") == 0.0
    assert garbled_share("x1jk dx2jk lj3dj nk4dj qk5dh") == 1.0
