"""The per-page OCR verdict: language-agnostic, and no longer fooled by a short text page."""

from __future__ import annotations

import io
import random

import pdfplumber
import pytest

from app.modules.ocr.detector import classify_page, classify_pages, garbage_reason
from app.modules.parsers.pdf.ocr_handler import OCRStrategy
from app.modules.parsers.pdf.pdf_inspection import DrawnContent
from tests.support.pdf_samples import text_pdf
from tests.unit.modules.ocr.kruti import HINDI as KRUTI_SOURCE
from tests.unit.modules.ocr.kruti import to_kruti
from tests.unit.modules.ocr.samples import (
    SCAN_LINES,
    low_density_text_pdf,
    mixed_pdf,
    scan_pdf,
    text_pdf_with,
)

FRENCH = "Le contrat de maintenance couvre l'étalonnage annuel, les pièces d'usure et le déplacement du technicien. " * 3
GERMAN = "Die Wartungsvereinbarung umfasst die jährliche Kalibrierung, Verschleißteile und die Anfahrt des Technikers. " * 3
JAPANESE = "保守契約には年次校正、消耗部品、技術者の出張費が含まれます。納品書は月末までに送付してください。" * 3
NUMBERS = "Invoice INV-2026-0931  Qty 12  Unit 14.50 EUR  Total 174.00 EUR  VAT 21% 36.54 EUR  Due 2026-11-30 " * 2
# Hindi in Unicode, and the same lines as a legacy Kruti Dev style font's text layer reads (Devanagari drawn at
# Latin-1 codes, in visual order).
HINDI = (
    "भारत सरकार के गृह मंत्रालय द्वारा जारी अधिसूचना। सभी विभागों को सूचित किया जाता है कि नई नीति एक अप्रैल से लागू होगी। "
    "आवेदन पत्र के साथ पहचान पत्र की स्वप्रमाणित प्रति संलग्न करना अनिवार्य है। कृपया अपने खाते का विवरण जाँच लें।"
)
KRUTI_LINES = [
    "Hkkjr ljdkj ds x`g ear~jky; n~okjk tkjh vf/klwpuk",
    "lHkh foHkkxksa dks lwfpr fd;k tkrk gS fd ubZ uhfr ,d vi~jSy ls ykxw gksxh",
    "vkosnu ir~j ds lkFk igpku ir~j dh l~oi~jekf.kr i~jfr layx~u djuk vfuokj~; gS",
    "dkj~;ky; dk le; lqcg nl cts ls 'kke ik¡p cts rd jgsxk",
    "d`i;k vius [kkrs dk fooj.k tk¡p ysa vkSj fdlh Hkh r~jqfV dh lwpuk rqjar nsa",
    'ftyk vf/kdkjh us ck<+ i~jHkkfor d~"ksr~jksa dk fujhd~"k.k fd;k',
]
# Latin text with the features a legacy layer has, one at a time: symbols between letters (code, a semicolon
# table, contractions) or words without vowels (abbreviations, codes, Czech).
CODE = (
    "rsign, rman, rexp, rbc = re\nisign, iman, iexp, ibc = im\nmag = max(rexp+rbc, iexp+ibc)\nwp = prec + 20\n"
    "A[1] = MPZ_ONE << wp\nfor i in range(n): s.append(term); t = s.join(xs)\n"
) * 3
SEMICOLONS = "name;region;phone ilse;bergen;4790 marta;oslo;4791 juan;madrid;3491 ken;tokyo;8190 " * 3
CONTRACTIONS = "We don't ship on Sundays and it's the buyer's call; the driver's van can't wait. " * 3
CZECH = "Vlk prst smrt krk čtvrt hrb vlna strž zmrzl trh prsten mlha srp " * 3


@pytest.mark.parametrize(
    "text",
    [FRENCH, GERMAN, JAPANESE, NUMBERS, "Short heading", HINDI, CODE, SEMICOLONS, CONTRACTIONS, CZECH],
    ids=["fr", "de", "ja", "numbers", "short", "hindi", "code", "semicolons", "contractions", "czech"],
)
def test_text_in_any_language_reads_as_text(text: str) -> None:
    assert garbage_reason(text) is None


def test_a_legacy_hindi_font_layer_is_caught_and_the_page_is_read_from_its_image() -> None:
    """Kruti Dev and its kin put Devanagari at Latin-1 codes: the layer is Latin garbage though the page looks right."""
    assert garbage_reason("\n".join(KRUTI_LINES)) == "legacy_font"
    verdicts = classify_pages(text_pdf_with(KRUTI_LINES))
    assert [(v.kind, v.reason) for v in verdicts] == [("broken_visible", "legacy_font")]


def test_a_legacy_layer_mixed_with_english_is_still_caught() -> None:
    """Bilingual circulars: half the lines in the legacy font, half in English."""
    english = ["Ministry of Home Affairs, Government of India", "Subject: Revised office timings for all departments",
               "Please submit the signed copy before the due date", "For any queries contact the regional office"]
    assert garbage_reason("\n".join([*KRUTI_LINES, *english])) == "legacy_font"


def test_a_unicode_devanagari_layer_is_text_and_records_its_script() -> None:
    from app.modules.ocr.detector import dominant_script

    assert dominant_script(HINDI) == "DEVANAGARI"
    assert classify_page(1, HINDI, len(HINDI), 0, None, all_invisible=False).kind == "text"


@pytest.mark.parametrize(
    ("text", "unmapped", "reason"),
    [
        ("x" * 60, 40, "unmapped_glyphs"),
        (" " * 20 + "abc", 0, "invalid_code_points"),
        ("@#%&*!^~ ;:/\\|<>{}[] " * 10 + "ab", 0, "symbol_soup"),
        ("Ã©tÃ© Ã  la cafÃ©tÃ©ria aujourdâ€™hui, trÃ¨s agrÃ©able et Ã©lÃ©gant " * 2, 0, "mojibake"),
        ("Прибор gauge давления pressure калибровки calibrate Сертификат validated " * 3, 0, "mixed_scripts"),
        ("averyveryverylongtokenwithoutanybreaksatallinsideit " * 8, 0, "no_word_breaks"),
    ],
    ids=["unmapped", "invalid", "symbols", "mojibake", "mixed-scripts", "no-breaks"],
)
def test_a_layer_that_is_not_text_is_caught(text: str, unmapped: int, reason: str) -> None:
    assert garbage_reason(text, unmapped) == reason


def test_a_layer_of_shifted_letters_is_not_caught_by_shape_alone() -> None:
    """The known blind spot: same script, word shapes intact. Needs an image comparison (not done)."""
    shifted = "".join(chr((ord(c) - 97 + 3) % 26 + 97) if c.islower() else c for c in "the quick brown fox jumps " * 6)
    assert garbage_reason(shifted) is None


def _drawn(paths: int = 0, image_share: float = 0.0) -> DrawnContent:
    side = image_share**0.5
    images = ((0.0, 0.0, 595 * side, 842 * side),) if image_share else ()
    return DrawnContent(paths=paths, images=images, width=595, height=842)


@pytest.mark.parametrize(
    ("chars", "text", "drawn", "invisible", "kind"),
    [
        (0, "", _drawn(), False, "blank"),
        (0, "", _drawn(image_share=1.0), False, "no_text"),
        (0, "", _drawn(paths=5), False, "no_text"),
        (2, "12", _drawn(paths=5000), False, "outlined"),
        (2, "12", _drawn(image_share=0.9), False, "outlined"),
        (95, "Revision history: issued 2026-09-01, reviewed 2026-10-15, approved by engineering team now.", _drawn(), False, "text"),
        (400, "@#%&*!^~ ;:/\\|<>{}[] " * 20, None, True, "broken_invisible"),
        (400, "@#%&*!^~ ;:/\\|<>{}[] " * 20, None, False, "broken_visible"),
        (400, FRENCH, None, True, "text"),
    ],
    ids=["blank", "scan", "drawing", "outlines", "picture", "sparse-text", "bad-invisible", "bad-visible", "good-invisible"],
)
def test_page_verdicts(chars: int, text: str, drawn: DrawnContent | None, invisible: bool, kind: str) -> None:
    assert classify_page(1, text, chars, 0, drawn, all_invisible=invisible).kind == kind


def test_a_short_text_page_is_text_where_the_old_density_rule_called_it_scanned() -> None:
    content = low_density_text_pdf()
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        old = [OCRStrategy.needs_ocr(page, None) for page in pdf.pages]

    assert old == [False, True]  # the misread this verdict replaces
    assert [v.kind for v in classify_pages(content)] == ["text", "text"]


def test_a_mixed_document_is_judged_page_by_page() -> None:
    verdicts = classify_pages(mixed_pdf())

    assert [(v.page_number, v.kind) for v in verdicts] == [(1, "text"), (2, "no_text"), (3, "blank"), (4, "outlined")]


@pytest.mark.parametrize(
    ("content", "kinds"),
    [
        (lambda: scan_pdf([SCAN_LINES, SCAN_LINES]), ["no_text", "no_text"]),
        (lambda: text_pdf(pages=2), ["text", "text"]),
        (lambda: text_pdf_with([FRENCH[:90], FRENCH[90:180]]), ["text"]),
        (lambda: text_pdf_with([JAPANESE[:30], JAPANESE[30:60]], font="HeiseiMin-W3"), ["text"]),
        (lambda: text_pdf_with(SCAN_LINES, invisible=True, over_scan=True), ["text"]),
        (lambda: text_pdf_with(["@#%&*!^~ ;:/\\|<>{}[] " * 4] * 6, invisible=True, over_scan=True), ["broken_invisible"]),
        (lambda: text_pdf_with(["Ã©tÃ© Ã  la cafÃ©tÃ©ria aujourdâ€™hui, trÃ¨s agrÃ©able"] * 4), ["broken_visible"]),
    ],
    ids=["scan", "english", "french", "japanese-cid", "good-ocr-layer", "bad-ocr-layer", "mojibake"],
)
def test_real_pages(content: object, kinds: list[str]) -> None:
    assert [v.kind for v in classify_pages(content())] == kinds  # type: ignore[operator]


def test_only_the_pages_asked_for_are_judged() -> None:
    assert [v.page_number for v in classify_pages(mixed_pdf(), [2, 4, 9])] == [2, 4]


def test_a_text_page_records_its_script_in_any_language() -> None:
    from app.modules.ocr.detector import dominant_script

    assert (dominant_script(FRENCH), dominant_script(JAPANESE), dominant_script("short")) == ("LATIN", "CJK", None)
    assert dominant_script("Сертификат калибровки прибора давления выдан лабораторией") == "CYRILLIC"
    assert [v.script for v in classify_pages(text_pdf_with([JAPANESE[:30], JAPANESE[30:60]], font="HeiseiMin-W3"))] == ["CJK"]
    assert [v.script for v in classify_pages(mixed_pdf())] == ["LATIN", None, None, None]


@pytest.mark.parametrize("depth", [0, 3, 4, 5, 8, 20])
def test_a_picture_nested_in_forms_is_read_however_deep(depth: int) -> None:
    """pdfium itself stops nesting at 40 levels; the detector looks as deep as pdfium loaded."""
    from tests.unit.modules.ocr.samples import nested_image_pdf

    assert classify_pages(nested_image_pdf(depth))[0].kind == "no_text"


def test_a_form_that_draws_itself_ends() -> None:
    from tests.unit.modules.ocr.samples import cyclic_form_pdf

    assert classify_pages(cyclic_form_pdf())[0].kind in ("blank", "no_text")


# --- Legacy Hindi fonts as their layers really read ---------------------------------------------------------------

DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
REAL_KRUTI = [to_kruti(line).translate(DIGITS) for line in KRUTI_SOURCE]


@pytest.mark.parametrize("seed", range(77070500, 77070540))
def test_a_page_of_kruti_dev_text_as_the_font_encodes_it_is_a_legacy_font_layer(seed: int) -> None:
    """Half forms (D R L U ...), the i sign before its cluster, reph Z and rakar z: a real layer rarely writes "~"."""
    rng = random.Random(seed)
    page = "\n".join(rng.sample(REAL_KRUTI, rng.randint(6, 12)))
    assert garbage_reason(page) == "legacy_font", page


def test_a_unicode_hindi_page_with_a_few_kruti_lines_is_caught() -> None:
    """A PDF whose ToUnicode map is broken for one font only: most lines Unicode Hindi, a few Kruti codes."""
    page = "\n".join([*KRUTI_SOURCE[:8], REAL_KRUTI[8], *KRUTI_SOURCE[9:16], REAL_KRUTI[16]])
    assert garbage_reason(page) == "legacy_font"


def test_a_layer_alternating_kruti_and_unicode_hindi_lines_is_caught() -> None:
    page = "\n".join(line if i % 2 else REAL_KRUTI[i] for i, line in enumerate(KRUTI_SOURCE))
    assert garbage_reason(page) is not None


NOT_LEGACY = {
    "vietnamese": "Tôi là người Việt Nam và tôi đã học ở trường đại học được ba năm. Chúng tôi có một cuộc họp vào "
                  "thứ hai để bàn về kế hoạch của công ty trong năm tới. Những người tham dự đều đồng ý với đề xuất.",
    "welsh": "Mae'r cwm yn dawel heddiw ac mae'r dwr yn llifo'n gyflym trwy'r cwm. Roedd y crwth yn hen offeryn ac "
             "mae cwrw lleol yn boblogaidd yn y dref. Bydd y gwlad yn dathlu yfory gyda chân a dawns.",
    "czech": "Vlk šel přes krk hory a smrt byla blízko. Prst mu krvácel, ale čtvrt hodiny šel dál. Strč prst skrz "
             "krk a vrť jím. Smrž roste v lese a vlk vrčí na srnu u trhu.",
    "lost_ligatures": "The of ce con rmed that the nal  gures for the scal year are suf cient. We re ect on the "
                      "ef cient work ow and the af liated sta  who signed the  le. Speci c de nitions follow.",
    "semicolon_list": "Items: bolts;nuts;washers;screws Units: pcs;kg;ml;mm Codes: Rd;St;Pvt;Ltd;Bldg Dept: HR;IT;PR;"
                      "Ops Status: ok;pending;failed;done Tags: alpha;beta;gamma;delta",
    "shell_backticks": "cd /tmp && ls -la; for f in `ls *.txt`; do grep -n foo $f; done\nx=`pwd`;cd $x;rm -rf bld\n"
                       "mkdir -p dst && cp src/*.c dst/;make -j4 CC=gcc;strip bin/prg\nchmod 755 bin/prg;ls bin",
    # A listing whose commands are joined by ";" was read as a legacy layer by the earlier rule.
    "shell_joined": "x=`pwd`;cd bld;ls -l\ncd src;mkdir -p obj;cc -c m.c;mv m.o obj\nfor d in lib bin;do cp -r $d dst;done\n"
                    "cd ..;tar czf pkg.tgz dst;rm -rf dst\nls|wc -l;df -h /;du -sh .\nexport PS1='$ ';cd ~;pwd\n"
                    "grep -rn TODO src|sort|uniq -c|sort -rn",
    "tex_german": 'Die Gr"o"se der T"ur ist f"ur den M"uller zu klein. Er sagte: "Sch"on!" und ging nach '
                  'Hause. Das Stra"senfest war gro"s und die K"uche roch gut.',
    "unicode_hindi": "\n".join(KRUTI_SOURCE),
    "hinglish": "Office timing kya hai? Meeting kal 10 baje hai. Report jaldi bhejo. Sab theek hai, chinta mat karo. "
                "Kal se nayi policy lagu hogi aur sabko email mil jayega.",
    "c_listing": "#include <stdio.h>\nstatic int nfd = 0;\nint main(int argc, char **argv) {\n  if (argc < 2) return 1;\n"
                 "  for (int i = 0; i < argc; i++) printf(\"%s\\n\", argv[i]);\n  fd_set rfds; FD_ZERO(&rfds);\n"
                 "  struct timeval tv = {5, 0};\n  return select(nfd + 1, &rfds, NULL, NULL, &tv);\n}",
    "javascript": "const btnEl = document.getElementById('btn');\nbtnEl.addEventListener('click', () => {\n"
                  "  const { x, y } = getXY(evt);\n  ctx.fillRect(x, y, w, h); ctx.strokeStyle = '#fff';\n});\n"
                  "fetch(url).then(r => r.json()).then(d => setState({ rows: d.rows, nxt: d.nxt }));",
    # Lines measured as the only hits in 1.2 million lines of code: "fd" and "ds" are also Kruti's कि and के.
    "python_assignments": 'fd = workspace.add_file("F0ROT", "rot.txt", content, mimetype="text/plain", filetype="text")\n'
                          'fd = workspace.add_file("F0SCHED", "sched.txt", content, mimetype="text/plain")\n'
                          'ds = FakeDataSource([SnowflakeResponse(success=False, error="reset"), ok(**body([]))])',
    "abbreviations": "PwC, KPMG and EY audit HDFC; the RBI and SEBI rules: KYC, AML, CFT, NBFC, FDI, GST, TDS, PAN.\n"
                     "Contact: Mr. J. K. Shrm, Dr. B. N. Vrm, Smt. R. Grg, HQ: Rm 12, Bldg 4, Sctr 17, Chndgrh",
}


@pytest.mark.parametrize("name", sorted(NOT_LEGACY))
def test_other_languages_code_and_shell_listings_are_not_a_legacy_font(name: str) -> None:
    assert garbage_reason(NOT_LEGACY[name]) != "legacy_font", NOT_LEGACY[name]


def test_a_page_drawn_in_a_font_named_for_a_legacy_hindi_font_is_read_from_its_image() -> None:
    """The font's name settles it, whatever its codes read as: every letter drawn in Kruti Dev is Devanagari."""
    words = ["Office timing and the hall booking details", "Please bring the receipt to the counter"]
    plain = text_pdf_with(words)
    kruti = plain.replace(b"/Helvetica", b"/KrutiDev0")  # same length: the file's offsets stay right

    assert [(v.kind, v.reason) for v in classify_pages(plain)] == [("text", "text_layer")]
    assert [(v.kind, v.reason) for v in classify_pages(kruti)] == [("broken_visible", "legacy_font")]


def test_a_short_heading_in_a_legacy_hindi_font_is_a_broken_layer() -> None:
    """Seven letters in Kruti Dev: too few for the text checks, but the font draws only Hindi codes."""
    kruti = text_pdf_with(["Hkkjr ds"]).replace(b"/Helvetica", b"/KrutiDev0")

    assert [(v.kind, v.reason) for v in classify_pages(kruti)] == [("broken_visible", "legacy_font")]


def test_english_identifiers_in_a_devanagari_font_keep_their_layer() -> None:
    pdf = text_pdf_with(["File names use my_file, new_file, and old_file."]).replace(b"/Helvetica", b"/Mangal-Rg")

    assert [(v.kind, v.reason) for v in classify_pages(pdf)] == [("text", "text_layer")]


# A Unicode Devanagari font's glyphs read through a ToUnicode map rewritten to legacy codes (measured on the eval
# kit's simulated pages): no known code table, but Latin letters drawn in a Devanagari font that are not words.
REWRITTEN = [
    "x~jk#e ia&pk#;r dh+ cS-Bdh e/ia0;ty dh+ lel~;# iaj pkpk#6gqbZ6",
    "_.k dh+ dfdhl~r le; iaj u pk=dh#u0iaj na&M yxk#;# t#,xk#",
    "ia;#6o`j.k l&jd~\"k.k dh0 yfy, o`Hd~\"k#jRia.k vHkfN;#u pky#;# t#,xk#",
    "miaNRd~r# yfUdh#;r dfuo`#j.k dh/n~j e/viauP yfUdh#;r nat6dhj#,C",
]


def test_latin_letters_a_devanagari_font_draws_as_non_words_are_a_broken_layer() -> None:
    english = ["Office timing and the hall booking details", "Please bring the receipt to the counter"]

    def in_devanagari_font(lines: list[str]) -> bytes:
        return text_pdf_with(lines).replace(b"/Helvetica", b"/Mangal-Rg")  # same length: offsets stay right

    assert [(v.kind, v.reason) for v in classify_pages(in_devanagari_font(REWRITTEN))] == [
        ("broken_visible", "legacy_font")
    ]
    # English set in the same font (a bilingual document's one font) reads as words: kept.
    assert [(v.kind, v.reason) for v in classify_pages(in_devanagari_font(english))] == [("text", "text_layer")]


# English typeset in a Devanagari font (bilingual offices do): invoices and reference blocks are full of IDs and
# abbreviations without vowels, and must keep their exact layer.
INVOICE = ["TAX INVOICE  GSTIN 09AAACN1234F1Z5  PAN BQRPV4821K", "Inv No. 4471  Dt 12/03/2026  PO No. PO-8812",
           "Sl  Item  HSN  Qty  Unit  Rate  Amt", "1  MS Pipe 25mm  7306  12  Nos  145.00  1740.00",
           "2  GI Elbow 25mm  7307  24  Pcs  38.50  924.00", "CGST 9%  SGST 9%  Rnd Off  Net Amt",
           "Bank: SBI  A/c 30012345678  IFSC SBIN0004521", "Regd Off: Plot 12, MIDC Rd, Nr Bus Stn, Pune 411019",
           "Ph 020-2234567  Fax 020-2234568  www.xyz.in"]
REFERENCE = ["Ref No: NRWB/ADM/2026/0412  Dt 03/12/2026", "Encl: Annex A, B, C  CC: DM, SDM, BDO, CDO",
             "Sub: Pymt of dues  Ref: Ltr No. 112/Accts/2026", "Sd/-  (R K Sharma)  Dy Secy  Fin Dept"]
SHELL = ["cd ds && ls -l ds/ | grep fd", "cp -r ds dk && rm -rf bld", "mv ds dh; ls dh | wc -l",
         "tar czf ds.tgz ds dh dk"]


@pytest.mark.parametrize(("lines", "font"), [(INVOICE, b"/Mangal-Rg"), (REFERENCE, b"/Kokila-Bd"), (SHELL, b"/Helvetica")],
                         ids=["invoice-in-mangal", "reference-block-in-kokila", "shell-with-ds-dk-dh"])
def test_english_ids_and_listings_keep_their_exact_layer(lines: list[str], font: bytes) -> None:
    pdf = text_pdf_with(lines).replace(b"/Helvetica", font)  # same length: offsets stay right

    assert [(v.kind, v.reason) for v in classify_pages(pdf)] == [("text", "text_layer")]


def test_a_flagless_command_beside_one_english_line_keeps_its_layer() -> None:
    """One legacy line among two is enough for a page, so this command is checked on its own: no flag, no slash, but
    a command and a file name, and the page keeps its layer. A Kruti line beside the same English line still does not."""
    english = "The archive contains three directories"
    assert garbage_reason("\n".join(["tar czf ds.tgz ds dh dk", english])) is None
    assert garbage_reason("\n".join([REAL_KRUTI[0], english])) == "legacy_font"


def test_one_kruti_line_is_enough_on_a_two_line_page_but_not_among_three() -> None:
    kruti, english = REAL_KRUTI[0], "The office opens at ten and closes at five on weekdays"
    assert garbage_reason("\n".join([kruti, english])) == "legacy_font"
    assert garbage_reason("\n".join([kruti, english, english])) is None
