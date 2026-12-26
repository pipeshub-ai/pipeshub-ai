"""what the statements PipesHub really sends cost the Neo4j heap, and whether that cost stops growing.

    python -I replay-vocabulary.py <bolt uri> <texts.jsonl> <container> <rounds> [outdir]

``texts.jsonl`` is the file PIPESHUB_QUERY_TEXT_LOG collects (one JSON string per line, each distinct text once) while the suites
run. Each text is sent as EXPLAIN (parsed and planned, not run), the whole set `rounds` times in a different order. After each
round the container's heap is collected (jcmd GC.run) and the live set and the bytes held by ANTLR classes are read; with
``outdir`` the top of the class histogram of every round is kept (``replay-hist-<round>.txt``) to name what grows.

The rule over those rounds is deployment/neo4j/ci/heap_rule.py (the maximum live set, not the last). The live set of a closed vocabulary rises while the server's caches fill and then stops. The gate is the slope of the last three
rounds: the live set may rise by at most max(5 MiB, 1 %) per round on average. Prints one line per round and a last line:
    REPLAY texts=N rounds=R live=a->b MiB plateau=P MiB slope_last3=S MiB/round
Exit 1 when the slope gate fails, or fewer than 6 rounds were asked for (a fill takes about 6 on this vocabulary).
"""

from __future__ import annotations

import json
import logging
import random
import re
import subprocess
import sys

from neo4j import GraphDatabase
from neo4j.exceptions import AuthError, ClientError, DriverError, Forbidden, ServiceUnavailable, SessionExpired


def sh(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=False).stdout


def measure(container: str, outdir: str | None = None, round_no: int = 0) -> tuple[int, int, int]:
    """(live set after a full collection in KiB, heap in KiB, bytes held by ANTLR classes in MiB)."""
    pid = sh("docker", "exec", container, "sh", "-c", "pgrep -f org.neo4j | head -1").strip()
    if not pid.isdigit():
        raise RuntimeError(f"no Neo4j process in {container}: the heap cannot be measured")
    sh("docker", "exec", "-u", "neo4j", container, "jcmd", pid, "GC.run")
    info = sh("docker", "exec", "-u", "neo4j", container, "jcmd", pid, "GC.heap_info")
    used = re.search(r"garbage-first heap\s+total (\d+)K, used (\d+)K", info)
    if not used:
        raise RuntimeError(f"jcmd GC.heap_info of {container} did not print a heap line (got {info[:120]!r}): a reading of 0 would pass the gate with no measurement")
    hist = sh("docker", "exec", "-u", "neo4j", container, "jcmd", pid, "GC.class_histogram")
    if outdir:
        with open(f"{outdir}/replay-hist-{round_no}.txt", "w", encoding="utf-8") as fh:
            fh.write("\n".join(hist.splitlines()[:80]) + "\n")
    antlr = sum(int(ln.split()[2]) for ln in hist.splitlines() if len(ln.split()) >= 4 and "antlr" in ln.split()[3])
    return int(used.group(2)), int(used.group(1)), antlr // (1024 * 1024)


def pool_kib(session) -> int:  # noqa: ANN001
    """The transaction pool the wrapper set, from the server itself (-1 when it cannot be read: the rule then has no input)."""
    rows = session.run("SHOW SETTINGS YIELD name, value WHERE name = 'dbms.memory.transaction.total.max' RETURN value").data()
    m = re.fullmatch(r"([\d.]+)\s*(KiB|MiB|GiB|B)?", rows[0]["value"].strip()) if rows else None
    return int(float(m.group(1)) * {"B": 1 / 1024, "KiB": 1, "MiB": 1024, "GiB": 1024 * 1024, None: 1 / 1024}[m.group(2)]) if m else -1


def replay(session, texts: list[str]) -> tuple[int, list[str]]:  # noqa: ANN001
    """EXPLAIN every text once. Returns (texts the planner refused, texts the replay could not send). A refusal is a server answer about the
    text itself (a client error: it needs parameters, the label does not exist yet); a lost connection or a driver error says nothing about the
    text, so the replay did not cover it and the caller must fail rather than measure a smaller vocabulary."""
    refused, lost = 0, []
    for text in texts:
        try:
            session.run("EXPLAIN " + text).consume()
        except (AuthError, Forbidden) as exc:  # wrong credentials or no permission say nothing about the text: nothing was planned
            lost.append(f"{type(exc).__name__}: {text[:80]!r}")
        except ClientError:
            refused += 1
        except (ServiceUnavailable, SessionExpired, DriverError, OSError) as exc:
            lost.append(f"{type(exc).__name__}: {text[:80]!r}")
    return refused, lost


def main() -> int:
    logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)  # one warning per missing label or parameter would fill the log
    uri, path, container, rounds = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
    outdir = sys.argv[5] if len(sys.argv) > 5 else None
    texts = list(dict.fromkeys(json.loads(line) for line in open(path, encoding="utf-8") if line.strip()))
    rnd = random.Random(7)
    print(f"texts={len(texts)}", flush=True)
    series: list[tuple[int, int, int]] = []
    with GraphDatabase.driver(uri, auth=("neo4j", "ensure-it-pass")) as driver, driver.session() as session:
        for r in range(1, rounds + 1):
            rnd.shuffle(texts)
            refused, lost = replay(session, texts)
            if lost:
                print(f"FAIL round {r}: {len(lost)} of {len(texts)} texts were not replayed (the connection failed): {lost[:3]}", flush=True)
                return 1
            series.append(measure(container, outdir, r))
            if refused * 10 > len(texts):  # measured: 3 refused of 1,452 (a text that needs a parameter the planner wants); a tenth means nothing was planned
                print(f"FAIL round {r}: the planner refused {refused} of {len(texts)} texts: the vocabulary was not replayed", flush=True)
                return 1
            print(f"round {r}: live_kib={series[-1][0]} live={series[-1][0] // 1024}MiB antlr={series[-1][2]}MiB refused={refused}", flush=True)
        # What the rule in heap_rule.py is given: the heap and the pool of THIS store, read from it.
        print(f"SIZES heap_kib={series[-1][1]} pool_kib={pool_kib(session)}", flush=True)
    live = [x[0] // 1024 for x in series]
    slope = (live[-1] - live[-3]) / 2 if len(live) >= 3 else float("inf")
    allowed = max(5.0, live[-1] * 0.01)
    print(f"REPLAY texts={len(texts)} rounds={rounds} live={live[0]}->{live[-1]} MiB plateau={max(live[-3:])} MiB slope_last3={slope:.1f} MiB/round (allowed {allowed:.1f})")
    return 0 if rounds >= 6 and slope <= allowed else 1


if __name__ == "__main__":
    sys.exit(main())
