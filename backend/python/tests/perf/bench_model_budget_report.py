"""Figures, tables and pictures from the runs of ``bench_model_budget_priority.py``.

    python tests/perf/bench_model_budget_report.py DIR      # DIR/<situation>/<version>/<round>/ holds one run each

Writes ``rounds.csv`` (every figure of every run), ``summary.csv`` and ``summary.md`` (median, lowest and highest round per version),
``timeline-<situation>-<version>.csv`` (per 5 s: requests per class, refusals, share of the limit) and, where matplotlib is
installed, one picture per time line. A difference is called real only when the two versions' rounds do not overlap.
"""

from __future__ import annotations

import collections
import csv
import json
import statistics
import sys
from pathlib import Path

ROOM, WARM, BIN = 140, 60, 5
BURSTS = ((120, 180), (300, 360))
TITLES = {"known": "Known limit", "unknown": "Unknown limit", "queue": "Server that queues", "burst": "Bursts of chat (shaded) during a sync, unknown limit",
          "backlog": "1,520 files at once"}  # fmt: skip
VERSIONS = {"main": "before", "adaptive": "more calls at once, no order", "priority": "chat first, then indexing, then classification"}
CLASSES = ("query", "index", "classify")
LOWER_IS_BETTER = {"chat p50 s", "chat p95 s", "chat refused", "search p95 s", "429s", "429s to chat", "429s of the embedding model", "classify files failed", "longest classify gap s",
                   "minutes to classify all", "classify lateness p50 min", "classify lateness p95 min",
                   "indexing steps back s", "classify steps back s", "indexing back s", "classify back s"}  # fmt: skip
INFORMATIVE = {"requests a minute served"}


def quantile(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))] if xs else float("nan")


def load(run: Path) -> dict:
    meta = json.loads((run / "run.json").read_text())
    data = {p.stem: json.loads(p.read_text()) for p in run.glob("*.json") if p.stem != "run"}
    t0 = meta["start"]
    data["indexing"] = [data[k] for k in sorted(data) if k.startswith("indexing")]
    calls = [(t - t0, *rest) for t, *rest in data["provider"]]
    data["provider"] = [c for c in calls if c[1] not in ("embed", "search")]
    data["embedded"] = [c for c in calls if c[1] in ("embed", "search")]
    data["search"] = [(t - t0, *rest) for t, *rest in data.get("search", [])]
    data["chat"] = [(t - t0, *rest) for t, *rest in data["chat"]]
    data["indexed"] = sorted(t - t0 for d in data["indexing"] for t in d["indexed"])
    data["classified"] = sorted((t - t0, t - came) for d in data["indexing"] for t, came in d["classified"])
    data["failed"] = [t - t0 for d in data["indexing"] for t in d["failed"]]
    data["end"] = max(t for t, *_ in data["provider"])
    return {**data, **meta}


def steps(times: list[float], burst: tuple[int, int]) -> tuple[float, float]:
    """Seconds until a class sends at most half of what it sent before the burst (over 10 s), and until it is back at 80 %."""
    a, b = burst

    def rate(x: float, y: float) -> float:
        return sum(x <= t < y for t in times) / (y - x)

    before = rate(a - 40, a)
    down = next((s for s in range(0, b - a - 9) if rate(a + s, a + s + 10) <= before / 2), None)
    up = next((s for s in range(0, 120) if rate(b + s, b + s + 10) >= before * 0.8), None)
    return (b - a if down is None else down), (120 if up is None else up)


def figures(d: dict) -> dict[str, float]:
    backlog = d["situation"] == "backlog"
    lo, hi = (0, d["end"]) if backlog else (WARM, d["end"])
    minutes = (hi - lo) / 60
    chat = [c for c in d["chat"] if lo <= c[0] < hi - 30]  # the provider stops at the end: a later question may be cut off
    ok = [c[1] for c in chat if c[3] == "ok"]
    found = [c[1] for c in d["search"] if lo <= c[0] < hi and c[3] == "ok"]
    sent = [p for p in d["provider"] if lo <= p[0] < hi]
    done = [t for t, _ in d["classified"] if lo <= t < hi]
    gaps = [b - a for a, b in zip([lo, *done], [*done, hi], strict=True)]
    f = {
        "chat p50 s": quantile(ok, 0.5), "chat p95 s": quantile(ok, 0.95), "chat refused": len(chat) - len(ok),
        "search p95 s": quantile(found, 0.95),
        "429s": sum(p[2] == 429 for p in sent), "429s to chat": sum(p[2] == 429 and p[1] == "query" for p in sent),
        "429s of the embedding model": sum(p[2] == 429 for p in d["embedded"] if lo <= p[0] < hi),
        "classified a minute": len(done) / minutes, "classify files failed": len(d["failed"]),
        "longest classify gap s": max(gaps), "requests a minute served": sum(p[2] == 200 for p in sent) / minutes,
    }
    if backlog:
        late = [x / 60 for _, x in d["classified"]]
        f |= {"minutes to classify all": d["classified"][-1][0] / 60, "classify lateness p50 min": quantile(late, 0.5),
              "classify lateness p95 min": quantile(late, 0.95)}  # fmt: skip
    else:
        f["indexed a minute"] = sum(lo <= t < hi for t in d["indexed"]) / minutes
    if d["situation"] == "burst":
        for who, name in (("index", "indexing"), ("classify", "classify")):
            pairs = [steps([p[0] for p in d["provider"] if p[1] == who], b) for b in BURSTS]
            f[f"{name} steps back s"] = statistics.mean(p[0] for p in pairs)
            f[f"{name} back s"] = statistics.mean(p[1] for p in pairs)
    return f


def verdict(name: str, base: list[float], ours: list[float]) -> str:
    if name in INFORMATIVE or min(ours) <= max(base) and min(base) <= max(ours):
        return "same"
    return "better" if (statistics.median(ours) < statistics.median(base)) == (name in LOWER_IS_BETTER) else "worse"


def timeline(d: dict, path: Path, title: str) -> None:
    backlog = d["situation"] == "backlog"
    end, width = d["end"], 60 if backlog else BIN
    rows = []
    for a in range(0, int(end), width):
        here = [p for p in d["provider"] if a <= p[0] < a + width]
        ok = {c: sum(p[1] == c and p[2] == 200 for p in here) for c in CLASSES}
        last_minute = sum(a + width - 60 <= p[0] < a + width and p[2] == 200 for p in d["provider"])
        rows.append([a, *ok.values(), sum(p[2] == 429 for p in here), None if backlog or d["situation"] == "queue" else round(100 * last_minute / ROOM)])
    with path.with_suffix(".csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["second", "chat_calls", "indexing_calls", "classify_calls", "refused_429", "percent_of_limit_last_minute"])
        w.writerows(rows)
    try:
        import matplotlib as mpl

        mpl.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    colours = {"query": "#2a78d6", "index": "#1baf7a", "classify": "#eda100"}
    names = {"query": "chat", "index": "indexing", "classify": "classification"}
    fig, axes = plt.subplots(4, 1, figsize=(10, 6.4), sharex=True, gridspec_kw={"height_ratios": [1, 1, 1, 0.7], "hspace": 0.28})
    fig.patch.set_facecolor("white")
    x = [r[0] for r in rows]
    top = max(12, *(max(r[1:4]) for r in rows)) * 1.1
    for ax, (i, c) in zip(axes, enumerate(CLASSES, 1), strict=False):
        ax.bar(x, [r[i] for r in rows], width=width * 0.86, align="edge", color=colours[c], linewidth=0)
        ax.set_ylim(0, top)
        ax.set_title(f"{names[c]}: calls served per {width} s", loc="left", fontsize=10, color="#0b0b0b")
    axes[3].bar(x, [r[4] for r in rows], width=width * 0.86, align="edge", color="#d03b3b", linewidth=0)
    axes[3].set_title(f"refused by the provider (429) per {width} s", loc="left", fontsize=10, color="#0b0b0b")
    axes[3].set_ylim(0, max(top, *(r[4] for r in rows)))
    axes[3].set_xlabel("seconds", color="#52514e")
    for ax in axes:
        ax.locator_params(axis="y", nbins=3, integer=True)
    for ax in axes:
        ax.set_facecolor("white")
        ax.grid(axis="y", color="#e1e0d9", linewidth=0.7)
        ax.set_axisbelow(True)
        ax.tick_params(colors="#898781", length=0)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color("#c3c2b7")
        if d["situation"] == "burst":
            for a, b in BURSTS:
                ax.axvspan(a, b, color="#2a78d6", alpha=0.08, linewidth=0)
    fig.suptitle(title, x=0.125, ha="left", fontsize=12, color="#0b0b0b")
    fig.savefig(path.with_suffix(".png"), dpi=110, bbox_inches="tight")
    plt.close(fig)


def followed(run: Path) -> list[list[object]]:
    """Of each class the call that waited longest and was answered, from the ``model_budget.call`` lines the product wrote."""
    lines = [json.loads(x) for log in run.glob("*.log") for x in log.read_text().splitlines()]
    calls = [x for x in lines if x["message"] == "model_budget.call" and x["outcome"] == "ok"]
    t0, rows = json.loads((run / "run.json").read_text())["start"], []
    for who in CLASSES:
        mine = [c for c in calls if c["call_class"] == who]
        if mine:
            c = max(mine, key=lambda x: x["waited_ms"])
            rows.append([who, c["call_id"], c["service"], round(c["asked_at"] - t0, 1), c["told_to_wait"], round(c["waited_ms"] / 1000, 2),
                         round(c["sent_ms"] / 1000, 2), round(c["answered_ms"] / 1000, 2), c["used_units"]])  # fmt: skip
    return rows


def main(root: Path) -> None:
    found: dict[str, dict[str, dict[str, list[float]]]] = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(list)))
    with (root / "rounds.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["situation", "version", "round", "figure", "value"])
        for run in sorted(root.glob("*/*/*/run.json")):
            situation, version, number = run.parent.parts[-3:]
            d = load(run.parent)
            for name, value in figures(d).items():
                found[situation][version][name].append(value)
                w.writerow([situation, version, number, name, round(value, 3)])
            if number == "1":
                timeline(d, root / f"timeline-{situation}-{version}", f"{TITLES[situation]}: {VERSIONS.get(version, version)}")
    follow = [[s.name, *row] for s in sorted(root.iterdir()) if (s / "priority/1/run.json").exists() for row in followed(s / "priority/1")]
    with (root / "followed-calls.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["situation", "class", "call_id", "process", "asked_at_s", "told_to_wait", "granted_after_s", "sent_after_s", "answered_after_s", "units"])
        w.writerows(follow)
    order = ["main", "adaptive", "priority"]
    md, rows = [], []
    for situation, versions in found.items():
        have = [v for v in order if v in versions]
        rounds = len(next(iter(versions[have[0]].values())))
        md += [f"\n**{situation}** ({rounds} rounds each)\n", "| figure | " + " | ".join(have) + " | against main | against adaptive |", "|---|" + "---|" * (len(have) + 2)]
        for name in versions[have[0]]:
            cells = []
            for v in have:
                xs = versions[v][name]
                cells.append(f"{statistics.median(xs):.3g} ({min(xs):.3g} to {max(xs):.3g})")
                rows.append([situation, name, v, round(statistics.median(xs), 3), round(min(xs), 3), round(max(xs), 3), len(xs)])
            judged = [verdict(name, versions[v][name], versions["priority"][name]) if {v, "priority"} <= set(have) else "" for v in ("main", "adaptive")]
            md.append(f"| {name} | " + " | ".join(cells + judged) + " |")
    with (root / "summary.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["situation", "figure", "version", "median", "lowest", "highest", "rounds"])
        w.writerows(rows)
    (root / "summary.md").write_text("\n".join(md) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
