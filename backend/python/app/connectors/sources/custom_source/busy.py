"""How long a request that somebody waits for keeps trying while another write holds its rows. The one limit for a push, the
steps of an upload and an administrator's change, so that each is answered long before the front door gives up (45 s)."""

from __future__ import annotations

import time

SECONDS = 15.0
"""All refused tries of one step together. One can take 5 s, and 10 s where a second write waits for the same row, so the
last one may end later, but by no more than what it takes longer than the one before it."""


class Tries:
    """Counts only the time of tries that were refused: the work of a large push is not waiting."""

    def __init__(self) -> None:
        self._spent, self._began = 0.0, time.monotonic()
        self.over = False

    def begin(self) -> None:
        self._began = time.monotonic()

    def again(self) -> bool:
        """After a refused try: whether another one that takes as long still fits. The next one counts from here, with
        the pause before it, unless it says when it begins: refusals that come at once must end too."""
        now = time.monotonic()
        took, self._began = now - self._began, now
        self._spent += took
        self.over = self._spent + took > SECONDS
        return not self.over
