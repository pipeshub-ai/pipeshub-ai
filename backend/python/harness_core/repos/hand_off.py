"""What a repository takes in the sandbox it is handed to, kept apart from the fetcher and the engine controller, which
both speak of it."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HandedCopy:
    """One fetch of a repository. Handing the same one over again writes the same files, so it takes no more room; a later
    fetch may not, even at the same commit, once its host has packed the objects anew.
    ``tree_bytes``: its checked-out files; ``None`` when they were not measured."""

    key: str
    tree_bytes: int | None = None

    def checkout_bytes(self, size_bytes: int) -> int:
        """What ``ph git clone`` writes for a copy of ``size_bytes``: its own copy of the objects, and the files (as
        much again when unmeasured, as ``references_mount`` allows for)."""
        return size_bytes + (size_bytes if self.tree_bytes is None else self.tree_bytes)


class HandOffTooLarge(Exception):
    """A repository that would not fit in what the turn's repository folder has left; nothing was written."""

    def __init__(self, size_bytes: int, left_bytes: int) -> None:
        super().__init__(f"{size_bytes} bytes do not fit in the {left_bytes} left")
        self.size_bytes = size_bytes
        self.left_bytes = left_bytes


class CheckoutTooLarge(HandOffTooLarge):
    """A repository whose checkout would not fit in the sandbox's memory, where this sandbox keeps checkouts; nothing
    was written. ``size_bytes`` is the checkout's."""


__all__ = ["CheckoutTooLarge", "HandOffTooLarge", "HandedCopy"]
