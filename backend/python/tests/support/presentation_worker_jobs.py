"""Jobs shipped to a parse worker by the chat deck tests (the worker imports this module by name)."""

from __future__ import annotations

import os
import time
from pathlib import Path


def hold_until(release: str, seconds: float = 30.0) -> int:
    """Runs in the worker: wait until the file *release* exists (a test lets go), then return this process's id."""
    deadline = time.monotonic() + seconds
    while not Path(release).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return os.getpid()


def run_out_of_memory() -> None:
    """Runs in the worker: what a deck past its memory limit raises."""
    raise MemoryError


RELEASE_ENV = "PRESENTATION_TEST_RELEASE"


def held_deck(content: bytes, caps: object) -> object:
    """Runs in the worker in place of ``presentation_to_blocks``: reads the deck once the file named by
    ``PRESENTATION_TEST_RELEASE`` exists (the environment the worker was started with)."""
    from app.modules.parsers.pptx.chat_presentation import presentation_to_blocks

    hold_until(os.environ[RELEASE_ENV])
    return presentation_to_blocks(content, caps)  # type: ignore[arg-type]
