"""Keeps calls within a vendor's limits, and learns the numbers from the vendor's answers.

Vendors limit calls open at once, or per second, minute, hour or day, often several together, counted in calls or in
points, for each mailbox, user, workspace, token or app. A connector names the thing that is limited, and what it knows of
its limits (``limits_of``). The number of each is, best first:

- what the vendor's headers say (``Limit.headers``);
- what a refusal showed: as many calls as the vendor was serving when it refused one more;
- the number the vendor publishes (``Limit.guess``), which is only where to start.

A refusal seldom says which limit it is about: it is taken for the one used furthest beyond what the vendor served before.
It can also be about none of them: the vendor is busy, or somebody else calls it too. So one that came at no more than was
served before changes no number, unless another follows closely. A number that is too low all the same corrects itself: it
is raised step by step when it was used up without a refusal (calls at once faster, up to what held before), and a call that
it would hold back for long is sent anyway, to ask the vendor, unless that refused one lately. A refusal holds back the
calls that spend the same limits, and no others. What was learned is kept in the shared budget's Redis, for the next
process; without it, that one starts from the published number.

An httpx request sent by the Graph clients or by ``ResilientHTTPTransport`` only needs ``limit_request``. A call through
another SDK goes between ``acquire`` and ``Call.end``. Either can spend the limits of several things, a user's and the
app's, say. Give the narrower thing the longer key, (app, user) and (app,): calls wait for that one first, so that one
waiting for its user does not hold up the others of the app.

Calls are counted per event loop: two processes that call the same mailbox do not count together, each learns its share.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import math
import threading
import time
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from logging import getLogger
from typing import TYPE_CHECKING, cast, override

import httpx

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.sync.run_context import get_run_sync_id, note_backoff_wait
from app.core.org_context import spawn_in_request
from app.services.rate_budget import budget_enabled, shared_budget

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence

logger = getLogger(__name__)

# How long a request waits for its limits, all its attempts together. Below the 120 s the indexing service waits for the
# first byte of a file. Nobody waits for a sync's requests; one that must wait for longer ends there, and the next goes on.
MAX_WAIT_S = 60.0
_MAX_WAIT_IN_A_SYNC_S = 900.0
_DAY_S = 86_400.0
# A number is raised at the earliest this long after it last changed; one over a longer time, after that time. Twice as
# long each time the vendor refused what a raise let through.
_RAISE_AFTER_S = 60.0
# By this share (at least by one), twice as much each time the last raise held. Small, because a raise that is refused
# stops the calls until the vendor counts anew.
_FIRST_RAISE = 0.02
# This share of a limit over time, its last part, is spent evenly over the time that is left.
_SPREAD = 0.2
# Which limit refused a call: one that is used no more than before is this much less likely, not out of the question ...
_SERVED_BEFORE = 0.02
# ... of two that are as likely it is the shorter one, more so the more it is shorter (at once counts as a second) ...
_SHORTER = 0.25
# ... one that nobody declared is half as likely ...
_NOT_DECLARED = 0.5
# ... and one that was blamed before, and was not the cause, a quarter: it would be blamed each time.
_IN_VAIN = 0.25
# A pause doubles with each refusal, and this many calls served make up for one.
_SERVED_PER_REFUSAL = 10
# A refusal sooner than this after the last one, or than three times the limit's own time, belongs to the same trouble.
_TROUBLE_S = 5.0
_MOMENT_S = 1.0  # so long a vendor can be busy without a limit being the cause
# How long too many open calls take to become fewer, about. A call that waited for them in vain comes back after it. More
# than the 15 s up to which our own services ask again at once (``app/utils/api_call.py``): each time is another minute.
_AT_ONCE_WAIT_S = 20.0
_MAX_BACKOFF_S = 60.0
_MAX_REFUSALS = 7  # after which a pause does not get longer
# A limit over time is counted in this many slices, and each is kept a little longer than the vendor would: its clock
# and the time a call travels are not ours.
_SLICES = 50
_CLOCK_MARGIN_S = 0.1
_ROUNDED_UP_S = 1.0  # what a Retry-After in whole seconds can be too long by
_IDLE_S = 600.0  # what is not used for this long is forgotten here; the learned numbers stay in Redis
_LIMITS, _DEADLINE, _PAUSE = "pipeshub_vendor_limits", "pipeshub_vendor_limits_deadline", "pipeshub_vendor_limits_pause"


@dataclass(frozen=True, slots=True)
class Limit:
    """One kind of limit: ``Limit(60, 300)`` is 300 a minute, ``Limit(guess=4)`` is 4 open at once, and a bucket of 40
    that fills up by 2 a second is ``Limit(20, 40)``.

    Calls at once and a second are watched in any case. Declare what is known of them, and each limit over a longer time,
    also when its number is not known: its refusals are otherwise taken for those of another.
    """

    seconds: float = 0
    guess: float = math.inf  # the published number, when there is one
    # The headers in which the vendor's answers say the limit, what is left of it, and when it starts again.
    headers: tuple[str, str, str] | None = None


_USUAL = (Limit(), Limit(1))
_created = itertools.count()


class VendorLimitReached(Exception):
    """The vendor will not serve the call before the caller's deadline, but ``seconds`` from now."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"The vendor's limit is used up for another {seconds:.0f} s")
        self.seconds = seconds


class _Number:
    """One limit: how much of it is in use, and how much may be."""

    def __init__(self, limit: Limit, name: str, now: float, likely: float) -> None:
        self.seconds = limit.seconds
        self.value = limit.guess
        self.used = 0.0
        self.proven = 0.0  # the most that was in use when the vendor served a call
        self._likely = likely / (limit.seconds or 1) ** _SHORTER
        self._name = f"{name}, {f'per {limit.seconds:g} s' if limit.seconds else 'at once'}"
        self._announced = False  # by the vendor's headers: then the number is not learned
        self._used_up = False  # since the number was last raised or refused
        self._raised_from: float | None = None  # until it is refused
        self._raise_by = _FIRST_RAISE
        self._raises_refused = 0  # one after another
        self._since = now
        self._least = 1.0
        self._held = 0.0  # the most it was, and the vendor served, before a refusal lowered it
        self._refused_at = -math.inf  # the last time: when calls could go on after it
        self._cost = 0.0  # so long after that call was sent
        self._served = 0  # calls since then
        self._trouble_since = math.inf  # the first of the refusals that followed each other closely
        self._blamed_at = math.inf  # what was in use when it was last blamed but not believed

    def strain(self, used: float, now: float) -> float:
        """How likely this limit refused a call that was sent when ``used`` was in use: more, the more of the number that
        is and the further beyond what the vendor served before, and the shorter the limit. What the vendor says about
        when to come back does not count: many always say the same."""
        number = 2 * max(self.proven, used, 1) if self.value == math.inf else self.value
        news = 1 - 0.9 * self.proven / max(used, 1)  # the share not served before, give or take a tenth
        # It was not the cause of the last one when the vendor served more at some time, or that trouble is over.
        in_vain = self.proven > self._blamed_at or (self._blamed_at < math.inf and self._quiet(now))
        likely = self._likely * (_IN_VAIN if in_vain else 1)
        return used / number * max(_SERVED_BEFORE, news) * likely

    def use(self, points: float) -> None:
        self.used += points
        self._used_up = self._used_up or self.used >= self.value * 0.9

    def serving(self, before: float, sent_at: float, retry_after: float, now: float) -> float:
        """What the vendor was serving when it refused a call, sent when ``before`` was in use."""
        return self.used

    def refused(
        self, sent_at: float, resume_at: float, used: float, serving: float, points: float, *, news: bool
    ) -> None:
        """The vendor refused a call worth ``points``, sent when ``used`` was in use, while it was ``serving`` that much.
        Calls go on at ``resume_at``. ``news``: it had served one since the refusal before.

        The limit need not be the cause: the vendor can be busy for a moment, or somebody else calls it too. So a refusal
        of what it served before changes no number, unless another one follows closely.
        """
        if self._announced:
            return
        before = self.value if self._raised_from is None else self._raised_from
        # Refusals of calls sent before calls go on count as one. The first decides, the others only bring the count
        # further down: together they halve the number at most, or undo the last raise.
        if sent_at >= self._refused_at:
            if self._quiet(sent_at):
                self._trouble_since = math.inf
            self._trouble_since = min(self._trouble_since, sent_at)
            again = sent_at - self._trouble_since > max(self.seconds, _MOMENT_S)
            believed = news and (again or not self._doubtful(used, serving + points))
            self._blamed_at = math.inf if believed else used
            raised = self._raised_from is not None
            self._least = self.value
            if believed or (raised and used > before and (self.value == math.inf or used > self.proven)):
                half = 1.0 if self.value == math.inf else max(1.0, self.value // 2)
                # A refused raise of the open calls leaves what held before it: some of them end while the refusal
                # travels, so that fewer are open now than the vendor served.
                self._least = half if believed and (self.seconds or not raised) else before
                self._held = max(self._held, min(before, self.proven))
                self._raises_refused = self._raises_refused + 1 if raised else 0
                self._raise_by = _FIRST_RAISE
                self._raised_from, self._used_up, self._since = None, False, resume_at
        self._refused_at, self._cost, self._served = resume_at, resume_at - sent_at, 0
        # When it is serving nothing at all, that is an outage, or somebody else's calls.
        count = serving + points - 1 if serving else before
        self._set(max(self._least, min(self.value, count)), "refused a call")

    def _doubtful(self, used: float, reached: float) -> bool:
        """Whether something else explains as well why a call was refused that brought what the vendor counts to
        ``reached``, and what is in use to ``used``."""
        return used <= self.proven

    def _quiet(self, now: float) -> bool:
        """Whether the vendor served enough since the last refusal for the next one to be about something else."""
        if not self.seconds:  # open calls can be slow: time says nothing of them
            never = self._refused_at == -math.inf
            return never or self._served >= _SERVED_PER_REFUSAL * min(self.value, self.proven)
        return self._served >= _SERVED_PER_REFUSAL and now - self._refused_at > max(3 * self.seconds, _TROUBLE_S)

    def served(self, now: float) -> None:
        self._served += 1
        after = max(self.seconds, _RAISE_AFTER_S)
        if self.value < self._held and not self.seconds:
            # Sooner back to as many open calls as held before: the vendor may have served fewer for a moment only. The more
            # a refusal costs, the later. Not so for a limit over time: what was served in one of our windows can be from
            # two of the vendor's.
            after = min(after, self._cost)
        if self._used_up and not self._announced and now - self._since >= self._doubled(after) and self._quiet(now):
            if self._raised_from is not None:  # the last raise held
                self._raises_refused = 0
                self._raise_by = min(1.0, self._raise_by * 2)
            self._raised_from, self._used_up, self._since = self.value, False, now
            self._set(self.value + max(1.0, self.value * self._raise_by // 1), "served all of it")

    def _doubled(self, seconds: float) -> float:
        return min(_DAY_S, seconds * 2**self._raises_refused)

    def _set(self, value: float, why: str) -> None:
        if value != self.value:
            logger.info("Vendor limit (%s): %g, was %g; the vendor %s", self._name, value, self.value, why)
            self.value = value


class _Window(_Number):
    """A limit over time: ``used`` is what was spent in the last ``seconds``."""

    def __init__(self, limit: Limit, name: str, now: float, likely: float) -> None:
        super().__init__(limit, name, now, likely)
        self._headers = limit.headers
        self._short = limit.seconds <= MAX_WAIT_S  # calls can wait for it, so a wrong number costs little and not for long
        self._slices: deque[list[float]] = deque()  # [when it began, points spent in it]
        self._keep = limit.seconds * (1 + 1 / _SLICES) + _CLOCK_MARGIN_S
        self._last_at = -math.inf
        # What the vendor's headers say: its own count holds until it starts again.
        self._left = 0.0
        self._told_at = self._resets_at = -math.inf

    def wait(self, points: float, now: float, patience: float) -> float:
        """Seconds until ``points`` more can be spent. Most of the limit is spent as fast as the calls come, the last
        part evenly over the time that is left, so a long sync slows down before it has to stand still. For that alone a
        call waits no longer than its ``patience``. A long limit is not spread before the vendor confirmed the number."""
        self._forget(now)
        if not points:
            return 0.0
        if now < self._resets_at:
            left, until = self._left, self._resets_at - now
        elif self._slices:
            left, until = self.value - self.used, self._slices[0][0] + self._keep - now
        else:
            return 0.0  # also for a call worth more than the whole limit
        if left < points:
            return until
        if left < self.value * _SPREAD and (self._short or self._refused_at > -math.inf):
            return max(0.0, min(patience, self._last_at + until * points / (left + points) - now))
        return 0.0

    def spend(self, points: float, now: float) -> list[float]:
        """Count ``points``, and return the slice they are in, for ``take_back``."""
        if not self._slices or now - self._slices[-1][0] >= self.seconds / _SLICES:
            self._slices.append([now, 0.0])
        self._slices[-1][1] += points
        self._left -= points
        self._last_at = now
        self.use(points)
        return self._slices[-1]

    def take_back(self, points: float, piece: list[float], sent_at: float, now: float) -> None:
        self._forget(now)
        if sent_at >= self._told_at:  # else what the vendor said since is without it, or counts it
            self._left += points
        if self._slices and piece[0] >= self._slices[0][0]:
            piece[1] -= points
            self.used -= points

    @override
    def serving(self, before: float, sent_at: float, retry_after: float, now: float) -> float:
        """What the vendor counts now: it counts anew after ``retry_after``, so it began that much less than a window ago.
        A wait longer than the window is a penalty, and says nothing about when it began."""
        if now - sent_at > self.seconds:  # it took so long to refuse that this window is over
            return before
        left = retry_after - _ROUNDED_UP_S
        began = now - self.seconds + (left if left < self.seconds else 0)
        return sum(points for at, points in self._slices if at >= began)

    @override
    def _doubtful(self, used: float, reached: float) -> bool:
        # Long before the number was used up: calls made before a restart explain that as well. So does a limit that is
        # shorter, when nothing is known of this one; of a second there is none.
        early = reached < self.value * 0.75 and not (self.seconds <= 1 and self.value == math.inf)
        return early or super()._doubtful(used, reached)

    def confirmed(self, now: float) -> bool:
        """Whether the number is hardly too low: the vendor's headers say it, or a refusal did lately. A short limit
        does without."""
        return self._short or self._announced or now - self._refused_at < self._doubled(_RAISE_AFTER_S)

    def forget(self) -> None:
        """Learn the number anew. A refusal at no more than before brings it back."""
        self._raised_from = self.value
        self._set(math.inf, "may serve more")

    def told(self, headers: Mapping[str, str], since: float, now: float) -> None:
        """What the answer to a call says of the limit; ``since``: the points spent after that call was sent."""
        if self._headers is None:
            return
        limit, left = (_number(headers.get(name)) for name in self._headers[:2])
        if not limit or left is None:
            return
        self._announced = True
        self._told_at = now
        self._set(limit, "says so")
        until = seconds_until(headers.get(self._headers[2]))
        resets_at = now + (self.seconds if until is None else min(until, self.seconds))
        # Answers overtake each other, and may not count the calls sent since: that can make it less than it says. But it is
        # no less than when all of those cost something; many a call costs nothing.
        same_window = now < self._resets_at and abs(resets_at - self._resets_at) < min(5.0, self.seconds / 2)
        self._left = min(left, max(self._left, left - since)) if same_window else left
        self._resets_at = resets_at
        if self._left < 1:
            self._refused_at = now

    def _forget(self, now: float) -> None:
        if -math.inf < self._resets_at <= now:
            self._resets_at = -math.inf
            self._slices.clear()
        while self._slices and self._slices[0][0] + self._keep <= now:
            self.used -= self._slices.popleft()[1]
        if not self._slices:
            self.used = 0.0


class VendorLimits:
    """All the limits one mailbox, user, workspace, token or app has, for the calls of one event loop."""

    def __init__(self, name: str, declared: Sequence[Limit], *, stored_as: str = "", narrow: int = 0) -> None:
        now = asyncio.get_running_loop().time()
        # Every call takes its turns in this order: two that took them in different ones would wait for each other.
        self.order = -narrow, next(_created)
        kinds = {limit.seconds: limit for limit in (*_USUAL, *declared)}
        likely = {seconds: 1.0 if limit in declared else _NOT_DECLARED for seconds, limit in kinds.items()}
        self._at_once = _Number(kinds.pop(0), name, now, likely[0])
        self._windows = [_Window(kinds[seconds], name, now, likely[seconds]) for seconds in sorted(kinds)]
        self._all = [self._at_once, *self._windows]
        self._ever = 0.0  # points spent
        self._refusals = 0.0  # not made up for yet
        # After a refusal, or when nobody knows how many may be open: one call, then one more for each that is served.
        self._may_open = 1 if self._at_once.value == math.inf else math.inf
        self.paused_until = -math.inf
        self.turn = asyncio.Lock()
        self._answered = asyncio.Event()
        self._open: set[_Spent] = set()  # and not answered yet
        self._keep = max([_IDLE_S, *(limit.seconds for limit in declared)])
        self._stored_as = stored_as
        self._stored: dict[str, float] | None = None  # until the first call asks for it
        self._storing: asyncio.Task[None] | None = None
        self.used_at = now
        self._began_at = now  # when a call last did

    def forgettable(self, now: float) -> bool:
        return now - self.used_at > self._keep and not self._at_once.used and not self.turn.locked()

    async def ready(self, points: float, patient_until: float, deadline: float) -> bool:
        """Wait until the vendor should serve a call worth ``points``. For the one whose ``turn`` it is. Whether that took
        any time."""
        loop, waited = asyncio.get_running_loop(), False
        if self._stored is None:
            await self._recall()
        while wait := self.wait(points, now := loop.time(), patience := max(0.0, patient_until - now)):
            if wait > patience:
                if self._goes_anyway(points, now, patience):
                    break
                wait = self.wait(points, now, patience)  # for the calls that are open, when the number was forgotten
            if deadline - now < wait < math.inf:
                raise VendorLimitReached(wait)
            waited = True
            self._answered.clear()
            with contextlib.suppress(TimeoutError):  # once a minute at least: by then it may go anyway
                _ = await asyncio.wait_for(self._answered.wait(), min(wait, MAX_WAIT_S))
        return waited

    def spend(self, points: float) -> _Spent:
        self.used_at = self._began_at = now = asyncio.get_running_loop().time()
        self._ever += points
        self._at_once.use(1)
        pieces = [window.spend(points, now) for window in self._windows]
        spent = _Spent(self, points, pieces, [number.used for number in self._all], self._ever)
        self._open.add(spent)
        return spent

    def take_back(self, spent: _Spent, sent_at: float) -> None:
        """The vendor refused the call: it does not count, nor as one that was open when others were sent."""
        for later in self._open:
            if later.ever >= spent.ever:
                later.used[0] -= 1
        now = asyncio.get_running_loop().time()
        for window, piece in zip(self._windows, spent.pieces, strict=True):
            window.take_back(spent.points, piece, sent_at, now)

    def wait(self, points: float, now: float, patience: float = 0.0) -> float:
        """Seconds until the next call may go; infinite when that is up to the calls still open."""
        wait = max(0.0, self.paused_until - now, *(window.wait(points, now, patience) for window in self._windows))
        if not wait and self._at_once.used >= min(self._may_open, self._at_once.value):
            return math.inf
        return wait

    def _goes_anyway(self, points: float, now: float, patience: float = 0.0) -> bool:
        """Whether to send a call that would have to wait for longer than its ``patience``.

        When a limit is used up, that asks the vendor: only our count says so, and the number can be too low. One call to
        begin with, and not when the vendor refused one lately. When the call waits for open ones, it goes if none began
        for a while: what is stuck here need not be at the vendor.
        """
        used_up = [window for window in self._windows if window.wait(points, now, patience) > patience]
        if now < self.paused_until or any(window.confirmed(now) for window in used_up):
            return False
        if not used_up:
            return now - self._began_at >= MAX_WAIT_S
        for window in used_up:
            window.forget()
        self._may_open = 1
        return self._at_once.used < self._at_once.value  # else it waits for an open one, as any call does

    def come_back_in(self, points: float, now: float) -> float:
        """Seconds after which a call that has waited for as long as it may should come again; 0 when it goes anyway."""
        if not self.wait(points, now) or self._goes_anyway(points, now):
            return 0.0
        wait = self.wait(points, now)
        return _AT_ONCE_WAIT_S if wait == math.inf else wait

    def suspects(self, spent: _Spent, *, at_once: bool) -> list[tuple[_Number, float, float]]:
        """The limits a refusal can be about, with what the call spends of each and what was in use of it: not those the
        call had to itself."""
        spends: list[tuple[_Number, float, float]] = []
        for number, used in zip(self._all, spent.used, strict=True):
            points = spent.points if number.seconds else 1.0
            if number is self._at_once or not at_once:  # two calls can arrive in another order than they were sent in
                spends.append((number, points, max(used, number.used + points)))
        return [(number, points, used) for number, points, used in spends if used > points] or spends

    def told(self, headers: Mapping[str, str], spent: _Spent) -> None:
        now = asyncio.get_running_loop().time()
        for window in self._windows:
            window.told(headers, self._ever - spent.ever, now)

    def served(self, sent_at: float, spent: _Spent) -> None:
        now = asyncio.get_running_loop().time()
        self._open.discard(spent)
        self._refusals = max(0.0, self._refusals - 1 / _SERVED_PER_REFUSAL)
        if sent_at >= self.paused_until:  # one that was open before says nothing about the next
            self._may_open += 1
        unanswered = sum(other.ever < spent.ever for other in self._open)  # sent before it, and can still be refused
        for number, use in zip(self._all, spent.used, strict=True):
            # Of a limit over time without what was refused meanwhile, or is long ago.
            number.proven = max(number.proven, min(use, number.used) if number.seconds else use - unanswered)
            number.served(now)
        self._answered.set()
        self._store()

    def refused(
        self, limit: _Number, points: float, before: float, sent_at: float, retry_after: float, *, at_once: bool
    ) -> None:
        now = asyncio.get_running_loop().time()
        serving = limit.serving(before, sent_at, retry_after, now)
        resume_at = now
        # Nothing was served since the last refusal: that pause was too short, or it is an outage. This says nothing new.
        news = self._may_open > 1 or sent_at < self.paused_until
        if at_once and serving:  # the calls that are open go on, and the next one when one of them was served
            self._may_open = min(self._may_open, serving)
        else:
            if sent_at >= self.paused_until:
                self._refusals = min(_MAX_REFUSALS, self._refusals + 1)
            backoff = min(_MAX_BACKOFF_S, 2.0 ** (self._refusals - 1))
            resume_at = max(self.paused_until, now + max(backoff, retry_after))
            note_backoff_wait(resume_at - max(self.paused_until, now))
            self.paused_until = resume_at
            self._may_open = 1
        limit.refused(sent_at, resume_at, before + points, serving, points, news=news)
        self._store()

    def ended(self, spent: _Spent) -> None:
        self._open.discard(spent)
        self._at_once.used -= 1
        self._answered.set()

    def _numbers(self) -> dict[str, float]:
        return {f"{number.seconds:g}": number.value for number in self._all if number.value != math.inf}

    async def _recall(self) -> None:
        if self._stored_as and budget_enabled():
            learned = await shared_budget().recall(self._stored_as)
            if learned is None:  # the next call asks again; until then nothing is kept, so as not to replace it
                return
            for number in self._all:
                number.value = learned.get(f"{number.seconds:g}", number.value)
        self._stored = self._numbers()

    def _store(self) -> None:
        """Keep what was learned. A change while the last one is being written goes with a later answer."""
        numbers = self._numbers()
        if not self._stored_as or self._stored in (None, numbers) or not budget_enabled():
            return
        if self._storing is None or self._storing.done():
            self._storing = spawn_in_request(self._keep_learned(numbers))

    async def _keep_learned(self, numbers: dict[str, float]) -> None:
        if await shared_budget().remember(self._stored_as, numbers):  # else a later answer tries again
            self._stored = numbers


@dataclass(frozen=True, slots=True, eq=False)
class _Spent:
    """What one call spends of one mailbox's, user's or app's limits."""

    limits: VendorLimits
    points: float
    pieces: list[list[float]]  # where each limit over time counts them
    used: list[float]  # of each limit, when the call was sent, itself included; at once without those refused since
    ever: float  # points spent up to this call


class Call:
    """A call the vendor is working on. Say how it answered, then ``end`` it once nothing of the answer is left to read."""

    def __init__(self, spends: Mapping[VendorLimits, float]) -> None:
        self._spent = [limits.spend(points) for limits, points in spends.items()]
        self._loop = asyncio.get_running_loop()
        self._sent_at = self._loop.time()

    def served(self, headers: Mapping[str, str] | None = None) -> None:
        for spent in self._spent:
            spent.limits.told(headers or {}, spent)
            spent.limits.served(self._sent_at, spent)

    def refused(
        self, retry_after: float | None = None, *, at_once: bool = False, headers: Mapping[str, str] | None = None
    ) -> None:
        """The vendor refused the call for its limits. ``at_once``: it said that too many calls are open. Ends the call."""
        call, wait = self._spent, retry_after or 0.0
        self.end()
        for spent in call:
            spent.limits.take_back(spent, self._sent_at)
            spent.limits.told(headers or {}, spent)
        suspects = [(spent.limits, *one) for spent in call for one in spent.limits.suspects(spent, at_once=at_once)]
        if not suspects:  # the call had ended before
            return
        now = self._loop.time()
        limits, limit, points, used = max(suspects, key=lambda s: s[1].strain(s[3], now))
        limits.refused(limit, points, used - points, self._sent_at, wait, at_once=at_once)

    def end(self) -> None:
        call, self._spent = self._spent, []
        for spent in call:
            spent.limits.ended(spent)

    def end_from_any_thread(self) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closed, and its limits with it
            _ = self._loop.call_soon_threadsafe(self.end)


async def acquire(
    spends: Mapping[VendorLimits, float], deadline: float = math.inf, account_paused_until: Callable[[], float] | None = None
) -> Call:
    """Wait, first come first served, until the vendor should serve a call that spends this many points of each limit.

    ``VendorLimitReached`` when that is not before ``deadline`` (a time of the event loop). A call that waits for open ones is
    sent all the same when none began for a minute: readers that hang must not hold up the rest. ``account_paused_until``
    says when the whole account may be called again, for a pause that the limits do not know of.
    """
    loop = asyncio.get_running_loop()

    def paused() -> float:
        """For how long nothing may be sent. ``VendorLimitReached`` when that is past the deadline."""
        until = [limits.paused_until for limits in spends]
        if account_paused_until is not None:
            until.append(account_paused_until())
        wait = max(until, default=-math.inf) - loop.time()
        if wait > max(0.0, deadline - loop.time()):
            raise VendorLimitReached(wait)
        return wait

    _ = paused()  # not only when its turn comes: a sync ahead of it may wait for longer
    patient_until = min(deadline, loop.time() + MAX_WAIT_S)
    in_order = sorted(spends.items(), key=lambda spend: spend[0].order)
    try:
        async with asyncio.timeout_at(None if deadline == math.inf else deadline), contextlib.AsyncExitStack() as turns:
            for limits, points in in_order:
                await turns.enter_async_context(limits.turn)
                await limits.ready(points, patient_until, deadline)
            waited = len(in_order) > 1
            while (wait := paused()) > 0 or waited:  # what was ready before a wait need not be after it
                if wait > 0:
                    await asyncio.sleep(wait)
                waited = any([await limits.ready(points, patient_until, deadline) for limits, points in in_order])
            return Call(spends)  # it is counted everywhere when it is sent, not while it waits for the next limit
    except TimeoutError:
        _ = paused()
        if wait := max(limits.come_back_in(points, loop.time()) for limits, points in in_order):
            raise VendorLimitReached(wait) from None
        return Call(spends)


_by_loop: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, OrderedDict[tuple[str, tuple[str, ...]], VendorLimits]] = (
    weakref.WeakKeyDictionary()
)
_by_loop_lock = threading.Lock()


def limits_of(name: str, key: tuple[str, ...], declared: Sequence[Limit]) -> VendorLimits:
    """The limits of what ``key`` stands for, a mailbox, say, shared by every caller on this event loop. ``name`` is what
    the log calls it: the key itself can be personal data."""
    loop = asyncio.get_running_loop()
    with _by_loop_lock:
        # Waiters bind a loop to the lock they wait for, so a closed loop's entry would keep its own key alive.
        for closed in [other for other in _by_loop if other.is_closed()]:
            _ = _by_loop.pop(closed, None)
        known = _by_loop.setdefault(loop, OrderedDict())
    limits = known.get((name, key))
    if limits is None:
        stored_as = f"{name}:{hashlib.sha256(repr(key).encode()).hexdigest()[:32]}"
        limits = known[name, key] = VendorLimits(name, declared, stored_as=stored_as, narrow=len(key))
    known.move_to_end((name, key))
    limits.used_at = now = loop.time()
    while next(iter(known.values())).forgettable(now):
        _ = known.popitem(last=False)
    return limits


def limit_request(request: httpx.Request, limits: VendorLimits, points: float = 1) -> None:
    """Have every attempt of ``request`` sent within ``limits``. Once for each thing whose limits the request spends."""
    request.extensions[_LIMITS] = {**request.extensions.get(_LIMITS, {}), limits: points}


def also_wait_for(request: httpx.Request, account_paused_until: Callable[[], float]) -> None:
    """Have ``request`` wait for the pause of its account too: it can begin while the request waits for its limits."""
    request.extensions[_PAUSE] = account_paused_until


def until_deadline(request: httpx.Request, seconds: float) -> float:
    """``seconds``, or what is left of the time ``request`` may wait: its limits then tell whether it can go."""
    return min(seconds, max(0.0, request.extensions[_DEADLINE] - asyncio.get_running_loop().time()))


def refused_for_own_limits(request: httpx.Request, response: httpx.Response) -> bool:
    """Whether ``response`` refuses ``request`` for the limits it was given, which nobody else has to wait for."""
    return response.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value and _LIMITS in request.extensions


def refused_for_too_long(request: httpx.Request, response: httpx.Response) -> bool:
    """Whether ``response`` refuses ``request`` for its own limits, and for longer than the request may wait: its caller
    is told now. To send it again would only come to the same later."""
    if not refused_for_own_limits(request, response):
        return False
    wait = seconds_until(response.headers.get("Retry-After")) or 0.0
    return asyncio.get_running_loop().time() + wait > request.extensions[_DEADLINE]


async def send_within_limits(
    request: httpx.Request, send: Callable[[], Awaitable[httpx.Response]]
) -> httpx.Response:
    """Send one attempt of ``request`` within the limits ``limit_request`` gave it, if any, and learn from the answer.

    The call counts as open until its body is read, closed or dropped. When the limits are used up for longer than the
    request may wait, the answer is the 429 the vendor would give, without asking it.
    """
    if _LIMITS not in request.extensions:
        return await send()
    may_wait = _MAX_WAIT_IN_A_SYNC_S if get_run_sync_id() else MAX_WAIT_S
    deadline = request.extensions.setdefault(_DEADLINE, asyncio.get_running_loop().time() + may_wait)
    try:
        call = await acquire(request.extensions[_LIMITS], deadline, request.extensions.get(_PAUSE))
    except VendorLimitReached as reached:
        return httpx.Response(
            HttpStatusCode.TOO_MANY_REQUESTS.value,
            headers={"Retry-After": str(math.ceil(reached.seconds))},
            json={"error": {"code": "TooManyRequests", "message": str(reached)}},
            request=request,
        )
    try:
        response = await send()
        if response.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value:
            try:
                why = await response.aread()
            except httpx.HTTPError:  # it broke off, and cannot be read again
                why = b""
                response = httpx.Response(response.status_code, headers=response.headers, request=request)
            call.refused(
                seconds_until(response.headers.get("Retry-After")),
                at_once=b"concurren" in why.lower(),
                headers=response.headers,
            )
        elif response.status_code < HttpStatusCode.INTERNAL_SERVER_ERROR.value:
            call.served(response.headers)
    except BaseException:
        call.end()
        raise
    if response.is_closed:
        call.end()
    else:
        response.stream = _OpenBody(cast("httpx.AsyncByteStream", response.stream), call)
    return response


class _OpenBody(httpx.AsyncByteStream):
    """A response body that keeps its call open until it is closed, or dropped without being read."""

    def __init__(self, stream: httpx.AsyncByteStream, call: Call) -> None:
        self._stream = stream
        self._call = call
        # A reader that never starts (the client left first) never closes the response.
        weakref.finalize(self, call.end_from_any_thread).atexit = False

    @override
    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    @override
    async def aclose(self) -> None:
        try:
            await self._stream.aclose()
        finally:
            self._call.end()


def seconds_until(value: str | None) -> float | None:
    """A ``Retry-After`` or reset header in seconds from now, a day at most: it can hold seconds, a Unix time in seconds
    or milliseconds, or a date."""
    seconds = _number(value)
    if seconds is None:
        try:
            when = datetime.fromisoformat(value or "")
        except ValueError:
            try:
                when = parsedate_to_datetime(value or "")
            except (ValueError, OverflowError):
                return None
        seconds = (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()
    if seconds > 1e11:
        seconds /= 1000
    if seconds > 1e9:
        seconds -= time.time()
    return min(max(seconds, 0.0), _DAY_S)


def _number(value: str | None) -> float | None:
    try:
        number = float(value or "")
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None
