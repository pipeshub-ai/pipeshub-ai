"""Pure time-series arithmetic for a soak: leaks, spikes and CPU rates.

Nothing here reads a file, a clock or a container. A series is a list of
`(t_seconds, value)`; memory values are in MB. The rules (and why each exists)
are in `growth`'s docstring; every default lives in `soak_thresholds.json` and is
passed in, so the numbers are stated in one place.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable, Optional

Series = list  # [(t, value)]

HOUR = 3600.0
#: Floors a PASS needs, whatever the shape: 12 is what the autocorrelation estimate needs, and with fewer the upper
#: bound of a slope is a handful of pair slopes.
MIN_PASS_FLOORS = 12
#: Cycles needed before the fit of the cycle means may fail a phase.
MIN_FAIL_CYCLES = 5


# --------------------------------------------------------------------------
# Robust slope
# --------------------------------------------------------------------------


def _t975(dof: float) -> float:
    """Two-sided 95 % Student t quantile (Cornish-Fisher in the degrees of freedom; 1.96 at infinity)."""
    z = 1.96
    dof = max(dof, 1.0)
    return z + (z**3 + z) / (4 * dof) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * dof**2)


def lag1_autocorrelation(residuals: list) -> float:
    """Lag-1 autocorrelation of `residuals`, bias-corrected for the sample size and clipped to [0, 0.99].
    Negative values are not used: a negatively correlated series would narrow an interval, and a pass must not
    rest on that. `residuals` may be one series or a list of series (segments): products are taken inside each."""
    parts = residuals if residuals and isinstance(residuals[0], list) else [residuals]
    n = sum(len(p) for p in parts)
    if n < 4:
        return 0.0
    num = den = 0.0
    for part in parts:
        if len(part) < 2:
            continue
        mean = statistics.fmean(part)
        num += sum((part[i] - mean) * (part[i + 1] - mean) for i in range(len(part) - 1))
        den += sum((r - mean) ** 2 for r in part)
    if den <= 0:
        return 0.0
    rho = num / den
    rho += (1.0 + 3.0 * rho) / n  # E[r1] is about rho - (1 + 3 rho) / n for a short series
    return min(max(rho, 0.0), 0.99)


def theil_sen(xs: list, ys: list, robust: bool = False, rho: Optional[float] = None) -> tuple:
    """(slope, lo, hi): median of pairwise slopes and its 95 % interval.

    The interval is Sen's, from the Kendall variance of the pair ranks, which assumes independent points. With very
    few points the interval is the full range of pair slopes.

    `robust` is for an interval that a PASS rests on. Bucket floors of a persistent wander are positively
    autocorrelated, so the independent interval is too narrow and a leak can sit inside "no growth" bounds. The
    robust interval widens the Kendall spread by sqrt(n / n_eff) with n_eff = n (1 - rho) / (1 + rho) from the lag-1
    autocorrelation rho of the residuals (floor 3 points), and replaces 1.96 by the t quantile at n_eff - 2 degrees
    of freedom. `rho` is estimated once, from the residuals of the floors the pass rests on (`_evidence_rho`), and
    given to every bound it uses (a sub-segment's few points cannot estimate it); without it, it is estimated from
    the points given when there are at least 12. FAIL rules keep the plain interval: they need a lower bound, and
    widening it would hide real leaks under correlated noise (a sawtooth's floors, for one).
    """
    n = len(xs)
    if n < 2:
        return 0.0, 0.0, 0.0
    slopes = []
    for i in range(n - 1):
        for j in range(i + 1, n):
            dx = xs[j] - xs[i]
            if dx != 0:
                slopes.append((ys[j] - ys[i]) / dx)
    if not slopes:
        return 0.0, 0.0, 0.0
    slopes.sort()
    m = len(slopes)
    med = statistics.median(slopes)
    var = n * (n - 1) * (2 * n + 5) / 18.0
    c = 1.96 * math.sqrt(var)
    if robust and n >= 4:
        icpt = statistics.median(y - med * x for x, y in zip(xs, ys, strict=True))
        if rho is None:  # with fewer than 12 points it cannot be estimated; the t quantile still widens the interval
            rho = lag1_autocorrelation([y - (icpt + med * x) for x, y in zip(xs, ys, strict=True)]) if n >= 12 else 0.0
        n_eff = min(max(n * (1.0 - rho) / (1.0 + rho), 3.0), float(n))
        c *= math.sqrt(n / n_eff) * _t975(n_eff - 2.0) / 1.96
    lo_rank = int(math.floor((m - c) / 2.0))
    hi_rank = int(math.ceil((m + c) / 2.0))
    lo = slopes[max(lo_rank, 0)] if lo_rank < m else slopes[0]
    hi = slopes[min(hi_rank, m - 1)] if hi_rank >= 0 else slopes[-1]
    return med, min(lo, med), max(hi, med)


def change_point(values: list, min_side: int = 2) -> Optional[int]:
    """Index k that best splits `values` into two constant-mean segments
    (values[:k], values[k:]), each at least `min_side` long. None if too short."""
    n = len(values)
    if n < 2 * min_side:
        return None
    best_k, best = None, float("inf")
    pre = [0.0]
    pre2 = [0.0]
    for v in values:
        pre.append(pre[-1] + v)
        pre2.append(pre2[-1] + v * v)

    def sse(a: int, b: int) -> float:
        cnt = b - a
        s = pre[b] - pre[a]
        return (pre2[b] - pre2[a]) - s * s / cnt

    for k in range(min_side, n - min_side + 1):
        cost = sse(0, k) + sse(k, n)
        if cost < best:
            best, best_k = cost, k
    return best_k


# --------------------------------------------------------------------------
# Leaks
# --------------------------------------------------------------------------


@dataclass
class Limits:
    max_pct_per_h: float = 5.0
    max_mb_per_h: float = 50.0
    min_abs_mb_per_h: float = 10.0
    horizon_h: float = 24.0
    min_floors: int = 6

    def threshold(self, median_mb: float) -> float:
        """The slope (MB/h) above which growth is a leak: one number, the
        smallest of the absolute limit and the larger of the relative limit and
        the small-series floor."""
        return min(self.max_mb_per_h, max(self.max_pct_per_h / 100.0 * abs(median_mb), self.min_abs_mb_per_h))


@dataclass
class Growth:
    verdict: str  # pass | fail | inconclusive
    shape: str  # flat | linear | step | bounded | late_onset | irregular | short
    reason: str
    slope_mb_per_h: float = 0.0
    ci_lo: float = 0.0
    ci_hi: float = 0.0
    pct_per_h: float = 0.0
    r2: float = 0.0
    limit_mb_per_h: float = 0.0
    floors: int = 0
    hours_to_max: Optional[float] = None
    upper_mb_per_h: Optional[float] = None
    min_run_s: Optional[float] = None
    notes: list = field(default_factory=list)
    # The phase was too short to judge (too few floors, or shorter than min_phase_s): says so, but is not evidence
    # either way, so a run with another phase that was judged does not wait on it.
    too_short: bool = False

    def as_dict(self) -> dict:
        return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def floors(series: Series, warmup_s: float, bucket_s: float) -> Series:
    """Minimum per `bucket_s` bucket after `warmup_s`: the post-GC floor. A
    sawtooth shorter than the bucket drops out; a leak under it does not."""
    pts = sorted(series)
    if not pts:
        return []
    t0 = pts[0][0] + warmup_s
    buckets: dict = {}
    for t, v in pts:
        if t < t0:
            continue
        buckets.setdefault(int((t - t0) // bucket_s), []).append((t, v))
    out = []
    for idx in sorted(buckets):
        vals = [v for _, v in buckets[idx]]
        out.append((t0 + (idx + 0.5) * bucket_s, min(vals)))
    return out


def _r2(xs: list, ys: list, slope: float) -> float:
    if len(xs) < 3:
        return 0.0
    icpt = statistics.median(y - slope * x for x, y in zip(xs, ys, strict=True))
    mean = statistics.fmean(ys)
    tot = sum((y - mean) ** 2 for y in ys)
    res = sum((y - (icpt + slope * x)) ** 2 for x, y in zip(xs, ys, strict=True))
    return max(0.0, 1.0 - res / tot) if tot > 0 else 0.0


def _ts_h(pts: Series, robust: bool = False, rho: Optional[float] = None) -> tuple:
    """Theil-Sen over (t seconds, v), slope in per-hour."""
    xs = [t / HOUR for t, _ in pts]
    ys = [v for _, v in pts]
    return theil_sen(xs, ys, robust=robust, rho=rho)


def min_run_for(sigma: float, limit: float, bucket_s: float, warmup_s: float, min_floors: int) -> float:
    """Run length (s) at which a Theil-Sen slope has a 95 % half-width of half
    the limit, for residual noise `sigma` around the trend."""
    delta_h = bucket_s / HOUR
    for n in range(min_floors, 2000):
        sxx = n * (n * n - 1) / 12.0 * delta_h * delta_h
        if 1.96 * sigma / math.sqrt(sxx) <= limit / 2.0:
            return warmup_s + n * bucket_s
    return warmup_s + 2000 * bucket_s


def _parts(pts: Series) -> list:
    """Thirds of a segment, or halves when it has fewer than 9 floors."""
    n = len(pts)
    k = 3 if n >= 9 else 2
    size = n // k
    return [pts[i * size : (i + 1) * size if i < k - 1 else n] for i in range(k)]


def period_of(values: list, min_lag: int = 4, threshold: float = 0.8, min_swing: float = 0.0) -> Optional[int]:
    """Smallest lag (in floors) at which the series, once its straight-line trend is
    removed, repeats itself: a local maximum of the autocorrelation of at least
    `threshold`. None when it does not (a wander, a step or a curve decays
    smoothly and has no such peak)."""
    n = len(values)
    if n < min_lag + 15:
        return None
    xs = list(range(n))
    slope, _, _ = theil_sen([float(x) for x in xs], values)
    icpt = statistics.median(v - slope * x for x, v in zip(xs, values, strict=True))
    res = [v - (icpt + slope * x) for x, v in zip(xs, values, strict=True)]
    if max(res) - min(res) < min_swing:  # a straight line with rounding steps is not a cycle
        return None

    def acf(lag: int) -> float:
        a, b = res[: n - lag], res[lag:]
        den = math.sqrt(sum(x * x for x in a) * sum(x * x for x in b))
        return sum(x * y for x, y in zip(a, b, strict=True)) / den if den > 0 else 0.0

    top = n - 15
    r = {lag: acf(lag) for lag in range(1, top + 2)}
    for lag in range(min_lag, top + 1):
        if r[lag] >= threshold and r[lag] > r[lag - 1] and r[lag] >= r[lag + 1]:
            return lag
    return None


def has_reset(values: list) -> bool:
    """A flush: one floor-to-floor drop that is both a sizeable share of the level
    and many times any ordinary step, so a cycle longer than the run's window
    (which no autocorrelation can see) is still named as a cycle."""
    if len(values) < 3:
        return False
    diffs = [b - a for a, b in zip(values, values[1:], strict=False)]
    typical = statistics.median(abs(d) for d in diffs)
    level = abs(statistics.median(values))
    return any(-d >= max(0.15 * level, 8.0 * typical) for d in diffs)


def _block_means(values: list, size: int = 6) -> list:
    """Means of consecutive blocks of floors (30 minutes at the defaults): what a slow cycle does, without the
    floor-to-floor noise of a fast sawtooth or a wander."""
    blocks = [values[i : i + size] for i in range(0, len(values) - size + 1, size)]
    return [statistics.fmean(b) for b in blocks] or [statistics.fmean(values)]


def swings(values: list) -> tuple:
    """(largest rise, largest fall) between any two floors, earlier to later."""
    low = high = values[0]
    up = down = 0.0
    for v in values[1:]:
        up = max(up, v - low)
        down = max(down, high - v)
        low, high = min(low, v), max(high, v)
    return up, down


def _evidence_segments(fl: Series, shape: str, seg1: Series, seg2: Series, judged: Series) -> list:
    """The stretches of floors a PASS rests on: both sides of a `step`, the last third of a `bounded` phase, the whole
    phase (and the judged segment inside it) otherwise."""
    if shape == "step":
        return [seg1, seg2]
    if shape == "bounded":
        return [fl[-max(len(fl) // 3, 2) :]]
    return [fl] if judged is fl or len(judged) == len(fl) else [fl, judged]


def _evidence_rho(segments: list) -> float:
    """The lag-1 autocorrelation of the floors the pass rests on, estimated once, from their residuals about each
    segment's own straight line (a step, or a cache filling before its last third, is not noise and is not in them).
    A segment of fewer than MIN_PASS_FLOORS floors cannot support a pass, so it is not estimated here."""
    parts = []
    for seg in segments:
        if len(seg) < MIN_PASS_FLOORS:
            continue
        sl, _, _ = _ts_h(seg)
        ic = statistics.median(v - sl * t / HOUR for t, v in seg)
        parts.append([v - (ic + sl * t / HOUR) for t, v in seg])
    return lag1_autocorrelation(parts) if parts else 0.0


def growth(
    series: Series,
    *,
    warmup_s: float = 900.0,
    bucket_s: float = 300.0,
    limits: Optional[Limits] = None,
    memory_max_mb: Optional[float] = None,
    min_phase_s: float = 0.0,
    phase_s: Optional[float] = None,
) -> Growth:
    """Is this memory series a leak? One phase at a time.

    1. Floors: the minimum per bucket after warm-up.
    2. Slope: Theil-Sen over the floors, with a 95 % interval. r2 is reported,
       never used to decide.
    3. Shape from the best single change point, in this order: `step` (one jump
       explains the growth, both sides under the limit: pass), `bounded` (the
       tail-third is at most a quarter of the head-third and under the limit:
       pass), `late_onset` (flat, then grows: judged on the second segment),
       `linear` (both sides alike: judged on the whole phase), else `irregular`
       (judged on the second segment).
    4. Fail only when the judged slope's lower bound is above 0 and it breaks a
       limit (MB/h, %/h above a small-series floor, or hours to `memory.max`),
       and it is still above half the limit in each third (each half under 9
       floors), and it is not decelerating, and (irregular) the whole-phase
       slope is above half the limit.
    5. A slope that is above a limit but fails one of those, or whose last six
       floors are above the limit with a positive lower bound, is
       `inconclusive (still growing: run longer)`, never a pass.
    """
    lim = limits or Limits()
    fl = floors(series, warmup_s, bucket_s)
    n = len(fl)
    # The phase's own length (its start and end marks), not first to last sample: a 6 h phase is 6 h.
    span = (
        phase_s if phase_s is not None else (max(t for t, _ in series) - min(t for t, _ in series) if series else 0.0)
    )
    if n < lim.min_floors:
        # Too few floors in a phase shorter than min_phase_s is a short phase. In a phase long enough to judge it means
        # the series stopped being sampled, which is not waved off.
        return Growth(
            "inconclusive",
            "short",
            f"{n} floors after {warmup_s:.0f} s warm-up; need {lim.min_floors}. "
            f"Minimum run {warmup_s + lim.min_floors * bucket_s:.0f} s at this warm-up and bucket",
            floors=n,
            min_run_s=warmup_s + lim.min_floors * bucket_s,
            too_short=bool(min_phase_s) and span < min_phase_s,
        )
    vals = [v for _, v in fl]
    med = statistics.median(vals)
    limit = lim.threshold(med)
    slope, lo, hi = _ts_h(fl)
    hours = [t / HOUR for t, _ in fl]
    result = Growth(
        "pass",
        "flat",
        "",
        slope,
        lo,
        hi,
        pct_per_h=(slope / med * 100.0) if med else 0.0,
        r2=_r2(hours, vals, slope),
        limit_mb_per_h=limit,
        floors=n,
    )
    resid = statistics.pstdev([v - (slope * x) for x, v in zip(hours, vals, strict=True)]) if n > 2 else 0.0
    result.min_run_s = min_run_for(resid, limit, bucket_s, warmup_s, lim.min_floors)

    def breaks(s: float, last: float) -> tuple:
        if s > lim.max_mb_per_h:
            return True, "mb_per_h"
        if s > lim.max_pct_per_h / 100.0 * abs(med) and s > lim.min_abs_mb_per_h:
            return True, "pct_per_h"
        if memory_max_mb and s > 0 and (memory_max_mb - last) / s < lim.horizon_h:
            return True, "time_to_max"
        return False, ""

    period = period_of(vals, min_swing=2.0 * limit * bucket_s / HOUR)
    cycle_fit = None  # the cycle means and their times, when there were cycles enough to fit
    if period:
        cycles = n // period
        if cycles < 3:
            result.shape = "periodic"
            result.verdict = "inconclusive"
            result.reason = (
                f"periodic (about {period * bucket_s / 60:.0f} min per cycle): raise bucket_s to the period and "
                f"run at least 3 cycles ({3 * period * bucket_s / 3600:.1f} h); {cycles} cycle(s) seen"
            )
            result.min_run_s = warmup_s + 3 * period * bucket_s
            return result
        # Cycle means are a handful of points: with fewer than MIN_FAIL_CYCLES the interval of their slope is just the
        # smallest pairwise slope, so a healthy cycle whose amplitude varies can look like growth. Fewer cycles do
        # not fail here; the ordinary rules below judge the phase.
        tail = vals[n - cycles * period :]
        means = [statistics.fmean(tail[i * period : (i + 1) * period]) for i in range(cycles)]
        cs, clo, _ = theil_sen([float(i * period * bucket_s / HOUR) for i in range(cycles)], means)
        cycle_fit = ([float(i * period * bucket_s / HOUR) for i in range(cycles)], means)
        if cycles >= MIN_FAIL_CYCLES and breaks(cs, vals[-1])[0] and clo > limit:
            result.shape = "periodic"
            result.slope_mb_per_h, result.ci_lo = cs, clo
            result.verdict = "fail"
            result.reason = (
                f"periodic: cycle means grow {cs:.1f} MB/h over {cycles} cycles of {period * bucket_s / 60:.0f} min"
            )
            return result
        result.notes.append(f"periodic ({period * bucket_s / 60:.0f} min); cycle means not judged or flat enough")

    if has_reset(vals):
        result.shape = "periodic"
        result.verdict = "inconclusive"
        result.reason = (
            "periodic: the series drops back (a flush or eviction) and fewer than 3 cycles are visible; "
            "raise bucket_s to the period and run at least 3 cycles"
        )
        return result

    k = change_point(vals)
    shape = "linear"
    judged = fl
    seg1 = fl[:k] if k else fl
    seg2 = fl[k:] if k else fl
    if k:
        s1 = _ts_h(seg1)[0]
        s2 = _ts_h(seg2)[0]
        jump = statistics.fmean(v for _, v in seg2) - statistics.fmean(v for _, v in seg1)
        rise = max(slope * (hours[-1] - hours[0]), 0.0)
        head = _ts_h(fl[: max(n // 3, 2)])[0]
        tail = _ts_h(fl[-max(n // 3, 2) :])[0]
        if jump > 0 and jump >= 0.8 * rise and s1 < limit and s2 < limit:
            shape = "step"
        elif head > 0 and tail <= head / 4.0 and tail < limit:
            shape = "bounded"
        elif abs(s1) < limit / 4.0 and s2 > limit:
            shape, judged = "late_onset", seg2
        elif abs(s1 - s2) < limit:
            shape = "linear"
        else:
            shape, judged = "irregular", seg2
    result.shape = shape

    jslope, jlo, jhi = _ts_h(judged) if len(judged) >= 2 else (0.0, 0.0, 0.0)
    result.slope_mb_per_h, result.ci_lo, result.ci_hi = jslope, jlo, jhi
    result.pct_per_h = (jslope / med * 100.0) if med else 0.0
    last = vals[-1]
    if jslope > 0 and memory_max_mb:
        result.hours_to_max = max((memory_max_mb - last) / jslope, 0.0)

    still = "inconclusive (still growing: run longer)"
    broke, which = breaks(jslope, last)
    if shape in ("step", "bounded") or not broke:
        tail6 = fl[-6:]
        ts, tlo, _ = _ts_h(tail6)
        if ts > limit and tlo > 0:
            result.verdict, result.reason = "inconclusive", f"{still}: last 6 floors grow {ts:.1f} MB/h"
            return result
        if shape != "step" and breaks(slope, last)[0] and lo > 0:
            result.verdict = "inconclusive"
            result.reason = f"{still}: the whole phase grows {slope:.1f} MB/h but the {shape} segment judged does not"
            return result
        # A pass says "no leak" and needs evidence across the cycle. A series that has risen and fallen by more than the
        # limit allows over the whole phase may be a cycle longer than the run: two periods are needed to say so.
        up, down = swings(_block_means(vals))
        span_h = hours[-1] - hours[0]
        if min(up, down) > limit * span_h:
            result.shape = "periodic"
            result.verdict = "inconclusive"
            result.reason = (
                f"inconclusive (periodic: the floors rose {up:.0f} MB and fell {down:.0f} MB, more than the "
                f"{limit * span_h:.0f} MB the limit allows over {span_h:.1f} h): run at least 2 periods, "
                "raise bucket_s or the duration"
            )
            return result
        # a pass needs a phase long enough to say it. Fails above still fire on a short phase; a pass does not.
        judged_s = span
        if min_phase_s and judged_s < min_phase_s:
            result.verdict = "inconclusive"
            result.too_short = True
            result.reason = (
                f"inconclusive (short phase: {judged_s / 3600:.1f} h judged, "
                f"a leak verdict needs {min_phase_s / 3600:.1f} h)"
            )
            return result
        # a pass is a claim of "no leak" and needs positive evidence: the 95 % upper bound of the growth, not just
        # its estimate, below every limit. No fail rule firing is not evidence. The whole phase is tried first; a
        # `step` or `bounded` shape may instead rest on the stretches it names (the two sides of the step, the last
        # third), each of at least MIN_PASS_FLOORS floors, so a step early in the phase is not a growth.
        tried = []
        accepted = False
        for stretch in ["whole"] + ([shape] if shape in ("step", "bounded") else []):
            evidence = _evidence_segments(fl, stretch, seg1, seg2, judged)
            if n < MIN_PASS_FLOORS or min(len(e) for e in evidence) < MIN_PASS_FLOORS:
                tried.append((None, f"{[len(e) for e in evidence]} floors in the {stretch} evidence"))
                continue
            rho_phase = _evidence_rho(evidence)
            if stretch == "step":
                uppers = [_ts_h(seg1, robust=True, rho=rho_phase)[2], _ts_h(seg2, robust=True, rho=rho_phase)[2]]
            elif stretch == "bounded":
                uppers = [_ts_h(fl[-max(n // 3, 2) :], robust=True, rho=rho_phase)[2]]
            else:
                uppers = [_ts_h(fl, robust=True, rho=rho_phase)[2], _ts_h(judged, robust=True, rho=rho_phase)[2]]
            if cycle_fit is not None:
                uppers.append(theil_sen(*cycle_fit, robust=True, rho=rho_phase)[2])
            upper = max(uppers)
            slow_to_max = memory_max_mb and upper > 0 and (memory_max_mb - last) / upper < lim.horizon_h
            tried.append((upper, f"upper bound {upper:.1f} MB/h on the {stretch} evidence"))
            if upper < limit and not slow_to_max:
                result.upper_mb_per_h = upper
                accepted = True
                break
        if not accepted:
            bounds = [u for u, _ in tried if u is not None]
            if bounds:
                result.upper_mb_per_h = min(bounds)
            result.verdict = "inconclusive"
            result.reason = (
                f"inconclusive (insufficient evidence: {'; '.join(t for _, t in tried)}, "
                f"not under the {limit:.1f} MB/h limit, with at least {MIN_PASS_FLOORS} floors in every stretch; "
                "noise or cycles): run longer or raise bucket_s"
            )
            return result
        result.reason = (
            f"shape {shape}; slope {jslope:.1f} MB/h under the {limit:.1f} MB/h limit"
            if not broke
            else f"shape {shape}, reported not failed"
        )
        if shape in ("step", "bounded"):
            result.reason = f"shape {shape}: reported, not a leak"
        return result

    # The slope breaks a limit. Decide fail or still-growing.
    third = max(n // 3, 2)
    head = _ts_h(fl[:third])[0]
    tail = _ts_h(fl[-third:])[0]
    if tail <= head / 2.0:
        result.verdict, result.reason = (
            "inconclusive",
            f"{still}: decelerating (tail {tail:.1f} vs head {head:.1f} MB/h)",
        )
        return result
    floor_lo = 0.0 if which == "time_to_max" else limit
    if jlo <= floor_lo:
        result.verdict, result.reason = (
            "inconclusive",
            f"{still}: 95% lower bound {jlo:.1f} is not above {floor_lo:.1f}",
        )
        return result
    if shape == "irregular" and slope <= limit / 2.0:
        result.verdict, result.reason = "inconclusive", f"{still}: irregular, whole-phase slope {slope:.1f} MB/h"
        return result
    if len(judged) < lim.min_floors:
        result.verdict, result.reason = "inconclusive", f"{still}: only {len(judged)} floors in the growing segment"
        return result
    parts = _parts(judged)
    if which == "time_to_max":
        ok = all(len(p) >= 2 and _ts_h(p)[0] > 0 and _ts_h(p)[1] > 0 for p in parts)
    else:
        ok = all(len(p) >= 2 and _ts_h(p)[0] > limit / 2.0 for p in parts)
    if not ok:
        result.verdict, result.reason = "inconclusive", f"{still}: slope not sustained across the segment"
        return result
    result.verdict = "fail"
    result.reason = (
        f"{shape}: {jslope:.1f} MB/h ({result.pct_per_h:.1f} %/h) breaks {which}; 95% interval [{jlo:.1f}, {jhi:.1f}]"
    )
    return result


def instance_rate(points: Series, floor_s: float = 150.0) -> Optional[float]:
    """MB/h over the second half of one worker instance's life, from floors of
    `floor_s`, so start-up growth is not counted. None when too short."""
    pts = sorted(points)
    if len(pts) < 4:
        return None
    t0, t1 = pts[0][0], pts[-1][0]
    half = [(t, v) for t, v in pts if t >= t0 + (t1 - t0) / 2.0]
    fl = floors(half, 0.0, floor_s)
    if len(fl) < 2:
        return None
    return _ts_h(fl)[0]


def _pooled(
    instances: dict,
    *,
    limits: Optional[Limits] = None,
    task_scoped: bool = False,
    min_instances: int = 5,
    floor_s: float = 150.0,
    min_phase_s: float = 0.0,  # applied by pooled_workers
) -> Growth:
    """A service whose workers are replaced faster than `growth` can see one.

    Each instance gives a rate over the second half of its life. The service
    fails when there are at least `min_instances`, the median rate breaks the
    limit and at least 80 % of the rates are above 0. A task-scoped service
    (declared in the thresholds file) is judged on the trend of its instances'
    end values instead, since each instance legitimately grows while it works.
    """
    lim = limits or Limits()
    ends = []
    rates = []
    for pts in instances.values():
        pts = sorted(pts)
        if not pts:
            continue
        ends.append((pts[0][0], pts[-1][1]))
        r = instance_rate(pts, floor_s)
        if r is not None:
            rates.append(r)
    count = len(ends)
    if count < min_instances:
        return Growth("inconclusive", "pooled", f"{count} instances, need {min_instances} to pool", floors=count)
    med_val = statistics.median(v for _, v in ends)
    limit = lim.threshold(med_val)
    if task_scoped:
        s, lo, hi = _ts_h(sorted(ends))
        fails = s > limit and lo > 0
        upper = _ts_h(sorted(ends), robust=True)[2]
        verdict = "fail" if fails else ("pass" if upper < limit else "inconclusive")
        return Growth(
            verdict,
            "task_scoped",
            f"end values of {count} instances trend {s:.1f} MB/h (limit {limit:.1f}; upper bound {upper:.1f})"
            + ("" if verdict != "inconclusive" else ": insufficient evidence"),
            s,
            lo,
            hi,
            limit_mb_per_h=limit,
            floors=count,
        )
    if len(rates) < min_instances:
        return Growth("inconclusive", "pooled", f"{len(rates)} instances lived long enough to rate", floors=count)
    med = statistics.median(rates)
    positive = sum(1 for r in rates if r > 0) / len(rates)
    broke = med > lim.max_mb_per_h or (med > lim.max_pct_per_h / 100.0 * abs(med_val) and med > lim.min_abs_mb_per_h)
    # a pass needs the 95 % upper bound of the median rate under the limit: the order statistic that the
    # binomial interval of a median gives (here at rank ceil(n/2 + 0.98 sqrt(n))).
    ordered = sorted(rates)
    upper = ordered[min(len(ordered), math.ceil(len(ordered) / 2.0 + 0.98 * math.sqrt(len(ordered)))) - 1]
    if broke and positive >= 0.8:
        verdict = "fail"
    elif upper < limit:
        verdict = "pass"
    else:
        verdict = "inconclusive"
    return Growth(
        verdict,
        "pooled",
        f"median rate {med:.1f} MB/h over {len(rates)} instances; {positive:.0%} positive (limit {limit:.1f}; "
        f"upper bound {upper:.1f})" + (": insufficient evidence" if verdict == "inconclusive" else ""),
        med,
        min(rates),
        max(rates),
        pct_per_h=(med / med_val * 100.0) if med_val else 0.0,
        limit_mb_per_h=limit,
        floors=count,
    )


def pooled_workers(instances: dict, *, min_phase_s: float = 0.0, phase_s: Optional[float] = None, **kw) -> Growth:
    """`_pooled`, with a pass needs a run of at least `min_phase_s`; a fail does not."""
    result = _pooled(instances, min_phase_s=min_phase_s, **kw)
    if result.verdict == "pass" and min_phase_s:
        times = [t for pts in instances.values() for t, _ in pts]
        span = phase_s if phase_s is not None else ((max(times) - min(times)) if times else 0.0)
        if span < min_phase_s:
            result.verdict = "inconclusive"
            result.reason = (
                f"inconclusive (short phase: {span / 3600:.1f} h of workers judged, a leak verdict needs "
                f"{min_phase_s / 3600:.1f} h)"
            )
    return result


# --------------------------------------------------------------------------
# Spikes
# --------------------------------------------------------------------------


@dataclass
class Spike:
    t_start: float
    t_end: float
    peak: float
    baseline: float
    samples: int

    @property
    def duration_s(self) -> float:
        return self.t_end - self.t_start


@dataclass
class LevelShift:
    t: float
    before: float
    after: float


def spikes(
    series: Series,
    *,
    window_s: float = 600.0,
    k: float = 6.0,
    abs_floor: float,
    rel_floor: float = 0.25,
    min_s: float = 15.0,
    min_baseline: int = 12,
) -> list:
    """Bursts above a robust baseline, and level shifts.

    threshold = median + max(k * 1.4826 * MAD, abs_floor, rel_floor * median),
    over the preceding `window_s`. The baseline is frozen while inside a burst
    (a burst does not raise its own threshold), so its length is reported
    correctly. Above `2 * window_s` it is a `LevelShift` and the baseline is
    re-seeded at the new level. Spikes are observations; the verdict never
    fails on one (the ceilings in soak_report are what fail).
    """
    pts = sorted(series)
    step = _step(pts)
    out: list = []
    buf: deque = deque()
    in_spike = False
    frozen_thr = frozen_med = 0.0
    start_t = last_above_t = 0.0
    peak = 0.0
    count = 0
    for t, v in pts:
        while buf and buf[0][0] < t - window_s:
            buf.popleft()
        if in_spike:
            if v > frozen_thr:
                count += 1
                peak = max(peak, v)
                last_above_t = t
                if t - start_t > 2 * window_s:
                    out.append(LevelShift(start_t, frozen_med, v))
                    buf.clear()
                    buf.append((t, v))
                    in_spike = False
                continue
            if count * step >= min_s:
                out.append(Spike(start_t, last_above_t, peak, frozen_med, count))
            in_spike = False
        if len(buf) >= min_baseline:
            vals = [x for _, x in buf]
            med = statistics.median(vals)
            mad = statistics.median(abs(x - med) for x in vals)
            thr = med + max(k * 1.4826 * mad, abs_floor, rel_floor * abs(med))
            if v > thr:
                in_spike = True
                frozen_thr, frozen_med = thr, med
                start_t = last_above_t = t
                peak, count = v, 1
                continue
        buf.append((t, v))
    if in_spike:
        if count * step >= min_s:
            out.append(Spike(start_t, last_above_t, peak, frozen_med, count))
    return out


def _step(pts: Series) -> float:
    if len(pts) < 2:
        return 1.0
    return max((pts[-1][0] - pts[0][0]) / (len(pts) - 1), 1e-9)


# --------------------------------------------------------------------------
# CPU rates from cumulative counters
# --------------------------------------------------------------------------


def cpu_rates(rows: Iterable[dict], interval_s: float, gap_factor: float = 3.0) -> tuple:
    """Per-interval CPU % from one process's cumulative `cpu_s`.

    Every interval comes from the monotonic clock (`mono_ns`). An interval is
    dropped, and reported, when the wall clock disagrees with it (a clock jump:
    `docker` VM resync after a host sleep), when it is longer than `gap_factor`
    intervals (a gap), or when the counter went backwards. Returns
    `(points [(t, pct)], dropped [(t, reason)])`.
    """
    pts: list = []
    dropped: list = []
    prev = None
    for row in sorted(rows, key=lambda r: r["mono_ns"]):
        if prev is not None:
            dm = (row["mono_ns"] - prev["mono_ns"]) / 1e9
            dw = row["t"] - prev["t"]
            dc = row["cpu_s"] - prev["cpu_s"]
            if dm <= 0:
                dropped.append((row["t"], "mono_reset"))
            elif abs(dw - dm) > max(1.0, 0.5 * dm):
                dropped.append((row["t"], "clock_jump"))
            elif dm > gap_factor * interval_s:
                dropped.append((row["t"], "gap"))
            elif dc < 0:
                dropped.append((row["t"], "counter_reset"))
            else:
                pts.append((row["t"], dc / dm * 100.0))
        prev = row
    return pts, dropped
