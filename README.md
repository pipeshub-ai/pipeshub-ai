# Chat first, then indexing, then classification: the measurements

What is real: the model gateway, the shared budget, the circuit breaker, the chat model and its SDK, HTTP, Redis, and separate processes for chat and for each indexing replica. What is not: the provider. It is a **stand-in** that waits as long as a model would and refuses above its limit. Files are waits around their model calls.

Time runs ten times faster in every process alike, the store's clock included. All figures are in the product's own time.

## Versions

| Folder | |
|---|---|
| `main` | before |
| `adaptive` | more indexing calls at once, no order between the classes |
| `priority` | this change |

## Situations

| Folder | The provider |
|---|---|
| `known` | serves 140 requests a minute; the model's `rateLimit` says so |
| `unknown` | serves as many, and nobody told us |
| `queue` | serves 8 at once, refuses nothing and answers late |
| `burst` | as `unknown`; three questions every two seconds for a minute, twice |
| `backlog` | a gateway that refuses more than 16 calls at once; 1,520 files arrive in 4 minutes, two calls of about 5 s each |

## Repeat it

The scripts are in `backend/python/tests/perf`. They need a Redis that holds nothing else.

    export BENCH_REDIS_URL=redis://127.0.0.1:6379/1
    cd backend/python
    for r in 1 2 3 4 5; do for s in known unknown queue burst backlog; do
      python tests/perf/bench_model_budget_priority.py run --situation $s --seed $r --scale 10 --out runs/$s/priority/$r
      python tests/perf/bench_model_budget_priority.py run --situation $s --seed $r --scale 10 --out runs/$s/main/$r --checkout /path/to/other/checkout/backend/python
    done; done
    python tests/perf/bench_model_budget_report.py runs

## Files

- `summary.md`, `summary.csv`: median, lowest and highest round. "better" and "worse" only where the rounds of two versions do not overlap.
- `rounds.csv`: every figure of every run.
- `timeline-*.csv`, `timeline-*.png`: one run, per 5 s (per minute for `backlog`).
- `followed-calls.csv`: the longest waiting call of each class, from the `model_budget.call` lines the product wrote.
- `runs.tar.gz`: every request the provider saw, every question, and the product's own log lines.
