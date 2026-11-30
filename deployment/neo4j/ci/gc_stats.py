"""Pauses of a JVM ``-Xlog:gc:file=...:uptime,tags`` log inside a window of JVM uptime, and the gate on them (QA-N1a-46).

    python3 -I gc_stats.py <gc.log> <from s> <to s> [--max-full N] [--max-share-permille N] [--full-recovers-to-permille N]

Prints ``GC window=<s>s pauses=<n> share=<x>% p50=.. p99=.. max=.. full=<n> full_after_max=<M>M heap_after_max=<M>M of <M>M``. ``full`` counts
ORGANIC Full GCs: G1 giving up on concurrent and young collections. Full GCs someone asked for (jcmd GC.run, a class histogram) are not counted.
Exits 1 when: the window has more organic Full GCs than --max-full; GC time takes more of the window than --max-share-permille; or an organic
Full GC left the heap more than --full-recovers-to-permille full. The last is the heap rule's own premise (live set <= 75 % of the heap) applied to
the moment of pressure: a Full GC that recovers to under 75 % is G1's designed fallback under a deliberate load; one that recovers to
almost nothing freed is the thrash that ends in OutOfMemoryError (a suite-aged store showed 17-18 of them, each back at 1277 of 1280 MiB).
"""

from __future__ import annotations

import re
import sys

WINDOW_S = 10.0
PAUSE = re.compile(r"^\[(\d+\.\d+)s\].*GC\(\d+\) (Pause [^(]*(?:\([^)]*\))?(?: \([^)]*\))?).*?(\d+)M->(\d+)M\((\d+)M\) (\d+\.\d+)ms")


def stats(lines: list[str], start: float, end: float) -> dict[str, float]:
    rows = []
    for line in lines:
        m = PAUSE.search(line)
        if m and start <= float(m.group(1)) <= end:
            rows.append((float(m.group(1)), m.group(2).strip(), int(m.group(4)), int(m.group(5)), float(m.group(6))))
    span = max(end - start, 1e-9)
    ms = sorted(r[4] for r in rows)
    organic = [r for r in rows if "Pause Full" in r[1] and "Diagnostic Command" not in r[1] and "Heap Inspection" not in r[1]]
    if not rows:
        return {"pauses": 0, "span": span, "share_permille": 0.0, "full": 0, "full_after_max": 0, "worst_share_permille": 0.0, "after_median": 0, "worst_after_median": 0, "p50": 0.0, "p99": 0.0, "max": 0.0, "after_max": 0, "heap": 0}
    # Worst sliding WINDOW_S-second window: a burst is not diluted by a long quiet window (QA-N1a-55).
    times = [r[0] for r in rows]
    worst, lo, acc = 0.0, 0, 0.0
    for hi, r in enumerate(rows):
        acc += r[4]
        while times[hi] - times[lo] > WINDOW_S:
            acc -= rows[lo][4]
            lo += 1
        worst = max(worst, acc / min(WINDOW_S, span))
    # Heap after the young and mixed collections: the live set the collector could not free in normal operation.
    normal_rows = [r for r in rows if "Pause Young" in r[1] or "Mixed" in r[1]]
    worst_median = 0
    for r in normal_rows:  # the same 10 s windows: the median heap after a collection in the worst of them (a burst cannot hide in a long window)
        w = sorted(x[2] for x in normal_rows if r[0] <= x[0] <= r[0] + WINDOW_S)
        if len(w) >= 5:
            worst_median = max(worst_median, w[len(w) // 2])
    normal = sorted(r[2] for r in rows if "Pause Young" in r[1] or "Mixed" in r[1])
    after_median = normal[len(normal) // 2] if normal else 0
    q = lambda f: ms[min(len(ms) - 1, int(f * len(ms)))]  # noqa: E731
    return {
        "pauses": len(rows),
        "span": span,
        "share_permille": sum(ms) / span,  # ms over s = permille
        "worst_share_permille": worst,
        "after_median": after_median,
        "worst_after_median": worst_median,
        "full": len(organic),
        "full_after_max": max((r[2] for r in organic), default=0),
        "p50": q(0.5),
        "p99": q(0.99),
        "max": ms[-1],
        "after_max": max(r[2] for r in rows),
        "heap": rows[-1][3],
    }


def main(argv: list[str]) -> int:
    path, start, end = argv[1], float(argv[2]), float(argv[3])
    max_full = int(argv[argv.index("--max-full") + 1]) if "--max-full" in argv else None
    max_share = int(argv[argv.index("--max-share-permille") + 1]) if "--max-share-permille" in argv else None
    with open(path, errors="replace", encoding="utf-8") as fh:
        s = stats(fh.read().splitlines(), start, end)
    print(
        f"GC window={s['span']:.0f}s pauses={s['pauses']} share={s['share_permille'] / 10:.2f}% worst{WINDOW_S:.0f}s={s['worst_share_permille'] / 10:.2f}% after_median={s['after_median']}M worst10s_after_median={s['worst_after_median']}M p50={s['p50']:.1f}ms p99={s['p99']:.1f}ms "
        f"max={s['max']:.1f}ms full={s['full']} full_after_max={s['full_after_max']}M heap_after_max={s['after_max']}M of {s['heap']}M"
    )
    recover = int(argv[argv.index("--full-recovers-to-permille") + 1]) if "--full-recovers-to-permille" in argv else None
    worst_max = int(argv[argv.index("--max-worst-window-permille") + 1]) if "--max-worst-window-permille" in argv else None
    median_max = int(argv[argv.index("--after-median-permille") + 1]) if "--after-median-permille" in argv else None
    wmedian_max = int(argv[argv.index("--worst-window-after-median-permille") + 1]) if "--worst-window-after-median-permille" in argv else None
    bad = (
        (wmedian_max is not None and s["heap"] and s["worst_after_median"] * 1000 > wmedian_max * s["heap"])
        or
        (worst_max is not None and s["worst_share_permille"] > worst_max)
        or (median_max is not None and s["heap"] and s["after_median"] * 1000 > median_max * s["heap"])
        or
        (max_full is not None and s["full"] > max_full)
        or (max_share is not None and s["share_permille"] > max_share)
        or (recover is not None and s["heap"] and s["full_after_max"] * 1000 > recover * s["heap"])
    )
    return 1 if bad or not s["pauses"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
