"""A Slack file's stored extension comes from its name, never from Slack's type code."""

from __future__ import annotations

import pytest

from app.connectors.sources.slack.common.file_types import file_extension


@pytest.mark.parametrize(("name", "code", "want"), [
    ("notes.txt", "text", "txt"),
    ("build.py", "python", "py"),
    ("README.md", "markdown", "md"),
    ("photo.jpeg", "jpg", "jpeg"),
    ("app.js", "javascript", "js"),
    ("Report.PDF", "pdf", "pdf"),
    ("config.yaml", "binary", "yaml"),
    ("archive.tar.gz", "gzip", "gz"),
])
def test_extension_is_the_names(name: str, code: str, want: str) -> None:
    assert file_extension(name, code) == want


@pytest.mark.parametrize(("name", "code", "want"), [
    ("Quarterly plan", "pdf", "pdf"),
    ("Untitled", "png", "png"),
    ("Untitled", "markdown", "md"),
    ("Untitled", "MARKDOWN", "md"),
    ("Untitled", "jpg", "jpg"),
    ("Untitled", "text", None),
    ("Untitled", "python", None),
    ("Untitled", "post", None),
    ("Untitled", "binary", None),
    ("README", None, None),
    (None, None, None),
    (".env", "text", None),
    ("trailing.", "text", None),
])
def test_a_name_without_an_extension_takes_only_a_code_that_is_one(name: str | None, code: str | None,
                                                                    want: str | None) -> None:
    assert file_extension(name, code) == want
