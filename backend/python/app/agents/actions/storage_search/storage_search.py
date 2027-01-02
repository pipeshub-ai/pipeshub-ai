"""Storage Pattern Match toolset -- run read-only Linux commands on indexed record storage.

Exposes ``run_command`` and ``find_records`` to the agent, scoped to a specific
connector's record directory.  Supports grep, find, rg, and other read-only
filesystem tools.

``find_records`` is the recommended first step: it locates matching record files
and returns structured metadata (record_id, record_name) that the agent can pass
directly to ``fetch_full_record`` for full content retrieval.

The tool only works when storage type is local (no-op / informative error for S3/Azure).
Commands run inside:
  Linux:  ~/.local/{mountName}/{orgId}/PipesHub/records/{connectorId}/
  macOS:  ~/Library/{mountName}/{orgId}/PipesHub/records/{connectorId}/
  Windows: ~/AppData/{mountName}/{orgId}/PipesHub/records/{connectorId}/
or, with PIPESHUB_LOCAL_STORAGE_DIR set, $PIPESHUB_LOCAL_STORAGE_DIR/{mountName}/{orgId}/PipesHub/records/{connectorId}/
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import itertools
import json as json_mod
import logging
import operator
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import regex
from pydantic import BaseModel, Field

from app.agent_loop_lib.tools.base import ParameterType, Tag, ToolParameter
from app.agent_loop_lib.tools.decorators import tool
from app.config.constants.service import config_node_constants
from app.connectors.core.registry.auth_builder import AuthBuilder
from app.connectors.core.registry.tool_builder import (
    ToolProvider,
    ToolsetBuilder,
    ToolsetCategory,
)
from app.core.org_context import spawn_detached
from app.core.org_jobs import for_each_org
from app.modules.agents.qna.chat_state import ChatState, remember_record_ids
from app.utils.bounded_cache import SizeBoundedCache
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import error_text
from app.utils.private_dirs import ensure_private_dir
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────────────────────

_MAX_OUTPUT_CHARS = 8_000
_EXEC_TIMEOUT_SECS = 30
# Per pipeline stage, whatever the caller asks for; bounds worker memory.
_MAX_STAGE_STDOUT_BYTES = 8 * 1024 * 1024
_MAX_STDERR_BYTES = 64 * 1024
# run_command on a connector the user cannot read in full executes against a
# view holding only the files they may read; this bounds the per-call work.
_MAX_VIEW_FILES = 20_000
_VIEW_ACCESS_CHECK_BATCH = 1_000
# Stored files one batch of ``find_readable_records`` covers: a search cut off by its time limit keeps the finished batches.
_READABLE_BATCH_FILES = 5_000
_VIEWS_DIR_NAME = ".pattern_match_views"
# A view lives for one command (30 s at most); anything much older was orphaned.
_STALE_VIEW_SECS = 15 * 60
# Views whose name starts so hold symbolic links. Older versions made hard links, under a bare hex name, and the storage
# service refuses to serve a file that has a second name: such a view is removed as soon as no command can be using it.
_VIEW_PREFIX = "v2-"
_STALE_HARD_LINK_VIEW_SECS = 90
# A view holds no data, only names, so it is made in memory (about 2 KB a record while the command runs): on a disk
# or a network volume, folders for thousands of records take seconds when a few people search at once. Where there is
# no such folder a view goes beside ``records/``, and the first command gets this much longer, as it makes the view.
_MEMORY_DIR = "/dev/shm"
_DISK_VIEW_SECS = 30
# After a start old views are looked for again this often, this many times: the process that made them may have died a
# moment before, and while an update rolls out an older version may still be making them.
_STARTUP_SWEEP_EVERY_SECS = 30
_STARTUP_SWEEPS = 20
_STORED_FILE_RE = re.compile(r"^(?:record|metadata)_([0-9a-f\-]+)\.json$", re.IGNORECASE)
_MAX_FETCH_RECORD_IDS = 5
_MAX_SCORE_READ_BYTES = 512_000
# Across all candidates of one find_records call; beyond it the rest keep grep order.
_MAX_SCORE_TOTAL_BYTES = 32_000_000
_SNIPPET_RADIUS = 90
# Ranking runs LLM-written patterns in Python's backtracking engine. grep has
# already proved every candidate matches, so a pattern that times out only
# costs that file its rank, never its place in the results.
_RANK_MATCH_TIMEOUT_SECS = 0.25
_RANK_TOTAL_SECS = 5.0
_MAX_RANK_PATTERN_CHARS = 512
_MAX_RANK_ALTERNATIVES = 32

# Binaries the agent is allowed to invoke (read-only, no destructive ops).
# NOTE: sed is deliberately excluded — it can write files (-i), execute
# commands (e flag), and write to arbitrary paths (w command).
# NOTE: awk is deliberately excluded — its system() builtin and `cmd | getline`
# / `print | cmd` forms shell out to arbitrary commands directly from within
# the awk program text, which no argument-level check can reliably catch.
_ALLOWED_BINARIES: frozenset[str] = frozenset({
    "grep", "egrep", "fgrep",
    "rg",
    "find",
    "ls",
    "wc",
    "head",
    "tail",
    "cat",
    "sort",
    "uniq",
    "tr",
    "xargs",
    "file",
    "echo",
})

# Flags on otherwise-safe, allowlisted binaries that nonetheless provide
# arbitrary command execution or arbitrary file writes -- the classic
# "GTFOBins" allowlist-bypass pattern. Rejected even though the binary itself
# is allowed. Checked against each bare flag token (before any `=value`).
_DANGEROUS_FLAGS_BY_BINARY: dict[str, frozenset[str]] = {
    # find -exec/-execdir/-ok/-okdir run an arbitrary command; -fprintf/-fprint/
    # -fprint0/-fls write arbitrary content to an arbitrary file path; -delete
    # removes matched files. Kept as a second layer of defense even though
    # _FIND_ALLOWED_PRIMARIES (an allowlist, checked separately in
    # _validate_command) already rejects all of these.
    "find": frozenset({
        "-exec", "-execdir", "-ok", "-okdir",
        "-fprintf", "-fprint", "-fprint0", "-fls",
        "-delete",
    }),
    # ripgrep --pre / --hostname-bin run an arbitrary command.
    "rg": frozenset({"--pre", "--pre-glob", "--hostname-bin"}),
    # sort -o writes a file; --compress-program executes one; -T writes temp
    # files to a chosen directory; the rest read a caller-chosen file.
    "sort": frozenset({
        "-o", "--output", "--compress-program", "-T", "--temporary-directory",
        "--files0-from", "--random-source",
    }),
    # xargs -a reads its argument list from a caller-chosen file.
    "xargs": frozenset({"-a", "--arg-file"}),
    "wc": frozenset({"--files0-from"}),
    # file -C writes a compiled magic file; -m / -f read caller-chosen files.
    "file": frozenset({"-C", "--compile", "-m", "--magic-file", "-f", "--files-from"}),
}

# Rejects `..` as a whole path segment, including after an option's `=`.
_TRAVERSAL_RE = re.compile(r"(?:^|[/=])\.\.(?:/|$)")

# Allowlist of read-only `find` primaries the agent may use. Checked in
# _validate_command in addition to (not instead of) _DANGEROUS_FLAGS_BY_BINARY
# above -- any "-"-prefixed find argument not in this set is rejected, closing
# off primaries we haven't reasoned about (e.g. any future GNU find addition)
# rather than relying solely on a denylist of known-dangerous ones.
_FIND_ALLOWED_PRIMARIES: frozenset[str] = frozenset({
    "-name", "-iname", "-type", "-mtime", "-newer", "-size", "-path", "-ipath",
    "-print", "-print0", "-maxdepth", "-mindepth", "-not", "-and", "-or",
    "-prune", "-regex", "-iregex", "-regextype", "-empty", "-readable",
    "-perm", "-user", "-group", "-links", "-inum", "-samefile",
    "-newermt", "-newerat", "-newerct",
    "-daystart", "-follow", "-mount", "-xdev",
    "-true", "-false", "-depth", "-noleaf",
    # Parentheses for grouping
    "(", ")",
})

# Shell metacharacters that enable arbitrary command injection. Commands are
# executed via create_subprocess_exec (never a shell), so $VAR/~/glob cannot
# expand; this filter is defense-in-depth, rejecting operators that would only
# ever indicate an injection attempt. The pipe `|` is allowed for pipelines
# (handled by splitting into exec stages); newlines are rejected outright.
_INJECTION_RE = re.compile(r'[;&<>`\n\r]|\$\(|`|\|\|')


def _unquoted(command: str) -> str:
    """*command* with the text inside quotes blanked, as the shell tokenizer sees
    it: inside quotes the operators above are plain characters (``List<String>``).
    Line breaks stay visible, so they are refused wherever they are, and so
    do ``$(`` and backticks inside double quotes, where a shell would run them."""
    out: list[str] = []
    quote = ""
    escaped = False
    for ch in command:
        blank = ch if ch in "\n\r" or (quote == '"' and ch in "$(`") else " "
        if escaped:
            escaped = False
            out.append(blank if quote else ch)
        elif ch == "\\" and quote != "'":
            escaped = True
            out.append(blank if quote else ch)
        elif quote:
            if ch == quote:
                quote = ""
            out.append(blank)
        elif ch in "'\"":
            quote = ch
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def _check_dangerous_flags(binary: str, args: list[str]) -> str | None:
    """Return an error message if args contain a disallowed flag for binary, else None."""
    disallowed = _DANGEROUS_FLAGS_BY_BINARY.get(binary)
    if not disallowed:
        return None
    for arg in args:
        # Match both `--pre foo` (separate token) and `--pre=foo` (joined) forms.
        flag = arg.split("=", 1)[0]
        if flag not in disallowed and flag.startswith("--") and len(flag) > 2:
            # GNU getopt accepts any unambiguous prefix: --out means --output.
            flag = next((d for d in disallowed if d.startswith(flag)), flag)
        elif flag not in disallowed and arg.startswith("-") and not arg.startswith("--"):
            # Short options cluster or carry an attached value: `-uo out`, `-o/tmp/x`.
            for ch in arg[1:]:
                if not ch.isalnum():
                    break
                if f"-{ch}" in disallowed:
                    flag = f"-{ch}"
                    break
        if flag in disallowed:
            return (
                f"Error: '{flag}' is not allowed with '{binary}' "
                "(it can execute commands, write files, or read files outside the "
                "record directory)."
            )
    return None


def _own_args(parts: list[str], index: int) -> list[str]:
    """Arguments belonging to the binary at ``parts[index]`` itself.

    For xargs that stops at its sub-command, whose flags are validated
    against the sub-command's own rules (``xargs grep -a`` is not ``xargs -a``).
    """
    if parts[index] != "xargs":
        return parts[index + 1:]
    sub_index = _find_xargs_sub_binary(parts, index)
    return parts[index + 1:sub_index]


def _option_value(arg: str) -> str | None:
    """The value embedded in an option token (`--opt=value`, `-Xvalue`), if any."""
    if not arg.startswith("-") or arg == "-":
        return None
    if "=" in arg:
        return arg.split("=", 1)[1]
    if not arg.startswith("--") and len(arg) > 2:
        return arg[2:]
    return None


# GNU xargs options that consume a SEPARATE value token immediately after
# them (e.g. `-I replace-str`, `-n max-args`). That value token can itself
# fail to start with "-" (e.g. `-I cat`), so it must never be mistaken for
# xargs's actual sub-command -- that mistake is exactly what let a
# disallowed sub-command hide a few tokens further down the argument list.
# Only the required-value forms belong here. The deprecated lowercase aliases
# `-i`/`-l`/`-e` take an OPTIONAL value that GNU xargs accepts only ATTACHED
# (`-i{}`, never `-i {}`); verified against findutils 4.9.0. Listing them would
# wrongly swallow the following token -- the real sub-command -- which both
# mis-validates and makes _force_xargs_null_delimited splice `-0` after the
# sub-command (so it is passed to the sub-command, not to xargs).
_XARGS_VALUE_FLAGS: frozenset[str] = frozenset({
    "-I", "-L", "-n", "-P", "-s", "-a", "-d", "-E",
})


# The only options an xargs stage may carry, each token on its own: an option this list does not know could take the next
# token as its value, and the program after that would start unchecked (`--process-slot-var grep sh`, `-0I cat sh`).
_XARGS_OPTION_RE = re.compile(
    r"--|-[0rtx]+|--null|--no-run-if-empty|--verbose|--exit"
    r"|-[ILnPsdE].*|-[ile][^-]*"
    r"|--(?:max-args|max-lines|max-procs|max-chars|replace|delimiter|eof)=.*",
    re.DOTALL,
)


def _xargs_option_error(parts: list[str], index: int) -> str | None:
    """Refuse an option of the xargs at ``parts[index]`` that is not on the list, before its sub-command is looked for."""
    sub_index = _find_xargs_sub_binary(parts, index)
    i = index + 1
    while i < (len(parts) if sub_index is None else sub_index):
        if _XARGS_OPTION_RE.fullmatch(parts[i]) is None:
            return f"Error: the xargs option '{parts[i]}' is not allowed."
        i += 2 if parts[i] in _XARGS_VALUE_FLAGS else 1
    return None


def _find_xargs_sub_binary(parts: list[str], index: int) -> int | None:
    """Return the index in *parts* of the token that xargs at ``parts[index]``
    will actually invoke.

    Walk parts[index+1:] sequentially: a value-consuming flag (see
    ``_XARGS_VALUE_FLAGS``) skips itself AND the token right after it (that
    token is the flag's value, never a sub-command candidate); any other
    "-"-prefixed token is a boolean flag and is skipped alone. The first
    surviving token's index is the real sub-command position. Returns None
    if every token is consumed as a flag or flag-value (e.g. a trailing,
    valueless `-I`) -- callers treat that the same as "no sub-command
    found", i.e. allow.

    Returning the INDEX (not just the token string) matters: a later
    `parts.index(sub_binary, ...)` re-lookup would find the first literal
    match of that string, which can be an earlier flag *value* that
    coincidentally equals the real sub-command's name (e.g. `-I xargs
    xargs find ...`) rather than the position this walk actually landed
    on. Returning the index sidesteps that ambiguity entirely.
    """
    i = index + 1
    n = len(parts)
    while i < n:
        tok = parts[i]
        if tok == "--":  # the end of xargs's own options: whatever follows is the sub-command
            return i + 1 if i + 1 < n else None
        if tok.startswith("-"):
            i += 2 if tok in _XARGS_VALUE_FLAGS else 1
            continue
        return i
    return None


def _find_primaries_error(args: list[str]) -> str | None:
    """Why a find with *args* is refused: an allowlist of read-only primaries, in
    addition to the denylist. Any "-"-prefixed argument not in it is rejected
    outright (numeric values like the "-1" in "-mtime -1" are exempted, since
    they are option VALUES, not primaries)."""
    for arg in args:
        if not arg.startswith("-") or arg in _FIND_ALLOWED_PRIMARIES:
            continue
        try:
            float(arg)
        except ValueError:
            return f"Error: find primary '{arg}' is not in the read-only allowlist."
    return None


def _validate_xargs_subcommand(parts: list[str], xargs_index: int) -> str | None:
    """Validate the sub-command invoked by the xargs at ``parts[xargs_index]``.

    xargs's own sub-command can itself be another xargs (e.g.
    ``xargs -0 xargs find . -exec ... +``), and that can nest arbitrarily
    deep. Walk forward through every nesting level -- not just one -- so a
    disallowed sub-command or dangerous flag can't be smuggled in behind
    extra xargs wrapping. Returns an error message, or None if the whole
    chain validates.
    """
    index = xargs_index
    while True:
        option_err = _xargs_option_error(parts, index)
        if option_err:
            return option_err
        sub_index = _find_xargs_sub_binary(parts, index)
        if sub_index is None:
            return None

        sub_binary = parts[sub_index]
        if sub_binary not in _ALLOWED_BINARIES:
            return (
                f"Error: xargs sub-command '{sub_binary}' is not allowed. "
                f"Allowed commands: {', '.join(sorted(_ALLOWED_BINARIES))}"
            )
        # xargs appends file names, and uniq writes to its second operand.
        if sub_binary == "uniq":
            return "Error: 'uniq' is not allowed as an xargs sub-command (it can overwrite files)."

        sub_flag_err = _check_dangerous_flags(sub_binary, _own_args(parts, sub_index))
        if sub_flag_err:
            return sub_flag_err
        if sub_binary == "find" and (find_err := _find_primaries_error(parts[sub_index + 1:])):
            return find_err

        if sub_binary != "xargs":
            return None
        index = sub_index


# ──────────────────────────────────────────────────────────────────────────────
# Pydantic input schema
# ──────────────────────────────────────────────────────────────────────────────

class RunCommandInput(BaseModel):
    connector_id: str = Field(
        description=(
            "The connector ID whose records to search. Scopes the command to "
            "that connector's record directory (records/<connector_id>/)."
        )
    )
    command: str = Field(
        description=(
            "A read-only Linux command to run inside the connector's record directory. "
            "Allowed binaries: grep, egrep, fgrep, rg, find, ls, wc, head, tail, "
            "cat, sort, uniq, xargs, file, echo. "
            "All paths must be relative (no leading /). "
            "Pipe (|) is supported; other shell operators (;, &&, ||, >, <, $()) are not. "
            "ALWAYS use double quotes for patterns and arguments. "
            "Examples: "
            "grep -r \"keyword\" .  "
            "find . -name \"*.json\" -mtime -7  "
            "grep -rl \"quarterly report\" . | head -20"
        )
    )
    record_date: str | None = Field(
        default=None,
        description=(
            "Optional ISO date (YYYY-MM-DD) to restrict the search to records "
            "whose stored file was written (indexed) within +/-1 day of that date. "
            "This is indexing time, not the source document's modification time. "
            "When set, a find-based time filter is prepended to the command. "
            "Only supported when the first stage is grep/egrep/fgrep/rg searching '.'. "
            "Example: '2026-06-01'"
        )
    )


_MAX_FIND_RECORDS = 20
# find_records answers every empty outcome identically, so it never reveals
# whether matching content exists in records the user cannot read.
_NO_ACCESSIBLE_MATCH_BODY = {
    "records": [],
    "total_found": 0,
    "message": (
        "No accessible records matched. The command must list record files "
        "(grep -l or -c, or find) for records to be returned."
    ),
}
_NO_ACCESSIBLE_MATCH = json_mod.dumps(_NO_ACCESSIBLE_MATCH_BODY)


_MAY_BE_INCOMPLETE_HINT = "Results may be incomplete: a record missing here may still match."


def _no_accessible_match(*, output_truncated: bool, may_be_incomplete: bool = False) -> str:
    """The "nothing" answer; one that was cut at a size limit says so. Where
    the search ran over records the caller cannot read, it always carries the
    same hint, whatever those records held."""
    if not output_truncated and not may_be_incomplete:
        return _NO_ACCESSIBLE_MATCH
    body = dict(_NO_ACCESSIBLE_MATCH_BODY)
    if output_truncated:
        body["output_truncated"] = True
    if may_be_incomplete:
        body["hint"] = _MAY_BE_INCOMPLETE_HINT
    return json_mod.dumps(body)


def _public_failure(output: str) -> str:
    """A failed command's error without its stdout/stderr, which can carry
    lines of records the user cannot read (e.g. ``sort -c`` echoes a line)."""
    if output.startswith("Command failed"):
        return output.split(":", 1)[0] + ". Its output is withheld."
    return output
_RECORD_FILENAME_RE = re.compile(r"record_([0-9a-f\-]+)\.json$", re.IGNORECASE)
# Matches a record_<virtualRecordId>.json reference anywhere in a text line
# (e.g. grep -r output "grp/doc/sid/record_<vrid>.json:match"), used to gate
# raw command output on per-record access.
_VRID_IN_TEXT_RE = re.compile(r"record_([0-9a-f\-]+)\.json", re.IGNORECASE)
# Matches grep -c output: a file path ending in .json followed by :count.
# Used to parse match counts for relevance ranking.
_GREP_COUNT_RE = re.compile(r"^(.*\.json):(\d+)$", re.IGNORECASE)


_ACCESS_UNVERIFIED = (
    "Error: cannot verify record access (permission service "
    "unavailable). Refusing to return records."
)


def _record_lines(output: str) -> list[tuple[str, str, int]]:
    """(path, vrid, match count) of every record file named in *output*, most matches first.

    Handles both grep -l output (plain paths) and grep -c output (path:count)
    so results can be ranked by keyword density. Cheap regex, no file opens.
    """
    line_vrids: list[tuple[str, str, int]] = []
    append = line_vrids.append
    count_match = _GREP_COUNT_RE.match
    name_match = _RECORD_FILENAME_RE.match
    for raw in output.splitlines():
        line = raw.strip()
        # A NUL joins two paths into one line (`find -print0`): the vrid would come
        # from the last one and the file read for ranking from the first.
        if not line or raw.startswith("[...output truncated") or "\0" in line:
            continue
        path = line
        match_count = 1  # default for grep -l (no count info)
        # Only a line ending in a digit can be grep -c output; skip the regex otherwise.
        csm = count_match(line) if line[-1].isdecimal() else None
        if csm:
            count = int(csm.group(2))
            if count == 0:
                continue
            # A line ending in :<count> is not itself a record file name.
            path = csm.group(1)
            match_count = count
        # posixpath.basename, inlined: this runs once per line of the output.
        fm = name_match(path, path.rfind("/") + 1)
        if fm:
            append((path, fm.group(1), match_count))
    # Most matches first, so the most relevant files win the max_results cap
    # instead of arbitrary filesystem-order files.
    line_vrids.sort(key=lambda x: x[2], reverse=True)
    return line_vrids


def _split_by_connector(output: str, connector_ids: Iterable[str]) -> dict[str, str] | None:
    """A command's output over ``./<connector_id>/...`` paths, as each connector's own run would print it. None when
    a line names no connector (e.g. ``ls -R`` prints bare names under a header)."""
    sections: dict[str, list[str]] = {cid: [] for cid in connector_ids}
    if output.strip() != "No matches found.":
        for line in output.splitlines():
            if not line.strip():
                continue
            cid, sep, rest = line.strip().removeprefix("./").partition("/")
            if not (sep and cid in sections):
                return None
            sections[cid].append("./" + rest)
    return {cid: "\n".join(lines) for cid, lines in sections.items()}


def _with_search_paths(command: str, paths: list[str]) -> str | None:
    """*command* with its first stage's trailing ``.`` search path replaced by
    *paths*, or None when the first stage does not end in a bare ``.``."""
    stages = _split_pipeline_stages(command)
    first = stages[0]
    if not first.endswith(" ."):
        return None
    try:
        if shlex.split(first) != [*shlex.split(first[:-1]), "."]:
            return None
    except ValueError:
        return None
    return " | ".join([first[:-1] + " ".join(shlex.quote(p) for p in paths), *stages[1:]])


class FindRecordsInput(BaseModel):
    connector_id: str = Field(
        description=(
            "The connector ID whose records to search. "
            "Scopes the command to that connector's record directory."
        )
    )
    command: str = Field(
        description=(
            "A read-only Linux command that outputs file paths (one per line). "
            "The tool runs this command, extracts record file paths from the output, "
            "and returns structured metadata (record_id, record_name, virtual_record_id). "
            "Use grep with -l (list files) or find to discover files. "
            "ALWAYS use double quotes for patterns. "
            "Examples: "
            "grep -ril \"keyword\" .  "
            "grep -rilZ \"keyword\" . | xargs -0 grep -il \"term2\"  "
            "find . -name \"*.json\" -mtime -7  "
            "The same allowed binaries and security rules as run_command apply."
        )
    )
    max_results: int = Field(
        default=10,
        description="Maximum number of records to return (1-20). Default 10.",
    )


# Helpers
# ──────────────────────────────────────────────────────────────────────────────

_TRUNCATION_MARKER_PREFIX = "[...output truncated"
_BYTE_CAP_MARKER = f"{_TRUNCATION_MARKER_PREFIX} at a pipeline stage's byte cap]"


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + f"\n{_TRUNCATION_MARKER_PREFIX} ({len(text)} chars total)]"


LOCAL_STORAGE_DIR_ENV = "PIPESHUB_LOCAL_STORAGE_DIR"
# The whitespace stripped from the folder: ASCII only, as Node's localMountPath strips it. Python's own strip() also
# takes U+0085 and U+001C-U+001F and JavaScript's trim() takes U+FEFF, so each would read another folder.
_FOLDER_BLANKS = " \t\n\r\v\f"


def _join_mount(base: str, mount_name: str) -> str:
    """``path.join(base, mount_name)`` as Node does it for a valid mount name: one normalised path, and a leading
    ``//`` is one ``/`` (``os.path.normpath`` keeps two)."""
    joined = os.path.normpath(os.path.join(base, mount_name))
    if joined.startswith("//"):
        joined = "/" + joined.lstrip("/")
    return joined


def no_records_dir_error(connector_id: str) -> str:
    return (
        f"Error: no records directory found for connector '{connector_id}'. "
        "Verify the connector_id is correct and records have been indexed."
    )


def _resolve_mount_root(mount_name: str) -> str:
    """Return the storage mount root, as ``localMountPath`` in local-storage.provider.ts resolves it.

    With PIPESHUB_LOCAL_STORAGE_DIR set (the Helm chart points it at the data volume) the root is
    ``<dir>/<mount_name>``; unset or blank (ASCII whitespace only), it is under the home directory, by OS. A mount
    name that is not one folder name, or a relative folder, raises ValueError, as Node refuses them. The Node test
    cases in nodejs/apps/tests/modules/storage/providers/local-mount-path.cases.json pin that both agree.
    """
    if not _is_valid_mount_name(mount_name, platform.system()):
        raise ValueError(_INVALID_MOUNT_NAME)
    configured = os.environ.get(LOCAL_STORAGE_DIR_ENV, "").strip(_FOLDER_BLANKS)
    if configured:
        if not os.path.isabs(configured):
            raise ValueError(f"{LOCAL_STORAGE_DIR_ENV} must be an absolute path")
        base = configured
    else:
        home = os.path.expanduser("~")
        system = platform.system()
        if system == "Darwin":
            base = os.path.join(home, "Library")
        elif system == "Windows":
            base = os.path.join(home, "AppData")
        else:  # Linux and everything else
            base = os.path.join(home, ".local")
    root = _join_mount(base, mount_name)
    # Defense in depth: the root is exactly the named folder inside the base folder, never anywhere else.
    if os.path.relpath(root, base) != mount_name:
        raise ValueError(_INVALID_MOUNT_NAME)
    return root


def is_local_storage(storage_cfg: dict | None) -> bool:
    """Return True when the configured storage backend is local disk.

    Shared by ``_resolve_connector_path`` (this module) and
    ``Retrieval._execute_parallel_search`` (retrieval.py) so both callers
    agree on what counts as "local" without duplicating the comparison.
    """
    storage_type = (storage_cfg or {}).get("storageType", "local")
    return storage_type in ("local", "LOCAL")


# The most a local filesystem holds in one folder name (NAME_MAX), in UTF-8 bytes, as Node's local-mount-name.ts.
LOCAL_MOUNT_NAME_MAX_BYTES = 255
_LOCAL_MOUNT_NAME_RULE = (
    f"A mount name is one folder name of at most {LOCAL_MOUNT_NAME_MAX_BYTES} bytes: no /, \\ or :, no control "
    "characters, not starting with a space and not ending with a space or a dot."
)
_INVALID_MOUNT_NAME = (
    f"The local storage mount name (mountName in the storage settings) is not valid. {_LOCAL_MOUNT_NAME_RULE} "
    "Save the storage settings again with a valid mount name, then upload again the files you need: files stored "
    "under the old name stay in their old folder and cannot be opened under the new name."
)
# The same characters Node refuses (isValidLocalMountName): separators, a Windows drive or stream mark, control
# characters and lone surrogates.
_FORBIDDEN_IN_MOUNT_NAME = re.compile("[/\\\\:\x00-\x1f\x7f-\x9f\ud800-\udfff]")
# Windows drops trailing dots and spaces from a folder name, and a space at either end makes two names look the same.
# A new name is held to this everywhere; a stored one only where it opens on Windows.
_SPACE = "[ \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_BAD_MOUNT_NAME_ENDS = re.compile(f"^{_SPACE}|(?:{_SPACE}|\\.)\\Z")


def _stored_mount_name(storage_cfg: dict | None) -> object:
    """The mount name as Node saves and reads it: inside the ``local`` JSON string (a top-level ``mountName`` is not
    read, as Node does not). A missing, blank or unreadable one is ``PipesHub``, as Node reads it."""
    local = (storage_cfg or {}).get("local")
    if isinstance(local, str):
        try:
            local = json_mod.loads(local)
        except ValueError:
            local = None
    nested = local.get("mountName") if isinstance(local, dict) else None
    return nested or "PipesHub"


def _is_valid_mount_name(mount_name: object, stored_on: str | None = None) -> bool:
    """The same rule as Node's ``isValidLocalMountName``: one folder name, so the mount stays inside its folder.
    Without ``stored_on`` it is a new name and every rule applies; with it (``platform.system()``), a stored name about
    to be opened there, where the space and trailing-dot rule applies only on Windows."""
    return (
        isinstance(mount_name, str)
        and mount_name not in ("", ".", "..")
        and _FORBIDDEN_IN_MOUNT_NAME.search(mount_name) is None
        and ((stored_on is not None and stored_on != "Windows") or _BAD_MOUNT_NAME_ENDS.search(mount_name) is None)
        and len(mount_name.encode("utf-8")) <= LOCAL_MOUNT_NAME_MAX_BYTES
    )


def _split_pipeline_stages(command: str) -> list[str]:
    """Split a command on un-quoted pipe characters.

    ``command.split("|")`` is NOT quote-aware — it breaks patterns like
    ``grep -riE 'term1|term2' .`` into fragments with unmatched quotes.
    This function walks the string character-by-character, tracking whether
    we are inside single or double quotes, and only splits on ``|`` that
    appear outside any quoting context.
    """
    stages: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escape_next = False

    for ch in command:
        if escape_next:
            current.append(ch)
            escape_next = False
            continue
        if ch == "\\" and not in_single:
            current.append(ch)
            escape_next = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
            continue
        if ch == "|" and not in_single and not in_double:
            stages.append("".join(current).strip())
            current = []
            continue
        current.append(ch)

    stages.append("".join(current).strip())
    return stages


# Pure in the command string; run_pattern_match sends one command to ~48 connectors.
@functools.lru_cache(maxsize=1024)
def _validate_command(command: str) -> tuple[bool, str]:
    """Validate command string against allowlist and security rules.

    Returns (True, "") on success or (False, error_message) on rejection.
    Validates every pipeline stage; only the pipe character is allowed as
    a shell operator — semicolons, redirects, subshells, etc. are blocked.
    """
    command = command.strip()
    if not command:
        return False, "Error: empty command provided"

    # Block injection metacharacters before any further processing.
    m = _INJECTION_RE.search(_unquoted(command))
    if m:
        return False, (
            f"Error: shell operator '{m.group()}' is not allowed. "
            "Only the pipe character | is permitted."
        )

    stages = _split_pipeline_stages(command)
    for stage in stages:
        if not stage:
            return False, "Error: empty pipeline stage (check for leading/trailing |)"

        try:
            parts = shlex.split(stage)
        except ValueError as exc:
            return False, f"Error: cannot parse command: {exc}"

        if not parts:
            return False, "Error: blank pipeline stage"

        binary = parts[0]
        if binary not in _ALLOWED_BINARIES:
            allowed_sorted = ", ".join(sorted(_ALLOWED_BINARIES))
            return False, (
                f"Error: command '{binary}' is not allowed. "
                f"Allowed commands: {allowed_sorted}"
            )

        flag_err = _check_dangerous_flags(binary, _own_args(parts, 0))
        if flag_err:
            return False, flag_err

        # uniq's second operand is an output file it overwrites.
        if binary == "uniq":
            operands: list[str] = []
            end_of_options = False
            j = 1
            while j < len(parts):
                tok = parts[j]
                if end_of_options or tok == "-" or not tok.startswith("-"):
                    # "-" is stdin; everything after "--" is an operand.
                    operands.append(tok)
                elif tok == "--":
                    end_of_options = True
                elif tok in ("-f", "-s", "-w"):
                    # These take their number as the next token.
                    j += 1
                j += 1
            if len(operands) > 1:
                return False, "Error: uniq accepts at most one input file (a second operand is written to)."

        if binary == "find" and (find_err := _find_primaries_error(parts[1:])):
            return False, find_err

        # xargs takes a sub-command as its argument -- validate that too,
        # walking through any further nested xargs (xargs -0 xargs ...).
        if binary == "xargs":
            xargs_err = _validate_xargs_subcommand(parts, 0)
            if xargs_err:
                return False, xargs_err

        # grep-family: the token after -e / --regexp is a regex PATTERN, not a
        # path. Mark it so a pattern containing a leading '/' (e.g. -e "/foo/")
        # is not misread as an absolute path. This is the only sanctioned way to
        # pass a slash-containing pattern; a bare positional is treated as a
        # path (we cannot tell pattern from path by shape).
        pattern_indices: set[int] = set()
        if binary in ("grep", "egrep", "fgrep", "rg"):
            for idx in range(1, len(parts)):
                if parts[idx] in ("-e", "--regexp") and idx + 1 < len(parts):
                    pattern_indices.add(idx + 1)
                # Joined forms carry the pattern in the same token: --regexp=/x/, -e/x/.
                elif parts[idx].startswith(("--regexp=", "-e")) and not parts[idx].startswith("--e"):
                    pattern_indices.add(idx)

        for idx in range(1, len(parts)):
            if idx in pattern_indices:
                continue
            arg = parts[idx]
            if _TRAVERSAL_RE.search(arg):
                return False, (
                    f"Error: path traversal ('..') is not allowed in argument '{arg}'. "
                    "All paths must be relative to the connector's record directory."
                )
            embedded = _option_value(arg)
            if embedded is not None and (embedded.startswith("/") or _TRAVERSAL_RE.search(embedded)):
                return False, (
                    f"Error: absolute paths and '..' are not allowed in option value '{arg}'. "
                    "Use relative paths only."
                )
            # Reject any absolute path unconditionally (/etc, /etc/, /root/, /proc/…).
            # The tool mandates relative paths; a legitimate slash-containing regex
            # literal must be passed via -e (e.g. grep -e "/foo/" .).
            if arg.startswith("/"):
                return False, (
                    f"Error: absolute paths are not allowed in argument '{arg}'. "
                    "Use relative paths only. If this is a grep regex literal that must "
                    "contain a slash, pass it with -e (e.g. grep -e \"/foo/\" .)."
                )

    return True, ""


# find_records searches the whole connector folder, readable records or not, and
# returns only records that pass the permission check. That is safe only while
# whether a file is listed depends on that file alone: these binaries list files
# by their own content or metadata. head/tail/sort/uniq and the like let one
# file's content decide whether another is listed, which would hint at the
# content of records the user cannot read.
_LISTING_BINARIES: frozenset[str] = frozenset({"grep", "egrep", "fgrep", "rg", "find", "ls", "xargs"})
# Options that read patterns or file lists from another file, or follow
# symlinks out of the folder.
_LISTING_FORBIDDEN_FLAGS: dict[str, frozenset[str]] = {
    "grep": frozenset({"-f", "--file", "--exclude-from", "--include-from", "-R", "--dereference-recursive"}),
    "rg": frozenset({"-f", "--file", "--ignore-file", "-L", "--follow"}),
    # Each compares against, or follows, another file; -newerXY does too unless Y is t (a time).
    "find": frozenset({"-newer", "-anewer", "-cnewer", "-samefile", "-follow", "-L"}),
}
_LISTING_FORBIDDEN_FLAGS["egrep"] = _LISTING_FORBIDDEN_FLAGS["grep"]
_LISTING_FORBIDDEN_FLAGS["fgrep"] = _LISTING_FORBIDDEN_FLAGS["grep"]
# GNU grep takes any unambiguous prefix of a long option (--exclude-f is
# --exclude-from); these are whole options of their own, not such prefixes.
_GREP_WHOLE_LONG_OPTIONS = frozenset({"--include", "--exclude"})
# Short options that take a value: in a cluster ("-lfx"), whatever follows one
# of them is its value, not more options.
_SHORT_OPTIONS_WITH_VALUE = {
    "grep": frozenset("efmABCdD"),
    "rg": frozenset("efgmABCdEjMrtT"),
}


def _short_options(family: str, arg: str) -> list[str]:
    """The options of one short-option token: ``-lfx`` is ``-l`` then ``-f`` (value ``x``)."""
    takes_value = _SHORT_OPTIONS_WITH_VALUE[family]
    options = []
    for ch in arg[1:]:
        options.append(f"-{ch}")
        if ch in takes_value:
            break
    return options


@functools.lru_cache(maxsize=1024)
def _listing_command_error(command: str) -> str | None:
    """Why *command* is not a pure file listing (see _LISTING_BINARIES), or None.

    Call after ``_validate_command`` has accepted the command.
    """
    for stage in _split_pipeline_stages(command):
        parts = shlex.split(stage)
        index = 0
        while True:
            binary = parts[index]
            if binary not in _LISTING_BINARIES:
                return (
                    f"Error: find_records only lists matching files; '{binary}' is not allowed here. "
                    "Use grep -l / -c, rg -l, find or ls (use run_command for anything else)."
                )
            forbidden = _LISTING_FORBIDDEN_FLAGS.get(binary, frozenset())
            family = "grep" if binary in ("grep", "egrep", "fgrep") else binary
            value_next = False
            for arg in _own_args(parts, index):
                if value_next:  # the value of the option before it ("-e", "-f")
                    value_next = False
                    continue
                flag = arg.split("=", 1)[0]
                if (
                    family == "grep"
                    and flag.startswith("--") and len(flag) > 2
                    and flag not in forbidden and flag not in _GREP_WHOLE_LONG_OPTIONS
                ):
                    flag = next((d for d in forbidden if d.startswith(flag)), flag)
                if family in _SHORT_OPTIONS_WITH_VALUE and arg.startswith("-") and not arg.startswith("--"):
                    options = _short_options(family, arg)
                    value_next = (
                        len(arg) > 1 and arg[-1] in _SHORT_OPTIONS_WITH_VALUE[family]
                        and options[-1] == f"-{arg[-1]}" and len(options) == len(arg) - 1
                    )
                else:
                    options = [flag]
                if family == "find" and re.fullmatch(r"-newer[aBcm][aBcm]", flag):
                    options = [flag, "-newer"]
                if any(option in forbidden for option in options):
                    return f"Error: '{arg}' is not allowed in find_records."
            if binary != "xargs":
                break
            sub_index = _find_xargs_sub_binary(parts, index)
            if sub_index is None:
                break
            index = sub_index
    return None


def _build_date_filtered_command(command: str, record_date: str) -> tuple[bool, str]:
    """Inject a find-based time filter around the user command.

    Validates the date format and returns the modified shell command string.
    Returns (True, new_command) on success or (False, error_message) on failure.
    """
    try:
        target = datetime.strptime(record_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return False, (
            f"Error: invalid record_date format '{record_date}'. "
            "Expected YYYY-MM-DD (e.g. '2026-06-01')."
        )

    after = (target - timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
    before = (target + timedelta(days=2)).strftime("%Y-%m-%d 00:00:00")

    # When the command has pipes (e.g. `grep -rilZ "x" . | xargs -0
    # grep -i "y"`), only the first stage receives the date-filtered
    # file list; subsequent stages consume the previous stage's output.
    stages = _split_pipeline_stages(command)
    ok, first_stage = _bind_stage_to_file_list(stages[0])
    if not ok:
        return False, first_stage

    date_filter = (
        f"find . -type f -name '*.json' -newermt '{after}' -not -newermt '{before}' "
        # -r: with no file selected, rg would otherwise search the whole directory.
        f"-print0 | xargs -0 -r {first_stage}"
    )
    if len(stages) > 1:
        rest = " | ".join(stages[1:])
        date_filter = f"{date_filter} | {rest}"
    return True, date_filter


_GREP_RECURSIVE_LONG_FLAGS = frozenset({"--recursive", "--dereference-recursive"})
_GREP_PATTERN_FLAGS = frozenset({"-e", "--regexp", "-f", "--file"})
# Short options that take a value (attached or as the next token).
_SHORT_VALUE_LETTERS = {"rg": "efmABCgtTjMErd"}
_GREP_SHORT_VALUE_LETTERS = "efmABCdD"


def _bind_stage_to_file_list(stage: str) -> tuple[bool, str]:
    """Rewrite a grep/rg stage to search only the files xargs hands it.

    A directory operand (`.`) or recursion would make grep search the whole
    connector regardless of the file list, so both are dropped; any other
    explicit path is rejected rather than silently widening the search.
    """
    try:
        tokens = shlex.split(stage)
    except ValueError as exc:
        return False, f"Error: cannot parse command: {exc}"
    binary = tokens[0] if tokens else ""
    if binary not in _GREP_BINARIES:
        return False, (
            "Error: record_date only supports a grep/egrep/fgrep/rg first stage. "
            "For other commands, filter by date in the command itself, e.g. "
            "find . -name \"*.json\" -newermt \"2026-06-01\"."
        )

    value_letters = _SHORT_VALUE_LETTERS.get(binary, _GREP_SHORT_VALUE_LETTERS)
    # -H keeps the file name on every line even when xargs passes a single file.
    out: list[str] = [binary, "-H"]
    positionals: list[int] = []
    has_pattern_flag = False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in _GREP_PATTERN_FLAGS:
            has_pattern_flag = True
            out.extend(tokens[i:i + 2])
            i += 2
            continue
        if tok in _GREP_VALUE_FLAGS:
            out.extend(tokens[i:i + 2])
            i += 2
            continue
        if tok in _GREP_RECURSIVE_LONG_FLAGS:
            i += 1
            continue
        if tok.startswith("--"):
            has_pattern_flag = has_pattern_flag or tok.split("=", 1)[0] in _GREP_PATTERN_FLAGS
            out.append(tok)
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            kept: list[str] = []
            takes_next = False
            for j, ch in enumerate(tok[1:], start=1):
                if ch in value_letters:
                    has_pattern_flag = has_pattern_flag or ch in "ef"
                    kept.append(tok[j:])
                    takes_next = j == len(tok) - 1
                    break
                # rg's -r is --replace, caught as a value letter above.
                if ch not in "rR":
                    kept.append(ch)
            if kept:
                out.append("-" + "".join(kept))
            if takes_next and i + 1 < len(tokens):
                out.append(tokens[i + 1])
                i += 1
            i += 1
            continue
        positionals.append(len(out))
        out.append(tok)
        i += 1

    if not has_pattern_flag and not positionals:
        return False, "Error: no search pattern found in the first stage."
    path_positions = positionals if has_pattern_flag else positionals[1:]
    for pos in path_positions:
        if out[pos] not in (".", "./"):
            return False, (
                f"Error: record_date cannot be combined with the explicit path "
                f"'{out[pos]}'. Search '.' or drop record_date."
            )
    drop = set(path_positions)
    return True, shlex.join(tok for idx, tok in enumerate(out) if idx not in drop)


async def _read_capped(stream: asyncio.StreamReader, max_bytes: int) -> tuple[bytes, bool]:
    """Read *stream* keeping at most *max_bytes*; returns (data, truncated).

    Reaching the cap counts as truncated without waiting for more output, so
    the caller can kill a still-scanning process right away.
    """
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        chunk = await stream.read(min(65536, max_bytes - total))
        if not chunk:
            return b"".join(chunks), False
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks), True


async def _drain_capped(stream: asyncio.StreamReader, max_bytes: int) -> bytes:
    """Read *stream* to EOF, keeping only the first *max_bytes*.

    Keeps draining past the cap so a chatty stderr cannot fill its pipe and
    stall the process.
    """
    kept = bytearray()
    while chunk := await stream.read(65536):
        if len(kept) < max_bytes:
            kept.extend(chunk[: max_bytes - len(kept)])
    return bytes(kept)


async def _communicate_capped(
    proc: asyncio.subprocess.Process,
    stdin_data: bytes | None,
    max_stdout_bytes: int,
) -> tuple[bytes, bytes, bool]:
    """Like ``proc.communicate`` but with stdout bounded to *max_stdout_bytes*.

    Once the cap is reached the process is killed. Returns
    (stdout, stderr, truncated).
    """
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    async def _feed() -> None:
        try:
            if stdin_data:
                proc.stdin.write(stdin_data)
                await proc.stdin.drain()
        except OSError:
            # The process exited or was killed before reading all its input.
            pass
        finally:
            proc.stdin.close()

    async def _read_stdout() -> tuple[bytes, bool]:
        data, truncated = await _read_capped(proc.stdout, max_stdout_bytes)
        if truncated:
            # Kill before _feed is awaited: a process blocked on full stdout
            # stops reading stdin, and _feed's drain would never return.
            _kill_tree(proc)
        return data, truncated

    stderr_task = asyncio.ensure_future(_drain_capped(proc.stderr, _MAX_STDERR_BYTES))
    try:
        _, (stdout, truncated) = await asyncio.gather(_feed(), _read_stdout())
        if truncated:
            # Anything a killed child still holds is abandoned rather than awaited.
            try:
                stderr = await asyncio.wait_for(asyncio.shield(stderr_task), timeout=2)
            except asyncio.TimeoutError:
                stderr = b""
        else:
            stderr = await stderr_task
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2)
    return stdout, stderr, truncated


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill *proc* and, on POSIX, every process it started (xargs → grep).

    Killing only xargs would leave its grep child holding the stdout pipe.
    """
    if proc.returncode is not None:
        return
    pid = proc.pid
    # Signal a group only when it is the one start_new_session gave this child
    # (pgid == pid). Anything else is someone else's group: a bad pid of 1
    # would be init's, and as root killpg(1) takes down the whole host.
    if os.name == "posix" and isinstance(pid, int) and pid > 1:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getpgid(pid) == pid and pid != os.getpgrp():
                os.killpg(pid, signal.SIGKILL)
                return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


def _trim_to_last_record(data: bytes) -> bytes:
    """Drop a trailing partial line / NUL-separated path left by truncation."""
    cut = max(data.rfind(b"\n"), data.rfind(b"\0"))
    return data[: cut + 1] if cut >= 0 else b""


# O_PATH opens without reading, so a FIFO cannot block; NOFOLLOW makes a
# symlinked leaf open as the link itself, which _resolves_inside then refuses.
_NOFOLLOW_PROBE_FLAGS = (
    getattr(os, "O_PATH", os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)


class _OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


_OPENAT2 = 437  # same on every arch
_AT_FDCWD = -100
_RESOLVE_NO_SYMLINKS = 0x04  # implies RESOLVE_NO_MAGICLINKS
_NO_SYMLINKS_HOW = _OpenHow(getattr(os, "O_PATH", 0) | getattr(os, "O_CLOEXEC", 0), 0, _RESOLVE_NO_SYMLINKS)
# For reading: NONBLOCK so a FIFO opens at once (and is then refused), NOFOLLOW
# so a symlinked leaf fails to open at all.
_READ_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_READ_NO_SYMLINKS_HOW = _OpenHow(_READ_FLAGS, 0, _RESOLVE_NO_SYMLINKS)


@functools.cache
def _openat2() -> object | None:
    """``syscall`` bound for openat2(2), or None when the kernel lacks it or a
    seccomp filter refuses it."""
    if not hasattr(os, "O_PATH"):
        return None
    try:
        call = ctypes.CDLL(None, use_errno=True).syscall
    except (OSError, AttributeError):
        return None
    call.restype = ctypes.c_long
    call.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t]
    fd = call(_OPENAT2, _AT_FDCWD, b"/", ctypes.addressof(_NO_SYMLINKS_HOW), ctypes.sizeof(_NO_SYMLINKS_HOW))
    if fd < 0:
        return None
    os.close(fd)
    return call


def _open_inside(path: str, real_dir: str, *, read: bool = False) -> int | None:
    """A descriptor of *path* if it exists, is not a symlink, and resolves
    inside *real_dir*, else None: O_PATH, or with *read* one to read from
    (``_READ_FLAGS``), so the file checked is the file read. The caller closes it.

    *real_dir* must already be a real path, so it holds no symlink. With
    openat2's RESOLVE_NO_SYMLINKS the kernel refuses a symlink anywhere in
    *path*, leaf included; a path with no '..' that is lexically under
    *real_dir* then resolves inside it, in one path walk (record paths are
    14-22 components deep). Without openat2 the path is opened and its
    descriptor's target read back through /proc: that refuses a symlinked leaf
    and anything resolving outside, but follows a directory link that stays in.
    """
    if ".." in path.split(os.sep):
        return None
    path = os.path.normpath(path)
    if path != real_dir and not path.startswith(real_dir + os.sep):
        return None
    call = _openat2()
    if call is not None:
        how = _READ_NO_SYMLINKS_HOW if read else _NO_SYMLINKS_HOW
        fd = call(_OPENAT2, _AT_FDCWD, os.fsencode(path), ctypes.addressof(how), ctypes.sizeof(how))
        return fd if fd >= 0 else None
    try:
        fd = os.open(path, _READ_FLAGS if read else _NOFOLLOW_PROBE_FLAGS)
    except OSError:
        return None
    try:
        if stat.S_ISLNK(os.fstat(fd).st_mode):
            real = ""
        else:
            try:
                real = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:  # no /proc (macOS)
                real = os.path.realpath(path)
    except OSError:
        real = ""
    if real == real_dir or real.startswith(real_dir + os.sep):
        return fd
    os.close(fd)
    return None


def _resolves_inside(path: str, real_dir: str) -> bool:
    """Whether *path* exists, is not a symlink, and resolves inside *real_dir*
    (a real path); see ``_open_inside``."""
    fd = _open_inside(path, real_dir)
    if fd is None:
        return False
    os.close(fd)
    return True


def _confined_join(real_dir: str, rel: str) -> str | None:
    """*real_dir*/*rel*, or None when *rel* is absolute or has a '..' component."""
    if (
        os.sep == "/" and rel.startswith("./") and rel[-1] != "/" and real_dir and real_dir[-1] != "/"
        and "/." not in rel and "//" not in rel and "\0" not in rel
    ):
        return real_dir + rel[1:]  # grep's "./a/b": nothing in it to normalise
    if not rel or "\0" in rel or os.path.isabs(rel) or ".." in rel.split(os.sep):
        return None
    return os.path.join(real_dir, os.path.normpath(rel))


@dataclass(frozen=True)
class _View:
    """A directory for one command that shows only the files the person may read, as ``[<folder>/]<vrid>/<file name>``.

    Named by virtualRecordId because a stored path carries the folder and group names of containers the user may not be
    able to see. The first command of a pipeline makes it and every command opens the files itself
    (``landlock_exec.view_files``); this holds only what they need to know."""

    dir: str
    # (directory the files come from, folder inside the view, {path in that folder: path below the directory})
    groups: list[tuple[str, str, dict[str, str]]]

    @functools.cached_property
    def entries(self) -> frozenset[str]:
        """Every path in the view, folders included."""
        found = {"."}
        for _source, folder, names in self.groups:
            for name in names:
                path = os.path.join(folder, name)
                while path and path not in found:
                    found.add(path)
                    path = os.path.dirname(path)
        return frozenset(found)

    @functools.cached_property
    def listing(self) -> bytes:
        """The view as ``landlock_exec.read_list`` reads it."""
        fields = [self.dir]
        for source, folder, names in self.groups:
            fields += [source, str(len(names))]
            for name, rel in names.items():
                fields += [os.path.join(folder, name), rel]
        return b"".join(os.fsencode(f) + b"\0" for f in fields)


def _view_of(view_dir: str, sources: list[tuple[str, str, list[tuple[str, str]]]]) -> _View:
    """The view at *view_dir* of (connector_dir, folder inside the view, [(relative path, vrid)])."""
    groups = []
    for connector_dir, folder, files in sources:
        names: dict[str, str] = {}
        for rel, vrid in files:
            names.setdefault(f"{vrid}/{os.path.basename(rel)}", rel)
        groups.append((connector_dir, folder, names))
    return _View(view_dir, groups)


@dataclass(frozen=True)
class _LinkRule:
    """How a binary is made to treat a view's symbolic links as the files they stand for."""

    flag: str  # makes it follow links
    # What would undo that, or print where a link leads: taken out, as on the files themselves it changes nothing.
    undo: frozenset[str]
    short_values: str  # short options that take a value
    long: str  # its long options; "=" after one whose value may be the next argument
    abbreviates: bool = True  # GNU programs take any unambiguous beginning of a long option

    @functools.cached_property
    def long_names(self) -> dict[str, bool]:
        return {f"--{name.rstrip('=')}": name.endswith("=") for name in self.long.split()}

    def long_option(self, name: str) -> str:
        """The option that *name* means; *name* itself when it is unknown or ambiguous (the binary then refuses it)."""
        if name in self.long_names or not self.abbreviates:
            return name
        meant = [full for full in self.long_names if full.startswith(name)]
        return meant[0] if len(meant) == 1 else name


_GREP_LINK_RULE = _LinkRule(
    # Given only to a grep that walks folders already; no option turns it off, and a later -d still decides over it.
    "-R", frozenset(), "efmABCdDX",
    "after-context= basic-regexp before-context= binary binary-files= byte-offset color colour context= count"
    " dereference-recursive devices= directories= exclude= exclude-dir= exclude-from= extended-regexp file= files-with-matches"
    " files-without-match fixed-regexp fixed-strings group-separator= help ignore-case include= initial-tab invert-match label="
    " line-buffered line-number line-regexp max-count= no-filename no-group-separator no-ignore-case no-messages null null-data"
    " only-matching perl-regexp quiet recursive regexp= silent text unix-byte-offsets version with-filename word-regexp",
)
_LINK_RULES = {
    "grep": _GREP_LINK_RULE, "egrep": _GREP_LINK_RULE, "fgrep": _GREP_LINK_RULE,
    "find": _LinkRule("-L", frozenset(), "", "", abbreviates=False),  # the validator refuses -P and -H
    "ls": _LinkRule(
        "-L", frozenset({"-H", "--dereference-command-line", "--dereference-command-line-symlink-to-dir", "--hyperlink"}), "ITw",
        "all almost-all author block-size= classify color context dereference dereference-command-line"
        " dereference-command-line-symlink-to-dir directory dired escape file-type format= full-time group-directories-first help"
        " hide= hide-control-chars human-readable hyperlink ignore= ignore-backups indicator-style= inode kibibytes literal no-group"
        " numeric-uid-gid quote-name quoting-style= recursive reverse show-control-chars si size sort= tabsize= time= time-style="
        " version width= zero",
    ),
    "file": _LinkRule(
        "-L", frozenset({"-h", "--no-dereference"}), "eFfmP",
        "apple brief checking-printout compile debug dereference exclude= exclude-quiet= extension files-from= help keep-going list"
        " magic-file= mime mime-encoding mime-type no-buffer no-dereference no-pad no-sandbox parameter= preserve-date print0 raw"
        " separator= special-files uncompress uncompress-noreport version",
    ),
    "rg": _LinkRule(
        "--follow", frozenset({"--no-follow", "--hyperlink-format"}), "ABCEMTdefgjmrt",
        "after-context= before-context= color= colors= context= context-separator= dfa-size-limit= encoding= engine="
        " field-context-separator= field-match-separator= file= generate= glob= hostname-bin= hyperlink-format= iglob= ignore-file="
        " max-columns= max-count= max-depth= max-filesize= maxdepth= no-follow path-separator= pre= pre-glob= regex-size-limit="
        " regexp= replace= sort= sortr= threads= type= type-add= type-clear= type-not=",
        abbreviates=False,
    ),
}


def _read_options(args: list[str], rule: _LinkRule) -> tuple[list[tuple[str, str]], list[str]]:
    """The options among *args* as (name, value), each long one by its full name, and *args* without those that *rule*
    takes out. Read as the binary reads them, so that no value is taken for an option or for the ``--`` that ends them."""
    options: list[tuple[str, str]] = []
    kept: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        following = args[i + 1] if i + 1 < len(args) else ""
        width = 1
        if arg.startswith("--"):
            name, has_value, value = arg.partition("=")
            name = rule.long_option(name)
            if not has_value and rule.long_names.get(name):
                value, width = following, 2
            options.append((name, value))
            if name not in rule.undo:
                kept += args[i:i + width]
        elif len(arg) > 1 and arg[0] == "-":
            end = next((n for n, ch in enumerate(arg[1:], 1) if ch in rule.short_values), None)
            letters, value = (arg[1:], "") if end is None else (arg[1:end + 1], arg[end + 1:])
            if end is not None and not value:
                value, width = following, 2
            options += [(f"-{ch}", "") for ch in letters[:-1]] + [(f"-{letters[-1]}", value)]
            left = "".join(ch for ch in letters if f"-{ch}" not in rule.undo)
            if left:
                kept += [f"-{left}{arg[len(letters) + 1:]}", *args[i + 1:i + width]]
        else:
            kept.append(arg)
        i += width
    return options, [*kept, *args[i:]]


def _following_links(tokens: list[str]) -> list[str]:
    """A stage for a run in a view: the same command, which there gives what it would give on the files themselves."""
    if tokens[0] == "xargs":
        sub = _find_xargs_sub_binary(tokens, 0)
        if sub is None:
            return tokens
        own, command = _with_safe_replace_string(tokens[:sub], tokens[sub:])
        return [*own, *_following_links(command)]
    rule = _LINK_RULES.get(os.path.basename(tokens[0]))
    if rule is None:
        return tokens
    options, kept = _read_options(tokens[1:], rule)
    if rule is _GREP_LINK_RULE and not any(_walks_folders(name, value) for name, value in options):
        return tokens
    return [tokens[0], rule.flag, *kept]


def _with_safe_replace_string(own: list[str], command: list[str]) -> tuple[list[str], list[str]]:
    """The same xargs (*own* up to its *command*) with another replace string when the one of ``-I`` is part of a flag that
    ``_following_links`` adds: xargs puts the path in every place of it, so ``-I L`` would make ``-L`` a wrong option."""
    replace, kept, places, i = "", [own[0]], [], 1
    while i < len(own):
        arg = own[i]
        width = 2 if arg in _XARGS_VALUE_FLAGS else 1
        given = own[i + 1] if arg == "-I" and i + 1 < len(own) else arg[2:] if arg.startswith(("-I", "-i")) else None
        if arg.partition("=")[0] == "--replace":
            given = arg.partition("=")[2]
        if given is None:
            kept += own[i:i + width]
            # After it, these turn the replacing off again; only "-n 1" does not.
            number = own[i + 1] if arg == "-n" and i + 1 < len(own) else arg.removeprefix("-n").removeprefix("--max-args=")
            one_each = arg.startswith(("-n", "--max-args")) and number.lstrip("0") == "1"
            if arg.startswith(("-L", "-l", "--max-lines", "-n", "--max-args")) and not one_each:
                replace = ""
        else:
            replace = given or "{}"  # of several the last one counts
            places.append(len(kept) + 1)
            kept += ["-I", replace]
        i += width
    if not replace or not any(replace in rule.flag for rule in _LINK_RULES.values()):
        return own, command
    other = "{file}"
    while any(other in arg for arg in command):
        other = f"{{{other}}}"
    for place in places:
        kept[place] = other
    return kept, [command[0], *(arg.replace(replace, other) for arg in command[1:])]  # xargs leaves the name as it is


def _walks_folders(name: str, value: str) -> bool:
    """Whether this grep option makes it search folders. ``-d`` takes a beginning of its value too; "re" could be "read"."""
    if name in ("-d", "--directories"):
        return value.startswith("rec") and "recurse".startswith(value)
    return name in ("-r", "-R", *_GREP_RECURSIVE_LONG_FLAGS)


def _sanitize_xargs_input(data: bytes, cwd: str, view: _View | None = None) -> bytes:
    """Confine the stdin feeding an ``xargs`` stage to safe in-scope file paths.

    ``xargs`` is the only allowlisted binary that turns its stdin into
    *arguments* for another program; every other binary treats piped stdin as
    data. The static command validation therefore never sees those runtime
    tokens, so a prior stage (e.g. ``grep -o`` over a user-uploaded record)
    could otherwise hand ``xargs`` an absolute path (``cat /proc/self/environ``),
    a traversal path, or a ``-exec`` flag (``find`` code execution).

    Every surviving token is an existing, non-symlink path that stays inside *cwd* and
    is neither a flag nor absolute nor contains ``..`` — i.e. exactly the record
    files a legitimate ``grep -l`` / ``find`` stage emits. Anything else is
    dropped, so the xargs sub-command can only ever act on in-scope records.
    In a *view* it is one of the view's own paths, which are known.
    """
    if not data:
        return b""
    # grep -Z / find -print0 emit NUL-delimited paths; grep -l / find -print
    # (and ls) emit newline-delimited. Split on whichever the stream uses; a
    # path may legitimately contain spaces, so never split on whitespace.
    sep = b"\0" if b"\0" in data else b"\n"
    real_cwd = os.path.realpath(cwd)
    kept: list[bytes] = []
    for raw in data.split(sep):
        token = raw[:-1] if raw.endswith(b"\r") else raw
        if not token:
            continue
        try:
            item = token.decode("utf-8")
        except UnicodeDecodeError:
            continue
        # A leading '-' would be read as a flag; an absolute path or a '..'
        # segment escapes the scope regardless of cwd.
        if item.startswith(("-", "/")) or os.path.isabs(item):
            continue
        if _TRAVERSAL_RE.search(item):
            continue
        if view is not None:
            if "\0" in item or os.path.normpath(item) not in view.entries:
                continue
        elif not _resolves_inside(os.path.join(real_cwd, item), real_cwd):
            continue
        kept.append(item.encode("utf-8"))
    return b"\0".join(kept)


def _force_xargs_null_delimited(tokens: list[str]) -> list[str]:
    """Ensure an ``xargs`` stage reads its items NUL-delimited.

    ``_sanitize_xargs_input`` re-emits the surviving paths NUL-separated;
    forcing ``-0`` makes xargs consume them verbatim, with none of its default
    whitespace splitting or quote/backslash processing (which could otherwise
    reconstruct a flag or path from crafted content, e.g. a literal ``"-exec"``
    token the quote stripping would unwrap). The ``-0`` is inserted just before
    the sub-command so it wins over any earlier ``-d`` the caller supplied.
    """
    own = _own_args(tokens, 0)
    if "-0" in own or "--null" in own or any(a.split("=", 1)[0] == "--null" for a in own):
        return tokens
    sub_index = _find_xargs_sub_binary(tokens, 0)
    insert_at = sub_index if sub_index is not None else len(tokens)
    if insert_at > 1 and tokens[insert_at - 1] == "--" and tokens[insert_at - 2] not in _XARGS_VALUE_FLAGS:
        insert_at -= 1  # after the end-of-options marker it would be the sub-command
    return tokens[:insert_at] + ["-0"] + tokens[insert_at:]


# landlock_exec could not confine the command, or make its view (xargs has the same exit code for reasons of its own).
_NOT_RUN_EXIT = 126
_NOT_RUN_MESSAGE = b"landlock: refusing to run unconfined"
_LANDLOCK_EXEC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "landlock_exec.py")
# Locale only: the app's environment holds its secrets, and no stage needs them.
_STAGE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "LC_COLLATE")
_ALLOW_UNCONFINED_ENV = "STORAGE_SEARCH_ALLOW_UNCONFINED"


@functools.cache
def _landlock_abi() -> int:
    from app.agents.actions.storage_search.landlock_exec import abi_version

    return abi_version()


def _unconfined_allowed() -> bool:
    return os.environ.get(_ALLOW_UNCONFINED_ENV, "").strip().lower() == "true"


def _stage_env() -> dict[str, str]:
    return {k: v for k in _STAGE_ENV_KEYS if (v := os.environ.get(k))}


# grep stages run through ripgrep when it is installed and can reproduce the
# stage exactly: it searches files on several threads, ~3x faster than GNU grep
# on one search. Anything else (or no ripgrep) runs as GNU grep, as written.
# Threads per ripgrep run: min(GREP_THREADS, CPUs / 2), or 2 when unset, so concurrent
# searches leave CPU for the event loop. Under load 2 threads served 5-10% more chats
# than CPUs / 2 (16) at the same latency; idle, a 1.7 GB scan takes ~50 ms instead of ~20.
# shortcut: threads print files in no fixed order, so a search cut short by a byte
# cap or `head` can return a different subset each run; sort output if that matters.
_GREP_THREADS_ENV = "GREP_THREADS"
_DEFAULT_GREP_THREADS = 2
_CGROUP_CPU_MAX = "/sys/fs/cgroup/cpu.max"
# grep short flags with an exact ripgrep equivalent ("" = ripgrep already does it).
# A stage using any other flag runs as GNU grep.
_RG_FOR_GREP_FLAG = {
    "r": "", "E": "", "I": "", "i": "-i", "l": "-l", "c": "-c", "H": "-H", "F": "-F",
    "w": "-w", "x": "-x", "Z": "-0", "L": "--files-without-match", "s": "--no-messages",
}
_RUST_REGEX_META = frozenset("\\.+*?()|[]{}^$#&-~")
_REPETITION_RE = re.compile(r"(\d+)?(,)?(\d+)?")


@functools.cache
def _available_cpus() -> int:
    """CPUs this process may use: the cgroup v2 quota when set, else its CPU affinity."""
    # shortcut: cgroup v1 quotas are not read (affinity is used), fine while images run on cgroup v2 hosts.
    try:
        with open(_CGROUP_CPU_MAX, encoding="ascii") as f:
            quota, period = f.read().split()[:2]
        if quota != "max":
            return max(-(-int(quota) // int(period)), 1)
    except (OSError, ValueError):
        pass  # no cgroup v2 quota file, or an unreadable one: fall back to the CPU affinity
    try:
        return len(os.sched_getaffinity(0)) or 1
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def _grep_threads() -> int:
    """Threads per ripgrep run: ``min(GREP_THREADS, CPUs // 2)``, or ``min(2, CPUs // 2)`` when unset; at least 1."""
    limit = max(_available_cpus() // 2, 1)
    try:
        wanted = int(os.environ.get(_GREP_THREADS_ENV, "").strip() or 0)
    except ValueError:
        wanted = 0
    return min(wanted if wanted > 0 else _DEFAULT_GREP_THREADS, limit)


@functools.cache
def _rg_binary() -> str | None:
    """ripgrep's path, only when it is under a system dir Landlock lets a stage execute."""
    from app.agents.actions.storage_search.landlock_exec import SYSTEM_DIRS

    rg = shutil.which("rg")
    return rg if rg and rg.startswith(tuple(d + "/" for d in SYSTEM_DIRS)) else None


def _parse_grep_stage(tokens: list[str]) -> tuple[str, list[str], list[str], list[str]] | None:
    """(binary, short flags, patterns, operands) of a grep-family stage, or
    None for anything but plain short flags, ``-e`` and ``--regexp``."""
    if not tokens or tokens[0] not in ("grep", "egrep", "fgrep"):
        return None
    flags: list[str] = []
    patterns: list[str] = []
    operands: list[str] = []
    args = iter(tokens[1:])
    for arg in args:
        if arg == "--":
            operands.extend(args)
            break
        if arg.startswith("--regexp="):
            patterns.append(arg.split("=", 1)[1])
        elif arg == "--regexp":
            patterns.append(next(args, ""))
        elif arg.startswith("--"):
            return None
        elif arg.startswith("-") and len(arg) > 1:
            for k, ch in enumerate(arg[1:], start=1):
                if ch == "e":
                    patterns.append(arg[k + 1:] or next(args, ""))
                    break
                if ch not in _RG_FOR_GREP_FLAG:
                    return None
                flags.append(ch)
        else:
            operands.append(arg)
    if not patterns:
        if not operands:
            return None
        patterns.append(operands.pop(0))
    return tokens[0], flags, patterns, operands


def _bracket_end(pattern: str, start: int) -> int | None:
    """Index of the ``]`` closing the bracket expression at *start*."""
    i = start + 1
    if i < len(pattern) and pattern[i] == "^":
        i += 1
    if i < len(pattern) and pattern[i] == "]":
        i += 1
    while i < len(pattern):
        if pattern.startswith("[:", i):
            close = pattern.find(":]", i + 2)
            if close < 0:
                return None
            i = close + 2
            continue
        if pattern[i] == "]":
            return i
        i += 1
    return None


def _posix_to_rust_regex(pattern: str, *, extended: bool) -> str | None:
    """A GNU grep BRE/ERE as the same regex in ripgrep's syntax, or None when
    it uses something the two may read differently (backreferences, buffer
    anchors, word-start/end anchors, POSIX classes, which ripgrep keeps to
    ASCII, collating elements, backslashes or set operators in brackets)."""
    out: list[str] = []
    i, n = 0, len(pattern)
    depth = 0  # open groups: GNU reads an ERE ")" with none open as a literal

    def at_start() -> bool:
        return not out or out[-1] in ("(", "|", "^")

    def after_quantifier() -> bool:
        # A quantifier on a quantifier: GNU reads "+?" as "optional", ripgrep as "lazy".
        return bool(out) and (out[-1] in ("*", "+", "?") or (out[-1].startswith("{") and out[-1].endswith("}")))

    def repetition(j: int, closer: str) -> tuple[str, int] | None:
        m = _REPETITION_RE.match(pattern, j)
        end = m.end()
        if (m.group(1) or m.group(3)) and pattern.startswith(closer, end):
            # GNU's "{,n}" is ripgrep's "{0,n}".
            return "{" + (m.group(1) or "0") + (m.group(2) or "") + (m.group(3) or "") + "}", end + len(closer)
        return None

    while i < n:
        c = pattern[i]
        if c == "[":
            j = _bracket_end(pattern, i)
            if j is None:
                return None
            body = pattern[i + 1:j]
            if "\\" in body or "[" in body or "&&" in body or "--" in body or "~~" in body:
                return None
            out.append(pattern[i:j + 1])
            i = j + 1
            continue
        if c == "\\":
            if i + 1 == n:
                return None
            d = pattern[i + 1]
            i += 2
            if not extended and d in "|()":
                if d == "(":
                    depth += 1
                elif d == ")":
                    if not depth:
                        return None  # GNU refuses an unmatched \) too, with its own message
                    depth -= 1
                out.append(d)
            elif not extended and d in "+?":
                if not at_start() and after_quantifier():
                    return None
                out.append("\\" + d if at_start() else d)
            elif not extended and d == "{":
                rep = repetition(i, "\\}")
                if rep is None or at_start() or after_quantifier():
                    return None
                out.append(rep[0])
                i = rep[1]
            elif d in "<>":
                return None  # word start/end: a plain \b would also match "-" after a word
            elif d in "wWsSbB":
                out.append("\\" + d)
            elif d.isdigit() or d in "`'":
                return None
            elif d.isalnum() or d == "_":
                out.append(d)  # GNU grep reads a stray backslash before a letter as the letter
            else:
                out.append("\\" + d if d in _RUST_REGEX_META else d)
            continue
        if not extended and c in "(){}|+?":
            out.append("\\" + c)
        elif c == "*" and at_start():
            if extended:
                return None  # GNU applies a leading ERE "*" to an empty match; ripgrep reads a literal
            out.append(r"\*")
        elif c == "*" and after_quantifier():
            return None
        elif extended and c in "+?" and (at_start() or after_quantifier()):
            return None  # as for "*" above
        elif extended and c == "{":
            if at_start() or pattern.startswith(",}", i + 1):
                return None  # a leading "{", and "{,}" (GNU reads it as "{0,}")
            rep = repetition(i + 1, "}")
            if rep is not None and after_quantifier():
                return None
            if rep is None:
                out.append(r"\{")
                i += 1
            else:
                out.append(rep[0])
                i = rep[1]
            continue
        elif c == "}":
            out.append(r"\}")
        elif extended and c == "(":
            depth += 1
            out.append(c)
        elif extended and c == ")":
            if depth:
                depth -= 1
                out.append(c)
            else:
                out.append(r"\)")
        elif c == "^" and not extended and out and out[-1] == "^":
            return None  # BRE "^^": GNU reads the second one as a literal
        elif c == "^" and not at_start() and not extended:
            out.append(r"\^")
        elif c == "$" and not extended and i + 1 < n and not pattern.startswith(("\\)", "\\|"), i + 1):
            out.append(r"\$")
        elif c in "#&~":
            out.append("\\" + c)
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _grep_stage_as_rg(tokens: list[str], *, via_xargs: bool) -> list[str] | None:
    """*tokens* (a grep stage, or the grep after ``xargs``) as a ripgrep command
    with the same output, or None to keep GNU grep."""
    rg = _rg_binary()
    parsed = _parse_grep_stage(tokens) if rg else None
    if parsed is None:
        return None
    binary, flags, patterns, operands = parsed
    # Without -r grep refuses a directory where ripgrep would search it.
    if ("r" in flags) == via_xargs:
        return None
    # grep -r with no path searches "."; ripgrep would read the stage's empty stdin.
    if not via_xargs and not operands:
        return None
    # Files xargs names are searched by ripgrep even when binary, which -I skips.
    if via_xargs and "I" in flags:
        return None
    fixed = binary == "fgrep" or "F" in flags
    extended = binary == "egrep" or "E" in flags
    rg_patterns = [p if fixed else _posix_to_rust_regex(p, extended=extended) for p in patterns]
    if any(p is None for p in rg_patterns):
        return None
    if "l" in flags or "L" in flags:
        flags = [f for f in flags if f != "c"]  # grep: -l/-L win over -c
    if "x" in flags:
        flags = [f for f in flags if f != "w"]  # grep: -x wins over -w; ripgrep takes the last one
    argv = [rg, "--no-config", "--no-ignore", "--hidden", f"-j{_grep_threads()}"]
    if via_xargs:
        # grep given a directory by xargs skips it ("Is a directory"); ripgrep would walk it.
        argv += ["--max-depth", "0"]
    argv += list(dict.fromkeys([*(m for f in flags if (m := _RG_FOR_GREP_FLAG[f])), *(["-F"] if fixed else [])]))
    if "c" in flags:
        argv.append("--include-zero")  # grep -c also prints files that matched 0 times
    for p in rg_patterns:
        argv += ["-e", p]
    return [*argv, "--", *operands]


def _rg_with_thread_cap(tokens: list[str]) -> list[str]:
    """A ripgrep stage the model wrote, given the thread cap unless it sets its own."""
    if any(t in ("-j", "--threads") or t.startswith(("-j", "--threads=")) for t in tokens[1:]):
        return tokens
    return [tokens[0], f"-j{_grep_threads()}", *tokens[1:]]


def _xargs_no_empty_run(xargs_args: list[str]) -> list[str]:
    """xargs's own arguments with -r: on empty input GNU xargs still runs its
    command once with no files, and ripgrep given no file searches the whole
    folder (grep reads /dev/null and finds nothing)."""
    if "-r" in xargs_args or "--no-run-if-empty" in xargs_args:
        return xargs_args
    return [xargs_args[0], "-r", *xargs_args[1:]]


def _with_ripgrep(stage_tokens: list[list[str]]) -> list[list[str]]:
    """The pipeline with each file-searching grep stage run by ripgrep where it
    gives the same output. Later stages that filter piped text stay GNU grep."""
    out = []
    for i, tokens in enumerate(stage_tokens):
        if tokens and tokens[0] == "xargs" and i > 0:
            sub = _find_xargs_sub_binary(tokens, 0)
            sub_tokens = tokens[sub:] if sub is not None else []
            if sub_tokens and sub_tokens[0] == "rg":
                out.append(_xargs_no_empty_run(tokens[:sub]) + _rg_with_thread_cap(sub_tokens))
                continue
            rg = _grep_stage_as_rg(sub_tokens, via_xargs=True) if sub_tokens else None
            out.append(_xargs_no_empty_run(tokens[:sub]) + rg if rg else tokens)
        elif i == 0 and tokens and tokens[0] == "rg":
            out.append(_rg_with_thread_cap(tokens))
        else:
            out.append((i == 0 and _grep_stage_as_rg(tokens, via_xargs=False)) or tokens)
    return out


async def _run_subprocess(
    command: str,
    *,
    cwd: str,
    timeout: int = _EXEC_TIMEOUT_SECS,
    max_stdout_bytes: int = 0,
    max_output_chars: int = _MAX_OUTPUT_CHARS,
    confine_to: str | tuple[str, ...] | None = None,
    stage_stdout_bytes: int = 0,
    fail_on_truncation: bool = False,
    view: _View | None = None,
) -> tuple[bool, str]:
    """Execute a validated pipeline without a shell and return (success, output).

    Each pipeline stage is tokenized and run via ``create_subprocess_exec`` --
    never ``create_subprocess_shell`` -- so ``$VAR`` / ``${VAR}`` / ``~`` /
    glob expansion cannot occur (there is no shell to perform it). Stage N's
    stdout is captured and fed as stage N+1's stdin in Python, reproducing pipe
    semantics without a shell. Pipeline exit status follows shell convention:
    the LAST stage's exit code and stderr decide success (no pipefail).

    The whole pipeline shares a single ``timeout`` deadline; every spawned
    process is killed if it is exceeded.

    Every stage's stdout is capped (*stage_stdout_bytes*, else
    ``_MAX_STAGE_STDOUT_BYTES``) and the
    stage is killed once it passes the cap. When *max_stdout_bytes* > 0 the
    **first** stage uses that smaller cap instead, so a grep over 100K+ files
    stops once the first few hundred matches are in. With *fail_on_truncation*
    a stage reaching its cap fails the call instead.

    *confine_to* is the directory, or directories, every stage may read. With a
    *view* (and *cwd* its directory) the first stage makes it, and each stage may
    read only the view's files when *confine_to* is set; the caller removes it.
    """
    stage_tokens: list[list[str]] = []
    for stage in _split_pipeline_stages(command):
        try:
            tokens = shlex.split(stage)
        except ValueError as exc:
            return False, f"Error: cannot parse command: {exc}"
        if not tokens:
            return False, "Error: blank pipeline stage"
        stage_tokens.append(tokens)
    stage_tokens = _with_ripgrep(stage_tokens)
    if view is not None:
        stage_tokens = [_following_links(tokens) for tokens in stage_tokens]

    procs: list[asyncio.subprocess.Process] = []
    loop = asyncio.get_event_loop()
    on_disk = view is not None and not view.dir.startswith(_MEMORY_DIR + os.sep)
    deadline = loop.time() + timeout + (_DISK_VIEW_SECS if on_disk else 0)
    stdin_data: bytes | None = None
    last_proc: asyncio.subprocess.Process | None = None
    last_stderr = b""
    killed_early = max_stdout_bytes > 0
    capped = False
    view_list = None

    try:
        if view is not None:
            # Thousands of paths: too long for arguments. In memory where the system can (Linux), else an unnamed file.
            view_list = os.fdopen(os.memfd_create("view"), "w+b") if hasattr(os, "memfd_create") else tempfile.TemporaryFile()
            await asyncio.to_thread(lambda: view_list.write(view.listing))
            view_list.flush()
        for i, tokens in enumerate(stage_tokens):
            # xargs is the only binary that turns its stdin into argv; confine
            # the piped items to in-scope record paths and force NUL framing so
            # crafted record text cannot become a flag or an out-of-scope path.
            stage_argv = tokens
            if tokens and tokens[0] == "xargs":
                if i > 0:
                    stdin_data = _sanitize_xargs_input(stdin_data or b"", cwd, view)
                stage_argv = _force_xargs_null_delimited(tokens)
            if view_list is not None:
                stage_argv = [
                    sys.executable, "-I", "-S", _LANDLOCK_EXEC, f"--view={view_list.fileno()}",
                    *(["--build"] if i == 0 else []), *(["--unconfined"] if confine_to is None else []), "--", *stage_argv,
                ]
            elif confine_to is not None:
                # Landlock: the stage (and whatever it starts) may read only
                # confine_to and the system's programs, write nothing, no network.
                readable = (confine_to,) if isinstance(confine_to, str) else confine_to
                stage_argv = [sys.executable, "-I", "-S", _LANDLOCK_EXEC, *readable, "--", *stage_argv]
            proc = await asyncio.create_subprocess_exec(
                *stage_argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd if view is None else None,  # a stage goes into the view itself, the first once it has made it
                env=_stage_env(),
                pass_fds=() if view_list is None else (view_list.fileno(),),
                # Own process group, so _kill_tree can reach xargs's children.
                start_new_session=os.name == "posix",
            )
            procs.append(proc)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError

            cap = max_stdout_bytes if (i == 0 and max_stdout_bytes > 0) else stage_stdout_bytes or _MAX_STAGE_STDOUT_BYTES
            stdout_bytes, stderr_bytes, truncated = await asyncio.wait_for(
                _communicate_capped(proc, stdin_data if i > 0 else None, cap),
                timeout=remaining,
            )
            if proc.returncode == _NOT_RUN_EXIT and stderr_bytes.startswith(_NOT_RUN_MESSAGE):
                # Whatever the later stages made of its missing output would pass for an answer ("0" from ``wc -l``).
                reason = _truncate(stderr_bytes.decode("utf-8", errors="replace").strip(), 200)
                logger.warning("[storage_pattern_match] the command was not run: %s", reason)
                return False, f"Command failed (exit {_NOT_RUN_EXIT}): {reason}"
            if truncated:
                if fail_on_truncation:
                    return False, "Error: command output reached its cap"
                killed_early = True
                capped = True
                # A half-written path would reach the next stage as a bogus file name.
                if i < len(stage_tokens) - 1:
                    stdout_bytes = _trim_to_last_record(stdout_bytes)

            stdin_data = stdout_bytes
            last_proc = proc
            last_stderr = stderr_bytes

        stdout = (stdin_data or b"").decode("utf-8", errors="replace")
        stderr = last_stderr.decode("utf-8", errors="replace")
        exit_code = last_proc.returncode if last_proc else 0

        if killed_early and stdout.strip():
            output = _truncate(stdout, max_output_chars)
            if capped:
                # Said in the output: a stage stopped at its byte cap, so files
                # past it were never searched and their absence means nothing.
                output += f"\n{_BYTE_CAP_MARKER}"
            return True, output

        if exit_code == 0:
            output = stdout if stdout.strip() else "No matches found."
            return True, _truncate(output, max_output_chars)

        if exit_code == 1 and not stderr.strip():
            # grep/rg exit 1 means "no matches" — not an error
            return True, "No matches found."

        if exit_code == 123:
            # xargs returns 123 when a child process (grep) exits non-zero.
            # In piped grep chains this means an intermediate grep found no
            # matches — treat as "no matches", not a hard error. Output means
            # another run of the same grep (xargs splits long lists) matched.
            if stdout.strip():
                return True, _truncate(stdout, max_output_chars)
            return True, "No matches found."

        error_detail = stderr.strip() or stdout.strip() or f"exit code {exit_code}"
        return False, f"Command failed (exit {exit_code}): {_truncate(error_detail, 2000)}"

    except TimeoutError:
        return False, f"Error: command timed out after {timeout}s"

    except Exception as exc:
        return False, f"Error executing command: {exc}"

    finally:
        if view_list is not None:
            view_list.close()
        for proc in procs:
            if proc.returncode is None:
                try:
                    _kill_tree(proc)
                    await proc.communicate()
                except Exception:
                    pass


_GREP_BINARIES = frozenset({"grep", "egrep", "fgrep", "rg"})
# Flags whose value is a separate token that must not be read as the pattern.
_GREP_VALUE_FLAGS = frozenset({
    "-m", "-A", "-B", "-C", "-f", "-g", "-t", "-T", "-d", "-D",
    "--max-count", "--include", "--exclude", "--exclude-dir", "--glob",
    "--type", "--type-not", "--context", "--after-context", "--before-context",
})
# A quantified group, e.g. "(a+)+", can backtrack exponentially in Python's
# engine; grep's DFA is immune, so only the Python-side ranking needs this.
_NESTED_QUANTIFIER_RE = re.compile(r"\)[*+?{]")
_UNBOUNDED_DOT_RE = re.compile(r"(?<!\\)\.([*+])")
_POSIX_CLASSES = {
    "[:space:]": r"\s", "[:blank:]": r" \t", "[:digit:]": "0-9",
    "[:alpha:]": "a-zA-Z", "[:alnum:]": "a-zA-Z0-9",
    "[:upper:]": "A-Z", "[:lower:]": "a-z",
}


def _bre_to_python(alternative: str) -> str:
    """Translate one GNU basic-regex alternative into Python regex syntax.

    In BRE, ``\\?`` ``\\+`` ``\\(`` ``\\)`` are operators and the bare
    characters are literals — the reverse of Python.
    """
    out: list[str] = []
    i = 0
    while i < len(alternative):
        ch = alternative[i]
        if ch == "\\" and i + 1 < len(alternative):
            nxt = alternative[i + 1]
            if nxt in "?+(){}":
                out.append(nxt)
            elif nxt in "<>":
                out.append(r"\b")
            else:
                out.append("\\" + nxt)
            i += 2
            continue
        out.append("\\" + ch if ch in "?+(){}|" else ch)
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class GrepStage:
    """What one grep-family pipeline stage searches for."""

    patterns: tuple[str, ...]
    fixed: bool
    extended: bool
    ignore_case: bool
    # -v, -L: the stage keeps what does NOT match.
    inverted: bool
    word: bool
    line: bool


def grep_stage(stage: str) -> GrepStage | None:
    """The patterns and matching flags of one pipeline stage, or None when the
    stage runs no grep-family binary or cannot be parsed."""
    try:
        tokens = shlex.split(stage)
    except ValueError:
        return None
    start = next((i for i, t in enumerate(tokens) if t in _GREP_BINARIES), None)
    if start is None:
        return None
    binary, args = tokens[start], tokens[start + 1:]
    short_flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    patterns: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-e", "--regexp") and i + 1 < len(args):
            patterns.append(args[i + 1])
            i += 2
        elif arg in _GREP_VALUE_FLAGS:
            i += 2
        else:
            if not arg.startswith("-"):
                positionals.append(arg)
            i += 1
    if not patterns:
        patterns = positionals[:1]
    return GrepStage(
        patterns=tuple(patterns),
        fixed=binary == "fgrep" or "F" in short_flags or "--fixed-strings" in args,
        extended=binary in ("egrep", "rg") or "E" in short_flags or "--extended-regexp" in args,
        ignore_case="i" in short_flags or "--ignore-case" in args,
        inverted=(
            "v" in short_flags or "L" in short_flags
            or "--invert-match" in args or "--files-without-match" in args
        ),
        word="w" in short_flags or "--word-regexp" in args,
        line="x" in short_flags or "--line-regexp" in args,
    )


@functools.lru_cache(maxsize=1024)
def _grep_search_regexes(command: str) -> tuple[regex.Pattern[str], ...]:
    """Compile each search alternative of every non-inverted grep stage.

    ``grep a . | xargs grep "b\\|c"`` yields regexes for a, b and c, so a
    file can be ranked by how many distinct alternatives it contains.
    """
    regexes: list[regex.Pattern[str]] = []
    for stage_text in _split_pipeline_stages(command):
        stage = grep_stage(stage_text)
        if stage is None or stage.inverted:
            continue
        for pattern in stage.patterns:
            regexes.extend(_compile_alternatives(pattern, fixed=stage.fixed, extended=stage.extended))
    # A term repeated across stages or alternatives must count once.
    return tuple({rx.pattern.lower(): rx for rx in regexes}.values())[:_MAX_RANK_ALTERNATIVES]


def _compile_alternatives(
    pattern: str, *, fixed: bool, extended: bool, ignore_case: bool = True, strict: bool = False,
) -> list[regex.Pattern[str]]:
    """Split a grep pattern into top-level alternatives and compile each.

    A pattern with groups is kept whole, since splitting ``(a|b)c`` on ``|``
    would produce two broken halves. Anything that fails to compile, or could
    backtrack catastrophically, is matched literally instead; an alternative
    longer than ``_MAX_RANK_PATTERN_CHARS`` is not used for ranking at all.
    With *strict*, any of those raises ValueError instead, for a caller that
    decides matches with these regexes rather than only ranking by them.
    """
    if fixed:
        alternatives = [regex.escape(p) for p in pattern.split("\n")]
    elif extended:
        alternatives = [pattern] if "(" in pattern else pattern.split("|")
    else:
        parts = [pattern] if "\\(" in pattern else pattern.split("\\|")
        alternatives = [_bre_to_python(p) for p in parts]
    if strict and len(alternatives) > _MAX_RANK_ALTERNATIVES:
        raise ValueError("too many alternatives")
    compiled: list[regex.Pattern[str]] = []
    for raw_alt in alternatives[:_MAX_RANK_ALTERNATIVES]:
        if len(raw_alt) > _MAX_RANK_PATTERN_CHARS:
            if strict:
                raise ValueError("alternative too long")
            continue
        alt = raw_alt
        for posix, py in _POSIX_CLASSES.items():
            alt = alt.replace(posix, py)
        if not alt:
            if strict:
                raise ValueError("empty alternative")
            continue
        if _NESTED_QUANTIFIER_RE.search(alt):
            if strict:
                raise ValueError("nested quantifier")
            alt = regex.escape(raw_alt)
        else:
            if strict and _UNBOUNDED_DOT_RE.search(alt):
                raise ValueError("unbounded wildcard")
            # Unbounded ".*" is quadratic on the long single-line blocks records hold.
            alt = _UNBOUNDED_DOT_RE.sub(lambda m: ".{0,200}" if m.group(1) == "*" else ".{1,200}", alt)
        flags = regex.IGNORECASE if ignore_case else 0
        try:
            compiled.append(regex.compile(alt, flags))
        except regex.error:
            if strict:
                raise ValueError("does not compile") from None
            compiled.append(regex.compile(regex.escape(raw_alt), flags))
    return compiled


# Disjoint alternation, so scanning a truncated file stays linear.
_BLOCK_DATA_RE = re.compile(r'"data"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _record_search_text(raw: str) -> str:
    """The human-readable text of a stored record file (blocks, summary).

    Never falls back to the raw file: it opens with the stored record name,
    which with dedup is the first-indexed owner's, and it would surface in
    snippets. A file that does not parse (e.g. cut at the read cap) yields
    only its block data strings.
    """
    try:
        doc = json_mod.loads(raw)
        rec = doc.get("record")
    except (ValueError, AttributeError, RecursionError):
        return "\n".join(_unescaped_block_data(raw))
    if not isinstance(rec, dict):
        return ""
    parts: list[str] = []
    blocks = (rec.get("block_containers") or {}).get("blocks") or []
    parts.extend(b["data"] for b in blocks if isinstance(b, dict) and isinstance(b.get("data"), str))
    summary = (rec.get("semantic_metadata") or {}).get("summary")
    if isinstance(summary, str):
        parts.append(summary)
    return "\n".join(p for p in parts if p)


def _unescaped_block_data(raw: str) -> list[str]:
    out: list[str] = []
    for m in _BLOCK_DATA_RE.finditer(raw):
        try:
            out.append(json_mod.loads('"' + m.group(1) + '"'))
        except ValueError:
            continue
    return out


class _ScoredRecord:
    """What scoring needs of a record file, without the file: its search text,
    that lowercased (see ``_ascii_folded``), and how many characters were read
    (charged to the ranking budget)."""

    __slots__ = ("search_text", "folded_text", "read")

    def __init__(self, search_text: str, read: int) -> None:
        self.search_text = search_text
        self.folded_text = _ascii_folded(search_text)
        self.read = read


# Non-ASCII characters that match an ASCII letter case-insensitively, or
# lowercase to one, so lowercasing would not line up with the regex engine.
_ASCII_CASE_EXCEPTIONS = ("İ", "ı", "ſ", "K")
_REGEX_SPECIAL = frozenset(".^$*+?{}[]|()")
# The text around a match, and whether more text comes before and after it.
_Match = tuple[str, bool, bool] | None
_CASE_FLAGS = regex.IGNORECASE | regex.FULLCASE | regex.VERBOSE | regex.V1


def _ascii_folded(text: str) -> str | None:
    """``text.lower()`` when it lines up character for character with how an
    ASCII pattern matches *text* case-insensitively, else None."""
    if any(ch in text for ch in _ASCII_CASE_EXCEPTIONS):
        return None
    folded = text.lower()
    return folded if len(folded) == len(text) else None


@functools.lru_cache(maxsize=1024)
def _ascii_literal(pattern: str, flags: int) -> str | None:
    """The lowercased ASCII text a case-insensitive *pattern* matches and nothing else, or None."""
    if flags & _CASE_FLAGS != regex.IGNORECASE:
        return None
    out: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            nxt = pattern[i + 1:i + 2]
            # \b, \s, \d, \1 ... are not literals; any other escaped character is.
            if not nxt or nxt.isalnum():
                return None
            out.append(nxt)
            i += 2
            continue
        if ch in _REGEX_SPECIAL:
            return None
        out.append(ch)
        i += 1
    literal = "".join(out)
    return literal.lower() if literal and literal.isascii() else None


# Record files by (path, mtime, size): every grep hit's file was read and
# JSON-parsed in full to score it, again on each search of every turn, and grep
# keeps returning the same files. Scoring runs on worker threads. Only the
# search text and its lowercased copy are kept (the raw file is several times
# larger), charged what they occupy plus ~200 bytes for the entry, key and slot.
_scored_record_cache: SizeBoundedCache[_ScoredRecord] = SizeBoundedCache(
    max_size=200_000_000,
    size_of=lambda v: sys.getsizeof(v.search_text) + sys.getsizeof(v.folded_text or "") + 200,
)


# Where a file's checked read was kept, and when it was last checked. Searches running together rank the same files: within
# these seconds they use the text already read, without opening each file again (three system calls each, on threads that take the
# interpreter from the event loop). Who may see a record is decided before ranking, on every search.
_SCORED_RECHECK_SECS = 5.0
_SCORED_CHECKED_MAX = 100_000
_scored_checked: dict[tuple[str, str], tuple[float, tuple[str, int, int]]] = {}


def _read_scored_record(full_path: str, confine_to: str | None = None) -> _ScoredRecord:
    """*full_path*'s search text, read for scoring. With *confine_to* (a real
    path) the file is opened once, inside it and not through a symlink, and
    read from that descriptor only if it is a regular file."""
    now = time.monotonic()
    if confine_to is not None and (checked := _scored_checked.get((full_path, confine_to))) is not None and now < checked[0]:
        hit = _scored_record_cache.get(checked[1])
        if hit is not None:
            return hit
    if confine_to is None:
        fd = os.open(full_path, _READ_FLAGS & ~getattr(os, "O_NOFOLLOW", 0))
    else:
        fd = _open_inside(full_path, confine_to, read=True)
        if fd is None:
            raise PermissionError(f"not a file inside the connector directory: {full_path}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"not a regular file: {full_path}")
        key = (full_path, st.st_mtime_ns, st.st_size)
        if confine_to is not None:
            if len(_scored_checked) >= _SCORED_CHECKED_MAX:
                _scored_checked.clear()
            _scored_checked[(full_path, confine_to)] = (now + _SCORED_RECHECK_SECS, key)
        hit = _scored_record_cache.get(key)
        if hit is not None:
            return hit
        with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
            fd = -1  # closed with f
            raw = f.read(_MAX_SCORE_READ_BYTES)
    finally:
        if fd >= 0:
            os.close(fd)
    hit = _ScoredRecord(_record_search_text(raw), len(raw))
    _scored_record_cache.put(key, hit)
    return hit


def _score_record_file(
    full_path: str,
    regexes: list[regex.Pattern[str]],
    *,
    timeout: float = _RANK_MATCH_TIMEOUT_SECS,
    confine_to: str | None = None,
    literals: list[str | None] | None = None,
) -> tuple[int, int, _Match, int]:
    """Return (distinct alternatives matched, total matches, the text for its snippet, bytes read).

    With *confine_to* (a real path), a file that is a symlink or resolves
    outside it is not read. *literals*: see ``_literals_of``.
    """
    try:
        rec = _read_scored_record(full_path, confine_to)
    except OSError:
        return 0, 0, None, 0
    distinct, total, match = score_text(
        rec.search_text, rec.folded_text, regexes, literals or _literals_of(regexes), timeout=timeout,
    )
    return distinct, total, match, rec.read


def _literals_of(regexes: Iterable[regex.Pattern[str]]) -> list[str | None]:
    """The plain text each regex stands for (``_ascii_literal``), None for one that needs the regex engine."""
    return [_ascii_literal(rx.pattern, rx.flags) for rx in regexes]


def score_text(
    text: str,
    folded: str | None,
    regexes: list[regex.Pattern[str]],
    literals: list[str | None],
    *,
    timeout: float = _RANK_MATCH_TIMEOUT_SECS,
) -> tuple[int, int, _Match]:
    """(distinct alternatives matched, total matches, the text around the rarest one's first match) of *text*.

    *folded* is ``_ascii_folded(text)`` and *literals* ``_literals_of(regexes)``,
    so a caller scoring many texts works them out once. A regex that runs past
    *timeout* scores the text as no match at all.
    """
    distinct = total = fewest = 0
    rarest: str | tuple[int, int] = ""
    # Plain terms are counted with str.count on the lowercased text: the same
    # non-overlapping matches finditer finds, at the same offsets.
    try:
        for rx, literal in zip(regexes, literals):
            if literal is not None and folded is not None:
                count, found = folded.count(literal), literal
                if not count:
                    continue
            else:
                matches = list(rx.finditer(text, timeout=timeout, concurrent=True))
                if not matches:
                    continue
                count, found = len(matches), matches[0].span()
            distinct += 1
            total += count
            if not fewest or count < fewest:
                fewest, rarest = count, found
    except TimeoutError:
        return 0, 0, None
    if not fewest:
        return 0, 0, None
    if isinstance(rarest, str):
        first = folded.find(rarest)
        rarest = first, first + len(rarest)
    # A piece, not the text itself: every ranked record's is held until the shown ones are known.
    start, end = max(0, rarest[0] - _SNIPPET_RADIUS), min(len(text), rarest[1] + _SNIPPET_RADIUS)
    return distinct, total, (text[start:end], start > 0, end < len(text))


def _snippet(match: _Match) -> str:
    """The text around *match* on one line, "" for none.

    It is the rarest matched alternative — the term that most distinguishes
    this record, e.g. "billion" rather than the company name that appears
    everywhere.
    """
    if not match:
        return ""
    around, before, after = match
    return f"{'…' if before else ''}{' '.join(around.split())}{'…' if after else ''}"


class _RankBudget:
    """Read and time budget for one ranking call, shared when it covers several connectors."""

    def __init__(self) -> None:
        self.bytes = _MAX_SCORE_TOTAL_BYTES
        self.deadline = time.monotonic() + _RANK_TOTAL_SECS


def _rank_candidates(
    candidates: list[tuple[str, str, int]],
    connector_dir: str,
    regexes: list[regex.Pattern[str]],
    shared: _RankBudget | None = None,
    stored: dict[str, str] | None = None,
) -> list[tuple[str, str, int, int, _Match]]:
    """Order (path, vrid, grep_count) by real matches in the record text.

    Returns (path, vrid, matched_terms, match_count, match), best first;
    ``_snippet`` gives the text around ``match`` for the few rows shown.
    ``grep -c`` counts matching lines and each record is one line, so its
    count is 0 or 1 for every file and cannot rank anything. Files beyond the
    read or time budget, or outside the connector directory, keep grep's order.
    For a run in a view, *stored* maps the paths of the output to those below
    *connector_dir*; a path it does not hold is not read.
    """
    real_dir = os.path.realpath(connector_dir)
    b = shared or _RankBudget()
    literals = _literals_of(regexes)
    scored: list[tuple[str, str, int, int, _Match]] = []
    for path, vrid, grep_count in candidates:
        # Lexical here; the read refuses symlinks and anything resolving outside real_dir.
        rel = path if stored is None else stored.get(os.path.normpath(path), "")
        full_path = _confined_join(real_dir, rel)
        distinct, total, match = 0, grep_count, None
        remaining = b.deadline - time.monotonic()
        if regexes and b.bytes > 0 and remaining > 0 and full_path is not None:
            distinct, total, match, read = _score_record_file(
                full_path, regexes, timeout=min(_RANK_MATCH_TIMEOUT_SECS, remaining),
                confine_to=real_dir, literals=literals,
            )
            b.bytes -= read
        scored.append((path, vrid, distinct, total, match))
    scored.sort(key=operator.itemgetter(2, 3), reverse=True)  # ties keep grep's order
    return scored


def _list_stored_files(
    connector_dir: str, allowed_vrids: frozenset[str] | None = None,
) -> list[tuple[str, str]] | None:
    """(relative path, virtualRecordId) of every stored record file, or None past the cap.

    With *allowed_vrids* only those records are listed (an empty set lists none).

    Only regular files: a symlink under records/ would point the view outside it.
    """
    found: list[tuple[str, str]] = []
    for root, _dirs, files in os.walk(connector_dir):
        for name in files:
            m = _STORED_FILE_RE.match(name)
            if not m or (allowed_vrids is not None and m.group(1) not in allowed_vrids):
                continue
            path = os.path.join(root, name)
            try:
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    continue
            except FileNotFoundError:  # removed or moved since the walk listed it
                continue
            found.append((os.path.relpath(path, connector_dir), m.group(1)))
            if len(found) > _MAX_VIEW_FILES:
                return None
    return found


# connector_dir -> (when its listing started, the listing). Searches that run together list the same folders, in Python
# that holds the interpreter, so they share one. It holds paths only: who may read what is checked on every search.
_LISTING_SHARED_SECS = 5.0
_listings: dict[str, tuple[float, asyncio.Task[list[tuple[str, str]] | None]]] = {}


async def _shared_listing(connector_dir: str) -> list[tuple[str, str]] | None:
    """``_list_stored_files``, at most ``_LISTING_SHARED_SECS`` old."""
    now = time.monotonic()
    for key in [k for k, (started, task) in _listings.items() if task.done() and now - started >= _LISTING_SHARED_SECS]:
        del _listings[key]
    kept = _listings.get(connector_dir)
    if (
        kept is None or kept[1].get_loop() is not asyncio.get_running_loop()
        or (kept[1].done() and (kept[1].cancelled() or kept[1].exception()))
    ):
        listing = spawn_detached(asyncio.to_thread(_list_stored_files, connector_dir), name="stored-files-listing")
        kept = _listings[connector_dir] = (now, listing)
    # Shielded: a search that is cancelled must not take the listing from the others.
    return await asyncio.shield(kept[1])


async def sweep_orphan_views_at_startup(config_service: Any, graph_provider: IGraphDBProvider) -> None:  # noqa: ANN401
    """Best effort: a view that an older version left behind when it died holds hard links to records, which nobody can
    open meanwhile, so these are looked for again until none is left (or for ten minutes).

    The storage settings are read in each org's own context; one mount can serve many orgs and is swept once."""
    roots: set[str] = set()

    async def find_root(_org_id: str) -> None:
        storage_cfg = await config_service.get_config(config_node_constants.STORAGE.value)
        if is_local_storage(storage_cfg):
            mount = _stored_mount_name(storage_cfg)
            if not _is_valid_mount_name(mount, platform.system()):
                logger.warning("[storage_pattern_match] record views not swept: the mount name is not a directory name")
                return
            roots.add(_resolve_mount_root(mount))

    try:
        await for_each_org(graph_provider, "orphan_view_sweep", find_root, logger)
        for again in range(_STARTUP_SWEEPS):
            if again:
                await asyncio.sleep(_STARTUP_SWEEP_EVERY_SECS)
            roots = {root for root in roots if await asyncio.to_thread(sweep_orphan_views, root)}
            if not roots:
                break
    except Exception:
        logger.warning("[storage_pattern_match] could not sweep old record views", exc_info=True)


def sweep_orphan_views(mount_root: str) -> bool:
    """At startup: remove stale view directories under *mount_root* (older ones
    only: another replica may share the mount and be using a fresh one). Returns
    whether a view with hard links is left, too fresh to be removed."""
    try:
        orgs = os.listdir(mount_root)
    except OSError:
        return False
    left = False
    for org in orgs:
        try:
            left |= _sweep_stale_views(os.path.join(mount_root, org, "PipesHub", _VIEWS_DIR_NAME))
        except OSError:  # a stray file or an unreadable org must not stop the others
            logger.warning("[storage_pattern_match] could not sweep views of %s", org, exc_info=True)
    return left


def _views_root(connector_dir: str) -> str:
    """Beside ``records/`` (older versions look for views to remove here), never inside it."""
    return os.path.join(os.path.dirname(os.path.dirname(connector_dir)), _VIEWS_DIR_NAME)


def _memory_views_root() -> str | None:
    """This user's own folder for views in memory, or None where there is none to be had."""
    if not os.path.isdir(_MEMORY_DIR):
        return None
    try:
        return ensure_private_dir(os.path.join(_MEMORY_DIR, f"pipeshub-search-views-{os.getuid()}"))
    except OSError as exc:
        logger.debug("[storage_pattern_match] views are made on the disk: %s", exc)
        return None


def _remove_view(view_dir: str) -> None:
    """Remove the view, if there is one. By ``rm``: thousands of entries removed in Python hold up the whole service."""
    if not os.path.lexists(view_dir):
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["rm", "-rf", "--", view_dir], env=_stage_env(), capture_output=True, timeout=_EXEC_TIMEOUT_SECS, check=False)
    if not os.path.lexists(view_dir):
        return

    def _log(_func: object, path: str, exc: BaseException) -> None:
        if not isinstance(exc, FileNotFoundError):
            logger.warning("[storage_pattern_match] could not remove view entry %s: %s", path, exc)
    shutil.rmtree(view_dir, onexc=_log)


def _sweep_stale_views(views_root: str, max_age_secs: float = _STALE_VIEW_SECS) -> bool:
    """Remove views a crashed worker left behind (a live one lasts one command), those with hard links the soonest.
    Returns whether one with hard links is left because it may still be in use."""
    try:
        entries = list(os.scandir(views_root))
    except (FileNotFoundError, NotADirectoryError):
        return False
    now = time.time()
    left = False
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            hard_links = not entry.name.startswith(_VIEW_PREFIX)
            age = now - entry.stat(follow_symlinks=False).st_mtime
            if age > (min(max_age_secs, _STALE_HARD_LINK_VIEW_SECS) if hard_links else max_age_secs):
                _remove_view(entry.path)
            else:
                left |= hard_links
        except OSError:
            continue
    return left


# ──────────────────────────────────────────────────────────────────────────────
# Toolset registration
# ──────────────────────────────────────────────────────────────────────────────

@ToolsetBuilder("Storage Pattern Match", provider=ToolProvider.PLATFORM)\
    .in_group("Internal Tools")\
    .with_description(
        "Run read-only Linux pattern matching commands on indexed record storage. "
        "Scoped per connector; supports grep, find, rg, and more."
    )\
    .with_category(ToolsetCategory.UTILITY)\
    .with_auth([
        AuthBuilder.type("NONE").fields([])
    ])\
    .as_internal()\
    .configure(lambda builder: builder.with_icon("/assets/icons/toolsets/storage_search.svg"))\
    .build_decorator()
class StoragePatternMatch:
    """Read-only pattern matching over local indexed record storage, exposed to agents."""

    def __init__(self, state: ChatState) -> None:
        self.state = state
        # vrid -> record_id, or None when not readable; answers for this turn only
        # (the tool instance does not outlive it), so repeated commands and the
        # output filter do not ask again.
        self._access_by_vrid: dict[str, str | None] = {}
        # (records dir, its real path): the same for every connector, read once.
        self._records_root: tuple[str | None, str | None] | None = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _resolve_connector_path(self, connector_id: str) -> tuple[str | None, str | None]:
        """Return (connector_dir, error_message).

        Reads mountName + storageType from etcd via config_service, builds the
        OS-correct scoped path, and verifies it exists on disk.
        Only local storage is supported; cloud providers return an informative error.
        """
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', connector_id):
            return None, f"Error: invalid connector_id '{connector_id}'"

        root = self._records_root or await self._read_records_root()
        records_dir, base_dir = root
        if records_dir is None:
            return None, base_dir
        self._records_root = root
        # Path mirrors getFullDocumentPath() in Node.js: orgId/PipesHub/records/<cid>
        connector_dir = os.path.join(records_dir, connector_id)

        # A real directory directly under the real records dir is inside it, and
        # nothing there means no records (most connectors of an org have none);
        # anything else (a link, an unreadable entry) takes the full check below.
        try:
            if stat.S_ISDIR(os.lstat(os.path.join(base_dir, connector_id)).st_mode):
                return connector_dir, None
        except FileNotFoundError:
            return None, no_records_dir_error(connector_id)
        except OSError:
            pass  # unreadable: the full check below decides

        # Defense-in-depth against path traversal: even though connector_id is
        # already validated against a strict charset above, verify the resolved
        # real path never escapes the connector's records base directory.
        resolved_dir = os.path.realpath(connector_dir)
        if resolved_dir != base_dir and not resolved_dir.startswith(base_dir + os.sep):
            return None, "Error: connector path escapes base directory"

        if not os.path.isdir(connector_dir):
            return None, no_records_dir_error(connector_id)

        return connector_dir, None

    async def _read_records_root(self) -> tuple[str | None, str | None]:
        """(this org's records directory, its real path), or (None, error)."""
        config_service = self.state.get("config_service")
        org_id = self.state.get("org_id", "")

        if not config_service:
            return None, "Error: config_service not available in agent state"
        if not org_id:
            return None, "Error: org_id not available in agent state"

        try:
            storage_cfg = await config_service.get_config(
                config_node_constants.STORAGE.value, use_cache=True
            )
        except SecretUnavailable:
            raise
        except Exception as exc:
            return None, f"Error: could not read storage config: {exc}"

        if not is_local_storage(storage_cfg):
            storage_type = (storage_cfg or {}).get("storageType", "local")
            return None, (
                f"Error: storage_pattern_match only works with local storage "
                f"(current type: '{storage_type}'). "
                "Use retrieval.search_internal_knowledge for cloud storage environments."
            )

        mount_name = _stored_mount_name(storage_cfg)
        try:
            mount_root = _resolve_mount_root(mount_name)
        except ValueError as exc:
            return None, f"Error: {exc}"
        if not os.path.isdir(mount_root):
            # Not "no records": a storage folder that is not there must not read as sources with nothing in them.
            return None, "Error: the local storage folder does not exist"
        records_dir = os.path.join(mount_root, org_id, "PipesHub", "records")
        return records_dir, os.path.realpath(records_dir)

    def _scope_connector_ids(self) -> frozenset[str] | None:
        """The agent's knowledge scope (apps ∪ KBs), or None when it has none.

        Resolved exactly as retrieval does, so these tools can never reach a
        connector the agent's semantic search could not. Under ``strictScope``
        (a project chat) an empty scope means nothing is searchable, not
        everything: the empty set, which every check reads as "deny".
        """
        from app.agents.actions.knowledge_graph.ops.scope import derive_scope
        from app.modules.retrieval.selection_scope import (
            connection_sources_of,
            names_below_apps,
        )
        from app.services.graph_db.interface.graph_db_provider import (
            SELECTION_APPS_FILTER_KEY,
            STRICT_SCOPE_FILTER_KEY,
            requested_scope_ids,
        )

        filters = self.state.get("filters") or {}
        if filters.get(STRICT_SCOPE_FILTER_KEY):
            # Only what the request names, read as retrieval reads it: the
            # agent's own knowledge is no fallback here.
            named = frozenset(requested_scope_ids(filters) or ())
            limit = connection_sources_of(filters)
            if limit is not None and not names_below_apps(limit):
                # A connected app's limit names whole apps: one it does not
                # name is never scanned, whatever the request names.
                return named & frozenset(limit.get("apps") or ())
            if limit is not None:
                # A limit that names folders or files reaches only the apps
                # recorded at the start of the turn, inside the limit; filters
                # that did not record them reach nothing. The record check
                # holds each record to the folder or file.
                return frozenset(filters.get(SELECTION_APPS_FILTER_KEY) or ())
            return named
        scope = derive_scope(self.state)
        if scope.is_empty():
            return None
        return frozenset(scope.app_ids) | frozenset(scope.kb_ids)

    def _out_of_scope_error(self, connector_id: str) -> str | None:
        scope = self._scope_connector_ids()
        if scope is not None and connector_id not in scope:
            if not scope:
                return "Error: this chat is limited to its selected sources, and none are selected."
            return (
                f"Error: connector '{connector_id}' is not part of this agent's knowledge. "
                f"Searchable connectors: {', '.join(sorted(scope))}"
            )
        return None

    async def _check_accessible_vrids(self, vrids: list[str]) -> dict[str, str] | None:
        """Resolve which of *vrids* the requesting user may access.

        Returns a {virtual_record_id: record_id} map, or None if the check
        cannot be performed (missing user_id / graph provider / lookup error) —
        callers MUST fail closed on None. Empty ``vrids`` returns an empty map.
        """
        if not vrids:
            return {}
        wanted = list(dict.fromkeys(vrids))
        missing = [v for v in wanted if v not in self._access_by_vrid]
        if missing:
            fetched = await self._fetch_accessible_vrids_for_turn(missing)
            if fetched is None:
                return None
            for vrid in missing:
                self._access_by_vrid[vrid] = fetched.get(vrid)
        return {
            vrid: record_id for vrid in wanted
            if (record_id := self._access_by_vrid[vrid]) is not None
        }

    async def _fetch_accessible_vrids_for_turn(self, vrids: list[str]) -> dict[str, str] | None:
        """``_fetch_accessible_vrids``, shared by every instance in this chat turn:
        one search runs several grep commands over the same records at once."""
        from app.utils.turn_memo import memo_each

        async def fetch(missing: list[str]) -> dict[str, str]:
            fetched = await self._fetch_accessible_vrids(missing)
            if fetched is None:
                raise PermissionError("record access could not be verified")
            return fetched

        namespace = (
            "storage_vrid_access", knowledge_user_id_of(self.state), self._org_id(),
            self._scope_connector_ids(),
            self._row_limit_key(),
        )
        try:
            by_vrid = await memo_each(namespace, vrids, fetch)
        except PermissionError:
            return None
        return {vrid: record_id for vrid, record_id in by_vrid.items() if record_id is not None}

    def _org_id(self) -> str:
        return self.state.get("org_id", "")

    def _row_limit_key(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """What limits this turn's rows (its selection and every server-set
        bound), as a key: two turns of one user under different limits must not
        share a permission answer."""
        from app.agents.actions.knowledge_graph.ops.turn_people import (
            turn_people_clauses,
        )
        from app.modules.retrieval.selection_scope import row_limit_key

        people = turn_people_clauses(self.state)
        key = row_limit_key(self.state.get("filters") or {})
        return (*key, ("people", (json_mod.dumps(people, sort_keys=True),))) if people is not None else key

    async def _fetch_accessible_vrids(self, vrids: list[str]) -> dict[str, str] | None:
        user_id = knowledge_user_id_of(self.state)
        org_id = self._org_id()
        graph_provider = self.state.get("graph_provider")
        if not user_id or not org_id or graph_provider is None:
            logger.info(
                "[_check_accessible_vrids] BAIL: user_id=%r org_id=%r has_gp=%s",
                user_id, org_id, graph_provider is not None,
            )
            return None
        logger.debug(
            "[_check_accessible_vrids] checking %d vrids for user=%s org=%s",
            len(vrids), user_id, org_id,
        )
        logger.debug("[_check_accessible_vrids] vrids=%s", vrids)
        try:
            # The same adjudicator semantic search uses, with no container trusted
            # and the agent's knowledge scope bounding which record may be cited.
            # The turn's selection and every bound (a saved agent's sources, a
            # project's, a connected app's limit) also bound which record may
            # be cited, as in the pattern-match merge.
            scopes = await self._turn_scopes(graph_provider, user_id, org_id)
            if scopes is None:
                return None
            accessible = await graph_provider.filter_accessible_virtual_record_ids(
                list(dict.fromkeys(vrids)), user_id, org_id,
                scope_connector_ids=self._scope_connector_ids(),
                **({"scopes": scopes} if scopes else {}),
            )
        except Exception as exc:
            logger.warning(
                "[storage_pattern_match] permission check failed: %s", error_text(exc),
                exc_info=True,
            )
            return None
        logger.debug(
            "[_check_accessible_vrids] result: %d/%d accessible",
            len(accessible) if accessible else 0, len(vrids),
        )
        logger.debug("[_check_accessible_vrids] map=%s", accessible)
        return accessible or {}

    async def _turn_scopes(
        self, graph_provider: Any, user_id: str, org_id: str,  # noqa: ANN401
    ) -> list[Any] | None:
        """The scopes a cited record must lie in (empty when the turn has
        none), resolved as the pattern-match merge resolves them, or None when
        they cannot be: callers fail closed."""
        from app.agents.actions.knowledge_graph.ops.turn_people import turn_people_scope
        from app.modules.retrieval.selection_scope import (
            allowed_filters,
            limits_rows,
            resolve_request_scopes,
            resolve_user_key,
        )

        filters = self.state.get("filters") or {}
        try:
            # The turn's people bound which record may be cited, as one more scope. Its records (indexed by the time
            # it was read) are enough: a stored file is cited only once its record is readable here, which a record
            # still being indexed is not (``_build_accessible_view``).
            people = await turn_people_scope(self.state)
        except Exception:
            return None
        if not (limits_rows(filters) or allowed_filters(filters)):
            return [people] if people is not None else []
        user_key = await resolve_user_key(graph_provider, user_id, org_id)
        if not user_key:
            return None
        scopes = (await resolve_request_scopes(graph_provider, user_key, org_id, filters))[1]
        return [*scopes, people] if people is not None else scopes

    async def _build_accessible_view(
        self, connector_dir: str, allowed_vrids: frozenset[str] | None = None,
    ) -> tuple[_View | None, str | None]:
        """Return (view, error): a view of only the readable records of *connector_dir*.

        Used for every connector, APP_LEVEL ones included: reaching a connector
        does not make its soft-deleted, failed or still-indexing records
        readable, and raw output cannot be traced back to the file it came
        from. The caller must remove the view after the run.
        """
        files = await asyncio.to_thread(_list_stored_files, connector_dir, allowed_vrids)
        if files is None:
            return None, (
                f"Error: this connector holds more than {_MAX_VIEW_FILES} record files, "
                "too many to check your access to each for run_command. Use "
                "storage_pattern_match.find_records instead; it returns only records "
                "you can access."
            )
        vrids = sorted({vrid for _, vrid in files})
        accessible: set[str] = set()
        for start in range(0, len(vrids), _VIEW_ACCESS_CHECK_BATCH):
            checked = await self._check_accessible_vrids(vrids[start:start + _VIEW_ACCESS_CHECK_BATCH])
            if checked is None:
                return None, (
                    "Error: cannot verify record access (permission service "
                    "unavailable). Refusing to run the command."
                )
            accessible.update(checked)

        return await self._make_view(
            _views_root(connector_dir), [(connector_dir, "", [f for f in files if f[1] in accessible])],
        ), None

    async def _make_view(
        self, views_root: str, sources: list[tuple[str, str, list[tuple[str, str]]]],
    ) -> _View:
        """A new view of the given files, in memory or else under *views_root*; the command run in it makes the directory.

        *sources* holds (connector_dir, folder inside the view, files). The caller must remove the directory.
        """
        def _make() -> _View:
            _sweep_stale_views(views_root)
            if memory := _memory_views_root():
                _sweep_stale_views(memory)
            return _view_of(os.path.join(memory or views_root, _VIEW_PREFIX + uuid.uuid4().hex), sources)

        return await asyncio.to_thread(_make)

    async def _filter_output_by_permission(
        self, command: str, output: str
    ) -> str | None:
        """Redact command output belonging to records the user cannot access.

        Defense in depth only: the command already ran in a view of readable records.

        Extracts record virtualRecordIds from both the command's file arguments
        and the output text, resolves accessibility via ``_check_accessible_vrids``,
        and:
          * returns None (→ caller denies) if the command directly targets a
            record the user may not access, or the permission check is unavailable
            while records are referenced (fail closed);
          * drops output lines that reference an inaccessible record;
          * returns output unchanged when no record is referenced (e.g. counts).

        Note: aggregate output that references no record path (e.g. `wc -l`) can
        still reflect inaccessible records in a count; content and file names are
        never surfaced. Callers needing per-record results should use find_records.
        """
        output_vrids = set(_VRID_IN_TEXT_RE.findall(output))
        command_vrids = set(_VRID_IN_TEXT_RE.findall(command))
        all_vrids = output_vrids | command_vrids
        if not all_vrids:
            return output

        accessible = await self._check_accessible_vrids(sorted(all_vrids))
        if accessible is None:
            return None
        accessible_vrids = set(accessible)

        # A record named directly in the command (cat/head/tail/file …) must be
        # accessible, else deny the whole result — output from such reads carries
        # no path prefix to redact line-by-line.
        if command_vrids - accessible_vrids:
            return None

        if not (output_vrids - accessible_vrids):
            return output

        kept: list[str] = []
        for line in output.splitlines():
            line_vrids = set(_VRID_IN_TEXT_RE.findall(line))
            if line_vrids - accessible_vrids:
                continue
            kept.append(line)
        result = "\n".join(kept).strip()
        return result if result else "No matches found."

    # ------------------------------------------------------------------
    # Tool
    # ------------------------------------------------------------------

    @tool(
        path="/tools/storage_pattern_match/run_command",
        short_description="Run read-only search commands on local blob storage",
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING, description="The connector ID whose records to search. Scopes the command to that connector's record directory (records/<connector_id>/).", required=True),
            ToolParameter(name="command", type=ParameterType.STRING, description="A read-only Linux command to run inside the connector's record directory. Allowed binaries: grep, egrep, fgrep, rg, find, ls, wc, head, tail, cat, sort, uniq, xargs, file, echo. All paths must be relative (no leading /). Pipe (|) is supported; other shell operators (;, &&, ||, >, <, $()) are not.", required=True),
            ToolParameter(name="record_date", type=ParameterType.STRING, description="Optional ISO date (YYYY-MM-DD) to restrict the search to records whose stored file was written (indexed) within +/-1 day of that date; this is indexing time, not source modification time. Only supported when the first stage is grep/egrep/fgrep/rg searching '.'.", required=False),
        ],
        tags=[Tag(key="category", value="search"), Tag(key="type", value="read"), Tag(key="effect", value="read")],
        display_name="Searched local storage",
        description=(
            "Execute a read-only Linux command on the indexed JSON record files for a specific "
            "connector. Records are stored in a hierarchical folder structure mirroring the data "
            "source (e.g. records/<connector_id>/<space>/<folder>/<docId>/record.json). "
            "The command runs scoped to that connector's directory — all paths are relative.\n\n"
            "**TIP**: If your goal is to identify records and then fetch their full content, "
            "prefer `storage_pattern_match.find_records` which returns structured record_ids "
            "you can pass to `fetch_full_record`. Use `run_command` when you need custom "
            "commands, regex patterns, or raw output.\n\n"
            "Use this for exact-text search, regex matching, file discovery by date/name, or "
            "any pattern-based access that goes beyond semantic search.\n\n"
            "## SEARCH STRATEGY (CRITICAL — follow these rules exactly)\n\n"
            "### Rule 1: ALWAYS use -Z and xargs -0 for piped grep commands\n"
            "File paths contain spaces and special characters. Without null-termination, xargs\n"
            "splits paths on spaces and breaks everything.\n"
            "  - Use grep -rilZ (capital Z = null-terminated output)\n"
            "  - Use xargs -0 (zero = read null-terminated input)\n\n"
            "### Rule 2: Do NOT add a trailing '.' in piped stages\n"
            "When piping through xargs, grep reads files from stdin — do NOT append '.' at the end.\n"
            "  WRONG:   grep -rilZ 'term' . | xargs -0 grep -i 'word' .\n"
            "  CORRECT: grep -rilZ 'term' . | xargs -0 grep -i 'word'\n"
            "Only the FIRST grep in the chain should have '.' (the starting directory).\n\n"
            "### Rule 3: Multi-word queries — break into piped filters\n"
            "Do NOT search for the entire phrase as one string.\n"
            "Break into individual terms, pipe grep to narrow results progressively:\n\n"
            "   WRONG (single phrase match, rarely works):\n"
            "     grep -ri \"Asana Q3 revenue\" .\n\n"
            "   WRONG (spaces break xargs, missing -Z/-0):\n"
            "     grep -ril \"asana\" . | xargs grep -il \"Q3\"\n\n"
            "   CORRECT (null-safe, intermediate filters use -lZ, final stage shows content):\n"
            "     grep -rilZ \"asana\" . | xargs -0 grep -ilZ \"Q3\" | xargs -0 grep -i -C2 \"revenue\"\n\n"
            "### Rule 4: Final stage must show CONTENT, not file paths\n"
            "Use -l only in intermediate filter stages. Final stage omits -l to return matching lines.\n"
            "Add -C2 to show context around matches.\n\n"
            "### Rule 5: Single keyword — direct grep with context\n"
            "     grep -ri -C2 \"revenue\" .\n\n"
            "## QUOTING RULES (CRITICAL — commands fail without correct quoting)\n"
            "- Use DOUBLE QUOTES for all patterns: grep -ri \"keyword\" .\n"
            "- For regex OR, use double quotes: grep -riE \"term1|term2|term3\" .\n"
            "- Do NOT use backslash escapes like \\0 or \\n in arguments.\n"
            "- If you need null-terminated output for tr, just omit the tr stage —\n"
            "  find_records automatically handles path parsing.\n\n"
            "## PATTERN CHEAT SHEET\n"
            "- Multi-term (content):    grep -rilZ \"term1\" . | xargs -0 grep -ilZ \"term2\" | xargs -0 grep -i -C2 \"term3\"\n"
            "- Multi-term (files only): grep -rilZ \"term1\" . | xargs -0 grep -ilZ \"term2\" | xargs -0 grep -l \"term3\"\n"
            "- Single keyword:          grep -ri -C2 \"term\" .\n"
            "- Regex OR (any term):     grep -riE \"term1|term2|term3\" .\n"
            "- Find by date:            find . -name \"*.json\" -mtime -7\n"
            "- Find + grep:             find . -name \"*.json\" -print0 | xargs -0 grep -i \"keyword\"\n"
            "- Count matching files:    grep -rl \"pattern\" . | wc -l\n"
            "- ALWAYS use -i for case-insensitive matching on user queries\n\n"
            "## Examples\n"
            "  grep -rilZ \"asana\" . | xargs -0 grep -ilZ \"Q3\" | xargs -0 grep -i -C2 \"revenue\"\n"
            "  grep -ri -C2 \"deployment error\" .\n"
            "  find . -name \"*.json\" -mtime -7 -print0 | xargs -0 grep -i \"keyword\"\n"
            "  grep -rl \"quarterly report\" . | head -20\n\n"
            "## WHEN TO USE\n"
            "- User asks to search record content with exact text or regex patterns\n"
            "- User wants to find records by filename, modification date, or size\n"
            "- Semantic retrieval returned imprecise results and exact pattern match is needed\n"
            "- User asks 'which files mention X' or 'find all records containing Y'\n"
            "- User wants to list, count, or inspect the raw record files for a connector\n\n"
            "## WHEN NOT TO USE\n"
            "- Semantic or conceptual search -- use retrieval.search_internal_knowledge instead\n"
            "- Searching live data from connected apps -- use connector-specific tools (e.g. drive.search_files)\n"
            "- Storage type is S3 or Azure Blob (local storage only)\n"
            "- User just wants to read one specific known record -- use fetch_full_record\n\n"
            "## TYPICAL QUERIES\n"
            "- Find all records mentioning budget Q3: grep -rilZ \"budget\" . | xargs -0 grep -i -C2 \"Q3\"\n"
            "- Which files were updated last week: find . -name \"*.json\" -mtime -7\n"
            "- Asana Q3 revenue: grep -rilZ \"asana\" . | xargs -0 grep -ilZ \"Q3\" | xargs -0 grep -i -C2 \"revenue\"\n"
            "- Count matching files for API key: grep -rl \"API key\" . | wc -l\n"
        ),
    )
    async def run_command(
        self,
        connector_id: str,
        command: str,
        record_date: str | None = None,
    ) -> tuple[bool, str]:
        """Run a read-only Linux command scoped to the connector's record directory."""
        org_id = self.state.get("org_id", "")
        logger.info(
            "[storage_pattern_match] org_id=%s connector_id=%s command_len=%d record_date=%s",
            org_id, connector_id, len(command), record_date,
        )

        # 1. Validate the command (allowlist + security checks) and the scope.
        valid, err = _validate_command(command)
        if not valid:
            return False, err
        scope_err = self._out_of_scope_error(connector_id)
        if scope_err:
            return False, scope_err

        # 2. Inject date filter if requested.
        effective_command = command

        if record_date is not None:
            ok, result = _build_date_filtered_command(command, record_date)
            if not ok:
                return False, result
            # The rewrite is a new command; it passes the same checks.
            valid, err = _validate_command(result)
            if not valid:
                return False, err
            effective_command = result

        # 3. Resolve and verify the connector's record directory.
        connector_dir, path_err = await self._resolve_connector_path(connector_id)
        if path_err:
            return False, path_err

        # 4. Execute against a view of only the records the user may read,
        # confined to it by the kernel: the validator is not the only barrier.
        confined = _landlock_abi() >= 1
        if not confined and not _unconfined_allowed():
            return False, (
                "Error: run_command is unavailable on this server: its kernel does not "
                "support Landlock, which confines the command to your records. Use "
                "storage_pattern_match.find_records instead."
            )
        if not confined:
            logger.warning(
                "[storage_pattern_match] running a command WITHOUT Landlock confinement (%s=true)",
                _ALLOW_UNCONFINED_ENV,
            )
        view, view_err = await self._build_accessible_view(connector_dir)
        if view is None:
            return False, view_err or ""
        logger.debug(
            "[storage_pattern_match] cwd=%s effective_command_len=%d",
            view.dir, len(effective_command),
        )
        try:
            success, output = await _run_subprocess(
                effective_command, cwd=view.dir, confine_to=view.dir if confined else None, view=view,
            )
        finally:
            await asyncio.to_thread(_remove_view, view.dir)

        # 5. Permission gate: never surface content or paths of records the
        # requesting user is not authorized to access. Mirrors the vrid gating
        # in retrieval._merge_pattern_match_blocks.
        if success:
            filtered = await self._filter_output_by_permission(effective_command, output)
            if filtered is None:
                return False, (
                    "Error: access denied — you do not have permission to read "
                    "one or more records targeted by this command."
                )
            output = filtered

        logger.info(
            "[storage_pattern_match] result: connector_id=%s success=%s output_len=%d",
            connector_id, success, len(output),
        )
        return success, output

    async def _records_by_connector(
        self, outputs: dict[str, tuple[str, str]], command: str, max_results: int,
        stored: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, tuple[list[dict[str, str]], int]] | None:
        """{connector_id: (records, paths found)} from each connector's
        (connector_dir, command output), or None when access cannot be
        verified (callers fail closed). *stored*: see ``_rank_candidates``, per connector.

        One access check, one ranking thread and one record lookup per round
        serve every connector; each connector still gets its own *max_results*.
        """
        org_id = self._org_id()
        lines = {cid: _record_lines(output) for cid, (_dir, output) in outputs.items()}
        # Permission gate: keep only records the requesting user may access.
        accessible = await self._check_accessible_vrids(
            [vrid for found in lines.values() for _p, vrid, _c in found]
        )
        if accessible is None:
            return None

        candidates: dict[str, list[tuple[str, str, int]]] = {}
        for cid, found in lines.items():
            seen: set[str] = set()
            candidates[cid] = []
            for path, vrid, match_count in found:
                if vrid in accessible and vrid not in seen:
                    seen.add(vrid)
                    candidates[cid].append((path, vrid, match_count))

        def _rank_all() -> dict[str, list[tuple[str, str, int, int, _Match]]]:
            # One budget for the whole batch: the per-connector runs ranked in
            # parallel threads, so a budget per connector here would add up
            # serially and outlast the pattern-match timeout.
            shared = _RankBudget()
            ranked_by: dict[str, list[tuple[str, str, int, int, _Match]]] = {}
            for cid, cands in candidates.items():
                try:
                    ranked_by[cid] = _rank_candidates(
                        cands, outputs[cid][0], _grep_search_regexes(command), shared, (stored or {}).get(cid),
                    )
                except Exception:
                    # Ranking only improves order; never lose the results over it.
                    logger.warning("[find_records] ranking failed, using grep order", exc_info=True)
                    ranked_by[cid] = [(path, vrid, 0, count, None) for path, vrid, count in cands]
            return ranked_by

        ranked = await asyncio.to_thread(_rank_all) if any(candidates.values()) else {cid: [] for cid in candidates}

        graph_provider = self.state.get("graph_provider")
        # Only the first max_results that the graph still holds are shown, so
        # look them up a slice at a time, in rank order, rather than all at
        # once; each round asks for every connector's next slice in one query.
        by_id: dict = {}

        def _distinct_ids(rows: list[tuple[str, str, int, int, _Match]]) -> Iterator[str]:
            seen: set[str] = set()
            for row in rows:
                if (record_id := accessible[row[1]]) and record_id not in seen:
                    seen.add(record_id)
                    yield record_id

        upcoming = {cid: _distinct_ids(rows) for cid, rows in ranked.items()}
        asked: dict[str, set[str]] = {cid: set() for cid in ranked}
        next_row = dict.fromkeys(ranked, 0)
        records: dict[str, list[dict[str, str]]] = {cid: [] for cid in ranked}
        while True:
            wanted: list[str] = []
            for cid, rows in ranked.items():
                while next_row[cid] < len(rows) and len(records[cid]) < max_results:
                    _path, vrid, matched_terms, match_count, match = rows[next_row[cid]]
                    record_id = accessible[vrid]
                    if record_id and record_id not in asked[cid]:
                        batch = list(itertools.islice(upcoming[cid], 2 * max_results))
                        asked[cid].update(batch)
                        wanted.extend(batch)
                        break  # this row again once the batch is in
                    next_row[cid] += 1
                    graph_rec = by_id.get(record_id) if record_id else None
                    if not graph_rec:
                        continue
                    # Named from the record the permission check chose, never from the
                    # storage path, whose folders can belong to other records or groups.
                    meta: dict[str, str] = {
                        "record_id": record_id,
                        "record_name": graph_rec.get("recordName") or "",
                        "virtual_record_id": vrid,
                    }
                    if matched_terms:
                        meta["matched_terms"] = str(matched_terms)
                    if match_count > 1:
                        meta["match_count"] = str(match_count)
                    if snippet := _snippet(match):
                        meta["match_preview"] = snippet
                    records[cid].append(meta)
            if not wanted:
                break
            try:
                graph_records = await graph_provider.get_records_by_record_ids(
                    record_ids=list(dict.fromkeys(wanted)), org_id=org_id,
                )
            except Exception:
                logger.warning("[find_records] record lookup failed", exc_info=True)
                return None
            by_id.update(
                (r.get("_key") or r.get("id"), r) for r in graph_records or [] if isinstance(r, dict)
            )
        return {cid: (records[cid], len(candidates[cid])) for cid in outputs}

    async def find_records_batch(
        self,
        searches: dict[str, tuple[str, list[str]]],
        command: str,
        *,
        max_results: int = 10,
        max_stdout_bytes: int = 0,
        max_output_chars: int = _MAX_OUTPUT_CHARS,
        timeout: int = _EXEC_TIMEOUT_SECS,
        capped: set[str] | None = None,
    ) -> dict[str, list[dict[str, str]]] | None:
        """``find_records`` for several connectors with one run of *command*.

        *capped*, when given, receives each connector whose output was cut or
        matched more records than it returns.

        *searches* maps connector_id to (connector_dir, search paths relative
        to it, ``"."`` for all of it); the directories must share one parent.
        The pipeline runs once from that parent over every search path,
        confined to exactly those connector directories, and its output is
        split back per connector. Every stage cap is the per-connector cap
        times the number of connectors, and a stage reaching it fails the call,
        so no connector loses its share to another; each connector's output is
        then cut to *max_output_chars* as its own run would be.

        Returns {connector_id: records}, records as in ``find_records``. None
        when the batch cannot stand in for one run per connector (no Landlock,
        no trailing ``.`` search path to replace, an invalid command, a
        failure, a cap, a timeout, access that cannot be verified): the caller
        then runs ``find_records`` per connector, which reports each failure.
        """
        searches = {cid: v for cid, v in searches.items() if not self._out_of_scope_error(cid)}
        dirs = {cid: connector_dir for cid, (connector_dir, _rels) in searches.items()}
        parents = {os.path.dirname(os.path.normpath(d)) for d in dirs.values()}
        # Unconfined, only the validator would keep a stage inside these directories.
        if not searches or len(parents) != 1 or _landlock_abi() < 1:
            return None
        max_results = min(max(max_results, 1), _MAX_FIND_RECORDS)
        paths: list[str] = []
        real_parent = os.path.realpath(next(iter(parents)))
        for cid, (connector_dir, rels) in searches.items():
            if os.path.basename(os.path.normpath(connector_dir)) != cid:
                return None
            # A linked connector directory is a symlink under the shared parent, and
            # the xargs sanitizer (RESOLVE_NO_SYMLINKS) would drop all its paths.
            if os.path.realpath(connector_dir) != os.path.join(real_parent, cid):
                return None
            for rel in rels:
                if _confined_join(connector_dir, rel) is None:
                    return None
                paths.append("./" + os.path.normpath(os.path.join(cid, rel)))
        batch_cmd = _with_search_paths(command, paths)
        if batch_cmd is None or not _validate_command(batch_cmd)[0] or _listing_command_error(batch_cmd):
            return None

        n = len(searches)
        success, output = await _run_subprocess(
            batch_cmd, cwd=parents.pop(), timeout=timeout,
            max_stdout_bytes=max_stdout_bytes * n,
            stage_stdout_bytes=_MAX_STAGE_STDOUT_BYTES * n,
            max_output_chars=_MAX_STAGE_STDOUT_BYTES * n,
            confine_to=tuple(dirs.values()),
            fail_on_truncation=True,
        )
        if not success:
            return None
        texts = _split_by_connector(output, searches)
        if texts is None:
            return None
        found = await self._records_by_connector(
            {cid: (dirs[cid], _truncate(text, max_output_chars)) for cid, text in texts.items()},
            command, max_results,
        )
        if found is None:
            # Access could not be verified: a run per connector reports that as a failure.
            return None
        return self._batch_result(found, texts, max_output_chars, capped)

    def _batch_result(
        self, found: dict[str, tuple[list[dict[str, str]], int]], texts: dict[str, str],
        max_output_chars: int, capped: set[str] | None,
    ) -> dict[str, list[dict[str, str]]]:
        if capped is not None:
            capped.update(
                cid for cid, (records, paths_found) in found.items()
                if len(texts[cid]) > max_output_chars or paths_found > len(records)
            )
        for records, _paths_found in found.values():
            if records:
                remember_record_ids(
                    self.state,
                    [meta["record_id"] for meta in records],
                    names={meta["record_id"]: meta["record_name"] for meta in records},
                )
        return {cid: records for cid, (records, _paths_found) in found.items()}

    async def find_readable_records(
        self,
        searches: dict[str, tuple[str, frozenset[str] | None]],
        command: str,
        *,
        max_results: int = 10,
        max_stdout_bytes: int = 0,
        max_output_chars: int = _MAX_OUTPUT_CHARS,
        timeout: int = _EXEC_TIMEOUT_SECS,
        capped: set[str] | None = None,
    ) -> AsyncIterator[dict[str, list[dict[str, str]]]]:
        """``find_records(readable_only=True)`` for many connectors, a batch of them at a time, in the order given.

        *searches* maps connector_id to (connector_dir, the records to keep to or None). Each batch makes one access
        check, one view (``<connector_id>/<virtualRecordId>/<file>``) of only the records the user may read, and one
        run of *command* over it, where a run per connector starts a process and a check for each. Yields
        {connector_id: records} per finished batch, so a caller that stops keeps those.

        A connector that no batch answered (a failure, a cap, no Landlock) is not in any answer: the caller then runs
        ``find_records`` for it, which reports why. *capped* is filled as in ``find_records_batch``.
        """
        if _landlock_abi() < 1 or not _validate_command(command)[0] or _listing_command_error(command):
            return
        waiting = deque((cid, *v) for cid, v in searches.items() if not self._out_of_scope_error(cid))
        max_results = min(max(max_results, 1), _MAX_FIND_RECORDS)

        while waiting:
            batch: dict[str, tuple[str, list[tuple[str, str]] | None]] = {}
            listed = 0
            while waiting and listed < _READABLE_BATCH_FILES:
                cid, connector_dir, allowed_vrids = waiting.popleft()
                files = await _shared_listing(connector_dir)
                if allowed_vrids is not None:
                    # Over the cap as a whole, the allowed records may still fit it.
                    files = (
                        await asyncio.to_thread(_list_stored_files, connector_dir, allowed_vrids) if files is None
                        else [f for f in files if f[1] in allowed_vrids]
                    )
                listed += len(files or [])
                batch[cid] = (connector_dir, files)
            answer = await self._search_readable_batch(
                batch, command, max_results=max_results, max_stdout_bytes=max_stdout_bytes,
                max_output_chars=max_output_chars, timeout=timeout, capped=capped,
            )
            if answer is not None:
                yield answer

    async def _search_readable_batch(
        self, batch: dict[str, tuple[str, list[tuple[str, str]] | None]], command: str, *,
        max_results: int, max_stdout_bytes: int, max_output_chars: int, timeout: int, capped: set[str] | None,
    ) -> dict[str, list[dict[str, str]]] | None:
        """One batch of ``find_readable_records``, or None when it could not be searched."""
        # Too many files to check: the answer find_records gives for it, "cut", whatever the files hold.
        too_large = {cid for cid, (_dir, files) in batch.items() if files is None}
        vrids = sorted({vrid for _dir, files in batch.values() for _rel, vrid in files or []})
        checks = await asyncio.gather(*(
            self._check_accessible_vrids(vrids[start:start + _VIEW_ACCESS_CHECK_BATCH])
            for start in range(0, len(vrids), _VIEW_ACCESS_CHECK_BATCH)
        ))
        if any(checked is None for checked in checks):
            return None
        accessible = {vrid for checked in checks for vrid in checked}
        readable = {
            cid: (connector_dir, kept) for cid, (connector_dir, files) in batch.items()
            if (kept := [f for f in files or [] if f[1] in accessible])
        }
        answer: dict[str, list[dict[str, str]]] = {cid: [] for cid in batch}
        if readable:
            view = await self._make_view(
                _views_root(next(iter(readable.values()))[0]),
                [(connector_dir, cid, files) for cid, (connector_dir, files) in readable.items()],
            )
            try:
                success, output = await _run_subprocess(
                    command, cwd=view.dir, timeout=timeout,
                    max_stdout_bytes=max_stdout_bytes * len(readable),
                    stage_stdout_bytes=_MAX_STAGE_STDOUT_BYTES * len(readable),
                    max_output_chars=_MAX_STAGE_STDOUT_BYTES * len(readable),
                    confine_to=view.dir, view=view, fail_on_truncation=True,
                )
            finally:
                await asyncio.to_thread(_remove_view, view.dir)
            texts = _split_by_connector(output, readable) if success else None
            if texts is None:
                return None
            found = await self._records_by_connector(
                {cid: (readable[cid][0], _truncate(text, max_output_chars)) for cid, text in texts.items()},
                command, max_results, {cid: names for _dir, cid, names in view.groups},
            )
            if found is None:
                return None
            answer.update(self._batch_result(found, texts, max_output_chars, capped))
        if capped is not None:
            capped.update(too_large)
        return answer

    # ------------------------------------------------------------------
    # find_records tool
    # ------------------------------------------------------------------

    @tool(
        path="/tools/storage_pattern_match/find_records",
        short_description="Find records matching a command and return structured metadata",
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING, description="The connector ID whose records to search. Scopes the command to that connector's record directory.", required=True),
            ToolParameter(name="command", type=ParameterType.STRING, description="A read-only Linux command that outputs file paths (one per line). Use grep with -l (list files) or find to discover files. The same allowed binaries and security rules as run_command apply.", required=True),
            ToolParameter(name="max_results", type=ParameterType.INTEGER, description="Maximum number of records to return (1-20). Default 10.", required=False, default=10),
        ],
        tags=[Tag(key="category", value="search"), Tag(key="type", value="read"), Tag(key="effect", value="read")],
        display_name="Found records in local storage",
        description=(
            "Run a read-only Linux command on the connector's record directory and "
            "automatically extract structured record metadata from any record file paths "
            "in the output. Returns record_id and record_name that you can pass directly "
            "to fetch_full_record to get the complete content.\n\n"
            "This is the RECOMMENDED tool when you need to identify records then fetch them. "
            "Workflow:\n"
            "  1. Call find_records with a command that lists matching files\n"
            "  2. Tool parses file paths and returns [{record_id, record_name, virtual_record_id}]\n"
            "  3. Call fetch_full_record(record_ids=[...]) with the record_id values\n"
            "  4. Answer the user's question from the full content\n\n"
            "The command should output FILE PATHS (use grep -l, find, ls, etc.). "
            "ALWAYS use double quotes for all patterns and arguments. "
            "All rules from run_command apply (allowed binaries, -Z/xargs -0 for pipes, "
            "no trailing dot in piped stages).\n\n"
            "## Command examples for find_records\n"
            "  grep -rilZ \"asana\" . | xargs -0 grep -ilZ \"Q3\"\n"
            "  find . -name \"*.json\" -mtime -7\n"
            "  grep -rl \"revenue\" .\n\n"
            "NOTE: Unlike run_command, find_records does NOT return raw command output. "
            "It parses file paths and returns structured JSON with record metadata.\n\n"
            "## WHEN TO USE\n"
            "- User asks a question that requires fetching full records\n"
            "- You need record_ids to pass to fetch_full_record\n"
            "- You want to identify which records are relevant before reading them in full\n"
            "- You need record names and IDs from file search results\n\n"
            "## WHEN NOT TO USE\n"
            "- You already have record_ids from retrieval context -- use fetch_full_record directly\n"
            "- You need raw command output (grep content, counts, etc.) -- use run_command instead\n"
            "- Semantic or conceptual search -- use retrieval.search_internal_knowledge\n\n"
            "## TYPICAL QUERIES\n"
            "- Find Asana Q3 revenue records: grep -rilZ \"asana\" . | xargs -0 grep -il \"Q3\"\n"
            "- Records modified last week: find . -name \"*.json\" -mtime -7\n"
            "- Files mentioning deployment: grep -rl \"deployment\" .\n"
        ),
    )
    async def find_records(
        self,
        connector_id: str,
        command: str,
        max_results: int = 10,
        max_stdout_bytes: int = 0,
        max_output_chars: int = _MAX_OUTPUT_CHARS,
        max_output_lines: int | None = None,
        *,
        readable_only: bool = False,
        allowed_vrids: frozenset[str] | None = None,
    ) -> tuple[bool, str]:
        """Run a command and parse record file paths from output into structured metadata.

        *max_output_lines* is the line cap the caller put on the command (a
        trailing ``head``); output that reaches it counts as truncated.

        *readable_only* greps a view holding only the records the caller may
        read, so the output limits can
        only be reached by readable files and say nothing about the others.
        *allowed_vrids* limits that view to those records (with *readable_only*).
        Where no view can be made (more than ``_MAX_VIEW_FILES`` files, or the
        access check is down) nothing is run and the answer is always "cut".
        Elsewhere (*readable_only* off) the output limits
        are not reported, only a constant hint that results may be incomplete.
        """
        org_id = self.state.get("org_id", "")
        logger.debug(
            "[storage_pattern_match.find_records] org_id=%s connector_id=%s command_len=%d max_results=%d",
            org_id, connector_id, len(command), max_results,
        )

        max_results = min(max(max_results, 1), _MAX_FIND_RECORDS)

        # Validate the command (same rules as run_command, and listing only) and the scope.
        valid, err = _validate_command(command)
        if not valid:
            return False, err
        listing_err = _listing_command_error(command)
        if listing_err:
            return False, listing_err
        scope_err = self._out_of_scope_error(connector_id)
        if scope_err:
            return False, scope_err

        # Resolve connector directory
        connector_dir, path_err = await self._resolve_connector_path(connector_id)
        if path_err:
            logger.info("[find_records] path error for %s: %s", connector_id, path_err)
            return False, path_err
        logger.debug("[find_records] connector_dir=%s", connector_dir)

        # Same rule as run_command: this command reads every record of the
        # connector, readable or not, so it runs confined or not at all.
        confined = _landlock_abi() >= 1
        if not confined and not _unconfined_allowed():
            return False, (
                "Error: find_records is unavailable on this server: its kernel does not "
                "support Landlock, which confines the command to this connector's records."
            )
        if not confined:
            logger.warning(
                "[find_records] running a command WITHOUT Landlock confinement (%s=true)",
                _ALLOW_UNCONFINED_ENV,
            )
        # Execute the command
        run_dir = connector_dir
        view: _View | None = None
        if readable_only:
            view, view_err = await self._build_accessible_view(connector_dir, allowed_vrids)
            if view is None:
                # Grepping the whole connector instead would answer "does any
                # record, readable or not, contain this", so nothing is run and
                # the answer is the same for every pattern.
                logger.info("[find_records] no readable view for %s: %s", connector_id, view_err)
                return True, _no_accessible_match(output_truncated=True)
            run_dir = view.dir
        # Where the run covers only readable records the output limits say
        # something true; elsewhere they depend on records the caller cannot read.
        raw_cut_is_safe = view is not None
        try:
            success, output = await _run_subprocess(
                command, cwd=run_dir, max_stdout_bytes=max_stdout_bytes,
                max_output_chars=max_output_chars,
                confine_to=run_dir if confined else None, view=view,
            )
            # Not even at DEBUG: this stdout is from before the permission check,
            # so it can name records the user may not read.
            logger.debug(
                "[find_records] subprocess result: connector_id=%s success=%s output_len=%d",
                connector_id, success, len(output),
            )

            # The command ran over every record in the connector, readable or not,
            # so its raw stdout/stderr are never returned: only records that pass
            # the permission check below, and one identical answer for "nothing".
            if not success:
                if "No matches found" in output:
                    return True, _no_accessible_match(output_truncated=False, may_be_incomplete=not raw_cut_is_safe)
                return False, _public_failure(output)

            if output.strip() == "No matches found.":
                return True, _no_accessible_match(output_truncated=False, may_be_incomplete=not raw_cut_is_safe)

            output_truncated = raw_cut_is_safe and (
                _TRUNCATION_MARKER_PREFIX in output
                or (
                    max_output_lines is not None
                    and sum(
                        1 for line in output.splitlines()
                        if line.strip() and not line.strip().startswith(_TRUNCATION_MARKER_PREFIX)
                    ) >= max_output_lines
                )
            )

            found = await self._records_by_connector(
                {connector_id: (connector_dir, output)}, command, max_results,
                {connector_id: view.groups[0][2]} if view else None,
            )
            if found is None:
                return False, _ACCESS_UNVERIFIED
            records, paths_found = found[connector_id]
            if not records:
                return True, _no_accessible_match(output_truncated=output_truncated, may_be_incomplete=not raw_cut_is_safe)

            remember_record_ids(
                self.state,
                [meta["record_id"] for meta in records],
                names={meta["record_id"]: meta["record_name"] for meta in records},
            )

            hint_parts = [
                "IMPORTANT: Do NOT blindly fetch all records. Review each record's "
                "record and match_preview to determine relevance to the query. "
                "Only pass record IDs for records that are clearly relevant. "
                f"fetch_full_record accepts at most {_MAX_FETCH_RECORD_IDS} IDs per call.",
            ]

            if output_truncated:
                hint_parts.append(
                    "The command's output was cut at a size limit, so records past it were "
                    "not searched: a record missing here may still match.",
                )
            elif not raw_cut_is_safe:
                hint_parts.append(_MAY_BE_INCOMPLETE_HINT)

            result = {
                "records": records,
                "total_found": paths_found,
                "returned": len(records),
                "output_truncated": output_truncated,
                "hint": " ".join(hint_parts),
                "success": True,
            }

            logger.debug(
                "[storage_pattern_match.find_records] paths_found=%d returned=%d",
                paths_found, len(records),
            )
            return True, json_mod.dumps(result, indent=2)
        finally:
            if view:
                await asyncio.to_thread(_remove_view, view.dir)

