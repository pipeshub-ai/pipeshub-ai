"""Generated memory series with a known truth, for the leak and spike tests.

Each world returns `[(t_seconds, mb)]` sampled every `dt` seconds. Worlds are
seeded, so a failing seed can be replayed. Names follow the soak plan's table.
"""

from __future__ import annotations

import math
import random

DT = 5.0
H = 3600.0


def _series(fn, seconds: float, seed: int, jitter: float = 3.0, dt: float = DT) -> list:
    rng = random.Random(seed)
    n = int(seconds / dt)
    return [(i * dt, fn(i * dt) + rng.gauss(0, jitter)) for i in range(n)]


def sawtooth(t: float, period: float, amp: float) -> float:
    return amp * ((t % period) / period)


def flat(seed: int, seconds: float = 3 * H) -> list:
    return _series(lambda t: 800.0, seconds, seed)


def flat_sawtooth(seed: int, period_s: float = 420.0, amp: float = 250.0, seconds: float = 3 * H) -> list:
    # the sawtooth's phase moves with the seed: a fixed one lines the drops up with the bucket grid
    return _series(lambda t: 400.0 + sawtooth(t + seed % period_s, period_s, amp), seconds, seed)


def cache(seed: int, tau_s: float, seconds: float = 3 * H) -> list:
    return _series(lambda t: 500.0 + 300.0 * (1 - math.exp(-t / tau_s)), seconds, seed)


def step(seed: int, seconds: float = 3 * H, at: float = H) -> list:
    return _series(lambda t: 500.0 + (400.0 if t >= at else 0.0), seconds, seed)


def leak_under_sawtooth(seed: int, seconds: float = 3 * H) -> list:
    """World C: 6 %/h of 1 GB under a 250 MB, 7 minute sawtooth."""
    return _series(lambda t: 1000.0 + 60.0 * t / H + sawtooth(t, 420.0, 250.0), seconds, seed)


def big_process_leak(seed: int, seconds: float = 6 * H) -> list:
    """World D: 190 MB/h on a 4 GB process (under 5 %/h)."""
    return _series(lambda t: 4000.0 + 190.0 * t / H, seconds, seed)


def small_helper(seed: int, seconds: float = 3 * H) -> list:
    """World E: 60 MB growing 4 MB/h."""
    return _series(lambda t: 60.0 + 4.0 * t / H, seconds, seed, jitter=0.5)


def late_leak(seed: int, seconds: float = 3.5 * H) -> list:
    """World G: flat for two hours, then 30 %/h of 1 GB."""
    return _series(lambda t: 1000.0 + (300.0 * (t - 2 * H) / H if t > 2 * H else 0.0), seconds, seed)


def staircase(seed: int, seconds: float = 3 * H) -> list:
    """World H: +50 MB every 15 minutes."""
    return _series(lambda t: 800.0 + 50.0 * (t // 900.0), seconds, seed)


def last_minutes_growth(seed: int, seconds: float = 3 * H) -> list:
    """World J: flat, then +150 MB in the last 15 minutes."""
    return _series(
        lambda t: 800.0 + (150.0 * (t - (seconds - 900.0)) / 900.0 if t > seconds - 900.0 else 0.0), seconds, seed
    )


def wander_ar1(seed: int, seconds: float = 3 * H, phi: float = 0.8, sd: float = 25.0) -> list:
    """World W: no drift. A mean-reverting wander of ~25 MB per 5 minutes."""
    rng = random.Random(seed * 7919 + 1)
    levels = [0.0]
    for _ in range(int(seconds / 300) + 2):
        levels.append(phi * levels[-1] + rng.gauss(0, sd))
    return _series(lambda t: 1000.0 + levels[int(t // 300)], seconds, seed)


def wander_walk(seed: int, seconds: float = 3 * H, sd: float = 25.0) -> list:
    """World W': a pure random walk (reported, not gated: indistinguishable from a slow trend)."""
    rng = random.Random(seed * 7919 + 2)
    levels = [0.0]
    for _ in range(int(seconds / 300) + 2):
        levels.append(levels[-1] + rng.gauss(0, sd))
    return _series(lambda t: 1000.0 + levels[int(t // 300)], seconds, seed)


def flush_leak(seed: int, seconds: float = 3 * H) -> list:
    """100 MB/h net, with an hourly 300 MB flush."""
    return _series(lambda t: 800.0 + 400.0 * ((t % H) / H) + 100.0 * (t // H), seconds, seed)


def accelerating(seed: int, seconds: float = 3 * H) -> list:
    return _series(lambda t: 800.0 + 40.0 * (t / H) ** 2, seconds, seed)


def step_plus_leak(seed: int, seconds: float = 3 * H) -> list:
    return _series(lambda t: 800.0 + (400.0 if t > H else 0.0) + 60.0 * t / H, seconds, seed)


def noisy_leak(seed: int, seconds: float = 3 * H) -> list:
    return _series(lambda t: 800.0 + 80.0 * t / H, seconds, seed, jitter=20.0)


def stable_in_load_leak_in_idle(seed: int) -> tuple:
    """World M: a 200 MB/h leak for 2 h of load, then 1 h of idle at the new level."""
    load = _series(lambda t: 800.0 + 200.0 * t / H, 2 * H, seed)
    idle = [(t + 2 * H, 800.0 + 400.0 + v - v) for t, v in _series(lambda t: 0.0, H, seed + 1)]
    return load, idle


def recycled_workers(
    seed: int,
    *,
    instances: int = 8,
    life_s: float = 1200.0,
    leak_pct_per_h: float = 40.0,
    base: float = 300.0,
    lazy_to: float | None = None,
    dt: float = DT,
) -> dict:
    """World F: each worker lives `life_s` and leaks `leak_pct_per_h` of `base`.
    With `lazy_to` it is F': it loads up to that size in its first 5 minutes, then is flat."""
    rng = random.Random(seed)
    out = {}
    for i in range(instances):
        t0 = i * life_s
        pts = []
        for j in range(int(life_s / dt)):
            age = j * dt
            if lazy_to is not None:
                v = base + (lazy_to - base) * min(age / 300.0, 1.0)
            else:
                v = base + base * leak_pct_per_h / 100.0 * age / H
            pts.append((t0 + age, v + rng.gauss(0, 2.0)))
        out[(1000 + i, 5000 + i)] = pts
    return out


def task_scoped_workers(seed: int, instances: int = 8, task_s: float = 600.0, dt: float = DT) -> dict:
    """World Ft: one 10-minute task per process; it grows while it loads one document."""
    rng = random.Random(seed)
    out = {}
    for i in range(instances):
        t0 = i * task_s
        out[(2000 + i, 7000 + i)] = [
            (t0 + j * dt, 100.0 + 300.0 * (j * dt / task_s) + rng.gauss(0, 2.0)) for j in range(int(task_s / dt))
        ]
    return out


def idle_cpu_with_blips(seed: int, seconds: float = H) -> list:
    """MAD = 0 idle series: exactly 0 in 80 % of samples, 0.1 to 0.6 % blips otherwise."""
    rng = random.Random(seed)
    n = int(seconds / DT)
    return [(i * DT, 0.0 if rng.random() < 0.8 else round(rng.uniform(0.1, 0.6), 2)) for i in range(n)]


def burst(seed: int, samples: int = 120, seconds: float = H, at: float = 1500.0, high: float = 60.0) -> list:
    rng = random.Random(seed)
    n = int(seconds / DT)
    a, b = int(at / DT), int(at / DT) + samples
    return [(i * DT, (high if a <= i < b else 2.0) + rng.gauss(0, 0.2)) for i in range(n)]


def hourly_staircase(seed: int, seconds: float = 3 * H) -> list:
    """N1: +200 MB every hour, a 200 MB/h leak."""
    return _series(lambda t: 800.0 + 200.0 * (t // H), seconds, seed)


def two_steps(seed: int, seconds: float = 3 * H) -> list:
    """N2: +300 MB at one hour and again at two."""
    return _series(lambda t: 800.0 + 300.0 * (t >= H) + 300.0 * (t >= 2 * H), seconds, seed)


def wave_over_leak(seed: int, seconds: float = 3 * H) -> list:
    """N3: 80 MB/h under a 150 MB wave with a three hour period. Over one window the wave can cancel the leak
    exactly, and then the data show no growth; the test accepts that and nothing else passing."""
    phase = seed % 7
    return _series(lambda t: 800.0 + 80.0 * t / H + 150.0 * math.sin(2 * math.pi * t / (3 * H) + phase), seconds, seed)


def cache_cycle(seed: int, seconds: float = 3 * H) -> list:
    """N5: a healthy 400 MB cache that fills over 90 minutes and is flushed: net zero."""
    return _series(lambda t: 800.0 + sawtooth(t + (seed % 5400), 5400.0, 400.0), seconds, seed)


def slow_release(seed: int, seconds: float = 3 * H) -> list:
    """N7: a healthy process giving memory back, -30 MB/h."""
    return _series(lambda t: 1200.0 - 30.0 * t / H, seconds, seed)


def leak_under_fast_sawtooth(seed: int, seconds: float = 3 * H) -> list:
    """N8: 55 MB/h under a 20 minute, 300 MB sawtooth."""
    return _series(lambda t: 1000.0 + 55.0 * t / H + sawtooth(t + (seed % 1200), 1200.0, 300.0), seconds, seed)


def sqrt_growth(seed: int, seconds: float = 3 * H) -> list:
    """N4: unbounded, slowing: 150 MB * sqrt(hours)."""
    return _series(lambda t: 800.0 + 150.0 * math.sqrt(t / H), seconds, seed)


def dip_then_rise(seed: int, seconds: float = 3 * H) -> list:
    """A phase that falls 200 MB, then rises 200 MB: the second segment grows steeply, the whole phase does not."""
    return _series(
        lambda t: 1000.0 - 200.0 * min(t / (0.6 * 3 * H), 1) + 200.0 * max(0.0, t - 0.6 * 3 * H) / (0.4 * 3 * H),
        seconds,
        seed,
    )


def unaligned(points: list, seed: int) -> list:
    """The same samples with the sample grid shifted off the 5-minute bucket grid."""
    off = random.Random(seed ^ 0x5EED).uniform(0, 300)
    return [(t + off, v) for t, v in points]


def sine_cycle(seed: int, period_min: float = 60.0, seconds: float = 3 * H) -> list:
    """A healthy 800 MB process whose working set swings +-300 MB with a fixed period (no flush, no net growth)."""
    ph = (seed % 13) * 0.5
    return unaligned(
        _series(lambda t: 800.0 + 300.0 * math.sin(2 * math.pi * t / (period_min * 60.0) + ph), seconds, seed), seed
    )


def random_cycles(seed: int, period_s: float, lo: float, hi: float, slope: float = 0.0, seconds: float = 3 * H) -> list:
    """A cache that fills over `period_s` and is flushed, each cycle to a random peak in [lo, hi] MB; `slope` MB/h
    of real drift under it. The amplitude varies, so the cycle means wander without any growth."""
    rng = random.Random(seed * 31 + 7)
    amps = [rng.uniform(lo, hi) for _ in range(80)]
    ph = rng.uniform(0, period_s)
    return unaligned(
        _series(
            lambda t: 800.0 + slope * t / H + amps[int((t + ph) // period_s)] * (((t + ph) % period_s) / period_s),
            seconds,
            seed,
        ),
        seed,
    )


def bimodal_cache(seed: int, seconds: float = 3 * H) -> list:
    """N6: a shared cache that switches between about 800 and 1100 MB every 20 to 40 minutes."""
    rng = random.Random(seed)
    t, level, segs = 0.0, 800.0, []
    while t < seconds + 600:
        d = rng.uniform(1200, 2400)
        segs.append((t, t + d, level))
        t += d
        level = 1100.0 if level == 800.0 else 800.0
    return unaligned(_series(lambda x: next(lv for a, b, lv in segs if a <= x < b), seconds, seed), seed)


def ar_leak(
    seed: int,
    slope: float,
    phi: float,
    sd: float = 25.0,
    hours: float = 6.0,
    base: float = 1000.0,
    step_s: float = 300.0,
) -> list:
    """A real leak of `slope` MB/h under persistent AR(1) noise (`sd` MB per 5 minutes, coefficient `phi`)."""
    rng = random.Random(seed * 977 + 1)
    levels = [rng.gauss(0, sd / math.sqrt(1 - phi * phi))]
    for _ in range(int(hours * H / step_s) + 4):
        levels.append(phi * levels[-1] + rng.gauss(0, sd))
    shift = rng.uniform(0, step_s)
    return [
        (i * DT, base + slope * i * DT / H + levels[int((i * DT + shift) // step_s)] + rng.gauss(0, 3))
        for i in range(int(hours * H / DT))
    ]


def short_leak(seed: int, slope: float, minutes: float) -> list:
    """A real leak in a phase of `minutes`, sd 20 MB noise."""
    rng = random.Random(seed)
    return [(i * DT, 1000.0 + slope * i * DT / H + rng.gauss(0, 20)) for i in range(int(minutes * 60 / DT))]


def mixed_workers(seed: int, leaking: int, releasing: int, life_s: float = 1200.0) -> dict:
    """Recycled workers, `leaking` of them at 120 MB/h and `releasing` at -20 MB/h, in a mixed order."""
    rng = random.Random(seed)
    out = {}
    for i in range(leaking + releasing):
        rate = 120.0 if i % 10 < leaking else -20.0
        out[(100 + i, 900 + i)] = [
            (i * life_s + j * DT, 300.0 + rate * j * DT / H + rng.gauss(0, 2.0)) for j in range(int(life_s / DT))
        ]
    return out


def noisy_task_scoped_workers(seed: int, step_mb: float) -> dict:
    """Task-scoped workers whose end values differ by 25 MB of noise and rise `step_mb` per instance."""
    rng = random.Random(seed)
    out = {}
    for i, (key, pts) in enumerate(sorted(task_scoped_workers(seed).items())):
        off = step_mb * i + rng.gauss(0, 25.0)
        out[key] = [(t, v + off) for t, v in pts]
    return out
