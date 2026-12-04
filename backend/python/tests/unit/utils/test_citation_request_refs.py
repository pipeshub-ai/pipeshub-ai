"""`rewrite_request_refs`: what a request-scoped citation ref becomes once the
text carrying it outlives the request (CE-15)."""

from __future__ import annotations

import re

from app.utils.citations import (
    EARLIER_TURN_REF,
    carry_request_refs,
    request_refs_in,
    rewrite_request_refs,
)

_REF_TOKEN = re.compile(r"ref\d+")
_MAP = {"ref1": "https://app/record/ONE/preview", "ref12": "https://app/record/TWELVE/preview"}


class TestRewriteRequestRefs:
    def test_expands_every_form_a_tool_writes(self) -> None:
        refs = {"ref1": "https://a.example/x", "ref2": "https://app/record/R/preview#blockIndex=2"}
        text = "[ref1] a\n[3|ref2] b\nurl/Citation ID: https://ref1.xyz\n* Citation ID for summary: ref2"

        out, expanded, unresolved = rewrite_request_refs(text, refs)

        assert out == (
            "[https://a.example/x] a\n[3|https://app/record/R/preview#blockIndex=2] b\n"
            "url/Citation ID: https://a.example/x\n"
            "* Citation ID for summary: https://app/record/R/preview#blockIndex=2"
        )
        assert (expanded, unresolved) == (4, 0)

    def test_leaves_words_paths_and_ids_that_only_contain_ref_alone(self) -> None:
        text = "xref12 https://git.example/ref12/x ref-12 refs refund ref12abc id=ref12"

        assert rewrite_request_refs(text, {"ref12": "https://wrong.example"}) == (text, 0, 0)

    def test_a_ref_no_mapping_knows_is_made_uncitable(self) -> None:
        out, expanded, unresolved = rewrite_request_refs("see [ref7] and https://ref8.xyz", None)

        assert _REF_TOKEN.search(out) is None
        assert (expanded, unresolved) == (0, 2)

    def test_a_ref_cut_by_a_preview_cap_is_never_read_as_a_shorter_ref(self) -> None:
        refs = {"ref1": "https://wrong.example/1"}
        text = "a [ref1… [truncated: 9000 chars total]\nb https://ref1.x… [truncated, 1200 of 4000 chars]"

        out, expanded, unresolved = rewrite_request_refs(text, refs)

        assert "wrong.example" not in out
        assert _REF_TOKEN.search(out) is None
        assert (expanded, unresolved) == (0, 2)

    def test_only_a_whole_tiny_url_is_rewritten(self) -> None:
        """A tiny URL followed by more host or path is a different URL; rewriting its prefix
        would splice a record URL into it."""
        for text in ("see https://ref1.xyz.evil now", "https://ref1.xyz/path", "ref1.xyz.evil"):
            assert rewrite_request_refs(text, _MAP) == (text, 0, 0)

    def test_a_ref_without_its_scheme_is_rewritten_whole(self) -> None:
        assert rewrite_request_refs("source: ref1.xyz", _MAP) == (f"source: {_MAP['ref1']}", 1, 0)

    def test_sentence_punctuation_may_follow_a_ref(self) -> None:
        text, expanded, _ = rewrite_request_refs("cite https://ref1.xyz. Or ref12, or (ref1).", _MAP)
        assert text == f"cite {_MAP['ref1']}. Or {_MAP['ref12']}, or ({_MAP['ref1']})."
        assert expanded == 3

    def test_a_tiny_url_inside_a_longer_url_is_left_alone(self) -> None:
        for text in ("https://example.com/redirect?next=https://ref1.xyz", "https://a.example/#https://ref1.xyz"):
            assert rewrite_request_refs(text, _MAP) == (text, 0, 0)
        assert rewrite_request_refs('see "https://ref1.xyz"', _MAP)[0] == f'see "{_MAP["ref1"]}"'


class _Mint:
    """A later request's refs: one per URL, numbered on from the ones it has."""

    def __init__(self, *taken: str) -> None:
        self.refs: dict[str, str] = {}
        for url in taken:
            self(url)

    def __call__(self, url: str) -> str:
        return self.refs.setdefault(url, f"ref{len(self.refs) + 1}")


class TestCarryRequestRefs:
    """`carry_request_refs`: a turn kept for the request that answers its card, put back there, keeps each ref pointing
    at the source it stood for. That request numbers its own refs afresh: its ref1 is another source."""

    def test_each_ref_becomes_this_requests_ref_for_its_url_written_as_it_was(self) -> None:
        mint = _Mint("https://en.example/page#b1")
        earlier = {"ref1": "https://app/record/R/preview#blockIndex=2", "ref2": "https://a.example/x"}
        text = "[ref1] owner\n[3|ref2] b\nurl/Citation ID: https://ref2.xyz\n[source](ref1) and ref2.xyz, (ref1)."

        out = carry_request_refs(text, earlier, mint)

        assert out == "[ref2] owner\n[3|ref3] b\nurl/Citation ID: https://ref3.xyz\n[source](ref2) and ref3.xyz, (ref2)."
        assert mint.refs == {"https://en.example/page#b1": "ref1", earlier["ref1"]: "ref2", earlier["ref2"]: "ref3"}

    def test_a_ref_the_earlier_request_did_not_name_or_one_a_cap_cut_is_made_uncitable(self) -> None:
        mint = _Mint()

        out = carry_request_refs("see [ref7], https://ref8.xyz and [ref1… [truncated]", {"ref1": "https://a.example/x"}, mint)

        assert out == f"see [{EARLIER_TURN_REF}], {EARLIER_TURN_REF} and [{EARLIER_TURN_REF}… [truncated]"
        assert mint.refs == {}

    def test_leaves_words_paths_and_ids_that_only_contain_ref_alone(self) -> None:
        text = "xref12 https://git.example/ref12/x ref-12 refs refund ref12abc id=ref12 https://ref12.xyz/path"

        assert carry_request_refs(text, {"ref12": "https://wrong.example"}, _Mint()) == text


def test_the_refs_a_text_carries_not_counting_one_a_cap_cut() -> None:
    text = "[ref1] a, https://ref2.xyz, [3|ref12] b, (ref2), ref4… cut, xref5, id=ref6"

    assert request_refs_in(text) == {"ref1", "ref2", "ref12"}
