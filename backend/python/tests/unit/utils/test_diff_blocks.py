"""`repair_diff_blocks` (`app/utils/diff_blocks.py`): miscounted hunk headers in an answer's diff blocks are recounted
from their bodies so `git apply` accepts them, empty hunks are dropped, and nothing else in the answer changes."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from app.utils.diff_blocks import repair_diff_blocks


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
    def test_confidence_trailer_inside_the_fence_is_not_counted_into_the_hunk(self) -> None:
        # One SWE-bench Lite answer put PipesHub's "---" / "Confidence:" trailer inside the diff fence; its header was
        # right, and counting the trailer into the hunk would have broken a diff that applied.
        diff = RECOUNTED + " \n---\nConfidence: High\n"
        expected = RECOUNTED.replace("@@ -9,5 +9,6 @@", "@@ -9,6 +9,7 @@") + " \n---\nConfidence: High\n"
        assert repair_diff_blocks(_block(diff)) == _block(expected)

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
