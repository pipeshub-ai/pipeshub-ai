"""A Slack file's extension, as the record query's ``extension`` field reads it: from the file's name.

Slack's ``filetype`` is its own type code, not an extension: a .txt file is ``text``, a .py file ``python``, a .jpeg
file ``jpg``, and several extensions share one code (https://docs.slack.dev/reference/objects/file-object, "File
types", read 2027-01-02). Stored as the extension, a filter on ``txt`` or ``py`` missed every such file.
"""

from __future__ import annotations

from app.config.file_types import by_extension, normalize_extension


def file_extension(filename: str | None, slack_filetype: str | None) -> str | None:
    """The name's extension, lower case without the dot. A name without one takes Slack's code only where that code is
    itself an extension PipesHub knows (``pdf``, ``png``, ``docx``), spelled as that type's first extension; a code such as ``text`` or ``python`` is no
    extension, and None leaves the record to its mime type."""
    stem, dot, tail = (filename or "").rpartition(".")
    if dot and stem.strip() and tail.strip():
        return normalize_extension(tail.strip())
    known = by_extension(slack_filetype) if slack_filetype else None
    # A code that is another spelling of a type's extension (markdown for md) is stored as the type's first, so a file
    # with no extension in its name reads as the one a named file of that type does.
    return known.extensions[0] if known is not None and known.extensions else None


__all__ = ["file_extension"]
