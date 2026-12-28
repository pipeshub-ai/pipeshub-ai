"""Compare a connector's records with buckets that other suites write to at the same time.

Every storage suite works in a run folder of its own (``helper.run_folder``) inside one shared bucket. A suite that
syncs whole buckets therefore also syncs the other suites' files, which come, change and go while it runs. What it may
expect of them follows from listing the buckets before and after: a file both listings hold in the same state was there,
unchanged, all along, and is checked like any other. Only what changed inside a run folder is left out.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from helper.run_folder import RUN_FOLDER_PREFIX

if TYPE_CHECKING:
    from collections.abc import Hashable, Iterable, Mapping


def steady_files(bucket: str, *listings: Mapping[str, Hashable]) -> set[str]:
    """The external ids (``<bucket>/<key>``) of the files that every listing (object key -> its state, such as ETag and
    time) holds in the same state. Folder placeholders (``<key>/``) are not files."""
    first, *later = listings
    return {
        f"{bucket}/{key}"
        for key, state in first.items()
        if not key.endswith("/") and all(key in listing and listing[key] == state for listing in later)
    }


def files_to_count(records: Iterable[str], since_first_sync: set[str], since_this_sync: set[str]) -> set[str]:
    """The files whose number of records a later sync must not change, from the ``records`` (external ids) before it.

    ``since_first_sync`` and ``since_this_sync`` are the ``steady_files`` since a listing made before the first sync and
    before the later one. A file another suite uploaded in between has a record only if the first sync still saw it, so
    it counts when it has one.
    """
    return since_first_sync | since_this_sync.intersection(records)


def not_one_record(files: Iterable[str], records: Iterable[str]) -> dict[str, int]:
    """File -> its number of records, for each of the ``files`` that does not have exactly one in ``records`` (external ids).

    Every file that was in the bucket, unchanged, throughout a sync has one afterwards, also one that the syncs before it
    never saw."""
    held = Counter(records)
    return {file: held[file] for file in sorted(files) if held[file] != 1}


def in_run_folder(external_id: str) -> bool:
    """Whether the record is a suite's run folder, or something in one."""
    return external_id.partition("/")[2].startswith(RUN_FOLDER_PREFIX)


def record_changes(before: Iterable[str], after: Iterable[str], steady: set[str]) -> dict[str, tuple[int, int]]:
    """External id -> how many records it had before and has after, for each id where the two differ.

    ``before`` and ``after`` are the external ids of all the connector's records, one entry per record, so a lost, an
    added and a duplicated record all show. In a run folder only the ``steady`` files and the folders above them count:
    another suite changed the rest.
    """
    folders = {file[:at] for file in steady for at, char in enumerate(file) if char == "/"}
    held, holds = Counter(before), Counter(after)
    return {
        external_id: (held[external_id], holds[external_id])
        for external_id in sorted(held.keys() | holds.keys())
        if held[external_id] != holds[external_id]
        and (external_id in steady or external_id in folders or not in_run_folder(external_id))
    }
