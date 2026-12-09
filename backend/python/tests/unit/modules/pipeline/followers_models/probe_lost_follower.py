# ruff: noqa: ANN201, ANN202, RUF005
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""Port of the the design review's r3_lost_follower.py and r3_lost_follower_stage_only.py (design review): an accepted
follower message is lost by the broker. Run on the r3 World, whose rule (clear ``followersDue`` at publish)
loses copies, against FIX (clear it only when the follower finishes its pages). Regression of the r3 rule
that r4 replaced."""
import random

from . import model_r3 as m


def lost_worlds(label, seed, loss=0.2, worlds=5000):
    """Worlds with a lost copy for ``label`` in {"r3", "FIX"}. Patches ``model_r3.World`` and restores it."""
    keep = {k: getattr(m.World, k) for k in ("publish", "follower_job", "publish_follower", "__init__")}
    orig_pf, orig_fj, orig_init = keep["publish_follower"], keep["follower_job"], keep["__init__"]
    rng = random.Random(seed)

    def lossy_pf(self, s):
        if self._rng.random() >= loss:
            orig_pf(self, s)

    def publish_r3(self, s):
        self.publish_follower(s)
        self.fdue[s] = False

    def publish_fix(self, s):
        self.publish_follower(s)

    def fj_fix(self, s, frozen=None):
        return orig_fj(self, s, frozen) + [lambda: self.fdue.__setitem__(s, False)]

    def init(self, *a, **k):
        orig_init(self, *a, **k)
        self._rng = rng
    try:
        m.World.publish_follower = lossy_pf
        m.World.publish = publish_r3 if label == "r3" else publish_fix
        m.World.follower_job = orig_fj if label == "r3" else fj_fix
        m.World.__init__ = init
        return sum(m.random_world("REVISED", rng) > 0 for _ in range(worlds))
    finally:
        for k, v in keep.items():
            setattr(m.World, k, v)
