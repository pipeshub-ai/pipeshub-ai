"""One rule for "this file becomes a code record", used by the sync (what it indexes) and by the commit (whether the code changed).

If the two disagreed, a commit could report a change to the code (so the code graph would be owed a build) for a file the sync then leaves out:
no record would change, no build would be requested, and the repository would wait for it for ever. Both judge a tree by the
``linguist-generated`` / ``linguist-vendored`` rules of its own root ``.gitattributes`` (``read_linguist``), as GitHub and GitLab do.
"""
from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING

from app.config import file_types
from app.modules.parsers.code_parser.file_role import (
    FileRole,
    has_bundle_header,
    has_generator_header,
    in_tracked_output_dir,
    in_weak_generated_dir,
    is_generated_content,
    is_ignored_path,
    is_sensitive_path,
    should_index_code_file,
)
from app.modules.parsers.code_parser.gitattributes import (
    LinguistExclusions,
    parse_linguist_exclusions,
)
from app.modules.parsers.code_parser.lang_config import detect_language

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

HEAD_BYTES = 64 * 1024
GITATTRIBUTES = ".gitattributes"
NO_RULES = LinguistExclusions()


def _read(path: Path, limit: int | None) -> bytes | None:
    """The bytes of ``path`` (the first ``limit`` of them), or None when there is no such file. Any other read error raises."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        if limit is not None:
            return os.pread(fd, limit, 0)
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read()
    except IsADirectoryError:
        return None
    finally:
        os.close(fd)

# Bump when ``decide`` or the record rules in the connector change what a file becomes: the sync then re-decides every file of an existing
# repository once, since it keeps a file whose mtime and size match without asking the rule again.
# 4: a Python look-alike (gen/, generated/, *_pb2.py) or forced-in file is not judged minified by line length.
# 5: Cython (.pyx, .pxd) became code records.
SELECTION_VERSION = 5


def _minifiable(name: str) -> bool:
    """Whether the name is of a type that is shipped minified into one long line (a script or a stylesheet), by the central file-type registry."""
    found = file_types.by_extension(name.rpartition(".")[2])
    return found is not None and found.key in ("js", "css")


def read_head(path: Path) -> bytes | None:
    """The first bytes of ``path``, or None when it cannot be read."""
    try:
        return _read(path, HEAD_BYTES)
    except OSError:
        return None


def read_linguist(tree: Path | None) -> LinguistExclusions:
    """The linguist rules of the root ``.gitattributes`` in ``tree`` (none without one; the repo connectors read the root one only).

    A read error other than "no such file" raises: read as "no rules" it would index every marked file, and the next sync would delete them again.
    The file is no larger than the store lets any file be."""
    return linguist_at(tree / GITATTRIBUTES if tree is not None else None)


def linguist_at(path: Path | None) -> LinguistExclusions:
    """The linguist rules of the ``.gitattributes`` file at ``path``, as ``read_linguist`` reads them."""
    data = _read(path, None) if path is not None else None
    return parse_linguist_exclusions(data.decode("utf-8", "replace")) if data else NO_RULES


def rules_digest(linguist: LinguistExclusions) -> str:
    """Names a set of linguist rules, the same in every process; empty for none."""
    if not linguist:
        return ""
    return hashlib.sha256(repr([(regex.pattern, attrs) for regex, attrs in linguist.rules]).encode()).hexdigest()[:16]


def _generated(head: Callable[[], bytes | None], name: str, *, header_only: bool, unreadable: bool | None = None) -> bool:
    data = head()
    if data is None:
        # An unreadable look-alike name stays out. A file the path rules admitted is not judged by a read that failed: it keeps its stored state and
        # fails visibly later, instead of being recorded as generated until it changes.
        return (not header_only) if unreadable is None else unreadable
    return has_bundle_header(data) or (has_generator_header(data) if header_only else is_generated_content(data, name))


def decide(rel: str, head: Callable[[], bytes | None], linguist: LinguistExclusions = NO_RULES) -> tuple[bool, FileRole, str | None]:
    """(becomes a code record, its role, why not). ``head`` reads the start of the file, and is called only when the name alone does not decide.

    The path rules, except that a name or folder that only *looks* generated (``gen/``, ``generated/``, ``*_pb2.py``) is decided by what the file
    says: a generator's header or a minified body excludes it, hand-written source is kept. ``.gitattributes`` marking the path
    ``linguist-generated`` or ``linguist-vendored`` excludes it; unsetting them (``-linguist-vendored``) overrides the path rules, not a
    credential name and not generated content (a generator's header, or a minified body where the path rules left the file out: the indexer
    refuses that content whatever the path); a path the store's push-time ignore
    list drops (``node_modules/``, a root ``vendor/``) never reaches this rule."""
    name = rel.rsplit("/", 1)[-1]
    ok, role = should_index_code_file(rel, name, tracked=True)  # a pushed repository is what git lists
    if is_sensitive_path(rel):
        return False, role, "sensitive"
    if linguist.excludes(rel):
        return False, role, "gitattributes"
    if ok or linguist.forces_in(rel):
        # A generator's header decides for any name: left to the indexer the file would end "not supported", uncounted by `status`. Under dist/,
        # build/ and the like a minified script is output too (it would end "not supported", uncounted); a long line elsewhere is source. A path
        # only the unset mark brings in (gen/, third_party/) is also judged by its body, as the name rules judge a look-alike: minified is generated.
        # A file the path rules admitted is not judged by a read that failed (``unreadable=False``): it keeps its stored state.
        # A file under `gen/` (by its path source, judged by its body) is judged as the look-alike names below are, as before `gen` was weak.
        path_ok = ok and not in_weak_generated_dir(rel)
        header_only = path_ok and not (in_tracked_output_dir(rel) and _minifiable(name))
        if _generated(head, name, header_only=header_only, unreadable=False if path_ok else None):
            return False, role, "generated"
        return True, FileRole.SOURCE if role is FileRole.GENERATED else role, None
    if is_ignored_path(rel, tracked=True) or role is not FileRole.GENERATED:
        return False, role, "ignored_path"
    if _generated(head, name, header_only=False):
        return False, role, "generated"
    return True, FileRole.SOURCE, None


def is_code_record(rel: str, head: Callable[[], bytes | None], linguist: LinguistExclusions = NO_RULES) -> bool:
    """Whether the file ``rel`` becomes a code record: a language the code graph reads, and not left out by ``decide``."""
    return bool(detect_language(rel.rsplit("/", 1)[-1])) and decide(rel, head, linguist)[0]
