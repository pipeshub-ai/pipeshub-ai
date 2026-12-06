# ruff: noqa: ANN201, ANN202, ANN204, B007, C420
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""Model of design revision 5, built on ``model_r4``.

the deferral rule. A follower that cannot settle a copy writes that copy's due time (now + the reconcile grace), a CAS on
      the copy's marker and revision, BEFORE it advances ``followersAfterKey`` past it, and then continues
      with the rest of the page. Only a failed due-time write fails the delivery. The failed copy is carried
      by its own durable due time and the copy sweep retries it. (r4 failed the delivery, so one copy whose
      settle always fails -- a poison copy -- blocked every later copy of the revision for ever.)
the chain-end fence. The chain-end clear of ``followersDue`` is fenced on ``(attempt, followersAfterKey as read)``, not on
      ``(attempt, updatedAt)``. Every page writes the row, so ``updatedAt`` moves under two deliveries of one
      chain (a sweep republish next to a slow original) and they fail each other's clear: safe, but it costs
      repeated passes. The fence on the cursor tolerates the other delivery's identical progress write.

Events added to the random worlds: one poison copy (its settle always fails, on every path, until the world
ends), a failed due-time write (probability 0.05), and a follower message delivered twice by the broker.

FINDING (this port, not in the review): the deferral rule as written loses a copy. The follower writes a failed copy's due time and
advances ``followersAfterKey`` past it; a settle that read the stage FAILED before the revision's re-run
COMPLETED then lands its FAILED outcome write ("marker kept, due time removed") and erases that due time. The copy is
owed, below the cursor and carried by nothing. It needs the deferral rule's new carrier plus a stale FAILED settle (the attach's
inline settle, or a sweep visit) and is invisible to r4, where the failed delivery re-read the copy. The fix is one
condition: **a removal of a due time is a CAS on the due-time value the settle read** (``settle_owed_copy`` /
``set_owed_due_time`` take ``expected_due``); the follower's fresh due time then survives the stale settle.
``REVISED`` is r5 with that condition; ``R5_AS_WRITTEN`` is r5 without it (it loses; 1-2 of 20,000 random worlds).

Variants (slice mutants in brackets):
  REVISED                r5 + the due-value CAS above
  R5_AS_WRITTEN          r5 exactly as the slice text has it (a stale FAILED settle may erase a follower's due time)
  M_FAIL_DELIVERY        [M38] the r4 rule: a failed settle fails the delivery (a poison copy blocks the rest)
  M_UPDATEDAT_FENCE      [M39] the chain-end clear is fenced on updatedAt (a COST mutant: wasted passes)
  M_SKIP_FAILED_SETTLE   [M33] acks past a failed copy without writing its due time
  M_CLEAR_AT_PUBLISH     [M31]
  M_UNFENCED_END_CLEAR   [M32]
  M_CONTINUATION_READS_ATTEMPT [M36]
  M_NO_FOLLOWERS_DUE     [M26]
  M_NO_COORDINATOR_SWEEP [M28]
  M_FOLLOWER_NO_REDRIVE  [M25]
"""
from . import model_r3 as m3
from . import model_r4 as m4

STAGES = m3.STAGES
K = m4.K
SettleFailed = m4.SettleFailed

VARIANTS = [
    "REVISED",
    "R5_AS_WRITTEN",
    "M_FAIL_DELIVERY",
    "M_UPDATEDAT_FENCE",
    "M_SKIP_FAILED_SETTLE",
    "M_CLEAR_AT_PUBLISH",
    "M_UNFENCED_END_CLEAR",
    "M_CONTINUATION_READS_ATTEMPT",
    "M_NO_FOLLOWERS_DUE",
    "M_NO_COORDINATOR_SWEEP",
    "M_FOLLOWER_NO_REDRIVE",
]
#: Mutants that lose a copy's enrichment (the observable is ``World5.check()``).
LOSING = [v for v in VARIANTS if v not in ("REVISED", "M_UPDATEDAT_FENCE")]
#: Mutants whose observable is a cost, not a loss (counted in ``World5.clear_failures``).
COST_ONLY = ["M_UPDATEDAT_FENCE"]


class _Due(str):
    """A due time as a distinct value: ``is`` tells two writes of the same instant apart, as the stored millisecond
    would. Equal to ``"short"`` for the copy sweep, which reads any due time that has passed."""


class Job(list):
    """A follower delivery's steps, able to build a second, independent delivery of the same message."""

    again = None


class World5(m4.World4):
    def __init__(self, v, kinds, **kw):
        # The r4 World knows the r4 mutant names; the r5 ones behave as the design inside it.
        super().__init__(v, kinds, **kw)
        self.upd = {s: 0 for s in STAGES}          # updatedAt of the stage-state row, as a counter
        self.clear_failures = 0                    # chain-end clears that lost their fence while the flag was still standing (wasted passes)
        self.due_write_fail_p = 0.05

    # -- the stage-state row: every write moves updatedAt --
    def settled(self, s):
        super().settled(s)
        self.upd[s] += 1

    # -- a poison copy never settles, on any path (inline, follower, copy sweep) --
    def settle_pair(self, i, s):
        if i == self.poison:
            return [lambda: None, lambda: None]
        write, clear = super().settle_pair(i, s)
        seen = {}

        def write2():
            seen["due"] = self.copies[i]["due"][s]     # the row the settle read
            write()

        def clear2():
            c = self.copies[i]
            before = c["due"][s]
            clear()
            # CAS on the due-time value read: a due time written since (the follower's the deferral rule write) survives
            if (self.v != "R5_AS_WRITTEN" and "due" in seen and c["owed"][s] and before
                    and before is not seen["due"] and c["due"][s] is False):
                c["due"][s] = before
        return [write2, clear2]

    def _settle_failed(self, i, s):
        """the follower's answer to a copy it cannot settle."""
        if self.v == "M_FAIL_DELIVERY":
            raise SettleFailed(i)                  # r4: never ack past an unsettled copy
        if self.v == "M_SKIP_FAILED_SETTLE":
            return                                 # acked past it with no due time (M33)
        if self.chaos and self.rng.random() < self.due_write_fail_p:
            raise SettleFailed(i)                  # only a failed due-time write fails the delivery
        c = self.copies[i]
        if c["owed"][s] and c["st"] == "C" and c["rev"] == "R0":    # CAS on the marker (and revision)
            c["due"][s] = _Due("short")            # now + DUPLICATE_RECONCILE_GRACE_MS (a new value)

    def _spawn(self, name, steps):
        super()._spawn(name, steps)
        if self.chaos and self.dup_p and self.rng.random() < self.dup_p:
            # at-least-once: the broker delivers it twice; each delivery has its own read state
            self.spawned.append((name, steps.again()))

    def follower_job(self, s, frozen=None, row=True, start=None, attempt=None):
        loc = {}

        def f1():
            if attempt is not None and self.v != "M_CONTINUATION_READS_ATTEMPT":
                loc["attempt"] = attempt
                if attempt != self.attempt[s]:
                    loc["stale"] = True
            else:
                loc["attempt"] = self.attempt[s]
            loc["upd"] = self.upd[s]
            loc["after_read"] = self.after[s] if row else -1
            loc["start"] = (self.after[s] if row else -1) if start is None else start
            marked = sorted(i for i, c in enumerate(self.copies)
                            if c["owed"][s] and c["st"] == "C" and c["rev"] == "R0")
            rest = [i for i in marked if i > loc["start"]]
            loc["page"] = rest[:K]
            loc["more"] = len(rest) > K

        def f2():
            loc["pairs"] = []
            if loc.get("stale"):
                loc["page"], loc["more"] = [], False
                return
            if self.S[s] == "X":
                live = [i for i in loc["page"] if self.copies[i]["owed"][s] and self.copies[i]["rev"] == "R0"]
                if live and s not in self.claims and self.v != "M_FOLLOWER_NO_REDRIVE":
                    self.claims.add(s)
                    self.spawned.append((f"R{s}", self.proc_B(s, representative=min(live))))
                loc["more"] = False
                return
            for i in loc["page"]:
                if i == self.poison or (self.chaos and self.rng.random() < self.fail_p):
                    self._settle_failed(i, s)
                    continue
                p = self.settle_pair(i, s)
                p[0]()
                loc["pairs"].append(p)

        def f3():
            for p in loc["pairs"]:
                p[1]()

        def f4():
            if loc.get("stale"):
                return
            if loc["more"] and loc["page"]:
                last = loc["page"][-1]
                if row and self.attempt[s] == loc["attempt"]:
                    self.after[s] = last
                    self.upd[s] += 1
                self._spawn(f"{'F' if row else 'G'}{s}",
                            self.follower_job(s, row=row, start=last, attempt=loc["attempt"]))
            elif row and self.v != "M_CLEAR_AT_PUBLISH":
                if self.v == "M_UNFENCED_END_CLEAR":
                    ok = True
                elif self.v == "M_UPDATEDAT_FENCE":
                    ok = self.attempt[s] == loc["attempt"] and self.upd[s] == loc["upd"]
                else:                              # (attempt, followersAfterKey as read)
                    ok = self.attempt[s] == loc["attempt"] and self.after[s] == loc["after_read"]
                if ok:
                    self.fdue[s] = False
                    self.after[s] = -1
                    self.upd[s] += 1
                elif self.fdue[s]:
                    # the flag is still standing and nobody cleared it: a wasted pass, the sweep republishes
                    self.clear_failures += 1
        job = Job([f1, f2, f3, f4])
        job.again = lambda: self.follower_job(s, frozen, row, start, attempt)
        return job

    def drain(self, rng=None):
        """Like r3's drain, but a follower delivery that fails is dropped (the broker redelivers; the
        coordinator sweep republishes in the next round)."""
        self.chaos = False
        for _ in range(12):
            while self.spawned:
                _, steps = self.spawned.pop(0)
                try:
                    for f in steps:
                        f()
                except SettleFailed:
                    continue
            for s in STAGES:
                if self.S[s] == "Q":
                    for f in self.proc_B(s):
                        f()
            if self.cls_fails_first and self.S["cls"] == "F":
                for f in self.proc_rerun("cls"):
                    f()
            for f in self.sweep_steps(late=True):
                f()
            if self.v != "M_NO_COORDINATOR_SWEEP":
                for f in self.coordinator_sweep_steps():
                    f()

    def check(self):
        """Healthy copies must be fully enriched; a poison copy must stay *carried*: still owed, and
        for a COMPLETED stage holding the due time the copy sweep retries it by."""
        poison = self.poison
        if poison is None:
            return super().check()
        c = self.copies[poison]
        carried = True
        if c["st"] == "C" and c["rev"] == "R0":
            carried = all(c["due"][s] or not c["owed"][s] or self.S[s] != "C" for s in STAGES)
        saved = self.copies
        self.copies = [x for i, x in enumerate(saved) if i != poison]
        try:
            bad = super().check()
        finally:
            self.copies = saved
        return bad + (0 if carried else 1)


def random_world5(v, rng, lose_p=0.2, fail_p=0.1, poison_p=0.3, dup_p=0.1):
    return m4.random_world4(v, rng, lose_p, fail_p, world_cls=World5, poison_p=poison_p, dup_p=dup_p)


def poison_scenario(variant, n=6, poison=1, rounds=200):
    """Port of the the design review's ``r4_poison_copy.py`` on the r5 World: ``n`` attached copies, copy
    ``poison`` always fails to settle, pages of K = 2. Returns (redeliveries, healthy copies still owed)."""
    w = World5(variant, ["A"] * n)
    w.chaos, w.lose_p, w.fail_p = False, 0.0, 0.0
    w.poison = poison
    for i in range(n):
        for f in w.proc_A(i):
            f()
    for s in STAGES:
        for f in w.proc_B(s):
            f()
    redeliveries = 0
    for _ in range(rounds):
        if not w.spawned:
            for f in w.coordinator_sweep_steps():
                f()
            if not w.spawned:
                break
        name, steps = w.spawned.pop(0)
        try:
            for f in steps:
                f()
        except SettleFailed:
            redeliveries += 1
            w.spawned.append((name, w.follower_job(name[1:], row=name[0] == "F")))
    others = [i for i in range(n) if i != poison and any(w.copies[i]["owed"][s] for s in STAGES)]
    return redeliveries, others


def concurrent_chain_scenario(variant, n=6, lag=1):
    """two deliveries of ONE chain (a sweep republish next to a slow original), stepped in lockstep with
    the second one ``lag`` steps behind. Returns (healthy copies still owed, chain-end clears that lost their fence,
    followersDue still standing)."""
    w = World5(variant, ["A"] * n)
    w.chaos = False
    for i in range(n):
        for f in w.proc_A(i):
            f()
    for s in ("cls",):
        for f in w.proc_B(s):
            f()
    w.spawned.clear()                     # drop the stage's own publish; we deliver two copies by hand
    jobs = [w.follower_job("cls", row=True), w.follower_job("cls", row=True)]
    cursors = [iter(j) for j in jobs]
    live = [True, True]
    tick = 0
    while any(live):
        for who in range(len(cursors)):
            if who == 1 and tick < lag:
                continue                  # the second delivery starts ``lag`` steps behind the first
            if not live[who]:
                continue
            try:
                next(cursors[who])()
            except StopIteration:
                live[who] = False
        tick += 1
        # continuations published by either delivery are delivered round-robin with the others
        for name, steps in w.spawned:
            cursors.append(iter(steps))
            live.append(True)
        w.spawned.clear()
        if tick > 200:
            break
    owed = [i for i in range(n) if w.copies[i]["owed"]["cls"]]
    return owed, w.clear_failures, w.fdue["cls"]
