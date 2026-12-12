"""`repair_diff_blocks` (`app/utils/diff_blocks.py`): miscounted hunk headers in an answer's diff blocks are recounted
from their bodies so `git apply` accepts them, empty hunks are dropped, and nothing else in the answer changes."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from app.utils import diff_blocks
from app.utils.diff_blocks import ends_inside_open_fence, repair_diff_blocks


def _block(diff: str, lang: str = "diff") -> str:
    return f"The fix:\n\n```{lang}\n{diff}```\n\nThat is all."


ORIGINAL = "".join(f"line {n}\n" for n in range(1, 21))

MISCOUNTED = (
    "--- a/f.py\n+++ b/f.py\n"
    "@@ -9,7 +9,8 @@ def foo():\n"  # body: 3 context + 1 removed + 2 added + 1 context -> -9,5 +9,6
    " line 9\n line 10\n line 11\n-line 12\n+line twelve\n+line twelve and a half\n line 13\n"
)
RECOUNTED = (
    "--- a/f.py\n+++ b/f.py\n"
    "@@ -9,5 +9,6 @@ def foo():\n"
    " line 9\n line 10\n line 11\n-line 12\n+line twelve\n+line twelve and a half\n line 13\n"
)


class TestRecount:
    def test_miscounted_header_is_recounted_and_body_kept(self) -> None:
        assert repair_diff_blocks(_block(MISCOUNTED)) == _block(RECOUNTED)

    def test_correct_diff_is_unchanged(self) -> None:
        assert repair_diff_blocks(_block(RECOUNTED)) == _block(RECOUNTED)

    def test_omitted_count_stays_omitted_when_right(self) -> None:
        diff = "--- a/f.py\n+++ b/f.py\n@@ -3 +3 @@\n-line 3\n+line three\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    def test_every_hunk_of_every_file_is_recounted(self) -> None:
        two = MISCOUNTED + MISCOUNTED.replace("f.py", "g.py").replace("@@ -9,7 +9,8", "@@ -1,1 +1,1")
        out = repair_diff_blocks(_block(two))
        assert out.count("@@ -9,5 +9,6 @@") == 1 and out.count("@@ -1,5 +1,6 @@") == 1

    def test_patch_fence_is_repaired_too(self) -> None:
        assert repair_diff_blocks(_block(MISCOUNTED, "patch")) == _block(RECOUNTED, "patch")

    def test_blank_context_line_gets_its_space(self) -> None:
        diff = "--- a/f.py\n+++ b/f.py\n@@ -1,9 +1,9 @@\n a\n\n-b\n+c\n"
        assert repair_diff_blocks(_block(diff)) == _block("--- a/f.py\n+++ b/f.py\n@@ -1,3 +1,3 @@\n a\n \n-b\n+c\n")

    def test_removed_line_starting_with_dashes_stays_in_its_hunk(self) -> None:
        diff = "--- a/q.sql\n+++ b/q.sql\n@@ -1,9 +1,9 @@\n select 1;\n--- old comment\n+-- new comment\n"
        out = repair_diff_blocks(_block(diff))
        assert "@@ -1,2 +1,2 @@\n select 1;\n--- old comment\n+-- new comment\n" in out


    def test_replaced_line_that_looks_like_a_file_header_stays_in_its_hunk(self) -> None:
        # "-- old" replaced by "++ new": the body lines read "--- old" / "+++ new", and the next hunk follows.
        diff = (
            "--- a/q.sql\n+++ b/q.sql\n@@ -1,3 +1,3 @@\n select 1;\n--- old\n+++ new\n"
            "@@ -9,2 +9,2 @@\n x\n-y\n+z\n"
        )
        out = repair_diff_blocks(_block(diff))
        assert "@@ -1,2 +1,2 @@\n select 1;\n--- old\n+++ new\n@@ -9,2 +9,2 @@" in out

    def test_replaced_header_like_lines_at_the_end_of_the_block_are_kept(self) -> None:
        diff = "--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n select 1;\n--- old\n+++ new\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    def test_a_second_file_header_after_a_completed_hunk_starts_a_new_section(self) -> None:
        diff = "--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-old\n+new\n--- a/g.py\n+++ b/g.py\n@@ -1 +1 @@\n-x\n+y\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    def test_an_empty_file_section_after_a_hunk_is_dropped_not_absorbed(self) -> None:
        diff = "--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-old\n+new\n--- a/empty.py\n+++ b/empty.py\n"
        assert repair_diff_blocks(_block(diff)) == _block("--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-old\n+new\n")

    def test_a_file_boundary_with_other_prefixes_holds_under_a_miscounted_header(self) -> None:
        diff = (
            "--- old/f.py\n+++ new/f.py\n@@ -1,9 +1,9 @@\n-old\n+new\n"
            "--- old/g.py\n+++ new/g.py\n@@ -3 +3 @@\n-x\n+y\n"
        )
        out = repair_diff_blocks(_block(diff))
        assert "@@ -1,1 +1,1 @@\n-old\n+new\n--- old/g.py\n+++ new/g.py\n@@ -3 +3 @@" in out

class TestTextAfterTheHunk:
    def test_confidence_trailer_inside_the_fence_is_not_counted_into_the_hunk_and_is_dropped(self) -> None:
        # One SWE-bench Lite answer put PipesHub's "---" / "Confidence:" trailer inside the diff fence; its header was
        # right, and counting the trailer into the hunk would have broken a diff that applied. Copied with the patch,
        # the trailer corrupts it, so it goes.
        diff = RECOUNTED + " \n---\nConfidence: High\n"
        expected = RECOUNTED.replace("@@ -9,5 +9,6 @@", "@@ -9,6 +9,7 @@") + " \n"
        assert repair_diff_blocks(_block(diff)) == _block(expected)

    @pytest.mark.parametrize("trailer", ["Confidence: high", "**Confidence:** Medium", "---\n\n**Confidence**: Medium"])
    def test_any_confidence_trailer_after_the_last_hunk_is_dropped(self, trailer: str) -> None:
        assert repair_diff_blocks(_block(RECOUNTED + "\n" + trailer + "\n")) == _block(RECOUNTED)

    def test_a_lone_rule_the_header_does_not_count_is_kept_out_of_the_hunk(self) -> None:
        assert repair_diff_blocks(_block(RECOUNTED + "---\n")) == _block(RECOUNTED + "---\n")

    def test_prose_with_a_confidence_line_after_the_hunk_is_kept(self) -> None:
        diff = RECOUNTED + "This renames foo.\nConfidence: high\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    @pytest.mark.parametrize("after", ["---\nConfidence: high", "---\nNote: done"])
    def test_an_over_counted_header_with_text_after_a_rule(self, after: str) -> None:
        # Old count over by one (4 for 3), then "---" and text: the "---" is a rule, not the deletion of a line "--"
        # that would make the count fit. A confidence trailer goes; other text stays, outside the hunk.
        diff = "--- a/f\n+++ b/f\n@@ -1,4 +1,4 @@\n a\n-b\n+B\n c\n"
        fixed = diff.replace("-1,4 +1,4", "-1,3 +1,3")
        expected = fixed if after.startswith("---\nConf") else fixed + after + "\n"
        assert repair_diff_blocks(_block(diff + after + "\n")) == _block(expected)

    def test_a_counted_dash_dash_deletion_before_the_next_hunk_stays_in_its_hunk(self) -> None:
        diff = "--- a/s\n+++ b/s\n@@ -1,2 +1 @@\n x\n---\n@@ -9 +8 @@\n-y\n+z\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    def test_text_after_the_closing_fence_is_left_alone(self) -> None:
        text = f"The fix:\n\n```diff\n{RECOUNTED}```\n\n---\nConfidence: high"
        assert repair_diff_blocks(text) == text  # the answer's trailer: the caller's confidence parser takes it

    def test_deleting_a_line_of_two_dashes_at_the_end_is_kept(self) -> None:
        # Body line "---" is the removal of a line "--"; the header counts it, so it is not a trailer rule.
        diff = "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +0,0 @@\n---\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    def test_prose_line_ends_the_hunk(self) -> None:
        diff = MISCOUNTED + "That changes one line.\n"
        assert repair_diff_blocks(_block(diff)) == _block(RECOUNTED + "That changes one line.\n")

    def test_blank_context_line_at_the_end_is_kept(self) -> None:
        diff = "--- a/f.py\n+++ b/f.py\n@@ -1,3 +1,3 @@\n a\n-b\n+c\n \n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)


CONF = "--- a/c.yml\n+++ b/c.yml\n@@ -1,2 +1,2 @@\n name: x\n-Confidence: high\n+Confidence: low\n"
CONF_FILE = {"c.yml": "name: x\nConfidence: high\n"}
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _patch(answer: str) -> str:
    return answer.split("```diff\n", 1)[1].split("```", 1)[0]


def _applies(tmp_path, files: dict[str, str], patch: str) -> bool:
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "p.diff").write_text(patch)
    return subprocess.run(["git", "apply", "--check", "p.diff"], cwd=tmp_path, capture_output=True).returncode == 0


class TestTextAfterTheLastHunk:
    """Only a confidence trailer after a diff's last hunk inside its fence goes: never code, prose, or text after the
    fence, and what is left applies."""

    @needs_git
    def test_removed_and_added_confidence_lines_are_code_and_the_trailer_after_them_goes(self, tmp_path) -> None:
        out = repair_diff_blocks(_block(CONF + "\n---\nConfidence: high\n"))
        assert _patch(out) == CONF
        assert _applies(tmp_path, CONF_FILE, _patch(out))

    def test_a_context_confidence_line_last_in_the_hunk_is_kept(self) -> None:
        diff = "--- a/c.yml\n+++ b/c.yml\n@@ -1,2 +1,2 @@\n-name: x\n+name: y\n Confidence: high\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)

    @needs_git
    def test_deleting_a_markdown_rule_stays_in_the_hunk_while_the_trailer_goes(self, tmp_path) -> None:
        diff = "--- a/d.md\n+++ b/d.md\n@@ -1,3 +1,2 @@\n # T\n----\n body\n"
        out = repair_diff_blocks(_block(diff + "---\n**Confidence:** Very High\n"))
        assert _patch(out) == diff
        assert _applies(tmp_path, {"d.md": "# T\n---\nbody\n"}, _patch(out))

    @needs_git
    def test_a_counted_dash_dash_deletion_survives_a_trailer_after_it(self, tmp_path) -> None:
        diff = "--- a/s.sql\n+++ b/s.sql\n@@ -1,2 +1 @@\n select 1;\n---\n"
        out = repair_diff_blocks(_block(diff + "\n---\nConfidence: high\n"))
        assert _patch(out) == diff
        assert _applies(tmp_path, {"s.sql": "select 1;\n--\n"}, _patch(out))

    @needs_git
    def test_a_counted_dash_dash_deletion_right_before_a_trailer_stays_in_its_hunk(self, tmp_path) -> None:
        # Both counts take in the "---" (old 2: "select 1;" and "--"), so it is a deletion, not the trailer's rule.
        diff = "--- a/s.sql\n+++ b/s.sql\n@@ -1,2 +1 @@\n-select 1;\n+SELECT 1;\n---\n"
        out = repair_diff_blocks(_block(diff + "Confidence: high\n"))
        assert _patch(out) == diff
        assert _applies(tmp_path, {"s.sql": "select 1;\n--\n"}, _patch(out))

    @needs_git
    def test_a_counted_header_like_pair_at_the_end_of_the_block_is_kept(self, tmp_path) -> None:
        # "-- x" replaced by "++ x" names a file on both sides, but the header still owes both lines.
        diff = "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n--- x\n+++ x\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)
        assert _applies(tmp_path, {"f.txt": "-- x\n"}, diff)

    @needs_git
    def test_a_counted_pair_with_git_prefixes_is_kept_as_body(self, tmp_path) -> None:
        # The hunk owes one more line each side, so git reads the pair as "-- a/x" replaced by "++ b/x".
        diff = "--- a/f.txt\n+++ b/f.txt\n@@ -1,2 +1,2 @@\n-old\n+new\n--- a/x\n+++ b/x\n"
        assert repair_diff_blocks(_block(diff)) == _block(diff)
        assert _applies(tmp_path, {"f.txt": "old\n-- a/x\n"}, diff)

    @pytest.mark.parametrize("pair", ["--- x{k}\n+++ y{k}\n", "--- a/x\n+++ b/x\n"])
    def test_header_like_pairs_never_recount_the_hunk(self, monkeypatch, pair: str) -> None:
        # Recounting the hunk so far at each pair made a hunk of such pairs quadratic; the scan keeps running counts.
        n = 200
        body = "".join(pair.format(k=k) for k in range(n))
        diff = f"--- a/f\n+++ b/f\n@@ -1,{n} +1,{n} @@\n" + body
        calls = []
        real = diff_blocks._counts
        monkeypatch.setattr(diff_blocks, "_counts", lambda body: calls.append(1) or real(body))
        assert repair_diff_blocks(_block(diff)) == _block(diff)
        assert len(calls) < 5

    @needs_git
    def test_a_lone_rule_after_a_header_over_counted_by_two_is_not_counted(self, tmp_path) -> None:
        diff = "--- a/f\n+++ b/f\n@@ -1,5 +1,4 @@\n a\n-b\n+B\n c\n---\n"
        out = repair_diff_blocks(_block(diff))
        assert "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n---\n" in out
        assert _applies(tmp_path, {"f": "a\nb\nc\n"}, _patch(out))

    def test_a_sentence_starting_with_confidence_after_the_fence_is_kept(self) -> None:
        text = f"The fix:\n\n```diff\n{CONF}```\n\nConfidence-weighted ranking now applies to every search."
        assert repair_diff_blocks(text) == text

    @pytest.mark.parametrize("line", ["Confidence-weighted ranking now applies.", "Confidence: high. Note: run it first."])
    def test_a_confidence_sentence_inside_the_fence_is_prose_and_kept(self, line: str) -> None:
        assert repair_diff_blocks(_block(CONF + "\n" + line + "\n")) == _block(CONF + "\n" + line + "\n")

    @needs_git
    def test_with_two_diff_blocks_prose_between_them_and_text_after_them_stay(self, tmp_path) -> None:
        second = "--- a/e.txt\n+++ b/e.txt\n@@ -1 +1 @@\n-a\n+b\n"
        text = f"```diff\n{CONF}```\n\nConfidence: medium for the first.\n\n```diff\n{second}---\nConfidence: high\n```\n\nConfidence: high\n"
        out = repair_diff_blocks(text)
        assert out == text.replace(f"{second}---\nConfidence: high\n", second)
        assert _applies(tmp_path, {**CONF_FILE, "e.txt": "a\n"}, CONF + second)

    @pytest.mark.parametrize(
        ("text", "inside"),
        [("```diff\n" + CONF, True), ("```diff\n" + CONF + "```\n\nConfidence: high", False), ("no fence", False)],
    )
    def test_ends_inside_open_fence(self, text: str, inside: bool) -> None:
        assert ends_inside_open_fence(text) is inside

    def test_an_unclosed_fence_keeps_its_trailer(self) -> None:
        text = "The fix:\n\n```diff\n" + CONF + "---\nConfidence: high\n"
        assert repair_diff_blocks(text) == text

    def test_a_crlf_answer_is_returned_unchanged(self) -> None:
        text = _block(CONF + "---\nConfidence: high\n").replace("\n", "\r\n")
        assert repair_diff_blocks(text) == text

    @pytest.mark.parametrize(
        "text", ["~~~diff\n" + CONF + "---\nConfidence: high\n~~~", "```python\nx = 1\n---\nConfidence: high\n```"]
    )
    def test_a_trailer_in_a_tilde_diff_or_another_code_block_is_kept(self, text: str) -> None:
        assert repair_diff_blocks(text) == text


class TestEmptyHunks:
    def test_empty_hunk_and_its_file_header_are_dropped(self) -> None:
        # The shape one SWE-bench Lite answer had: a second file with a placeholder hunk, which patch calls malformed.
        diff = RECOUNTED + "--- a/docs/settings.txt\n+++ b/docs/settings.txt\n@@ -1,0 +1,0 @@\n"
        assert repair_diff_blocks(_block(diff)) == _block(RECOUNTED)

    def test_git_header_of_a_dropped_file_goes_too(self) -> None:
        diff = RECOUNTED + "diff --git a/d.txt b/d.txt\nindex 1..2 100644\n--- a/d.txt\n+++ b/d.txt\n@@ -1,0 +1,0 @@\n"
        assert repair_diff_blocks(_block(diff)) == _block(RECOUNTED)


class TestLeftAlone:
    def test_text_without_diff_blocks_is_returned_as_is(self) -> None:
        text = "No code here. @@ -1,2 +1,2 @@ in prose."
        assert repair_diff_blocks(text) is text

    def test_other_code_blocks_are_untouched(self) -> None:
        text = "```python\n@@ -1,9 +1,9 @@\nprint(1)\n```"
        assert repair_diff_blocks(text) == text

    def test_unclosed_block_still_streaming_is_untouched(self) -> None:
        text = "The fix:\n\n```diff\n" + MISCOUNTED
        assert repair_diff_blocks(text) == text

    def test_fence_line_with_a_language_does_not_close_the_block(self) -> None:
        # "```python" inside a diff block is not its closing line, so the block is still open.
        text = "```diff\n" + MISCOUNTED + "```python\nprint(1)\n"
        assert repair_diff_blocks(text) == text

    def test_longer_opening_fence_needs_as_long_a_closer(self) -> None:
        text = "````diff\n" + MISCOUNTED + "```\n"
        assert repair_diff_blocks(text) == text
        assert repair_diff_blocks("````diff\n" + MISCOUNTED + "````\n") == "````diff\n" + RECOUNTED + "````\n"

    def test_a_diff_example_inside_another_block_is_that_blocks_text(self) -> None:
        text = "````text\n```diff\n" + MISCOUNTED + "```\n````\n"
        assert repair_diff_blocks(text) == text

    def test_a_diff_block_after_a_closed_outer_block_is_still_repaired(self) -> None:
        text = "````text\n```diff\nexample\n```\n````\n\n" + _block(MISCOUNTED)
        assert repair_diff_blocks(text) == "````text\n```diff\nexample\n```\n````\n\n" + _block(RECOUNTED)

    def test_a_backtick_line_with_inline_code_does_not_hide_the_next_diff_block(self) -> None:
        # "```example``` text" is inline code, not a fence opener, so it cannot pair with the diff block's closer.
        text = "```example``` text\n\n" + _block(MISCOUNTED)
        assert repair_diff_blocks(text) == "```example``` text\n\n" + _block(RECOUNTED)

    def test_an_info_string_that_only_starts_with_patch_is_not_a_diff_block(self) -> None:
        assert repair_diff_blocks(_block(MISCOUNTED, "patchwork")) == _block(MISCOUNTED, "patchwork")
        assert repair_diff_blocks(_block(MISCOUNTED, "diff title=f.py")) == _block(RECOUNTED, "diff title=f.py")

    def test_text_around_the_block_is_kept(self) -> None:
        out = repair_diff_blocks(_block(MISCOUNTED))
        assert out.startswith("The fix:\n\n```diff\n") and out.endswith("```\n\nThat is all.")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_repaired_diff_applies_with_git_where_the_original_does_not(tmp_path) -> None:
    (tmp_path / "f.py").write_text(ORIGINAL)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    def applies(diff: str) -> bool:
        (tmp_path / "p.diff").write_text(diff)
        return subprocess.run(["git", "apply", "--check", "p.diff"], cwd=tmp_path, capture_output=True).returncode == 0

    repaired = repair_diff_blocks(_block(MISCOUNTED)).split("```diff\n", 1)[1].split("```", 1)[0]
    assert not applies(MISCOUNTED)
    assert applies(repaired)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_diff_with_its_trailer_applies_once_repaired(tmp_path) -> None:
    (tmp_path / "f.py").write_text(ORIGINAL)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "p.diff").write_text(
        repair_diff_blocks(_block(RECOUNTED + "---\n**Confidence:** High\n")).split("```diff\n", 1)[1].split("```", 1)[0]
    )
    assert subprocess.run(["git", "apply", "--check", "p.diff"], cwd=tmp_path, capture_output=True).returncode == 0


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("after", ["---\nConfidence: high", "---\nNote: done"])
def test_an_over_counted_hunk_with_a_rule_and_text_after_it_applies(tmp_path, after: str) -> None:
    (tmp_path / "f").write_text("a\nb\nc\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    diff = "--- a/f\n+++ b/f\n@@ -1,4 +1,4 @@\n a\n-b\n+B\n c\n" + after + "\n"
    (tmp_path / "p.diff").write_text(repair_diff_blocks(_block(diff)).split("```diff\n", 1)[1].split("```", 1)[0])
    assert subprocess.run(["git", "apply", "--check", "p.diff"], cwd=tmp_path, capture_output=True).returncode == 0
