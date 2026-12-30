"""Web citations a model writes without ``https://``.

A web result reaches the model as ``url/Citation ID: https://ref5.xyz``. Models often copy the ID without its
scheme: ``[NIAID](ref5.xyz)``. The answer pipeline read only the full form, so those links were left in the answer
as links to nowhere. A real one must become its numbered link; one no result minted must go, its text kept.
"""

import pytest

from app.harness.engines.engine_citations import (
    ReadRecord,
    ReadRecords,
    rewrite_engine_citations,
)
from app.utils.citations import (
    _add_tiny_url_scheme,
    normalize_citations_and_chunks,
    normalize_citations_and_chunks_for_agent,
    normalize_malformed_citations,
)
from tests.support.cpu_budget import thread_cpu

NIAID = "https://www.niaid.nih.gov/diseases-conditions/tuberculosis-treatment"
PUBMED = "https://pubmed.ncbi.nlm.nih.gov/36126008/"
REAL_1 = "ref1"
REAL_2 = "ref2"
NEVER_MINTED = "ref9"

ROWS = [
    {"url": NIAID, "content": "TB treatment takes four to nine months.", "org_id": ""},
    {"url": PUBMED, "content": "About 1.25 million people died from TB.", "org_id": ""},
]
REF_TO_URL = {REAL_1: NIAID, REAL_2: PUBMED}

NORMALIZERS = pytest.mark.parametrize(
    "normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent]
)


def _run(normalize, answer: str) -> tuple[str, list[dict]]:
    return normalize(answer, [], records=[], ref_to_url=REF_TO_URL, web_records=ROWS)


def _no_dead_ref(text: str) -> None:
    assert ".xyz" not in text, text
    assert "](ref" not in text, text


@NORMALIZERS
def test_a_real_result_cited_without_its_scheme_becomes_its_link(normalize) -> None:
    text, cites = _run(normalize, f"Treatment takes months [NIAID]({REAL_1}.xyz).")
    assert text == f"Treatment takes months (NIAID) [1]({NIAID})."
    assert [c["citationType"] for c in cites] == ["web|url"]


@NORMALIZERS
def test_real_citations_stay_and_an_invented_one_goes(normalize) -> None:
    answer = (
        f"Take the medicines exactly as prescribed [NIAID]({REAL_1}.xyz). "
        f"About 1.25 million people died [PubMed/NIH]({REAL_2}.xyz). "
        f"Vaccination is recommended [vaccine guidance]({NEVER_MINTED}.xyz)."
    )
    text, cites = _run(normalize, answer)
    assert f"(NIAID) [1]({NIAID})" in text
    assert f"(PubMed/NIH) [2]({PUBMED})" in text
    assert "Vaccination is recommended vaccine guidance." in text
    assert len(cites) == 2
    _no_dead_ref(text)


@NORMALIZERS
@pytest.mark.parametrize("target", [f"{NEVER_MINTED}.xyz", f"{NEVER_MINTED}.xyz/", f"//{NEVER_MINTED}.xyz"])
def test_an_invented_ref_without_a_scheme_goes_and_its_text_stays(normalize, target: str) -> None:
    text, cites = _run(normalize, f"Deaths fell [the report]({target}).")
    assert text == "Deaths fell the report."
    assert cites == []


@NORMALIZERS
@pytest.mark.parametrize(
    "target",
    [
        f"{REAL_1}.xyz/",  # trailing slash
        f"//{REAL_1}.xyz",  # protocol-relative
        f"http://{REAL_1}.xyz",  # the full form still resolves
        f"https://{REAL_1}.xyz",
        f"<{REAL_1}.xyz>",  # wrapped
        f"[{REAL_1}.xyz]",
    ],
)
def test_every_way_of_writing_a_real_ref_resolves(normalize, target: str) -> None:
    text, cites = _run(normalize, f"Treatment takes months [source]({target}).")
    assert text == f"Treatment takes months [1]({NIAID})."
    assert len(cites) == 1


@NORMALIZERS
def test_two_refs_in_one_link_without_a_scheme_become_two_links(normalize) -> None:
    text, cites = _run(normalize, f"Both agree [source]({REAL_1}.xyz, {REAL_2}.xyz).")
    assert text == f"Both agree [1]({NIAID}) [2]({PUBMED})."
    assert len(cites) == 2


@NORMALIZERS
@pytest.mark.parametrize(
    "answer",
    [
        f"Both agree {REAL_1}.xyz,{REAL_2}.xyz.",
        f"Both agree https://{REAL_1}.xyz,{REAL_2}.xyz.",
        f"Both agree [source](//{REAL_1}.xyz),{REAL_2}.xyz.",
        f"Both agree {REAL_1},{REAL_2}.xyz.",
        f"Both agree {REAL_1}.xyz/,{REAL_2}.xyz.",
    ],
)
def test_a_list_of_refs_without_spaces_is_read_whole(normalize, answer: str) -> None:
    text, cites = _run(normalize, answer)
    assert text == f"Both agree [1]({NIAID}),[2]({PUBMED})."
    assert len(cites) == 2


@NORMALIZERS
@pytest.mark.parametrize(
    "targets",
    [
        "//{0}.xyz, {1}", "{0}.xyz, [source]({1}.xyz)", "<//{0}.xyz>, <//{1}.xyz>",
        "{0},{1}.xyz", "{0}.xyz/,{1}.xyz", "https://{0}.xyz/;{1}.xyz", "{0}.xyz,{1}",
    ],
)
def test_refs_written_in_different_ways_in_one_link_all_resolve(normalize, targets: str) -> None:
    text, cites = _run(normalize, f"Both agree [source]({targets.format(REAL_1, REAL_2)}).")
    assert f"[1]({NIAID}) [2]({PUBMED})" in text
    assert len(cites) == 2
    _no_dead_ref(text)


def test_a_page_listed_beside_a_ref_stays() -> None:
    assert (
        normalize_malformed_citations(f"[NIAID]({REAL_1}.xyz, https://example.com/tb)")
        == f"[NIAID](https://{REAL_1}.xyz) [source](https://example.com/tb)"
    )


@NORMALIZERS
@pytest.mark.parametrize("words", ["{}.xyz", "//{}.xyz", "https://{}.xyz"])
@pytest.mark.parametrize("target", ["{}.xyz", "//{}.xyz", "https://{}.xyz"])
def test_a_ref_as_a_links_words_does_not_stay_in_the_sentence(normalize, words: str, target: str) -> None:
    text, _ = _run(normalize, f"Months [{words.format(REAL_1)}]({target.format(REAL_1)}).")
    assert text == f"Months [1]({NIAID})."
    text, _ = _run(normalize, f"Months [{words.format(NEVER_MINTED)}]({target.format(NEVER_MINTED)}) in all.")
    assert "ref" not in text


@NORMALIZERS
def test_a_bare_ref_in_the_prose_becomes_a_citation_with_no_stray_suffix(normalize) -> None:
    # Before, ``\bref…\b`` wrapped the ref alone and left ``.xyz`` behind: ``[1](url).xyz``.
    answer = "Treatment takes months ({real}.xyz). Deaths: {dead}.xyz."
    text, cites = _run(normalize, answer.format(real=REAL_1, dead=NEVER_MINTED))
    assert text.startswith(f"Treatment takes months ([1]({NIAID})). Deaths:")
    assert len(cites) == 1
    _no_dead_ref(text)
    # Exactly what the same answer gives with the scheme written out.
    full = answer.format(real=f"https://{REAL_1}", dead=f"https://{NEVER_MINTED}")
    assert (text, cites) == _run(normalize, full)


@NORMALIZERS
@pytest.mark.parametrize("scheme", ["", "https://"])
def test_a_bracketed_tiny_url_in_the_prose_becomes_one_citation(normalize, scheme: str) -> None:
    # Before, ``[https://ref1.xyz]`` came out as ``[source [1](url)]``: the bracket pass read only ``[refN]``.
    text, cites = _run(normalize, f"Treatment takes months [{scheme}{REAL_1}.xyz].")
    assert text == f"Treatment takes months [1]({NIAID})."
    assert len(cites) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Read [the terms](https://refunds.xyz) first.",  # a site anyone can own: not the minted shape
        "Read [the terms](refunds.xyz) first.",
        "See https://docs.example.com/ref1.xyz for the path.",  # inside a path
        "See docs.ref1.xyz, a subdomain.",  # inside a longer host
        "See xref1.xyz, part of a word.",
        "See ref1.xyz.example.com, a longer host.",
        "See ref1.xyzabc, another name.",
        "See ref1.xyz/path, a path below it.",
        "The redirect went to https://ref1.xyz already.",
        "Ask for ?next=ref1.xyz in a query.",
        "Ask for ?ids=a,ref1.xyz or ?ids=a;ref1.xyz in a query.",
        "See https://example.com/?ids=a,ref1.xyz and https://example.com/?q=(ref1.xyz) too.",
        "See ref1.xyz?a=b and ref1.xyz#part, addresses of their own.",
        # The full form, too, only as a whole URL.
        "See https://ref1.xyz.example.com now.",
        "See https://ref1.xyz/path now.",
        # An ordinary link keeps its target and its words.
        "Read [the terms](https://example.com/?ids=a,ref1.xyz) first.",
        "Read [the terms](https://example.com/?ids=a;ref1.xyz) first.",
        "Read [the terms](/list?ids=a,ref1.xyz) first.",
        "Read [the terms](docs/a,ref1.xyz) first.",
        'Read [the terms](https://example.com "about ref1.xyz") first.',
        "Read [the terms](https://example.com 'ref1.xyz') first.",
        "Read [the terms](https://example.com (ref1.xyz)) first.",
        "Read [the terms](/list?ids=ref9.xyz,ref1.xyz) first.",
        "Read [the terms](/list?ids=ref9,ref1.xyz) first.",
        "Read [ref1.xyz](https://example.com) first.",
        "Read [what ref1.xyz says](https://example.com) first.",
        # With a scheme these would leave for another site, and the citation check would want a source for them.
        "Read [the terms](ref1.xyz?a=b) first.",
        "Read [the terms](//ref1.xyz#part) first.",
        "Read [the terms](//ref1.xyz/path) first.",
    ],
)
def test_text_that_is_not_a_scheme_less_ref_is_left_alone(text: str) -> None:
    before = text
    after = normalize_malformed_citations(text)
    # Only the bare-ref wrapping the full form always had may apply; no ``https://`` is added inside anything.
    assert after.replace("[source](https://ref1.xyz)", "https://ref1.xyz") == before


def test_an_engine_answer_citing_a_read_ref_without_a_scheme_keeps_it() -> None:
    read = ReadRecords((ReadRecord(refs=(REAL_1,)),))
    out = rewrite_engine_citations(f"Treatment takes months [NIAID]({REAL_1}.xyz). Invented [x]({NEVER_MINTED}.xyz).", read)
    assert f"[NIAID]({REAL_1})" in out.text
    assert out.text.endswith("Invented x.")
    assert (out.kept, out.dropped) == (1, 1)


@pytest.mark.parametrize(
    "unit",
    [
        "//ref1.xyz", "ref1.xyz,", "ref" + "1" * 40 + ".xy ", "[", "(", "[x](", "[x](ref1.xyz ", "[a[b](",
        "https://", "(https://a", "[https://a", "https://a ",
    ],
)
def test_the_scheme_pass_does_not_rescan_hostile_input(unit: str) -> None:
    hostile = unit * (60_000 // len(unit))
    with thread_cpu() as cpu:
        _add_tiny_url_scheme(hostile)
        _add_tiny_url_scheme(f"[x]({hostile} zz)")
    assert cpu.seconds < 2.0  # milliseconds; minutes if a pattern rescans the text from every start
