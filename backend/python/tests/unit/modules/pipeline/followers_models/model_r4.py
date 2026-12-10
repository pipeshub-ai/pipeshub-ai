# ruff: noqa: ANN201, ANN202, ANN204, C420
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""Model of the design revision 4, built on revised_model_r3.py.

New in r4 (the the design review's six-point fix):
  1. followersDue is kept until the follower chain has settled every marked copy of that terminal state,
     and cleared by a CAS fenced on the state attempt the follower read (a later terminal outcome keeps
     its own flag);
  2. the chain's progress is on the state row (followersAfterKey); a republished follower resumes there;
  3. Coordinator.sweep republishes any terminal state whose followersDue is still standing (past
     REPUBLISH_BACKSTOP_MS in the code; "eventually" here);
  4. promotion/attach follower publishes are a fast path: they never write the stage row;
  5. a follower that cannot settle a copy fails its delivery (it is redelivered), never acks past it;
  6. events added: an accepted follower message LOST by the broker, and one copy's settle FAILING.

Follower pages hold K = 2 copies so continuations are exercised (the design's K is 64).
Exhaustive suites (from r3) run with this World as a regression; loss and failure are checked in
random worlds (loss probability 0.2 per follower publish, settle failure 0.1), with the the design review's seeds.
"""
import time  # noqa: F401

from . import model_r3 as m3

STAGES = m3.STAGES
K = 2
WORLDS = 20000


class SettleFailed(Exception):
    pass


class World4(m3.World):
    def __init__(self, v, kinds, **kw):
        super().__init__(v, kinds, **kw)
        self.attempt = {s: 0 for s in STAGES}
        self.after = {s: -1 for s in STAGES}       # followersAfterKey on the stage-state row
        self.chaos = False
        self.rng = None
        self.lose_p = 0.0
        self.fail_p = 0.0
        self.poison = None
        self.dup_p = 0.0

    # terminal CAS: attempt moves on, followersDue set and the chain restarts, in one statement
    def settled(self, s):
        self.attempt[s] += 1
        if self.v != "M_NO_FOLLOWERS_DUE":
            self.fdue[s] = True
        self.after[s] = -1

    def _spawn(self, name, steps):
        if self.chaos and self.rng.random() < self.lose_p:
            return                    # accepted by the broker, then lost (a trimmed stream)
        self.spawned.append((name, steps))

    def publish(self, s):
        """The stage-terminal publish: a row follower. It does NOT clear followersDue (r4)."""
        self._spawn(f"F{s}", self.follower_job(s, row=True))
        if self.v == "M_CLEAR_AT_PUBLISH":
            self.fdue[s] = False

    def publish_follower(self, s, frozen=None):
        """Promotion / attach fast path (p3): never writes the stage row."""
        self._spawn(f"G{s}", self.follower_job(s, row=self.v == "M_FAST_PATH_CLEARS"))

    def follower_job(self, s, frozen=None, row=True, start=None, attempt=None):
        loc = {}

        def f1():
            # A continuation carries the attempt it belongs to. Read afresh, an old chain's continuation
            # would act as the new attempt's page from the old key and clear its flag with copies before
            # that key unsettled (the first r4 run lost 1 world this way; M_CONTINUATION_READS_ATTEMPT).
            if attempt is not None and self.v != "M_CONTINUATION_READS_ATTEMPT":
                loc["attempt"] = attempt
                if attempt != self.attempt[s]:
                    loc["stale"] = True
            else:
                loc["attempt"] = self.attempt[s]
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
                loc["more"] = False   # the redrive's own terminal settle carries the rest
                return
            for i in loc["page"]:
                if self.chaos and self.rng.random() < self.fail_p:
                    if self.v == "M_SKIP_FAILED_SETTLE":
                        continue      # acked past a copy it could not settle
                    raise SettleFailed(i)
                p = self.settle_pair(i, s)
                p[0]()
                loc["pairs"].append(p)

        def f3():
            for p in loc["pairs"]:
                p[1]()

        def f4():
            if loc.get("stale"):
                return            # superseded chain: the current attempt's chain owns the row
            fenced = self.attempt[s] == loc["attempt"] or self.v == "M_UNFENCED_END_CLEAR"
            if loc["more"] and loc["page"]:
                last = loc["page"][-1]
                if row and self.attempt[s] == loc["attempt"]:
                    self.after[s] = last          # CAS on the attempt read
                self._spawn(f"{'F' if row else 'G'}{s}", self.follower_job(s, row=row, start=last, attempt=loc["attempt"]))
            elif row and fenced and self.v != "M_CLEAR_AT_PUBLISH":
                self.fdue[s] = False              # chain done for this terminal state: fenced clear
                self.after[s] = -1
        return [f1, f2, f3, f4]

    def coordinator_sweep_steps(self):
        def c1():
            for s in STAGES:
                if self.fdue[s] and self.S[s] in ("C", "F", "X"):
                    # republish, resuming from followersAfterKey; the flag stays until the chain ends
                    self._spawn(f"F{s}", self.follower_job(s, row=True))
                if s in self.claims:
                    live = [k for k, cc in enumerate(self.copies)
                            if cc["owed"][s] and cc["st"] == "C" and cc["rev"] == "R0"]
                    if live:
                        self.spawned.append((f"R{s}", self.proc_B(s, representative=min(live))))
                    else:
                        self.claims.discard(s)
        return [c1]

    def drain(self, rng=None):
        self.chaos = False            # eventually the broker delivers and settles succeed
        super().drain(rng)


VARIANTS = [
    "REVISED",
    "M_CLEAR_AT_PUBLISH",       # r3: followersDue cleared when the follower is published
    "M_UNFENCED_END_CLEAR",     # cleared at the end of the chain without the attempt fence
    "M_FAST_PATH_CLEARS",       # a promotion/attach follower writes (and clears) the stage row
    "M_SKIP_FAILED_SETTLE",     # a follower acks past a copy whose settle failed
    "M_NO_FOLLOWERS_DUE",
    "M_NO_COORDINATOR_SWEEP",
    "M_FOLLOWER_NO_REDRIVE",
    "M_CONTINUATION_READS_ATTEMPT",  # a continuation reads the attempt afresh instead of carrying it
]


def random_world4(v, rng, lose_p, fail_p, world_cls=None, poison_p=0.0, dup_p=0.0):
    n = rng.randint(1, 8)
    kinds = [rng.choice("AP") for _ in range(n)]
    w = (world_cls or World4)(v, kinds, lifecycle=rng.choice([None, None, "delete", "reindex"]),
               cls_fails_first=rng.random() < 0.3, snapshot=rng.random() < 0.7)
    w.chaos, w.rng, w.lose_p, w.fail_p = True, rng, lose_p, fail_p
    if poison_p and rng.random() < poison_p:
        w.poison = rng.randrange(n)      # r5: one copy whose settle always fails
    w.dup_p = dup_p                      # r5: the broker delivers a follower message twice
    attempts = {}
    procs = {}
    gen = 0

    def add(name, ident, steps, respawn=None):
        nonlocal gen
        gen += 1
        procs[(name, ident, gen)] = (iter(steps), respawn)

    for i, k in enumerate(kinds):
        if k == "A":
            add("A", i, w.proc_A(i))
        if rng.random() < 0.15:
            add("M", i, w.proc_move(i))
    if "P" in kinds:
        add("P", 0, w.proc_P())
    for s in STAGES:
        add("B", s, w.proc_B(s))
    add("L", 0, w.proc_L())
    for k in range(rng.randint(1, 3)):
        add("SW", k, w.sweep_steps())
    if w.cls_fails_first:
        add("Rr", "cls", w.proc_rerun("cls"))
    if v != "M_NO_COORDINATOR_SWEEP":
        for k in range(rng.randint(1, 2)):
            add("CS", k, w.coordinator_sweep_steps())
    while procs or w.spawned:
        while w.spawned:
            name, steps = w.spawned.pop(0)
            s = name[1:]
            # a follower's redelivery re-runs the same job (same row/fast flag and page start)
            add(name, s, steps, respawn=steps)
        if not procs:
            continue
        key = rng.choice(list(procs))
        name, ident, _ = key
        it, respawn_steps = procs[key]
        crash = rng.random() < 0.05 and name not in ("L", "M")
        if not crash:
            try:
                next(it)()
                continue
            except StopIteration:
                del procs[key]
                continue
            except SettleFailed:
                crash = True          # the delivery fails and is redelivered
        del procs[key]
        if name == "A" and w.copies[ident]["st"] != "C":
            add("A", ident, w.proc_A(ident))
        elif name == "P":
            add("P", 0, w.proc_P())
        elif name == "B" and w.S[ident] == "Q":
            add("B", ident, w.proc_B(ident))
        elif name in ("B", "Rr") or (name.startswith("R")):
            stage = ident if ident in STAGES else "cls"
            if not (name.startswith("R") and name != "Rr" and stage in w.claims):
                w.redelivered_after_settle(stage)
        elif name[0] in ("F", "G"):
            # at-least-once: the broker redelivers the unacked follower message; a message that keeps
            # failing is dead-lettered after 20 deliveries (the sweep republishes it later)
            attempts[(name, ident)] = attempts.get((name, ident), 0) + 1
            if attempts[(name, ident)] <= 20:
                row = name[0] == "F" or v == "M_FAST_PATH_CLEARS"
                add(name, ident, w.follower_job(ident, row=row, start=None if row else -1))
        elif name == "SW":
            add("SW", ident, w.sweep_steps())
    w.drain()
    return w.check()


def exhaustive_regression(v, stride=1):
    """r3's exhaustive suites with the r4 World (no loss, no failure): the r4 changes must not
    break what r3 proved."""
    original = m3.World
    m3.World = World4
    try:
        return m3.exhaustive(v, stride)
    finally:
        m3.World = original
