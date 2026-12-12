"""Which binary files a skill may bundle.

A skill's files are text by default: an import skips anything that is not UTF-8, and the
resource routes take text. An edition can admit some binary files (`edition_services.
skill_binary_resource_policy`); they are stored like any other skill file (blob storage)
and reach the sandbox with the skill.
"""

from __future__ import annotations

from typing import Protocol

__all__ = ["SkillBinaryResourcePolicy", "admitted_content", "binary_resource_policy"]


class SkillBinaryResourcePolicy(Protocol):
    def admits(self, path: str, data: bytes) -> bool:
        """Whether a skill may bundle this binary file at ``path``."""
        ...


def binary_resource_policy() -> SkillBinaryResourcePolicy | None:
    from app import edition_services

    return edition_services.skill_binary_resource_policy()


def admitted_content(path: str, data: bytes) -> str | bytes | None:
    """``data`` as a skill may hold it at ``path``: text when it is a text file, the bytes when it is a binary file
    the edition admits, None when it may not be added. A file of a binary kind (`is_binary_kind`: a PDF, an Office
    file, ...) always goes to the policy, so a PDF whose bytes happen to be UTF-8 is not let in as text past it."""
    from app.agents.agent_loop.skills.resource_blobs import is_binary_kind

    if not is_binary_kind(path):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    policy = binary_resource_policy()
    return data if policy is not None and policy.admits(path, data) else None
