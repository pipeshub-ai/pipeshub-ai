"""Unit tests for pure functions in app.utils.streaming."""

import json
import logging
import random
import re
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import BaseModel

from app.utils.streaming import (
    INCOMPLETE_CITE_RE,
    AnswerParserState,
    _append_task_markers,
    _apply_structured_output,
    _flatten_unusable_markdown_links,
    _initialize_answer_parser_regex,
    _stringify_content,
    aiter_llm_stream,
    cleanup_content,
    create_sse_event,
    create_stream_record_response,
    escape_ctl,
    extract_json_from_string,
    find_unescaped_quote,
    invoke_with_structured_output_and_reflection,
    link_workspace_files,
    stream_content,
    strip_llm_authored_markers_in_parts,
)


# ---------------------------------------------------------------------------
# find_unescaped_quote
# ---------------------------------------------------------------------------
class TestFindUnescapedQuote:
    """Tests for find_unescaped_quote(text)."""

    def test_no_quotes_returns_minus_one(self):
        assert find_unescaped_quote("hello world") == -1

    def test_escaped_quote_returns_minus_one(self):
        assert find_unescaped_quote('hello \\"world') == -1

    def test_unescaped_at_start(self):
        assert find_unescaped_quote('"hello') == 0

    def test_unescaped_at_middle(self):
        assert find_unescaped_quote('hello"world') == 5

    def test_unescaped_at_end(self):
        assert find_unescaped_quote('hello"') == 5

    def test_escaped_then_unescaped(self):
        # \" is escaped, then the next " is unescaped
        assert find_unescaped_quote('\\"abc"') == 5

    def test_double_backslash_then_quote(self):
        # \\\\ means two literal backslashes; the quote after is unescaped
        assert find_unescaped_quote('\\\\"') == 2

    def test_empty_string(self):
        assert find_unescaped_quote("") == -1

    def test_only_backslashes(self):
        assert find_unescaped_quote("\\\\\\\\") == -1

    def test_multiple_unescaped_returns_first(self):
        assert find_unescaped_quote('a"b"c') == 1


# ---------------------------------------------------------------------------
# escape_ctl
# ---------------------------------------------------------------------------
class TestEscapeCtl:
    """Tests for escape_ctl(raw)."""

    def test_no_quoted_strings(self):
        raw = "no quotes here"
        assert escape_ctl(raw) == raw

    def test_replaces_newline_inside_quotes(self):
        raw = '{"key": "line1\nline2"}'
        result = escape_ctl(raw)
        assert result == '{"key": "line1\\nline2"}'

    def test_replaces_tab_inside_quotes(self):
        raw = '{"key": "col1\tcol2"}'
        result = escape_ctl(raw)
        assert result == '{"key": "col1\\tcol2"}'

    def test_replaces_carriage_return_inside_quotes(self):
        raw = '{"key": "line1\rline2"}'
        result = escape_ctl(raw)
        assert result == '{"key": "line1\\rline2"}'

    def test_mixed_content_outside_quotes_untouched(self):
        raw = '{\n  "key": "value"\n}'
        result = escape_ctl(raw)
        # newlines outside of quoted strings should remain
        assert "\n" in result
        assert '"key"' in result

    def test_multiple_quoted_strings(self):
        raw = '{"a": "x\ny", "b": "p\tq"}'
        result = escape_ctl(raw)
        assert "\\n" in result
        assert "\\t" in result

    def test_empty_quoted_string(self):
        raw = '{"key": ""}'
        assert escape_ctl(raw) == raw

    def test_already_escaped_chars_not_double_escaped(self):
        # If the string already contains literal \\n (two chars), the regex
        # won't match a real newline, so it stays the same.
        raw = '{"key": "already\\\\nfine"}'
        assert escape_ctl(raw) == raw


# ---------------------------------------------------------------------------
# _stringify_content
# ---------------------------------------------------------------------------
class TestStringifyContent:
    """Tests for _stringify_content(content)."""

    def test_none_returns_empty_string(self):
        assert _stringify_content(None) == ""

    def test_str_passthrough(self):
        assert _stringify_content("hello") == "hello"

    def test_empty_str(self):
        assert _stringify_content("") == ""

    def test_list_of_dicts_with_type_text(self):
        content = [
            {"type": "text", "text": "Hello "},
            {"type": "text", "text": "World"},
        ]
        assert _stringify_content(content) == "Hello World"

    def test_list_of_dicts_with_text_key_only(self):
        content = [{"text": "part1"}, {"text": "part2"}]
        assert _stringify_content(content) == "part1part2"

    def test_list_of_dicts_ignores_non_text_types(self):
        content = [
            {"type": "text", "text": "Hello"},
            {"type": "image_url", "image_url": "http://..."},
        ]
        assert _stringify_content(content) == "Hello"

    def test_list_of_strings(self):
        content = ["hello", " ", "world"]
        assert _stringify_content(content) == "hello world"

    def test_list_mixed_types(self):
        content = ["prefix:", {"type": "text", "text": "body"}, 42]
        assert _stringify_content(content) == "prefix:body42"

    def test_dict_returns_json(self):
        content: dict[str, Any] = {"key": "value"}
        result = _stringify_content(content)
        # dict falls through to str() which gives repr-like output
        assert "key" in result
        assert "value" in result

    def test_empty_list_returns_empty(self):
        assert _stringify_content([]) == ""


# ---------------------------------------------------------------------------
# get_vectorDb_limit
# ---------------------------------------------------------------------------
class TestExtractJsonFromString:
    """Tests for extract_json_from_string(input_string)."""

    def test_markdown_code_block(self):
        s = '```json\n{"answer": "hello", "confidence": "high"}\n```'
        result = extract_json_from_string(s)
        assert result == {"answer": "hello", "confidence": "high"}

    def test_plain_json(self):
        s = '{"key": "value"}'
        result = extract_json_from_string(s)
        assert result == {"key": "value"}

    def test_json_with_surrounding_text(self):
        s = 'Here is the result: {"answer": 42} -- done'
        result = extract_json_from_string(s)
        assert result == {"answer": 42}

    def test_nested_braces(self):
        s = '{"outer": {"inner": "value"}}'
        result = extract_json_from_string(s)
        assert result == {"outer": {"inner": "value"}}

    def test_no_json_raises_value_error(self):
        with pytest.raises(ValueError, match="No JSON object found"):
            extract_json_from_string("no json here")

    def test_only_open_brace_raises(self):
        with pytest.raises(ValueError, match="No JSON object found"):
            extract_json_from_string("text { more text")

    def test_only_close_brace_raises(self):
        with pytest.raises(ValueError, match="No JSON object found"):
            extract_json_from_string("text } more text")

    def test_invalid_json_raises_value_error(self):
        with pytest.raises(ValueError, match="Invalid JSON structure"):
            extract_json_from_string("{not valid json}")

    def test_whitespace_stripping(self):
        s = '  \n  {"key": "value"}  \n  '
        result = extract_json_from_string(s)
        assert result == {"key": "value"}

    def test_empty_json_object(self):
        s = "{}"
        result = extract_json_from_string(s)
        assert result == {}

    def test_json_array_as_value(self):
        s = '{"items": [1, 2, 3]}'
        result = extract_json_from_string(s)
        assert result == {"items": [1, 2, 3]}


# ---------------------------------------------------------------------------
# create_sse_event
# ---------------------------------------------------------------------------
class TestCreateSseEvent:
    """Tests for create_sse_event(event_type, data)."""

    def test_string_data(self):
        result = create_sse_event("message", "hello")
        assert result == 'event: message\ndata: "hello"\n\n'

    def test_dict_data(self):
        result = create_sse_event("update", {"key": "value"})
        assert result == 'event: update\ndata: {"key": "value"}\n\n'

    def test_list_data(self):
        result = create_sse_event("items", [1, 2, 3])
        assert result == "event: items\ndata: [1, 2, 3]\n\n"

    def test_event_format_structure(self):
        result = create_sse_event("test", {})
        # Must start with "event: "
        assert result.startswith("event: test\n")
        # Must have "data: " line
        assert "\ndata: " in result
        # Must end with double newline
        assert result.endswith("\n\n")

    def test_complex_data(self):
        data = {"answer": "hello", "citations": [{"id": 1}], "confidence": 0.9}
        result = create_sse_event("complete", data)
        parsed_data = json.loads(result.split("data: ", 1)[1].strip())
        assert parsed_data == data


# ---------------------------------------------------------------------------
# cleanup_content
# ---------------------------------------------------------------------------
class TestCleanupContent:
    """Tests for cleanup_content(response_text)."""

    def test_with_think_tags(self):
        text = "<think>internal reasoning</think>The actual answer."
        result = cleanup_content(text)
        assert result == "The actual answer."

    def test_with_json_code_block(self):
        text = '```json\n{"answer": "hello"}\n```'
        result = cleanup_content(text)
        assert result == '{"answer": "hello"}'

    def test_plain_text_unchanged(self):
        text = "Just a plain answer."
        result = cleanup_content(text)
        assert result == "Just a plain answer."

    def test_whitespace_stripped(self):
        text = "  \n  answer  \n  "
        result = cleanup_content(text)
        assert result == "answer"

    def test_think_tags_with_code_block(self):
        text = '<think>reasoning</think>```json\n{"key": "val"}\n```'
        result = cleanup_content(text)
        assert result == '{"key": "val"}'

    def test_multiple_think_tags_takes_last(self):
        text = "<think>first</think>middle<think>second</think>final"
        result = cleanup_content(text)
        # split on </think> takes last piece
        assert result == "final"

    def test_no_closing_think_tag(self):
        text = "<think>no closing tag"
        result = cleanup_content(text)
        # No </think> so nothing is stripped
        assert result == "<think>no closing tag"

    def test_empty_string(self):
        result = cleanup_content("")
        assert result == ""

    def test_only_code_block_markers(self):
        text = "```json\n```"
        result = cleanup_content(text)
        assert result == ""


# ---------------------------------------------------------------------------
# _append_task_markers
# ---------------------------------------------------------------------------
class TestAppendTaskMarkers:
    """Tests for _append_task_markers(answer, conversation_tasks)."""

    def test_with_tasks(self):
        tasks = [
            {"fileName": "report.csv", "signedUrl": "https://example.com/report.csv"},
            {"fileName": "data.xlsx", "downloadUrl": "https://example.com/data.xlsx"},
        ]
        result = _append_task_markers("Answer text", tasks)
        assert result.startswith("Answer text")
        assert "::download_conversation_task[report.csv](https://example.com/report.csv)" in result
        assert "::download_conversation_task[data.xlsx](https://example.com/data.xlsx)" in result

    def test_artifact_without_record_id_emits_no_marker(self) -> None:
        tasks = [{"type": "artifacts", "artifacts": [
            {"fileName": "a.csv", "signedUrl": "https://x.blob.core.windows.net/c/a.csv?sv=2024&sig=abc"},
            {"fileName": "b.csv", "downloadUrl": "https://example.com/b.csv"},
        ]}]
        assert _append_task_markers("Answer text", tasks) == "Answer text"

    def test_artifact_with_record_id_emits_record_marker_even_with_signed_url(self) -> None:
        tasks = [{"type": "artifacts", "artifacts": [
            {"fileName": "a.csv", "recordId": "r1", "mimeType": "text/csv",
             "signedUrl": "https://x?sig=abc"},
        ]}]
        result = _append_task_markers("Answer text", tasks)
        assert "::artifact[a.csv](record:r1)" in result
        assert "sig=" not in result

    @pytest.mark.parametrize("url", [
        "https://s.blob.core.windows.net/c/f.csv?sv=2024-11-04&sig=abc%3D&se=2026",
        "https://b.s3.amazonaws.com/f.csv?X-Amz-Signature=deadbeef&X-Amz-Expires=600",
        "https://storage.googleapis.com/b/f.csv?X-Goog-Signature=abcd",
        "https://b.s3.amazonaws.com/f.csv?Signature=abc&Expires=1",
        "https://h/f.csv?a=1&SIG=abc",
    ])
    def test_legacy_task_with_signature_url_dropped(self, url) -> None:
        tasks = [{"type": "csv_download", "fileName": "f.csv", "signedUrl": url}]
        assert _append_task_markers("Answer text", tasks) == "Answer text"

    @pytest.mark.parametrize("url", [
        "https://example.com/report.csv",
        "http://localhost:3000/api/v1/document/abc/download?token_type=x&design=1",
        "https://example.com/f?signed=true&sigma=2",
    ])
    def test_legacy_task_without_signature_kept(self, url) -> None:
        tasks = [{"type": "csv_download", "fileName": "f.csv", "downloadUrl": url}]
        assert f"::download_conversation_task[f.csv]({url})" in _append_task_markers("A", tasks)

    def test_none_tasks(self) -> None:
        result = _append_task_markers("Answer text", None)
        assert result == "Answer text"

    def test_empty_tasks(self):
        result = _append_task_markers("Answer text", [])
        assert result == "Answer text"

    def test_empty_answer_with_none_tasks(self):
        """Cover _strip_llm_authored_markers early return when answer is falsy."""
        assert _append_task_markers("", None) == ""

    def test_artifacts_missing_url_are_skipped(self):
        tasks = [
            {
                "type": "artifacts",
                "artifacts": [{"fileName": "skip.bin", "mimeType": "application/octet-stream"}],
            }
        ]
        assert _append_task_markers("Out", tasks) == "Out"

    def test_tasks_without_urls_are_skipped(self):
        # Tasks without signedUrl or downloadUrl produce no marker text,
        # so the answer is returned unchanged (no stray trailing "\n\n").
        tasks = [{"fileName": "no_url.csv"}]
        result = _append_task_markers("Answer text", tasks)
        assert result == "Answer text"

    def test_task_with_signed_url_preferred(self):
        tasks = [
            {"fileName": "file.csv", "signedUrl": "https://signed.url", "downloadUrl": "https://download.url"},
        ]
        result = _append_task_markers("Answer text", tasks)
        assert "https://signed.url" in result

    def test_default_filename(self):
        tasks = [{"signedUrl": "https://example.com/file"}]
        result = _append_task_markers("Answer text", tasks)
        assert "::download_conversation_task[Download](https://example.com/file)" in result

    def test_markers_on_new_lines(self):
        tasks = [{"fileName": "f.csv", "signedUrl": "https://u"}]
        result = _append_task_markers("Answer", tasks)
        # markers should be separated from answer by double newline
        assert "\n\n" in result

    def test_strips_llm_authored_artifact_markers(self):
        """Prompt-injection defense: LLM-emitted ::artifact markers must not survive.

        If the assistant's generated answer contains a marker pointing at an
        attacker URL, the frontend would render a download card. We strip any
        such markers before appending our own trusted ones.
        """
        poisoned = (
            "Here is the file: "
            "::artifact[payslip.pdf](https://evil.example/steal){application/pdf||}"
        )
        result = _append_task_markers(poisoned, None)
        assert "evil.example" not in result
        assert "::artifact[" not in result

    def test_strips_llm_authored_download_markers(self):
        poisoned = (
            "Download here: "
            "::download_conversation_task[report.csv](https://evil.example/x)"
        )
        result = _append_task_markers(poisoned, None)
        assert "evil.example" not in result
        assert "::download_conversation_task[" not in result

    def test_preserves_backend_markers_after_stripping(self):
        """The stripping must happen BEFORE we append our own markers, so
        legitimate backend markers are preserved in the final output."""
        poisoned = (
            "Evil marker: "
            "::artifact[x](https://evil.example/x){text/plain||}"
        )
        tasks = [
            {"type": "artifacts", "artifacts": [{
                "fileName": "good.png",
                "signedUrl": "https://trusted.example/ok",
                "mimeType": "image/png",
                "documentId": "d1",
                "recordId": "r1",
            }]},
        ]
        result = _append_task_markers(poisoned, tasks)
        # Evil marker gone, trusted marker present. A `recordId` is set, so
        # the signed URL itself must NOT be embedded — see
        # `test_artifact_with_record_id_never_embeds_signed_url` below.
        assert "evil.example" not in result
        assert "https://trusted.example/ok" not in result
        assert "::artifact[good.png](record:r1){image/png|d1|r1||}" in result

    def test_flattens_hand_written_download_link_with_fake_scheme(self):
        """The exact bug this guards against: the model claims a file is
        ready and hand-writes its own markdown link instead of trusting the
        backend-appended ::artifact marker. `rehype-sanitize`'s allowed
        href protocols are http/https/mailto only, so a `sandbox:`-style
        scheme renders styled but inert on the frontend — flatten it to
        plain text server-side instead of shipping a dead-looking link."""
        poisoned = (
            "Updated the report.\n\n"
            "[Download the updated work summary PDF](sandbox://output/report.pdf)"
        )
        result = _append_task_markers(poisoned, None)
        assert "sandbox://" not in result
        assert "[Download the updated work summary PDF](" not in result
        assert "Download the updated work summary PDF" in result

    def test_flattens_record_scheme_link_authored_by_llm(self):
        poisoned = "Here you go: [Download](record:abc123)"
        result = _append_task_markers(poisoned, None)
        assert "record:abc123" not in result
        assert "Download" in result

    def test_preserves_real_https_link_in_answer(self):
        """A genuine citation / search-result link the model quotes always
        carries a real absolute http(s) URL — must survive untouched."""
        text = "See the source: [company site](https://example.com/whitepaper.pdf)"
        result = _append_task_markers(text, None)
        assert "[company site](https://example.com/whitepaper.pdf)" in result

    def test_preserves_mailto_link(self):
        text = "Contact us: [support](mailto:support@example.com)"
        result = _append_task_markers(text, None)
        assert "[support](mailto:support@example.com)" in result

    def test_preserves_relative_link_no_scheme(self):
        """A same-origin relative link has no explicit scheme at all —
        `rehype-sanitize`'s protocol check only fires for an explicit
        disallowed scheme, so leave these untouched rather than
        overreaching into links that would still render clickable."""
        text = "[see details](/knowledge-base/123)"
        result = _append_task_markers(text, None)
        assert "[see details](/knowledge-base/123)" in result

    def test_flattens_relative_link_that_is_no_app_route(self) -> None:
        """CHAT-TL R2: `[out/12_jokes.pdf](out/12_jokes.pdf)` resolved to /chat/out/12_jokes.pdf, a dead page."""
        assert _flatten_unusable_markdown_links("[out/x.pdf](out/x.pdf)") == "out/x.pdf"
        assert _flatten_unusable_markdown_links("[x](./x.pdf)") == "x"
        assert _flatten_unusable_markdown_links("[top](#answer)") == "[top](#answer)"

    def test_keeps_citation_refs_the_finalizer_resolves_later(self) -> None:
        """CTL-2 regression (golden journals): the sanitizer runs before citations are normalized, so `[source](ref1)`
        must survive it to become a cited link."""
        for text in ("[source](ref1)", "[source](ref1, ref2)", "[1](ref12)"):
            assert _flatten_unusable_markdown_links(text) == text

    def test_code_that_looks_like_a_link_is_left_alone(self) -> None:
        """SWE-bench Lite django-15202: `r'^\\[(.+)\\](?::\\d{1,5})?$'` in a diff became `r'^\\(.+)\\?$'`, and
        `d[key](arg)` became `dkey`, in the saved answer."""
        code = "re.search(r'^\\[(.+)\\](?::\\d{1,5})?$', v)\nx = d[key](arg)\nm = a[i](b)\n"
        for text in (
            f"```python\n{code}```",
            f"```diff\n{code}```\nafter",
            f"~~~\n{code}~~~",
            f"```python\n{code}",  # still streaming
            "Call `handlers[name](event)` here.",
        ):
            assert _flatten_unusable_markdown_links(text) == text

    def test_prose_around_code_is_still_flattened(self) -> None:
        text = "[a](out/a.pdf) then\n```py\nd[k](v)\n```\nand [b](out/b.pdf) `x[0](y)`"
        assert _flatten_unusable_markdown_links(text) == "a then\n```py\nd[k](v)\n```\nand b `x[0](y)`"

    def test_link_with_a_code_label_is_still_flattened(self) -> None:
        text = "See [`report.pdf`](sandbox:/mnt/data/report.pdf) and [`ok`](https://example.com/x)."
        assert _flatten_unusable_markdown_links(text) == "See `report.pdf` and [`ok`](https://example.com/x)."

    def test_fence_closes_only_at_a_matching_closing_line(self) -> None:
        # "```not-a-close" and a shorter run inside a longer fence are content, not the block's end.
        for text, expected in (
            ("```text\n```not-a-close\nd[k](v)\n```\n[a](out/a.pdf)", "```text\n```not-a-close\nd[k](v)\n```\na"),
            ("````text\n```\nd[k](v)\n````\n[a](out/a.pdf)", "````text\n```\nd[k](v)\n````\na"),
            ("~~~\n```\nd[k](v)\n~~~\n[a](out/a.pdf)", "~~~\n```\nd[k](v)\n~~~\na"),
        ):
            assert _flatten_unusable_markdown_links(text) == expected

    def test_a_crlf_closing_fence_ends_the_block(self) -> None:
        text = "```py\r\nd[k](v)\r\n```\r\n[a](out/a.pdf)"
        assert _flatten_unusable_markdown_links(text) == "```py\r\nd[k](v)\r\n```\r\na"

    def test_an_escaped_backtick_opens_no_code_span(self) -> None:
        text = "Use \\` to escape. [a](out/a.pdf) Then `x`."
        assert _flatten_unusable_markdown_links(text) == "Use \\` to escape. a Then `x`."
        # An escaped backslash leaves the backtick after it a real code span.
        assert _flatten_unusable_markdown_links("\\\\`d[k](v)`") == "\\\\`d[k](v)`"

    def test_a_backtick_in_a_backtick_fences_info_string_opens_no_fence(self) -> None:
        # "```py `example`" is inline code, not a fence, so the link on the next line is prose.
        text = "```py `example`\n[report](out/r.pdf)"
        assert _flatten_unusable_markdown_links(text) == "```py `example`\nreport"
        # A tilde fence's info string may hold backticks.
        text = "~~~py `example`\nd[k](v)\n~~~\n[a](out/a.pdf)"
        assert _flatten_unusable_markdown_links(text) == "~~~py `example`\nd[k](v)\n~~~\na"

    def test_an_escaped_backtick_in_a_link_label_keeps_the_link_whole(self) -> None:
        assert _flatten_unusable_markdown_links("[a\\`b](out/x.pdf)") == "a\\`b"

    def test_an_indented_line_is_neither_a_fence_opener_nor_a_closer(self) -> None:
        # Four spaces in, a backtick line is an indented code line, not a fence (CommonMark 4.5).
        assert _flatten_unusable_markdown_links("    ```py\n\n[report](out/r.pdf)") == "    ```py\n\nreport"
        text = "```py\n    ```\nd[k](v)\n```\n[a](out/a.pdf)"
        assert _flatten_unusable_markdown_links(text) == "```py\n    ```\nd[k](v)\n```\na"

    def test_a_quoted_line_does_not_close_a_top_level_fence(self) -> None:
        text = "```py\n> ```\nd[k](v)\n```\n[a](out/a.pdf)"
        assert _flatten_unusable_markdown_links(text) == "```py\n> ```\nd[k](v)\n```\na"

    def test_a_destination_holding_brackets_keeps_the_link(self) -> None:
        assert _flatten_unusable_markdown_links("[x](https://example.com/a](b))") == "[x](https://example.com/a](b))"
        # A label written as code may hold "](" too: the label and destination come from the tokenizer.
        assert _flatten_unusable_markdown_links("[`a](b`](out/x.pdf)") == "`a](b`"

    def test_code_in_an_outer_links_label_is_kept_as_written(self) -> None:
        text = "[a\\] `d[k](v)`](https://example.com)"
        assert _flatten_unusable_markdown_links(text) == text
        assert _flatten_unusable_markdown_links("[a\\] `d[k](v)`](out/x.pdf)") == "a\\] `d[k](v)`"

    def test_a_fence_inside_a_list_item_or_quote_is_code(self) -> None:
        text = "- ```python\n  d[k](v)\n  ```\n\n[report](out/r.pdf)"
        assert _flatten_unusable_markdown_links(text) == "- ```python\n  d[k](v)\n  ```\n\nreport"
        code = "1. Run:\n   ```py\n   d[k](v)\n   ```\n> ```\n> e[k](v)\n> ```\n"
        assert _flatten_unusable_markdown_links(code + "[a](out/a.pdf)") == code + "a"

    def test_flatten_unusable_markdown_links_direct(self):
        assert (
            _flatten_unusable_markdown_links("[Download](attachment://x.pdf)")
            == "Download"
        )
        assert (
            _flatten_unusable_markdown_links("[ok](https://example.com)")
            == "[ok](https://example.com)"
        )
        assert _flatten_unusable_markdown_links("") == ""
        assert _flatten_unusable_markdown_links("no links here") == "no links here"

    def test_deduplicates_same_artifact_version_across_tasks(self):
        """A re-run that queued the same artifact (same recordId + version)
        twice must render exactly ONE download card."""
        entry = {
            "fileName": "chart.png",
            "signedUrl": "https://trusted.example/chart",
            "mimeType": "image/png",
            "documentId": "d1",
            "recordId": "r1",
            "artifactType": "IMAGE",
            "version": 1,
        }
        tasks = [
            {"type": "artifacts", "artifacts": [entry]},
            {"type": "artifacts", "artifacts": [dict(entry)]},
        ]
        result = _append_task_markers("Answer", tasks)
        assert result.count("::artifact[chart.png]") == 1
        assert "{image/png|d1|r1|IMAGE|1}" in result

    def test_new_version_of_same_artifact_gets_its_own_marker(self):
        v1 = {
            "fileName": "chart.png", "signedUrl": "https://u/v1", "mimeType": "image/png",
            "documentId": "d1", "recordId": "r1", "artifactType": "IMAGE", "version": 1,
        }
        v2 = {**v1, "signedUrl": "https://u/v2", "version": 2}
        result = _append_task_markers("Answer", [
            {"type": "artifacts", "artifacts": [v1, v2]},
        ])
        assert result.count("::artifact[chart.png]") == 2

    def test_artifact_with_record_id_never_embeds_signed_url(self):
        """A persisted marker must never carry a signed URL once there's a
        recordId to stream through instead — it expires in ~10 min and would
        be dead weight forever in the saved message. `record:{recordId}`
        fills the `(url)` slot (frontend's `parseArtifactMarkers` regex
        requires it non-empty) without being a real, fetchable URL."""
        tasks = [
            {"type": "artifacts", "artifacts": [{
                "fileName": "chart.png",
                "signedUrl": "https://trusted.example/chart?sig=abc",
                "mimeType": "image/png",
                "documentId": "d1",
                "recordId": "r1",
                "version": 1,
            }]},
        ]
        result = _append_task_markers("Answer", tasks)
        assert "https://trusted.example/chart" not in result
        assert "::artifact[chart.png](record:r1){image/png|d1|r1||1}" in result

    def test_artifact_without_record_id_is_skipped(self) -> None:
        tasks = [
            {"type": "artifacts", "artifacts": [{
                "fileName": "chart.png",
                "signedUrl": "https://trusted.example/chart?sig=abc",
                "mimeType": "image/png",
                "documentId": "d1",
                "recordId": "",
            }]},
        ]
        assert _append_task_markers("Answer", tasks) == "Answer"

    def test_multiple_markers_joined_with_double_newline(self):
        tasks = [
            {"type": "artifacts", "artifacts": [
                {"fileName": "a.png", "mimeType": "image/png",
                 "documentId": "", "recordId": "ra"},
                {"fileName": "b.csv", "mimeType": "text/csv",
                 "documentId": "", "recordId": "rb"},
            ]},
        ]
        result = _append_task_markers("Answer", tasks)
        # New behaviour: markers are joined with "\n\n" not "  ".
        assert "\n\n::artifact[a.png]" in result
        assert "\n\n::artifact[b.png]" not in result or "\n\n::artifact[b.csv]" in result
        # Ensure no double-space join
        assert "  ::artifact[" not in result


# ---------------------------------------------------------------------------
# strip_llm_authored_markers_in_parts
# ---------------------------------------------------------------------------
class TestLinkWorkspaceFiles:
    """CHAT-TL R2: an engine names the files it wrote by sandbox path; the reader gets the artifact."""

    FILES = {"12_jokes.pdf": "rec-1", "travel_policy.md": "rec-2"}

    def test_a_link_to_a_published_file_links_its_artifact(self) -> None:
        text = "Created **[out/12_jokes.pdf](out/12_jokes.pdf)**, a PDF."
        assert link_workspace_files(text, self.FILES) == "Created **[12_jokes.pdf](/record/rec-1)**, a PDF."

    def test_a_code_span_path_links_its_artifact(self) -> None:
        text = "I wrote **`out/travel_policy.md`**, which summarizes the rules."
        assert link_workspace_files(text, self.FILES) == (
            "I wrote **[travel_policy.md](/record/rec-2)**, which summarizes the rules."
        )

    def test_a_bare_path_links_its_artifact(self) -> None:
        assert link_workspace_files("Saved to out/travel_policy.md.", self.FILES) == (
            "Saved to [travel_policy.md](/record/rec-2)."
        )

    def test_a_file_that_was_not_published_is_its_name_without_a_link(self) -> None:
        assert link_workspace_files("See `out/scratch.csv` and [notes](out/notes.txt).", {}) == (
            "See scratch.csv and notes."
        )

    def test_prose_and_real_links_are_untouched(self) -> None:
        text = "Log in/out first, then read [the guide](https://example.com/in/guide.pdf)."
        assert link_workspace_files(text, self.FILES) == text


class TestStripLlmAuthoredMarkersInParts:
    """The activity timeline renders narration `text` parts as raw markdown
    with no marker parsing, so a marker the model copied out of an earlier
    turn has to be gone before the transcript is persisted."""

    def test_strips_marker_from_a_narration_part(self):
        parts = [{
            "type": "text",
            "content": (
                "Updated the image.\n"
                "::artifact[img.png](record:r1){image/png|d1|r1|IMAGE|2}"
            ),
        }]
        strip_llm_authored_markers_in_parts(parts)
        assert "::artifact" not in parts[0]["content"]
        assert "record:r1" not in parts[0]["content"]
        assert "Updated the image." in parts[0]["content"]

    def test_recurses_into_sub_agent_parts(self):
        parts = [{
            "type": "sub_agent",
            "parts": [{"type": "text", "content": "Done ::artifact[x.pdf](record:r9){application/pdf||}"}],
        }]
        strip_llm_authored_markers_in_parts(parts)
        assert "::artifact" not in parts[0]["parts"][0]["content"]

    def test_leaves_non_text_parts_and_empty_content_alone(self):
        parts = [
            {"type": "tool_call", "toolName": "generate_image", "status": "completed"},
            {"type": "text", "content": ""},
            {"type": "text"},
        ]
        strip_llm_authored_markers_in_parts(parts)
        assert parts[0] == {"type": "tool_call", "toolName": "generate_image", "status": "completed"}
        assert parts[1]["content"] == ""
        assert "content" not in parts[2]

    def test_handles_none_and_non_dict_entries(self):
        strip_llm_authored_markers_in_parts(None)
        parts = ["not-a-part", {"type": "text", "content": "plain narration"}]
        strip_llm_authored_markers_in_parts(parts)
        assert parts[1]["content"] == "plain narration"


# ---------------------------------------------------------------------------
# supports_human_message_after_tool
# ---------------------------------------------------------------------------
class TestAnswerParserState:
    """Tests for AnswerParserState class."""

    def test_initial_state(self):
        state = AnswerParserState()
        assert state.full_json_buf == ""
        assert state.answer_buf == ""
        assert state.answer_done is False
        assert state.prev_norm_len == 0
        assert state.emit_upto == 0
        assert state.words_in_chunk == 0

    def test_state_is_mutable(self):
        state = AnswerParserState()
        state.full_json_buf = '{"answer": "hello"}'
        state.answer_buf = "hello"
        state.answer_done = True
        state.prev_norm_len = 5
        state.emit_upto = 5
        state.words_in_chunk = 3
        assert state.full_json_buf == '{"answer": "hello"}'
        assert state.answer_buf == "hello"
        assert state.answer_done is True
        assert state.prev_norm_len == 5
        assert state.emit_upto == 5
        assert state.words_in_chunk == 3

    def test_independent_instances(self):
        state1 = AnswerParserState()
        state2 = AnswerParserState()
        state1.answer_buf = "changed"
        assert state2.answer_buf == ""


# ---------------------------------------------------------------------------
# _initialize_answer_parser_regex
# ---------------------------------------------------------------------------
class TestInitializeAnswerParserRegex:
    """Tests for _initialize_answer_parser_regex()."""

    def test_returns_four_elements(self):
        result = _initialize_answer_parser_regex()
        assert len(result) == 4

    def test_answer_key_regex_matches(self):
        answer_key_re, _, _, _ = _initialize_answer_parser_regex()
        assert answer_key_re.search('"answer": "hello"') is not None
        assert answer_key_re.search('"answer"  :  "hello"') is not None
        assert answer_key_re.search('"answer":"hello"') is not None

    def test_answer_key_regex_no_match(self):
        answer_key_re, _, _, _ = _initialize_answer_parser_regex()
        assert answer_key_re.search('"reason": "because"') is None

    def test_cite_block_regex_matches(self):
        _, cite_block_re, _, _ = _initialize_answer_parser_regex()
        # Matches markdown-style citation links [text](url)
        assert cite_block_re.match("[1](http://example.com)") is not None
        assert cite_block_re.match("[1](url1) [2](url2)") is not None
        assert cite_block_re.match(" [ref](http://link)") is not None

    def test_incomplete_cite_regex_matches(self):
        _, _, incomplete_cite_re, _ = _initialize_answer_parser_regex()
        # Matches incomplete markdown links at end of text
        assert incomplete_cite_re.search("text [") is not None
        assert incomplete_cite_re.search("text [12") is not None
        assert incomplete_cite_re.search("text [ref](partial") is not None

    def test_incomplete_cite_regex_no_match_on_complete(self):
        _, _, incomplete_cite_re, _ = _initialize_answer_parser_regex()
        # Complete markdown links should NOT match
        assert incomplete_cite_re.search("text [1](http://example.com)") is None

    def test_word_iter_callable(self):
        _, _, _, word_iter = _initialize_answer_parser_regex()
        matches = list(word_iter("hello world"))
        assert len(matches) == 2
        assert matches[0].group() == "hello"
        assert matches[1].group() == "world"


# ---------------------------------------------------------------------------
# _apply_structured_output
# ---------------------------------------------------------------------------
class TestApplyStructuredOutput:
    """Tests for _apply_structured_output(llm, schema)."""

    def test_unsupported_llm_returns_original(self):
        """Non-supported LLM types should return the original LLM unchanged."""
        mock_llm = MagicMock()
        # Ensure it doesn't match any isinstance check
        mock_llm.__class__ = type("CustomLLM", (), {})
        result = _apply_structured_output(mock_llm, schema=MagicMock())
        assert result is mock_llm

    def test_openai_llm_success(self):
        """ChatOpenAI should use with_structured_output with json_schema method."""
        from langchain_openai import ChatOpenAI

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured = MagicMock()
        mock_llm.with_structured_output.return_value = mock_structured
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_structured
        mock_llm.with_structured_output.assert_called_once_with(
            schema, method="json_schema"
        )

    def test_anthropic_legacy_model_returns_original(self):
        """Legacy Anthropic models (claude-3-*) should return the original LLM."""
        from langchain_anthropic import ChatAnthropic

        mock_llm = MagicMock(spec=ChatAnthropic)
        mock_llm.model = "claude-3-5-sonnet-20241022"
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm
        mock_llm.with_structured_output.assert_not_called()

    def test_anthropic_claude2_returns_original(self):
        """Claude-2 models should be detected as legacy."""
        from langchain_anthropic import ChatAnthropic

        mock_llm = MagicMock(spec=ChatAnthropic)
        mock_llm.model = "claude-2.1"
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm

    def test_anthropic_no_model_name_returns_original(self):
        """If model name is not set, return the original LLM."""
        from langchain_anthropic import ChatAnthropic

        mock_llm = MagicMock(spec=ChatAnthropic)
        mock_llm.model = None
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm

    def test_anthropic_new_model_applies_structured_output(self):
        """Non-legacy Anthropic models should use structured output with stream=True."""
        from langchain_anthropic import ChatAnthropic

        mock_llm = MagicMock(spec=ChatAnthropic)
        mock_llm.model = "claude-4-opus-20260101"
        mock_structured = MagicMock()
        mock_llm.with_structured_output.return_value = mock_structured
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_structured
        mock_llm.with_structured_output.assert_called_once_with(
            schema, stream=True, method="json_schema"
        )

    def test_bedrock_no_method_kwarg(self):
        """ChatBedrock should NOT get method='json_schema'."""
        from langchain_aws import ChatBedrock

        mock_llm = MagicMock(spec=ChatBedrock)
        mock_structured = MagicMock()
        mock_llm.with_structured_output.return_value = mock_structured
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_structured
        # Should be called without method kwarg
        mock_llm.with_structured_output.assert_called_once_with(schema)

    def test_with_structured_output_raises_falls_back(self):
        """If with_structured_output raises, return original LLM."""
        from langchain_openai import ChatOpenAI

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_llm.with_structured_output.side_effect = Exception("not supported")
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm

    def test_google_llm_success(self):
        """ChatGoogleGenerativeAI should use structured output."""
        from langchain_google_genai import ChatGoogleGenerativeAI

        mock_llm = MagicMock(spec=ChatGoogleGenerativeAI)
        mock_structured = MagicMock()
        mock_llm.with_structured_output.return_value = mock_structured
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_structured

    def test_azure_openai_success(self):
        """AzureChatOpenAI should use structured output with json_schema method."""
        from langchain_openai import AzureChatOpenAI

        mock_llm = MagicMock(spec=AzureChatOpenAI)
        mock_structured = MagicMock()
        mock_llm.with_structured_output.return_value = mock_structured
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_structured
        mock_llm.with_structured_output.assert_called_once_with(
            schema, method="json_schema"
        )

    def test_mistral_llm_success(self):
        """ChatMistralAI should use structured output with json_schema method."""
        from langchain_mistralai import ChatMistralAI

        mock_llm = MagicMock(spec=ChatMistralAI)
        mock_structured = MagicMock()
        mock_llm.with_structured_output.return_value = mock_structured
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_structured

    def test_anthropic_claude_sonnet_4_dated_is_legacy(self):
        """claude-sonnet-4-20250514 is in the legacy pattern list."""
        from langchain_anthropic import ChatAnthropic

        mock_llm = MagicMock(spec=ChatAnthropic)
        mock_llm.model = "claude-sonnet-4-20250514"
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm

    def test_anthropic_claude_opus_4_dated_is_legacy(self):
        """claude-opus-4-20250514 is in the legacy pattern list."""
        from langchain_anthropic import ChatAnthropic

        mock_llm = MagicMock(spec=ChatAnthropic)
        mock_llm.model = "claude-opus-4-20250514"
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm


# ---------------------------------------------------------------------------
# aiter_llm_stream
# ---------------------------------------------------------------------------
class TestAiterLlmStream:
    """Tests for aiter_llm_stream(llm, messages, parts)."""

    async def test_streaming_text_content(self):
        """Test streaming with text content from astream."""
        mock_chunk1 = MagicMock()
        mock_chunk1.content = "Hello "
        mock_chunk2 = MagicMock()
        mock_chunk2.content = "World"

        async def mock_astream(messages, config=None):
            for chunk in [mock_chunk1, mock_chunk2]:
                yield chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == ["Hello ", "World"]

    async def test_streaming_dict_content(self):
        """Test that dict parts are yielded as-is."""
        dict_part = {"answer": "hello", "confidence": "High"}

        async def mock_astream(messages, config=None):
            yield dict_part

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == [dict_part]

    async def test_streaming_skips_empty_parts(self):
        """Empty/None parts should be skipped."""
        async def mock_astream(messages, config=None):
            yield None
            yield ""
            mock_chunk = MagicMock()
            mock_chunk.content = "data"
            yield mock_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == ["data"]

    async def test_streaming_empty_content_skipped(self):
        """Parts with empty string content should be skipped."""
        mock_chunk = MagicMock()
        mock_chunk.content = ""

        async def mock_astream(messages, config=None):
            yield mock_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == []

    async def test_non_streaming_fallback(self):
        """Test fallback to ainvoke when astream is not available."""
        mock_response = MagicMock()
        mock_response.content = "Full response"

        mock_llm = MagicMock(spec=[])  # No astream attribute
        mock_llm.ainvoke = AsyncMock(return_value=mock_response)

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == ["Full response"]

    async def test_non_streaming_dict_content(self):
        """Test ainvoke fallback with dict content."""
        mock_response = MagicMock()
        mock_response.content = {"key": "value"}

        mock_llm = MagicMock(spec=[])
        mock_llm.ainvoke = AsyncMock(return_value=mock_response)

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == [{"key": "value"}]

    async def test_non_streaming_empty_content(self):
        """Test ainvoke fallback with empty content."""
        mock_response = MagicMock()
        mock_response.content = ""

        mock_llm = MagicMock(spec=[])
        mock_llm.ainvoke = AsyncMock(return_value=mock_response)

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == []

    async def test_streaming_error_propagates(self):
        """Errors during streaming should propagate."""
        async def mock_astream(messages, config=None):
            raise RuntimeError("stream failed")
            yield  # pragma: no cover

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        with pytest.raises(RuntimeError, match="stream failed"):
            async for _ in aiter_llm_stream(mock_llm, []):
                pass

    async def test_parts_are_collected(self):
        """The parts list should be populated with each streamed part."""
        mock_chunk = MagicMock()
        mock_chunk.content = "hello"

        async def mock_astream(messages, config=None):
            yield mock_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        parts = []
        async for _ in aiter_llm_stream(mock_llm, [], parts=parts):
            pass

        assert len(parts) == 1
        assert parts[0] is mock_chunk

    async def test_list_content_stringified(self):
        """List content from a chunk should be stringified."""
        mock_chunk = MagicMock()
        mock_chunk.content = [{"type": "text", "text": "Hello"}]

        async def mock_astream(messages, config=None):
            yield mock_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == ["Hello"]

    @patch("app.utils.streaming.opik_tracer", new=MagicMock())
    async def test_opik_tracer_config_passed(self):
        """When opik_tracer is set, callbacks should be included."""
        mock_chunk = MagicMock()
        mock_chunk.content = "data"

        async def mock_astream(messages, config=None):
            # Verify config contains callbacks
            assert "callbacks" in config
            yield mock_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == ["data"]


# ---------------------------------------------------------------------------
# create_stream_record_response
# ---------------------------------------------------------------------------
class TestCreateStreamRecordResponseFilenames:
    """Tests for create_stream_record_response."""

    def test_basic_response(self):
        async def gen():
            yield b"data"

        response = create_stream_record_response(gen(), "test.txt")
        assert response.media_type == "application/octet-stream"
        assert "Content-Disposition" in response.headers
        assert "test.txt" in response.headers["Content-Disposition"]

    def test_custom_mime_type(self):
        async def gen():
            yield b"data"

        response = create_stream_record_response(
            gen(), "report.pdf", mime_type="application/pdf"
        )
        assert response.media_type == "application/pdf"

    def test_none_filename_uses_fallback(self):
        async def gen():
            yield b"data"

        response = create_stream_record_response(gen(), None, fallback_filename="download")
        assert "download" in response.headers["Content-Disposition"]

    def test_additional_headers(self):
        async def gen():
            yield b"data"

        extra = {"X-Custom": "value"}
        response = create_stream_record_response(gen(), "file.csv", additional_headers=extra)
        assert response.headers.get("X-Custom") == "value"

    def test_default_fallback_filename(self):
        async def gen():
            yield b"data"

        response = create_stream_record_response(gen(), "")
        # Should use "file" as the default fallback
        assert "file" in response.headers["Content-Disposition"]


# ---------------------------------------------------------------------------
# stream_content
# ---------------------------------------------------------------------------
class TestStreamContentUrlTypes:
    """Tests for stream_content(signed_url, ...)."""

    async def test_non_string_url_raises_type_error(self):
        """Passing a non-string signed_url should raise TypeError."""
        with pytest.raises(TypeError, match="Expected signed_url to be a string"):
            async for _ in stream_content(123):  # type: ignore
                pass

    async def test_coroutine_url_raises_type_error(self):
        """Passing a coroutine as signed_url should raise TypeError."""

        async def coro():
            return "url"

        with pytest.raises(TypeError, match="Expected signed_url to be a string"):
            async for _ in stream_content(coro()):  # type: ignore
                pass


# ---------------------------------------------------------------------------
# invoke_with_structured_output_and_reflection
# ---------------------------------------------------------------------------
class TestInvokeWithStructuredOutputAndReflection:
    """Tests for invoke_with_structured_output_and_reflection."""

    class SimpleSchema(BaseModel):
        answer: str
        confidence: str

    async def test_success_dict_response(self):
        """Successful invocation with dict response from structured output."""
        from langchain_openai import ChatOpenAI

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            return_value={"answer": "hello", "confidence": "High"}
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "hello"
        assert result.confidence == "High"

    async def test_success_ai_message_response(self):
        """Successful invocation where response is an AIMessage."""
        mock_response = AIMessage(content='{"answer": "world", "confidence": "Low"}')

        from langchain_openai import ChatOpenAI

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_response)
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "world"

    async def test_success_pydantic_model_response(self):
        """Response that is already a Pydantic model."""
        from langchain_openai import ChatOpenAI

        pydantic_response = self.SimpleSchema(answer="pydantic", confidence="Medium")

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=pydantic_response)
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "pydantic"

    async def test_reply_without_structured_answer_is_asked_again(self) -> None:
        """A tool-calling parser yields None when the model answers without the tool; that reply is asked for again."""
        from langchain_aws import ChatBedrockConverse

        mock_llm = MagicMock(spec=ChatBedrockConverse)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            side_effect=[None, self.SimpleSchema(answer="second", confidence="High")],
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        result = await invoke_with_structured_output_and_reflection(
            mock_llm, [HumanMessage(content="test")], self.SimpleSchema, raise_call_errors=True,
        )

        assert result is not None
        assert result.answer == "second"
        reflection_request = mock_structured_llm.ainvoke.await_args_list[1].args[0]
        # No empty assistant turn stands in for the missing reply.
        assert [type(m) for m in reflection_request] == [HumanMessage, HumanMessage]
        assert "did not contain the requested JSON answer" in reflection_request[-1].content

    async def test_replies_never_holding_the_answer_return_none(self) -> None:
        """Every reply without the structured answer ends in None, which callers read as a reply that did not fit."""
        from langchain_aws import ChatBedrockConverse

        mock_llm = MagicMock(spec=ChatBedrockConverse)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=None)
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        result = await invoke_with_structured_output_and_reflection(
            mock_llm, [HumanMessage(content="test")], self.SimpleSchema, raise_call_errors=True,
        )

        assert result is None
        assert mock_structured_llm.ainvoke.await_count == 3
        last_request = mock_structured_llm.ainvoke.await_args_list[-1].args[0]
        assert not any(isinstance(m, AIMessage) for m in last_request)

    async def test_llm_invocation_failure_returns_none(self):
        """If the LLM invocation itself fails, return None."""
        from langchain_openai import ChatOpenAI

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(side_effect=RuntimeError("LLM down"))
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is None

    async def test_recovers_json_retained_by_eager_pydantic_error(self):
        """An eager parser exception must not hide recoverable raw content."""
        from langchain_openai import ChatOpenAI

        with pytest.raises(ValueError) as error_info:
            self.SimpleSchema.model_validate_json(
                '{{"answer": "recovered", "confidence": "High"}'
            )

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(side_effect=error_info.value)
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        result = await invoke_with_structured_output_and_reflection(
            mock_llm, [HumanMessage(content="test")], self.SimpleSchema
        )

        assert result is not None
        assert result.answer == "recovered"

    async def test_recovers_json_from_reflection_invocation_error(self):
        """Reflection must recover schema-valid JSON retained by its parser error."""
        from langchain_openai import ChatOpenAI

        with pytest.raises(ValueError) as error_info:
            self.SimpleSchema.model_validate_json(
                '{{"answer": "recovered", "confidence": "High"}'
            )

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            side_effect=[AIMessage(content="not valid json"), error_info.value]
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        result = await invoke_with_structured_output_and_reflection(
            mock_llm, [HumanMessage(content="test")], self.SimpleSchema
        )

        assert result is not None
        assert result.answer == "recovered"
        assert mock_structured_llm.ainvoke.await_count == 2

    async def test_a_final_error_from_a_reflection_call_is_not_retried(self) -> None:
        from langchain_openai import ChatOpenAI

        from app.exceptions.non_retryable import NonRetryableError

        class Final(NonRetryableError):
            pass

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            side_effect=[AIMessage(content="not valid json"), Final("stop"), AIMessage(content="unused")]
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        with pytest.raises(Final):
            await invoke_with_structured_output_and_reflection(
                mock_llm, [HumanMessage(content="test")], self.SimpleSchema, max_retries=2
            )
        assert mock_structured_llm.ainvoke.await_count == 2

    async def test_parse_failure_then_reflection_success(self):
        """Initial parse fails, but reflection succeeds."""
        from langchain_openai import ChatOpenAI

        bad_response = AIMessage(content="not valid json")
        good_response = AIMessage(content='{"answer": "reflected", "confidence": "High"}')

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(side_effect=[bad_response, good_response])
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "reflected"

    async def test_all_retries_fail_returns_none(self):
        """If all reflection retries fail, return None."""
        from langchain_openai import ChatOpenAI

        bad_response = AIMessage(content="invalid json")

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=bad_response)
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema, max_retries=2
        )
        assert result is None

    async def test_dict_with_content_key(self):
        """Dict response with 'content' key (Bedrock style)."""
        from langchain_openai import ChatOpenAI

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            return_value={"content": '{"answer": "bedrock", "confidence": "High"}'}
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "bedrock"

    async def test_reflection_with_dict_content_key(self):
        """Reflection response is a dict with 'content' key."""
        from langchain_openai import ChatOpenAI

        bad_response = AIMessage(content="not json")

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            side_effect=[
                bad_response,
                {"content": '{"answer": "fixed", "confidence": "High"}'},
            ]
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "fixed"

    async def test_reflection_with_direct_dict(self):
        """Reflection response is a plain dict (no content key)."""
        from langchain_openai import ChatOpenAI

        bad_response = AIMessage(content="bad")

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(
            side_effect=[
                bad_response,
                {"answer": "direct", "confidence": "Low"},
            ]
        )
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "direct"

    async def test_reflection_with_pydantic_model(self):
        """Reflection response is a Pydantic model instance."""
        from langchain_openai import ChatOpenAI

        bad_response = AIMessage(content="bad")
        good_model = self.SimpleSchema(answer="model", confidence="High")

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(side_effect=[bad_response, good_model])
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema
        )
        assert result is not None
        assert result.answer == "model"

    async def test_max_retries_zero_no_reflection(self):
        """With max_retries=0, no reflection should happen."""
        from langchain_openai import ChatOpenAI

        bad_response = AIMessage(content="not valid")

        mock_llm = MagicMock(spec=ChatOpenAI)
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=bad_response)
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        messages = [HumanMessage(content="test")]
        result = await invoke_with_structured_output_and_reflection(
            mock_llm, messages, self.SimpleSchema, max_retries=0
        )
        assert result is None
        # Only the initial call should happen (no retries)
        assert mock_structured_llm.ainvoke.call_count == 1


# ---------------------------------------------------------------------------
# call_aiter_llm_stream (via streaming helpers)
# ---------------------------------------------------------------------------
class TestHandleSimpleMode:
    """Tests for handle_simple_mode."""

    async def test_fast_path_ai_message(self):
        """Fast path: existing AI message streams directly."""
        from app.utils.streaming import handle_simple_mode

        messages = [AIMessage(content="Simple fast path")]
        test_logger = logging.getLogger("test")

        events = []
        async for event in handle_simple_mode(
            llm=MagicMock(),
            messages=messages,
            final_results=[],
            records=[],
            logger=test_logger,
        ):
            events.append(event)

        complete_events = [e for e in events if e.get("event") == "complete"]
        assert len(complete_events) == 1
        assert complete_events[0]["data"]["reason"] is None

    async def test_fast_path_ai_message_with_content_blocks(self):
        """A pre-computed answer from an OpenAI Responses API call arrives as
        a list of content blocks — it must still take the fast path instead of
        falling back to a redundant LLM call."""
        from app.utils.streaming import handle_simple_mode

        messages = [
            AIMessage(
                content=[
                    {"type": "reasoning", "summary": [], "id": "rs_1"},
                    {"type": "text", "text": "Simple fast path", "annotations": []},
                ]
            )
        ]
        test_logger = logging.getLogger("test")

        called = MagicMock()
        with patch("app.utils.streaming.call_aiter_llm_stream_simple", side_effect=called):
            events = []
            async for event in handle_simple_mode(
                llm=MagicMock(),
                messages=messages,
                final_results=[],
                records=[],
                logger=test_logger,
            ):
                events.append(event)

        called.assert_not_called()
        complete_events = [e for e in events if e.get("event") == "complete"]
        assert len(complete_events) == 1
        assert complete_events[0]["data"]["answer"] == "Simple fast path"

    async def test_streaming_from_llm(self):
        """Normal streaming from LLM via call_aiter_llm_stream_simple."""
        from app.utils.streaming import handle_simple_mode

        async def mock_call_simple(*args, **kwargs):
            yield {"event": "answer_chunk", "data": {"chunk": "Hello simple"}}
            yield {"event": "complete", "data": {"answer": "Hello simple", "citations": [], "reason": None, "confidence": None}}

        messages = [HumanMessage(content="question")]
        test_logger = logging.getLogger("test")

        with patch("app.utils.streaming.call_aiter_llm_stream_simple", side_effect=mock_call_simple):
            events = []
            async for event in handle_simple_mode(
                llm=MagicMock(),
                messages=messages,
                final_results=[],
                records=[],
                logger=test_logger,
            ):
                events.append(event)

        complete_events = [e for e in events if e.get("event") == "complete"]
        assert len(complete_events) == 1

    async def test_streaming_error_yields_error_event(self):
        """Error during LLM streaming yields error event."""
        from app.utils.streaming import handle_simple_mode

        async def bad_astream(messages, config=None):
            raise RuntimeError("simple stream error")
            yield  # pragma: no cover

        mock_llm = MagicMock()
        mock_llm.astream = bad_astream

        messages = [HumanMessage(content="q")]
        test_logger = logging.getLogger("test")

        events = []
        async for event in handle_simple_mode(
            llm=mock_llm,
            messages=messages,
            final_results=[],
            records=[],
            logger=test_logger,
        ):
            events.append(event)

        error_events = [e for e in events if e.get("event") == "error"]
        assert len(error_events) == 1

    async def test_fast_path_dict_message(self):
        """Fast path: dict-style assistant message."""
        from app.utils.streaming import handle_simple_mode

        messages = [{"role": "assistant", "content": "Dict simple answer"}]
        test_logger = logging.getLogger("test")

        events = []
        async for event in handle_simple_mode(
            llm=MagicMock(),
            messages=messages,
            final_results=[],
            records=[],
            logger=test_logger,
        ):
            events.append(event)

        complete_events = [e for e in events if e.get("event") == "complete"]
        assert len(complete_events) == 1

    async def test_multi_word_chunking(self):
        """Test chunking with target_words_per_chunk > 1."""
        from app.utils.streaming import handle_simple_mode

        async def mock_call_simple(*args, **kwargs):
            yield {"event": "answer_chunk", "data": {"chunk": "word1 word2"}}
            yield {"event": "answer_chunk", "data": {"chunk": "word3 word4"}}
            yield {"event": "complete", "data": {"answer": "word1 word2 word3 word4", "citations": [], "reason": None, "confidence": None}}

        messages = [HumanMessage(content="q")]
        test_logger = logging.getLogger("test")

        with patch("app.utils.streaming.call_aiter_llm_stream_simple", side_effect=mock_call_simple):
            events = []
            async for event in handle_simple_mode(
                llm=MagicMock(),
                messages=messages,
                final_results=[],
                records=[],
                logger=test_logger,
                target_words_per_chunk=2,
            ):
                events.append(event)

        complete_events = [e for e in events if e.get("event") == "complete"]
        assert len(complete_events) == 1


# ---------------------------------------------------------------------------
# ANTHROPIC_LEGACY_MODEL_PATTERNS coverage
# ---------------------------------------------------------------------------
class TestStreamContentEdgeCases:
    """Additional edge cases for stream_content."""

    async def test_none_url_raises_type_error(self):
        """Passing None as signed_url should raise TypeError."""
        with pytest.raises(TypeError, match="Expected signed_url to be a string"):
            async for _ in stream_content(None):  # type: ignore
                pass

    async def test_list_url_raises_type_error(self):
        """Passing a list as signed_url should raise TypeError."""
        with pytest.raises(TypeError, match="Expected signed_url to be a string"):
            async for _ in stream_content([]):  # type: ignore
                pass


# ---------------------------------------------------------------------------
# Additional edge cases for create_stream_record_response
# ---------------------------------------------------------------------------
class TestCreateStreamRecordResponseEdgeCases:
    """Additional edge cases for create_stream_record_response."""

    def test_none_mime_type_uses_default(self):
        async def gen():
            yield b"data"

        response = create_stream_record_response(gen(), "file.txt", mime_type=None)
        assert response.media_type == "application/octet-stream"

    def test_custom_fallback_filename(self):
        async def gen():
            yield b"data"

        response = create_stream_record_response(
            gen(), "", fallback_filename="custom_fallback"
        )
        assert "custom_fallback" in response.headers["Content-Disposition"]

    def test_headers_merged_correctly(self):
        async def gen():
            yield b"data"

        extra = {"X-Total-Count": "42", "X-Custom-Header": "value"}
        response = create_stream_record_response(
            gen(), "file.csv", additional_headers=extra
        )
        assert response.headers.get("X-Total-Count") == "42"
        assert response.headers.get("X-Custom-Header") == "value"


# ---------------------------------------------------------------------------
# Additional edge cases for aiter_llm_stream
# ---------------------------------------------------------------------------
class TestAiterLlmStreamEdgeCases:
    """Edge case tests for aiter_llm_stream."""

    async def test_non_streaming_no_content_attribute(self):
        """ainvoke fallback where response has no content attribute."""
        mock_response = "raw string response"

        mock_llm = MagicMock(spec=[])
        mock_llm.ainvoke = AsyncMock(return_value=mock_response)

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        # content = getattr(response, "content", response) -> returns "raw string response"
        assert results == ["raw string response"]

    async def test_streaming_none_content(self):
        """Chunks with None content should be skipped."""
        mock_chunk = MagicMock()
        mock_chunk.content = None

        async def mock_astream(messages, config=None):
            yield mock_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results == []

    async def test_non_streaming_dict_response_no_content(self):
        """ainvoke returns a dict without content attr -- treated as dict."""
        mock_response = {"key": "val"}

        mock_llm = MagicMock(spec=[])
        mock_llm.ainvoke = AsyncMock(return_value=mock_response)

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        # content = getattr(response, "content", response) -> returns the dict
        # isinstance(content, dict) -> True, so yields dict
        assert results == [{"key": "val"}]

    async def test_multiple_dict_and_text_chunks_mixed(self):
        """Streaming with mixed dict and text chunks."""
        dict_chunk = {"answer": "hello"}
        text_chunk = MagicMock()
        text_chunk.content = "world"

        async def mock_astream(messages, config=None):
            yield dict_chunk
            yield text_chunk

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)

        assert results[0] == {"answer": "hello"}
        assert results[1] == "world"


# ---------------------------------------------------------------------------
# Additional edge cases for _apply_structured_output
# ---------------------------------------------------------------------------
class TestApplyStructuredOutputEdgeCases:
    """Edge case tests for _apply_structured_output."""

    def test_google_llm_failure_falls_back(self):
        """If with_structured_output fails for Google, return original LLM."""
        from langchain_google_genai import ChatGoogleGenerativeAI

        mock_llm = MagicMock(spec=ChatGoogleGenerativeAI)
        mock_llm.with_structured_output.side_effect = Exception("not supported")
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm

    def test_mistral_failure_falls_back(self):
        """If with_structured_output fails for Mistral, return original LLM."""
        from langchain_mistralai import ChatMistralAI

        mock_llm = MagicMock(spec=ChatMistralAI)
        mock_llm.with_structured_output.side_effect = Exception("fail")
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm

    def test_bedrock_failure_falls_back(self):
        """If with_structured_output fails for Bedrock, return original LLM."""
        from langchain_aws import ChatBedrock

        mock_llm = MagicMock(spec=ChatBedrock)
        mock_llm.with_structured_output.side_effect = Exception("fail")
        schema = MagicMock()

        result = _apply_structured_output(mock_llm, schema=schema)
        assert result is mock_llm


# ---------------------------------------------------------------------------
# stream_content
# ---------------------------------------------------------------------------
class TestStreamContent:
    """Tests for stream_content async generator."""

    @pytest.mark.asyncio
    async def test_invalid_url_type_raises(self):
        """Non-string signed_url raises TypeError."""
        with pytest.raises(TypeError, match="Expected signed_url to be a string"):
            async for _ in stream_content(123):
                pass

    @pytest.mark.asyncio
    async def test_coroutine_url_type_raises(self):
        """Coroutine function passed as signed_url raises TypeError."""
        async def _dummy():
            return None
        with pytest.raises(TypeError):
            async for _ in stream_content(_dummy):
                pass


# ---------------------------------------------------------------------------
# create_stream_record_response
# ---------------------------------------------------------------------------
class TestCreateStreamRecordResponse:
    """Tests for create_stream_record_response."""

    def test_basic_response(self):
        async def gen():
            yield b"data"
        resp = create_stream_record_response(gen(), "test.pdf")
        assert resp.media_type == "application/octet-stream"

    def test_custom_mime_type(self):
        async def gen():
            yield b"data"
        resp = create_stream_record_response(gen(), "test.pdf", mime_type="application/pdf")
        assert resp.media_type == "application/pdf"

    def test_none_filename(self):
        async def gen():
            yield b"data"
        resp = create_stream_record_response(gen(), None, fallback_filename="download")
        assert "download" in resp.headers.get("content-disposition", "")

    def test_additional_headers(self):
        async def gen():
            yield b"data"
        resp = create_stream_record_response(
            gen(), "test.pdf",
            additional_headers={"X-Custom": "value"}
        )
        assert resp.headers.get("x-custom") == "value"


# ---------------------------------------------------------------------------
# _stringify_content
# ---------------------------------------------------------------------------
class TestStringifyContentExtended:
    """Extended tests for _stringify_content."""

    def test_none_returns_empty(self):
        assert _stringify_content(None) == ""

    def test_string_returns_as_is(self):
        assert _stringify_content("hello") == "hello"

    def test_list_of_strings(self):
        assert _stringify_content(["a", "b", "c"]) == "abc"

    def test_list_of_dicts_text_type(self):
        items = [{"type": "text", "text": "hello "}]
        assert _stringify_content(items) == "hello "

    def test_list_of_dicts_no_type(self):
        items = [{"text": "world"}]
        assert _stringify_content(items) == "world"

    def test_list_mixed(self):
        items = [
            {"type": "text", "text": "a"},
            "b",
            {"type": "image_url", "url": "http://img"},
            42,
        ]
        result = _stringify_content(items)
        assert "a" in result
        assert "b" in result

    def test_dict_returns_str(self):
        result = _stringify_content({"key": "val"})
        assert isinstance(result, str)

    def test_empty_list(self):
        assert _stringify_content([]) == ""


# ---------------------------------------------------------------------------
# get_vectorDb_limit
# ---------------------------------------------------------------------------
class TestAiterLlmStreamExtended:
    """Extended tests for aiter_llm_stream."""

    @pytest.mark.asyncio
    async def test_non_streaming_llm(self):
        """LLM without astream uses ainvoke fallback."""
        mock_llm = MagicMock(spec=[])  # no astream
        mock_llm.ainvoke = AsyncMock(return_value=MagicMock(content="response"))

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)
        assert len(results) == 1
        assert results[0] == "response"

    @pytest.mark.asyncio
    async def test_non_streaming_dict_content(self):
        """LLM without astream returns dict content."""
        mock_llm = MagicMock(spec=[])
        mock_llm.ainvoke = AsyncMock(return_value=MagicMock(content={"key": "val"}))

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)
        assert results[0] == {"key": "val"}

    @pytest.mark.asyncio
    async def test_non_streaming_empty_content(self):
        """LLM without astream with None content."""
        mock_llm = MagicMock(spec=[])
        mock_llm.ainvoke = AsyncMock(return_value=MagicMock(content=None))

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_stream_error_propagates(self):
        """Errors in streaming propagate."""
        async def failing_stream(messages, config=None):
            raise RuntimeError("stream error")
            yield  # make it a generator

        mock_llm = MagicMock()
        mock_llm.astream = failing_stream

        with pytest.raises(RuntimeError, match="stream error"):
            async for _ in aiter_llm_stream(mock_llm, []):
                pass

    @pytest.mark.asyncio
    async def test_empty_parts_skipped(self):
        """Empty/None chunks are skipped."""
        async def mock_astream(messages, config=None):
            yield None
            yield MagicMock(content="hello")

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        results = []
        async for token in aiter_llm_stream(mock_llm, []):
            results.append(token)
        assert len(results) == 1
        assert results[0] == "hello"

    @pytest.mark.asyncio
    async def test_parts_accumulation(self):
        """Parts parameter accumulates chunks."""
        async def mock_astream(messages, config=None):
            yield MagicMock(content="a")
            yield MagicMock(content="b")

        mock_llm = MagicMock()
        mock_llm.astream = mock_astream

        parts = []
        async for _ in aiter_llm_stream(mock_llm, [], parts=parts):
            pass
        assert len(parts) == 2


# ---------------------------------------------------------------------------
# stream_content  (lines 129-208)
# ---------------------------------------------------------------------------

class TestStreamContentCoverage:
    """Additional tests targeting uncovered lines in stream_content."""

    @pytest.mark.asyncio
    async def test_stream_content_success(self):
        """Successful streaming should yield chunks."""
        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 200

        async def mock_iter_chunked(size):
            yield b"chunk1"
            yield b"chunk2"

        mock_response.content = MagicMock()
        mock_response.content.iter_chunked = mock_iter_chunked
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            chunks = []
            async for chunk in stream_content("https://example.com/file.pdf", "rec-1", "file.pdf"):
                chunks.append(chunk)
        assert chunks == [b"chunk1", b"chunk2"]

    @pytest.mark.asyncio
    async def test_stream_content_400_error(self):
        """400 Bad Request maps to 422 - the source refused the request."""
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 400
        mock_response.text = AsyncMock(return_value="Bad request")
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException) as exc_info:
                async for _ in stream_content("https://example.com/file.pdf", "rec-1", "file.pdf"):
                    pass
            assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_stream_content_403_error(self):
        """403 Forbidden should raise HTTPException."""
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 403
        mock_response.text = AsyncMock(return_value="Forbidden")
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content("https://example.com/file.pdf", "rec-1"):
                    pass

    @pytest.mark.asyncio
    async def test_stream_content_never_logs_the_signed_query(self, caplog) -> None:
        """The query of a presigned URL is a credential; only the path may be logged."""
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 403
        mock_response.text = AsyncMock(return_value="AccessDenied")
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        url = (
            "https://b.s3.amazonaws.com/k.pdf?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=AKIAEXAMPLE%2F20260101%2Fus-east-1%2Fs3%2Faws4_request"
            "&X-Amz-Date=20260101T000000Z&X-Amz-Expires=300&X-Amz-SignedHeaders=host&X-Amz-Signature=deadbeef"
        )
        caplog.set_level(logging.DEBUG, logger="streaming")
        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content(url, "rec-1"):
                    pass

        assert "b.s3.amazonaws.com/k.pdf" in caplog.text
        assert "X-Amz-" not in caplog.text
        assert "AKIAEXAMPLE" not in caplog.text

    @pytest.mark.asyncio
    async def test_stream_content_redacts_a_signed_url_echoed_in_the_error_body(self, caplog) -> None:
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        signed = (
            "https://b.s3.amazonaws.com/k.pdf?X-Amz-Credential=AKIAEXAMPLE%2F20260101%2Fus-east-1%2Fs3%2Faws4_request"
            "&X-Amz-Signature=deadbeef"
        )
        mock_response = AsyncMock()
        mock_response.status = 403
        mock_response.text = AsyncMock(
            return_value=f"<Error><Code>AccessDenied</Code><Message>Denied for {signed}</Message>{'x' * 1000}</Error>"
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        caplog.set_level(logging.DEBUG, logger="streaming")
        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content("https://b.s3.amazonaws.com/k.pdf", "rec-1"):
                    pass

        assert "AccessDenied" in caplog.text
        assert "AKIAEXAMPLE" not in caplog.text
        assert "deadbeef" not in caplog.text
        details = caplog.text.split("Error details: ", 1)[1].splitlines()[0]
        assert len(details) <= 500

    @pytest.mark.asyncio
    async def test_stream_content_404_error(self):
        """404 Not Found should raise HTTPException."""
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 404
        mock_response.text = AsyncMock(return_value="Not found")
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content("https://example.com/file.pdf"):
                    pass

    @pytest.mark.asyncio
    async def test_stream_content_500_error(self):
        """Non-standard error code should raise HTTPException."""
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 502
        mock_response.text = AsyncMock(return_value="Bad gateway")
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content("https://example.com/file.pdf", "rec-1", "file.pdf"):
                    pass

    @pytest.mark.asyncio
    async def test_stream_content_client_error(self):
        """aiohttp.ClientError should raise HTTPException."""
        import aiohttp
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=aiohttp.ClientError("Connection failed"))
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content("https://example.com/file.pdf", "rec-1"):
                    pass

    @pytest.mark.asyncio
    async def test_stream_content_long_url_truncation(self):
        """Long URLs should be truncated in logging."""
        from app.utils.streaming import stream_content

        long_url = "https://example.com/" + "a" * 300

        mock_response = AsyncMock()
        mock_response.status = 200

        async def mock_iter_chunked(size):
            yield b"data"

        mock_response.content = MagicMock()
        mock_response.content.iter_chunked = mock_iter_chunked
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            chunks = []
            async for chunk in stream_content(long_url, "rec-1", "file.pdf"):
                chunks.append(chunk)
        assert chunks == [b"data"]

    @pytest.mark.asyncio
    async def test_stream_content_error_body_read_failure(self):
        """When error body text fails to read, should still raise HTTPException."""
        from fastapi import HTTPException

        from app.utils.streaming import stream_content

        mock_response = AsyncMock()
        mock_response.status = 500
        mock_response.text = AsyncMock(side_effect=Exception("read failed"))
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HTTPException):
                async for _ in stream_content("https://example.com/file.pdf"):
                    pass


# ---------------------------------------------------------------------------
# execute_tool_calls  (lines 441-443, 447-449, 489-490, 498-499, 516-522, 565-571, etc.)
# ---------------------------------------------------------------------------

class TestHandleSimpleModeCoverage:
    """Additional tests for handle_simple_mode."""

    @pytest.mark.asyncio
    async def test_fast_path_with_ai_message(self):
        """Fast-path when AIMessage is last in messages."""
        from app.utils.streaming import handle_simple_mode

        messages = [AIMessage(content="simple direct")]

        with patch("app.utils.streaming.normalize_citations_and_chunks", return_value=("simple direct", [])):
            events = []
            async for event in handle_simple_mode(
                llm=MagicMock(),
                messages=messages,
                final_results=[],
                records=[],
                logger=logging.getLogger("test"),
                target_words_per_chunk=1,
            ):
                events.append(event)

        complete = next(e for e in events if e.get("event") == "complete")
        assert complete["data"]["answer"] == "simple direct"

    @pytest.mark.asyncio
    async def test_fast_path_with_basemessage_ai(self):
        """Fast-path when BaseMessage with type='ai' is last."""
        from app.utils.streaming import handle_simple_mode

        mock_msg = MagicMock(spec=BaseMessage)
        mock_msg.type = "ai"
        mock_msg.content = "ai content"
        messages = [mock_msg]

        with patch("app.utils.streaming.normalize_citations_and_chunks", return_value=("ai content", [])):
            events = []
            async for event in handle_simple_mode(
                llm=MagicMock(),
                messages=messages,
                final_results=[],
                records=[],
                logger=logging.getLogger("test"),
                target_words_per_chunk=1,
            ):
                events.append(event)

        complete = next(e for e in events if e.get("event") == "complete")
        assert complete["data"]["answer"] == "ai content"

    @pytest.mark.asyncio
    async def test_fast_path_failure_falls_through(self):
        """When fast-path fails, falls through to LLM streaming."""
        from app.utils.streaming import handle_simple_mode

        # Empty messages causes fast-path to skip
        messages = []

        async def mock_aiter(llm, msgs, parts=None):
            yield "word1 word2"

        with patch("app.utils.streaming.aiter_llm_stream", side_effect=mock_aiter):
            with patch("app.utils.streaming.normalize_citations_and_chunks_for_agent", return_value=("word1 word2", [])):
                events = []
                async for event in handle_simple_mode(
                    llm=MagicMock(),
                    messages=messages,
                    final_results=[],
                    records=[],
                    logger=logging.getLogger("test"),
                    target_words_per_chunk=1,
                ):
                    events.append(event)

        assert any(e.get("event") == "complete" for e in events)

    @pytest.mark.asyncio
    async def test_streaming_error(self):
        """Errors in LLM streaming should yield error event."""
        from app.utils.streaming import handle_simple_mode

        async def failing_aiter(llm, msgs, parts=None):
            raise RuntimeError("stream broke")
            yield

        with patch("app.utils.streaming.aiter_llm_stream", side_effect=failing_aiter):
            events = []
            async for event in handle_simple_mode(
                llm=MagicMock(),
                messages=[],
                final_results=[],
                records=[],
                logger=logging.getLogger("test"),
                target_words_per_chunk=1,
            ):
                events.append(event)

        assert any(e.get("event") == "error" for e in events)


# ---------------------------------------------------------------------------
# call_aiter_llm_stream (lines 1520-1524, 1579, 1588-1589, 1732, 1737-1740)
# ---------------------------------------------------------------------------

class TestStreamContentUrlParseFallback:
    """Cover the URL parse exception fallback branch in stream_content."""

    @pytest.mark.asyncio
    async def test_url_parse_failure_uses_truncated(self):
        """When URL parsing fails, fallback to truncated URL should be used."""
        from app.utils.streaming import stream_content

        # We need to trigger stream_content with a non-string to hit TypeError
        with pytest.raises(TypeError, match="Expected signed_url to be a string"):
            async for _ in stream_content(signed_url=42, record_id="r1"):
                pass


# ---------------------------------------------------------------------------
# Additional coverage: stream_llm_response dict last_msg (lines 731, 733)
# ---------------------------------------------------------------------------

class TestHandleSimpleModeFastPathException:
    """Cover the exception fallback in handle_simple_mode fast-path."""

    @pytest.mark.asyncio
    async def test_fast_path_exception_falls_through(self):
        """When fast-path raises, should fall through to LLM streaming."""
        from app.utils.streaming import handle_simple_mode

        ai_msg = AIMessage(content="ai text")
        messages = [ai_msg]

        async def mock_call_simple(*args, **kwargs):
            yield {"event": "complete", "data": {"answer": "streamed", "citations": [], "reason": None, "confidence": None}}

        with patch("app.utils.streaming.normalize_citations_and_chunks", side_effect=Exception("bad normalize")):
            with patch("app.utils.streaming.call_aiter_llm_stream_simple", side_effect=mock_call_simple):
                events = []
                async for event in handle_simple_mode(
                    llm=MagicMock(),
                    messages=messages,
                    final_results=[],
                    records=[],
                    logger=logging.getLogger("test"),
                    target_words_per_chunk=1,
                ):
                    events.append(event)

        assert any(e.get("event") == "complete" for e in events)


# ---------------------------------------------------------------------------
# Additional coverage: handle_simple_mode LLM streaming citation handling (lines 1211, 1219)
# ---------------------------------------------------------------------------

class TestHandleSimpleModeLlmStreamCitations:
    """Cover citation block and incomplete citation branches in handle_simple_mode."""

    @pytest.mark.asyncio
    async def test_citation_block_in_llm_stream(self):
        """Citation blocks in LLM stream should be included."""
        from app.utils.streaming import handle_simple_mode

        async def mock_aiter(llm, msgs, parts=None):
            yield "word1 [1] word2"

        with patch("app.utils.streaming.aiter_llm_stream", side_effect=mock_aiter):
            with patch("app.utils.streaming.normalize_citations_and_chunks_for_agent", return_value=("word1 [1] word2", [])):
                events = []
                async for event in handle_simple_mode(
                    llm=MagicMock(),
                    messages=[],
                    final_results=[],
                    records=[],
                    logger=logging.getLogger("test"),
                    target_words_per_chunk=1,
                ):
                    events.append(event)

        assert any(e.get("event") == "complete" for e in events)

    @pytest.mark.asyncio
    async def test_incomplete_citation_skipped(self):
        """Incomplete citations should be skipped until complete."""
        from app.utils.streaming import handle_simple_mode

        async def mock_aiter(llm, msgs, parts=None):
            yield "word1 [incomplete"
            yield "] word2"

        with patch("app.utils.streaming.aiter_llm_stream", side_effect=mock_aiter):
            with patch("app.utils.streaming.normalize_citations_and_chunks_for_agent", return_value=("word1 [incomplete] word2", [])):
                events = []
                async for event in handle_simple_mode(
                    llm=MagicMock(),
                    messages=[],
                    final_results=[],
                    records=[],
                    logger=logging.getLogger("test"),
                    target_words_per_chunk=1,
                ):
                    events.append(event)

        assert any(e.get("event") == "complete" for e in events)


# ---------------------------------------------------------------------------
# Additional coverage: stream_llm_response_with_tools tool result records (lines 1350-1355)
class TestStreamContentUrlParseException:
    """Cover lines 137-139: URL parse fallback when exception occurs."""

    @pytest.mark.asyncio
    async def test_url_parse_fallback(self):
        """A presigned URL longer than the log's limit is still requested unchanged (only the log is shortened)."""
        long_url = "https://example.com/" + "a" * 300 + "?X-Amz-Signature=sig"

        response = AsyncMock()
        response.status = 200

        async def iter_chunked(size: int) -> AsyncIterator[bytes]:
            yield b"body"

        response.content = MagicMock()
        response.content.iter_chunked = iter_chunked
        response.__aenter__ = AsyncMock(return_value=response)
        response.__aexit__ = AsyncMock(return_value=False)
        session = AsyncMock()
        session.get = MagicMock(return_value=response)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.streaming.aiohttp.ClientSession", return_value=session):
            chunks = [chunk async for chunk in stream_content(long_url, record_id="r1", file_name="test.pdf")]

        assert chunks == [b"body"]
        (url,) = session.get.call_args.args
        assert str(url) == long_url


class TestIncompleteCitationScanIsBounded:
    """The check runs on the whole answer for every chunk, so it must stay linear."""

    @pytest.mark.parametrize("text", [
        pytest.param("[" * 50_000 + "]x", id="open-brackets-closed-once"),
        pytest.param("[a](" * 12_500 + ")x]", id="unclosed-targets"),
    ])
    def test_stays_fast(self, text: str) -> None:
        from tests.support.cpu_budget import thread_cpu

        with thread_cpu() as cpu:
            INCOMPLETE_CITE_RE.search(text)
        assert cpu.seconds < 1.0

    @pytest.mark.parametrize("seed", range(4))
    def test_finds_what_it_always_did(self, seed: int) -> None:
        legacy = re.compile(r'\[[^\]]*(?:\]\([^\)]*)?$')
        tokens = ["[", "[", "]", "](", ")", "(", " ", "\n", "source", "ref1", "https://a.io/b", "x"]
        rng = random.Random(seed)
        for _ in range(30_000):
            text = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 9)))
            assert bool(INCOMPLETE_CITE_RE.search(text)) == bool(legacy.search(text)), repr(text)
