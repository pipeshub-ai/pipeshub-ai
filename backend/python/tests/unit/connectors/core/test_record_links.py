"""The forms a pasted web address can take, and the record addresses they name."""

import time

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.base.data_processor.record_links import (
    MAX_ISSUE_KEYS,
    MAX_LINKED_URLS,
    MAX_MARKDOWN_CHARS,
    addresses_linking_to,
    canonical_address,
    link_target,
    markdown_prose,
    mentions_in,
    related_for_urls,
)
from app.models.entities import RecordType

PR = "https://github.com/acme/api/pull/3081"
JIRA = "https://acme.atlassian.net/browse/PA-1718"
PAGE = "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Release+plan"


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


class TestLinkTarget:
    @pytest.mark.parametrize("pasted", [
        PR,
        PR + "/",
        PR + "/files",
        PR + "/files#diff-abc",
        PR + "#issuecomment-123",
        PR + "?w=1",
        "<" + PR + ">",
        PR + ").",
    ])
    def test_pull_request_forms_name_the_pull_request(self, pasted) -> None:
        target = link_target(pasted.strip("<>"))
        assert target.url == PR
        assert target.candidates[0] == PR
        assert target.record_type is RecordType.PULL_REQUEST

    def test_issue_address_also_looks_up_the_pull_request_form(self) -> None:
        # GitHub serves a pull request at /issues/N too.
        target = link_target("https://github.com/acme/api/issues/3081")
        assert target.candidates == (
            "https://github.com/acme/api/issues/3081",
            "https://github.com/acme/api/pull/3081",
        )
        assert target.record_type is RecordType.TICKET

    @pytest.mark.parametrize("pasted", [
        JIRA,
        JIRA + "?focusedCommentId=10001",
        JIRA + "?atlOrigin=eyJpIjoi",
        JIRA + "/",
        JIRA + "#comment",
    ])
    def test_jira_forms_name_the_issue(self, pasted) -> None:
        target = link_target(pasted)
        assert target.url == JIRA
        assert target.candidates == (JIRA,)
        assert target.record_type is RecordType.TICKET

    def test_jira_server_under_a_path_keeps_the_path(self) -> None:
        target = link_target("https://jira.corp.example/jira/browse/OPS-9?x=1")
        assert target.url == "https://jira.corp.example/jira/browse/OPS-9"

    def test_confluence_page_is_looked_up_with_and_without_its_title(self) -> None:
        target = link_target(PAGE + "?focusedCommentId=1")
        assert target.url == "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345"
        assert target.candidates == (PAGE, target.url)
        assert target.record_type is RecordType.CONFLUENCE_PAGE

    def test_other_address_drops_fragment_and_tracking(self) -> None:
        target = link_target("https://docs.example.com/guide?utm_source=slack#install")
        assert target.url == "https://docs.example.com/guide"
        assert "https://docs.example.com/guide?utm_source=slack" in target.candidates
        assert "https://docs.example.com/guide/" in target.candidates

    def test_credentials_in_the_address_are_dropped(self) -> None:
        target = link_target("https://user:secret@github.com/acme/api/pull/1")
        assert "secret" not in target.url
        assert all("secret" not in c for c in target.candidates)

    @pytest.mark.parametrize("value", ["", "not a url", "mailto:a@b.com", "ftp://x.example/f"])
    def test_not_a_web_address(self, value) -> None:
        assert link_target(value) is None


class TestGitHubShapeOnlyOnGitHub:
    def test_another_sites_issues_path_is_an_ordinary_address(self) -> None:
        target = link_target("https://docs.example.com/api/v1/issues/42/details")
        assert target.url == "https://docs.example.com/api/v1/issues/42/details"
        assert target.record_type is RecordType.WEBPAGE

    def test_enterprise_server_named_for_github(self) -> None:
        target = link_target("https://github.corp.example/acme/api/pull/7/files")
        assert target.url == "https://github.corp.example/acme/api/pull/7"


class TestAddressesLinkingTo:
    @pytest.mark.parametrize("pasted", [
        JIRA + "?focusedCommentId=10001",
        JIRA + "?atlOrigin=eyJpIjoi",
        JIRA + "#comment",
    ])
    def test_a_link_record_for_any_paste_of_the_issue_is_found(self, pasted: str) -> None:
        # A link record stores the canonical form of its paste.
        assert canonical_address(pasted) in addresses_linking_to(JIRA)

    @pytest.mark.parametrize("pasted", [PR + "/files#diff-1", PR + "?w=1", "https://github.com/acme/api/issues/3081"])
    def test_a_link_record_for_any_paste_of_the_pull_request_is_found(self, pasted: str) -> None:
        assert canonical_address(pasted) in addresses_linking_to(PR)

    def test_page_retitled_since_the_paste(self) -> None:
        pasted = "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Old+title"
        assert canonical_address(pasted) in addresses_linking_to(PAGE)


    def test_pull_request_includes_its_tabs(self) -> None:
        forms = addresses_linking_to(PR)
        assert PR in forms
        assert PR + "/" in forms
        assert PR + "/files" in forms

    def test_page_includes_the_stored_title_form_and_the_bare_page(self) -> None:
        forms = addresses_linking_to(PAGE)
        assert PAGE in forms
        assert "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345" in forms

    def test_no_address(self) -> None:
        assert addresses_linking_to(None) == ()
        assert addresses_linking_to("") == ()


class TestRelatedForUrls:
    def test_one_entry_per_address_named_by_address(self) -> None:
        related = related_for_urls([PR, PR + "/files", JIRA, "not a url"])
        assert [r.external_record_id for r in related] == [PR, JIRA]
        assert related[0].weburl == PR
        assert related[0].relation_type is RecordRelations.LINKED_TO

    def test_capped(self) -> None:
        urls = [f"https://github.com/acme/api/pull/{n}" for n in range(MAX_LINKED_URLS + 10)]
        assert len(related_for_urls(urls)) == MAX_LINKED_URLS


class TestMentionsIn:
    def test_pull_request_title_and_markdown_body(self) -> None:
        related = mentions_in(
            "PA-1844: fix the export",
            "Fixes [PA-1718](https://acme.atlassian.net/browse/PA-1718).\n"
            "Design: https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Plan\n"
            "Also touches PA-1844 and OPS-7.",
        )
        assert [r.weburl for r in related if r.weburl] == [
            "https://acme.atlassian.net/browse/PA-1718",
            "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Plan",
        ]
        # The link text "PA-1718" is a key too; both resolve to the same issue.
        assert [r.issue_key for r in related if r.issue_key] == ["PA-1844", "PA-1718", "OPS-7"]

    def test_key_inside_an_address_is_not_read_again(self) -> None:
        related = mentions_in("see https://acme.atlassian.net/browse/PA-1718")
        assert [r.issue_key for r in related if r.issue_key] == []

    def test_jira_description_document(self) -> None:
        adf = {"type": "doc", "content": [
            {"type": "paragraph", "content": [
                {"type": "text", "text": "Blocked by OPS-12, see "},
                {"type": "text", "text": "the PR", "marks": [
                    {"type": "link", "attrs": {"href": "https://github.com/acme/api/pull/3081"}},
                ]},
                {"type": "inlineCard", "attrs": {"url": "https://github.com/acme/api/pull/3100"}},
            ]},
        ]}
        related = mentions_in("Ship the export", adf)
        assert [r.weburl for r in related if r.weburl] == [
            "https://github.com/acme/api/pull/3081",
            "https://github.com/acme/api/pull/3100",
        ]
        assert [r.issue_key for r in related if r.issue_key] == ["OPS-12"]

    @pytest.mark.parametrize("text", ["utf-8", "UTF8", "A-1", "x-PA-1", "PA-0", "PA-1x"])
    def test_not_issue_keys(self, text: str) -> None:
        assert [r.issue_key for r in mentions_in(text) if r.issue_key] == []

    def test_nothing_in_empty_or_missing_bodies(self) -> None:
        assert mentions_in(None, "", {}, []) == []

    def test_keys_are_capped(self) -> None:
        text = " ".join(f"PA-{n}" for n in range(1, MAX_ISSUE_KEYS + 20))
        assert len(mentions_in(text)) == MAX_ISSUE_KEYS



class TestMarkdownProse:
    """What of a Markdown body is the author's prose: code and HTML comments carry pasted logs and the examples an
    issue template ships, which would link every issue opened from it."""

    def test_html_comment_is_dropped(self) -> None:
        body = "Steps\n<!-- e.g. https://github.com/acme/api/issues/1 or PROJ-123 -->\nSee OPS-7"
        assert mentions_in(markdown_prose(body)) == mentions_in("Steps\n \nSee OPS-7")

    @pytest.mark.parametrize("opening", ["<!--", "   <!--"])
    def test_an_unclosed_comment_that_opens_a_line_runs_to_the_end(self, opening: str) -> None:
        # An HTML block: GitHub renders nothing of the text after it.
        prose = markdown_prose(f"Fix OPS-7\n{opening} e.g. PROJ-123\nSee https://github.com/acme/api/issues/2")
        assert prose.strip() == "Fix OPS-7"

    @pytest.mark.parametrize("after", ["\n\nSee OPS-9", "\nSee OPS-9"])
    def test_an_unclosed_comment_in_a_quote_ends_with_the_quote(self, after: str) -> None:
        # The HTML block is inside the quote, which a line without the quote marker ends.
        prose = markdown_prose(f"> <!-- e.g. PROJ-123{after}")
        assert "PROJ-123" not in prose and "OPS-9" in prose

    def test_an_unclosed_comment_inside_a_line_is_text(self) -> None:
        # Not a comment on GitHub ("&lt;!--" is shown), so the mentions after it are the author's.
        prose = markdown_prose("Fix OPS-7 <!-- not closed\nSee OPS-9 https://github.com/acme/api/issues/2")
        assert "OPS-9" in prose and "issues/2" in prose

    def test_a_comment_marker_in_fenced_code_does_not_hide_the_text_after_the_fence(self) -> None:
        body = "Crash\n```html\n<!-- TODO: fix\n```\nRelated: https://github.com/acme/api/issues/12\nSee OPS-12"
        assert mentions_in(markdown_prose(body)) == mentions_in("Related: https://github.com/acme/api/issues/12\nSee OPS-12")

    def test_a_comment_marker_in_inline_code_does_not_hide_the_text_after_it(self) -> None:
        prose = markdown_prose("Starts with `<!--` and then OPS-9")
        assert "OPS-9" in prose and "<!--" not in prose

    def test_a_fence_inside_a_comment_is_part_of_the_comment(self) -> None:
        # The comment starts first, so its end decides: the fence marker inside it opens no code block.
        prose = markdown_prose("Intro\n<!--\n```\nPROJ-1\n-->\nafter OPS-9")
        assert "PROJ-1" not in prose and "OPS-9" in prose

    @pytest.mark.parametrize("fence", ["```", "~~~", "````"])
    def test_fenced_code_is_dropped(self, fence: str) -> None:
        body = f"Crash in OPS-7\n{fence}text\nERROR UTF-8 https://github.com/acme/api/issues/12\n{fence}\nafter"
        prose = markdown_prose(body)
        assert "issues/12" not in prose and "UTF-8" not in prose
        assert "OPS-7" in prose and "after" in prose

    def test_a_closed_fence_in_a_crlf_body_keeps_the_text_after_it(self) -> None:
        prose = markdown_prose("Crash\r\n```\r\nSHA-256\r\n```\r\nSee OPS-12 https://github.com/acme/api/issues/3")
        assert "SHA-256" not in prose
        assert "OPS-12" in prose and "issues/3" in prose

    def test_unclosed_fence_runs_to_the_end(self) -> None:
        assert "SHA-256" not in markdown_prose("OPS-7\n```\nSHA-256")

    def test_inline_code_is_dropped(self) -> None:
        prose = markdown_prose("Set `ISO-8601` dates, then ``a ` b https://x.example/y`` and OPS-7")
        assert "ISO-8601" not in prose and "x.example" not in prose and "OPS-7" in prose

    def test_a_fence_closes_only_on_its_own_character_with_nothing_after_it(self) -> None:
        prose = markdown_prose("```\nOPS-1\n```~~\nOPS-2\n```\nOPS-3")
        assert "OPS-1" not in prose and "OPS-2" not in prose and "OPS-3" in prose

    @pytest.mark.parametrize("body", ["- ~~~\n  PROJ-1\n  ~~~\nSee OPS-9", "> ~~~\n> PROJ-1\n> ~~~\n\nSee OPS-9"])
    def test_a_fence_inside_a_list_item_or_a_quote_is_code(self, body: str) -> None:
        prose = markdown_prose(body)
        assert "PROJ-1" not in prose and "OPS-9" in prose

    def test_a_code_span_does_not_cross_paragraphs(self) -> None:
        prose = markdown_prose("Stray `\n\nSee OPS-9\n\nEnds ` here")
        assert "OPS-9" in prose

    def test_a_code_span_may_hold_one_line_break(self) -> None:
        assert "PROJ-1" not in markdown_prose("Run `make\nPROJ-1` then OPS-9")

    def test_an_escaped_backtick_opens_no_code_span(self) -> None:
        assert "OPS-7" in markdown_prose("a \\` b OPS-7 c \\` d")

    def test_a_backslash_inside_a_code_span_does_not_escape_its_closing_backtick(self) -> None:
        prose = markdown_prose("`PROJ-1\\` then OPS-9")
        assert "PROJ-1" not in prose and "OPS-9" in prose

    @pytest.mark.parametrize("unit", ["`", "a `", "[", "![", "<", "<a ", "a <", "*", "_a ", "\\", '<a b="'])
    def test_a_body_past_the_limit_costs_no_more_than_one_at_it(self, unit: str) -> None:
        # The control is the same marker at the limit, timed here: a scan that grows with the text past the limit
        # (a quadratic one grows sixteen-fold) fails, whatever the machine's speed. mentions_in runs on the event loop.
        def cost(chars: int) -> float:
            body = (unit * (chars // len(unit) + 1))[:chars]
            runs = []
            for _ in range(3):
                started = time.process_time()
                markdown_prose(body)
                runs.append(time.process_time() - started)
            return min(runs)

        at_limit = cost(MAX_MARKDOWN_CHARS)
        assert cost(4 * MAX_MARKDOWN_CHARS) < 2 * at_limit + 0.05

    def test_autolink_outranks_a_code_span_that_starts_inside_it(self) -> None:
        related = mentions_in(markdown_prose("See <https://github.com/acme/api/issues/2`b`c> and OPS-9"))
        assert {r.external_record_id for r in related} >= {"OPS-9"}
        assert any("issues/2" in (r.weburl or r.external_record_id) for r in related)
        assert "issues/2`b`c" in markdown_prose("See <https://github.com/acme/api/issues/2`b`c>")

    @pytest.mark.parametrize("body", ['<div title="<!--">OPS-7</div>', 'a <span title="<!--">OPS-7</span>'])
    def test_a_comment_marker_in_a_quoted_attribute_is_not_a_comment(self, body: str) -> None:
        assert "OPS-7" in markdown_prose(body)

    @pytest.mark.parametrize("comment", ["<!-->", "<!--->"])
    def test_a_short_comment_is_closed_and_the_html_after_it_kept(self, comment: str) -> None:
        prose = markdown_prose(f"<div>\n{comment}\nSee OPS-9\n\nafter")
        assert "OPS-9" in prose and "after" in prose

    @pytest.mark.parametrize(
        "body",
        [
            "[spec](https://docs.example.com/a`b`c) and OPS-9",
            '[spec](https://docs.example.com/a`b`c "the `spec`") and OPS-9',
            "[spec](<https://docs.example.com/a`b`c>) and OPS-9",
        ],
    )
    def test_a_backtick_in_a_link_destination_is_part_of_the_address(self, body: str) -> None:
        related = mentions_in(markdown_prose(body))
        assert [r.weburl for r in related if r.weburl] == ["https://docs.example.com/a`b`c"]
        assert "OPS-9" in {r.external_record_id for r in related}

    def test_a_code_span_around_a_link_tail_is_still_code(self) -> None:
        prose = markdown_prose("[a] then `](https://x.example/PROJ-1)` and OPS-9")
        assert "PROJ-1" not in prose and "x.example" not in prose and "OPS-9" in prose

    def test_a_link_tail_with_no_label_before_it_leaves_code_spans_alone(self) -> None:
        assert "PROJ-1" not in markdown_prose("see ](/x/a`PROJ-1`b)")

    def test_a_link_tail_after_a_closed_label_leaves_code_spans_alone(self) -> None:
        # The "[" belongs to "[a]", which is closed: the later "](" closes nothing, so its backticks are code.
        assert "PROJ-1" not in markdown_prose("[a] then ](x`PROJ-1`) and OPS-9")
        assert "PROJ-1" not in markdown_prose("\\[a then ](x`PROJ-1`) and OPS-9")
        assert "OPS-9" in markdown_prose("[a] then ](x`PROJ-1`) and OPS-9")

    def test_a_label_with_a_bracket_inside_still_closes_with_its_destination(self) -> None:
        related = mentions_in(markdown_prose("[a [b] c](https://docs.example.com/a`b`c) and OPS-9"))
        assert [r.weburl for r in related if r.weburl] == ["https://docs.example.com/a`b`c"]

    @pytest.mark.parametrize(
        ("body", "address"),
        [
            ("[a](https://docs.example.com/a(b(c))d`e`)", "https://docs.example.com/a(b(c))d`e`"),
            ("[a](https://docs.example.com/a(b)`e`)", "https://docs.example.com/a(b)`e`"),
            ("[a](https://docs.example.com/a\\)`e`)", "https://docs.example.com/a\\)`e`"),
        ],
    )
    def test_nested_and_escaped_parentheses_stay_in_the_destination(self, body: str, address: str) -> None:
        assert address in markdown_prose(body)

    def test_short_tails_that_fail_leave_a_later_destination_whole(self) -> None:
        body = ("[a](" + "(" * 33 + " ") * 3 + "x" * 5000 + " [spec](https://docs.example.com/a`b`c)"
        assert "https://docs.example.com/a`b`c" in markdown_prose(body)

    def test_a_label_around_a_link_is_no_label(self) -> None:
        # A link holds no other link: the outer "](" closes nothing, so its backticks are code.
        assert "PROJ-1" not in markdown_prose("[a [b](x) c](/y`PROJ-1`)")
        assert "PROJ-1" not in markdown_prose("[a \\![b](x) c](/y`PROJ-1`)")
        # The labels closed do not count against a link that follows.
        assert "https://x.example/a`b`c" in markdown_prose("[a [b](x) c](/y) [d](https://x.example/a`b`c)")

    def test_a_link_around_an_image_keeps_its_destination(self) -> None:
        prose = markdown_prose("[![build](https://x.example/i`1`.svg)](https://x.example/a`b`c)")
        assert "https://x.example/i`1`.svg" in prose and "https://x.example/a`b`c" in prose

    def test_unbalanced_parentheses_end_no_destination(self) -> None:
        assert "PROJ-1" not in markdown_prose("[a](/x/a(b`PROJ-1` c)")

    @pytest.mark.parametrize("spaces", [64, 256, 4096])
    def test_a_link_tail_of_spaces_that_never_closes_is_read_once(self, spaces: int) -> None:
        # The control is the same text with its ")": read once either way.
        def cost(body: str) -> float:
            runs = []
            for _ in range(3):
                started = time.process_time()
                assert "x" in markdown_prose(body)
                runs.append(time.process_time() - started)
            return min(runs)

        unclosed = "[x](" + " " * spaces + "x"
        assert cost(unclosed) < 10 * cost(unclosed + ")") + 0.05

    def test_an_autolink_keeps_its_address_as_written(self) -> None:
        related = mentions_in(markdown_prose("See <https://docs.example.com/spec%20v2> and `<https://x.example/y>`"))
        assert [r.weburl for r in related] == ["https://docs.example.com/spec%20v2"]

    def test_a_crlf_body_keeps_its_code_closed_at_the_limit(self) -> None:
        # Cut after the line endings are read as the parser reads them: the closing backtick stays inside the limit.
        body = "\r\n" * 32760 + "`OPS-7 " + "a" * 10 + "`"
        assert "OPS-7" not in markdown_prose(body)

    @pytest.mark.parametrize(
        "unit",
        ["a<?", "a<!--", "a<![CDATA[", "a<!A", "a<a ", "[a](", '[a](x "', "[a a](b(", "[a](x", "[", "[[a](b(c"],
    )
    def test_unclosed_raw_html_and_link_tails_below_the_limit_cost_linear_time(self, unit: str) -> None:
        # The control is the same marker at a quarter of the limit: linear time grows four-fold, a scan that runs to
        # the end of the text from each marker sixteen-fold.
        def cost(chars: int) -> float:
            body = (unit * (chars // len(unit) + 1))[:chars]
            runs = []
            for _ in range(3):
                started = time.process_time()
                markdown_prose(body)
                runs.append(time.process_time() - started)
            return min(runs)

        quarter = cost(MAX_MARKDOWN_CHARS // 4)
        assert cost(MAX_MARKDOWN_CHARS) < 10 * quarter + 0.05

    def test_prose_is_kept(self) -> None:
        body = "Fixes [OPS-7](https://acme.atlassian.net/browse/OPS-7), see https://drive.google.com/file/d/abc/view"
        assert markdown_prose(body) == body

    @pytest.mark.parametrize(
        "body",
        [
            "See https://x.example/a` and `PROJ-1`",
            "See HTTPS://x.example/a`. and `PROJ-1`",
            "(https://x.example/a` and `PROJ-1`",
            "See www.x.example/a` and `PROJ-1`",
            "*www.x.example/a` and `PROJ-1`",
        ],
    )
    def test_a_bare_url_takes_its_backtick_and_the_next_code_span_stays_code(self, body: str) -> None:
        # GitHub autolinks the address up to the space, backtick included, so no code span opens inside it.
        prose = markdown_prose(body)
        assert "PROJ-1" not in prose
        assert "x.example/a`" in prose

    @pytest.mark.parametrize(
        "body",
        [
            "See https://a_b.c_d/x` and `PROJ-1`",
            "See xhttps://x/a` and `PROJ-1`",
            "See ftp://x/a` and `PROJ-1`",
            "See awww.x.example/a` and `PROJ-1`",
            "See WWW.x.example/a` and `PROJ-1`",
            "[x https://x.example/a` and `PROJ-1`",
        ],
    )
    def test_what_github_does_not_autolink_still_opens_a_code_span(self, body: str) -> None:
        assert "PROJ-1" in markdown_prose(body)

    def test_an_address_whose_host_opens_with_a_backtick_is_no_autolink(self) -> None:
        assert markdown_prose("See https://`a` and `PROJ-1`").split() == ["See", "https://", "and"]

    @pytest.mark.parametrize(
        "body",
        [
            "[a [b][ref] c](/y`PROJ-1`)\n\n[ref]: /x",
            "[a [b][] c](/y`PROJ-1`)\n\n[b]: /x",
            "[a [b] c](/y`PROJ-1`)\n\n[b]: /x",
            "[a [b][Ref] c](/y`PROJ-1`)\n\n[ref]: /x",
            "[b][ref](/y`PROJ-1`)\n\n[ref]: /x",
        ],
    )
    def test_a_reference_link_closes_the_labels_around_it(self, body: str) -> None:
        assert "PROJ-1" not in markdown_prose(body)

    def test_a_reference_that_names_no_definition_leaves_the_outer_link(self) -> None:
        assert "/y`PROJ-1`" in markdown_prose("[a [b][ref] c](/y`PROJ-1`)\n\n[other]: /x")

    def test_a_reference_definition_keeps_its_address(self) -> None:
        related = mentions_in(markdown_prose("See [spec][1]\n\n[1]: https://docs.example.com/spec%20v2"))
        assert [r.weburl for r in related] == ["https://docs.example.com/spec%20v2"]

    @pytest.mark.parametrize("body", ["[fix][`PROJ-1`]\n\n[`PROJ-1`]: /x", "[fix][PROJ-1]\n\n[proj-1]: /x"])
    def test_a_reference_links_label_is_not_prose(self, body: str) -> None:
        assert markdown_prose(body).split() == ["[fix]", "/x"]

    def test_a_definition_no_link_uses_keeps_no_address(self) -> None:
        body = "See [spec][1]\n\n[1]: https://docs.example.com/a\n[2]: https://docs.example.com/b"
        assert [r.weburl for r in mentions_in(markdown_prose(body))] == ["https://docs.example.com/a"]

    def test_a_label_with_an_escaped_line_break_names_its_definition(self) -> None:
        body = "[x][a\\\nb]\n\n[a\\\nb]: https://docs.example.com/a"
        assert [r.weburl for r in mentions_in(markdown_prose(body))] == ["https://docs.example.com/a"]

    def test_a_reference_address_is_read_where_its_link_is(self) -> None:
        """An early reference link keeps its place in the address budget ahead of later prose addresses."""
        later = "\n".join(f"https://other.example.com/{i}" for i in range(MAX_LINKED_URLS))
        body = f"See [spec][1].\n\n[1]: https://docs.example.com/spec\n\n{later}"
        weburls = [r.weburl for r in mentions_in(markdown_prose(body))]
        assert weburls[0] == "https://docs.example.com/spec"

    @pytest.mark.parametrize("unit", ["[a]: /x\n", "[a][b] ", "[[a]", "https://", " www.a"])
    def test_definitions_references_and_bare_urls_cost_linear_time(self, unit: str) -> None:
        def cost(chars: int) -> float:
            body = (unit * (chars // len(unit) + 1))[:chars] + "\n\n[b]: /x"
            started = time.process_time()
            markdown_prose(body)
            return time.process_time() - started

        # Linear time grows four-fold, quadratic sixteen-fold. The two sizes take turns, so a runner that slows down
        # part-way slows both; a busy round is measured again, and quadratic work fails every round.
        quarter = whole = float("inf")
        for _ in range(8):
            quarter = min(quarter, cost(MAX_MARKDOWN_CHARS // 4))
            whole = min(whole, cost(MAX_MARKDOWN_CHARS))
            if whole < 10 * quarter + 0.05:
                return
        pytest.fail(f"{whole:.3f} s for the whole limit, {quarter:.3f} s for a quarter of it")

    @pytest.mark.parametrize("unit", ["[a]\n\n", "[a][a]\n\n", "[b] [a]\n\n"])
    def test_a_reference_repeated_in_many_paragraphs_costs_linear_time(self, unit: str) -> None:
        # The definition comes first so the cut at the limit keeps it; each paragraph is the same inline text, and
        # a pass over every use of a label once per paragraph grows sixteen-fold from a quarter of the limit.
        definitions = "[a]: https://docs.example.com/a\n[b]: https://docs.example.com/b\n\n"

        def cost(chars: int) -> float:
            body = definitions + unit * ((chars - len(definitions)) // len(unit))
            runs = []
            for _ in range(3):
                started = time.process_time()
                prose = markdown_prose(body)
                runs.append(time.process_time() - started)
            assert prose.count("https://docs.example.com/a") == 1
            return min(runs)

        quarter = cost(MAX_MARKDOWN_CHARS // 4)
        assert cost(MAX_MARKDOWN_CHARS) < 10 * quarter + 0.05

    @pytest.mark.parametrize(
        ("body", "address"),
        [
            ("see ](https://x.example/a`PROJ-1`b)", "https://x.example/a`PROJ-1`b"),
            ("[a](https://x.example/a(b`PROJ-1` c)", "https://x.example/a(b`PROJ-1`"),
        ],
    )
    def test_backticks_inside_a_bare_url_are_part_of_its_address(self, body: str, address: str) -> None:
        related = mentions_in(markdown_prose(body))
        assert [(r.weburl, r.issue_key) for r in related] == [(address, None)]
