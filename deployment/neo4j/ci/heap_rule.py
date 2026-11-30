"""The heap floor's own rule, as one tested function (QA-N1a-45).

    heap >= live / 0.75 + pool          (live: the data reachable after a full collection, in KiB)

Where the rule comes from, with no margin of its own: G1's time stays under the 5 % gate while the live set fills at most 75 % of the
heap (measured at 3977 MiB: live/heap 52 % -> 1.1 % of wall time in GC, 76-78 % -> 2.5-4.0 %), so the heap must hold the live set
over 0.75; and the transaction pool (``dbms.memory.transaction.total.max``, a policy of 30 % of the heap) is memory the store may
also be using at that moment. Integer arithmetic: ``4 * live <= 3 * (heap - pool)``, not a rounded 1.33.

The input is what the rule is about. The live set of a store that ran the test suites holds the suites' own residue (the parser's
grammar cache and the parsed statements of Cypher that only tests send: 154 MiB of ANTLR alone, 80 % of the 690 MiB measured on a
suite-aged store), which product code never sends and the floor does not have to hold. So the live set is measured on a FRESH
store (one per measured step) that is sent only the texts product code sent during that step, for several rounds, with a full
collection after each round. The statistic is the MAXIMUM over the rounds, not the last round: one round's value moves with what is
in flight and was 649-697 MiB between rounds of one run on the suite-aged store (the last round's value decided a pass by 7 MiB in
one run and a failure by 3 KiB in another); the maximum of a closed vocabulary's rounds is its plateau seen from above and does
not depend on which round the run stopped at. The spread over the rounds is printed with the verdict.

    python3 -I heap_rule.py <replay log>      exit 0 when the rule holds, 1 when not, 2 when the log has no measurement
"""

from __future__ import annotations

import re
import statistics
import sys
from dataclasses import dataclass

# The fraction of the heap the live set may fill after a full collection (the GC-time gate, see above).
LIVE_SHARE_NUM, LIVE_SHARE_DEN = 3, 4


@dataclass(frozen=True)
class Verdict:
    ok: bool
    live_max_kib: int
    live_min_kib: int
    live_median_kib: int
    need_kib: int  # live_max / 0.75 + pool, rounded up
    heap_kib: int
    pool_kib: int
    rounds: int

    def line(self) -> str:
        spread = self.live_max_kib - self.live_min_kib
        return (
            f"HEAP {'PASS' if self.ok else 'FAIL'}: live max {self.live_max_kib}K (min {self.live_min_kib}K, median {self.live_median_kib}K, "
            f"spread {spread}K over {self.rounds} rounds) / 0.75 + pool {self.pool_kib}K = {self.need_kib}K, heap {self.heap_kib}K "
            f"(room {self.heap_kib - self.need_kib}K)"
        )


def check(live_kib: list[int], heap_kib: int, pool_kib: int) -> Verdict:
    """The rule on the live sets (KiB after a full GC, one per round). Refuses an empty or non-positive measurement."""
    if not live_kib or heap_kib <= 0 or pool_kib < 0 or min(live_kib) <= 0:
        raise ValueError("no usable measurement")
    top = max(live_kib)
    need = -(-top * LIVE_SHARE_DEN // LIVE_SHARE_NUM) + pool_kib
    return Verdict(
        ok=need <= heap_kib,
        live_max_kib=top,
        live_min_kib=min(live_kib),
        live_median_kib=int(statistics.median(live_kib)),
        need_kib=need,
        heap_kib=heap_kib,
        pool_kib=pool_kib,
        rounds=len(live_kib),
    )


_ROUND = re.compile(r"^round \d+: .*\blive_kib=(\d+)\b")
_SIZES = re.compile(r"^SIZES heap_kib=(\d+) pool_kib=(\d+)")


def parse(log: str) -> tuple[list[int], int, int]:
    """The per-round live sets, the heap and the transaction pool from replay-vocabulary.py's output."""
    live, heap, pool = [], 0, -1
    for line in log.splitlines():
        if m := _ROUND.match(line):
            live.append(int(m.group(1)))
        elif m := _SIZES.match(line):
            heap, pool = int(m.group(1)), int(m.group(2))
    return live, heap, pool


def main(argv: list[str]) -> int:
    with open(argv[1], encoding="utf-8") as fh:
        live, heap, pool = parse(fh.read())
    try:
        verdict = check(live, heap, pool)
    except ValueError as exc:
        print(f"HEAP no measurement: {exc} (rounds {len(live)}, heap {heap}K, pool {pool}K)")
        return 2
    print(verdict.line())
    return 0 if verdict.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
