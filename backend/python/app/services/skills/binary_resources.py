"""Which binary files a skill may bundle, and why one is refused.

A skill's files are text by default: an import refuses anything that is not UTF-8, and the
resource routes take text. An edition can admit some binary files (`edition_services.
skill_binary_resource_policy`); they are stored like any other skill file (blob storage)
and reach the sandbox with the skill. The policy answers a `FileVerdict`: a refusal says why,
and an admitted file may carry a warning, which is stored with the file and shown to people.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

__all__ = [
    "TEXT_ONLY",
    "AdmittedBytes",
    "CheckedFile",
    "FileVerdict",
    "SkillBinaryResourcePolicy",
    "admitted_content",
    "binary_resource_policy",
    "check_file",
    "file_warning",
    "too_large",
]

TEXT_ONLY = "Only text files can be added to a skill."
_REFUSED = "This kind of file can't be added to a skill."


@dataclass(frozen=True, slots=True)
class FileVerdict:
    """What a policy says of one file: admitted or not, why not (``reason``, without the file's name), and for an
    admitted file what people should know of it (``warning``). Truthy when admitted, so it reads as the bool
    ``admits`` used to answer."""

    ok: bool
    reason: str = ""
    warning: str = ""

    def __bool__(self) -> bool:
        return self.ok


class SkillBinaryResourcePolicy(Protocol):
    def admits(self, path: str, data: bytes) -> FileVerdict | bool:
        """Whether a skill may bundle this binary file at ``path``: a `FileVerdict` (a plain bool is read as one
        with no reason or warning)."""
        ...


class AdmittedBytes(bytes):
    """An admitted binary file's bytes, carrying the warning its verdict gave: a store write keeps that warning
    instead of asking the policy again (`file_warning`), so a file is checked once per request."""

    warning: str

    def __new__(cls, data: bytes, warning: str = "") -> AdmittedBytes:
        admitted = super().__new__(cls, data)
        admitted.warning = warning
        return admitted


@dataclass(frozen=True, slots=True)
class CheckedFile:
    """A file as a skill may hold it: ``content`` (text as `str`, an admitted binary file as bytes) or None, with the
    refusal naming the file (``refusal``) or the warning it is stored with."""

    content: str | bytes | None
    refusal: str = ""
    warning: str = ""


def binary_resource_policy() -> SkillBinaryResourcePolicy | None:
    from app import edition_services

    return edition_services.skill_binary_resource_policy()


def _verdict(answer: FileVerdict | bool) -> FileVerdict:  # noqa: FBT001 - a policy may still answer a bool
    return answer if isinstance(answer, FileVerdict) else FileVerdict(bool(answer))


def too_large(path: str, size: int, limit: int) -> str:
    """The refusal of a file over the per-file limit."""
    mib = 1 << 20
    return f"{path}: too large ({size / mib:.1f} MB, limit {limit // mib} MB)"


def check_file(path: str, data: bytes) -> CheckedFile:
    """``data`` as a skill may hold it at ``path``: text when it is a text file, the bytes when it is a binary file
    the edition admits, else a refusal that names the file and says why. A file of a binary kind (`is_binary_kind`:
    a PDF, an Office file, ...) always goes to the policy, so a PDF whose bytes happen to be UTF-8 is not let in as
    text past it."""
    from app.agents.agent_loop.skills.resource_blobs import is_binary_kind

    if not is_binary_kind(path):
        try:
            return CheckedFile(data.decode("utf-8"))
        except UnicodeDecodeError:
            pass
    policy = binary_resource_policy()
    if policy is None:
        return CheckedFile(None, f"{path}: {TEXT_ONLY}")
    verdict = _verdict(policy.admits(path, data))
    if not verdict.ok:
        return CheckedFile(None, f"{path}: {verdict.reason or _REFUSED}")
    return CheckedFile(AdmittedBytes(data, verdict.warning), warning=verdict.warning)


def admitted_content(path: str, data: bytes) -> str | bytes | None:
    """`check_file`'s content alone: None when the file may not be added."""
    return check_file(path, data).content


def file_warning(path: str, data: bytes) -> str:
    """The warning an admitted binary file is stored with ("" for none, and for a file no policy admits). Bytes
    `check_file` admitted carry their verdict's warning; only other bytes go to the policy."""
    if isinstance(data, AdmittedBytes):
        return data.warning
    policy = binary_resource_policy()
    if policy is None:
        return ""
    verdict = _verdict(policy.admits(path, data))
    return verdict.warning if verdict.ok else ""
