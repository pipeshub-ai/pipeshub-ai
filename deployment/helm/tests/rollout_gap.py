"""Reads `<epoch> <ready app pods>` samples taken during a rolling update (kind_smoke.sh) and fails on a gap.

A gap is any sample with no Ready app pod after the app had one. The rollout is only judged from the first
sample on: pods that were never Ready before the upgrade are not a rollout outage.

    python3 rollout_gap.py samples.txt
"""

import sys


def gaps(samples: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Samples (epoch, ready) where ready is 0 after an earlier sample had at least one."""
    seen_ready = False
    out = []
    for epoch, ready in samples:
        if ready > 0:
            seen_ready = True
        elif seen_ready:
            out.append((epoch, ready))
    return out


def read(path: str) -> list[tuple[int, int]]:
    with open(path, encoding="utf-8") as handle:
        return [tuple(int(x) for x in line.split()[:2]) for line in handle if line.strip()]  # type: ignore[misc]


def main(argv: list[str]) -> int:
    samples = read(argv[1])
    if len(samples) < 3:
        print(f"rollout_gap: only {len(samples)} samples; the upgrade was not observed", file=sys.stderr)
        return 2
    bad = gaps(samples)
    low = min(ready for _, ready in samples)
    print(f"rollout_gap: {len(samples)} samples, min Ready app pods {low}, {len(bad)} with none")
    if bad:
        first, last = bad[0][0], bad[-1][0]
        print(f"rollout_gap: no Ready app pod from epoch {first} to {last} ({last - first}s+)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
