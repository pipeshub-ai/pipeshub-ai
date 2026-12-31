"""The rate bucket script with a clock argument, for simulated time. Never part of ``app/``: the production text reads Redis
``TIME`` only (``test_production_script_has_no_clock_argument``)."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket_lua import render

if TYPE_CHECKING:
    import random

CLOCK_ARGV_INDEX = 19
_TEST_NOW = f"local now = tonumber(ARGV[{CLOCK_ARGV_INDEX}])"


def clocked_script() -> str:
    """The script that takes ``now`` (µs) as ``ARGV[19]``."""
    return render(_TEST_NOW)


def normalise(reply: object) -> list[object]:
    """A script reply as the reference model returns it: text decoded, numbers as ints."""
    if isinstance(reply, (list, tuple)):
        return [normalise(x) for x in reply]
    if isinstance(reply, bytes):
        return reply.decode()
    return reply  # type: ignore[return-value]


_POISON = ["nan", "inf", "-1", "1e400", "abc", "-inf", ""]
_LIMITS = [0, 0, 100, 600, 3000, 200_000, 1_000_000]


def _random_args(rng: random.Random, pe_guess: int, members: list[str], an_guess: int | None = None) -> dict[str, str]:
    op = rng.choice(["ADMIT"] * 6 + ["SETTLE"] * 3 + ["THROTTLE"] * 2 + ["DEBIT"] * 3 + ["MEMBERS", "LEAVE"])
    kw: dict[str, object] = {
        "rpm": rng.choice(_LIMITS), "tpm": rng.choice(_LIMITS), "member": rng.choice(members),
        "cost_r": rng.choice([0, 1, 1, 2, 5, 40, 5000]), "cost_t": rng.choice([0, 100, 1500, 12_500, 400_000]),
        "kind": rng.choice(["index", "query", "classify"]), "share": rng.choice([0, 0, 400_000, 700_000]), "hint_us": rng.choice([0, 0, 500_000, 5_000_000, 3_600_000_000]),
        "epoch": rng.choice([-1, pe_guess, pe_guess, rng.randint(0, 5)]), "ok": rng.randint(0, 1),
        "rand": rng.random(), "single": rng.randint(0, 1),
    }  # fmt: skip
    if op == "SETTLE":
        kw["cost_r"], kw["cost_t"] = rng.choice([-2, -1, 0, 3]), rng.choice([-1500, 0, 800])
        if an_guess is not None:  # a refund that names its grant: the last one, a stale one, one that does not exist, or none
            kw["seq"] = rng.choice([-1, an_guess, an_guess, an_guess - 1, an_guess + 1, 0, 5])
    args = ops.args_of(op, **kw)
    if rng.random() < 0.04:
        args[rng.choice(["rpm", "tpm", "cost_r", "cost_t", "hint_us", "epoch", "rand", "target", "B", "seq", "share"])] = rng.choice(_POISON)
    return args




AVERAGE_FIELDS = frozenset({"qk", "qr", "uk", "ur", "vk", "vr"})  # the rate averages per class: the only stored fields that go through ``exp``


def stored_matches(got: dict[str, str], want: dict[str, str], *, rel_tol: float = 1e-12) -> bool:
    """Stored hash against the reference's: the same keys and the same text, except that the two query averages are compared
    as numbers (``exp`` can differ in the last digit between libm builds, and one engine owns a bucket)."""
    if got.keys() != want.keys():
        return False
    for name, text in got.items():
        if name in AVERAGE_FIELDS:
            if not math.isclose(float(text), float(want[name]), rel_tol=rel_tol, abs_tol=0.0):
                return False
        elif text != want[name]:
            return False
    return True
