# Embedding throughput harness

How much of a provider's requests-per-minute and tokens-per-minute limit the indexing embedding loop uses, how many requests the provider answers 429, and how many records fail. The production `VectorStore` runs in one or more OS processes against a fake provider that enforces the limits, so a run needs no stack, no secrets and spends nothing.

| File | What it is |
| --- | --- |
| `fake_provider.py` | OpenAI-shaped `/v1/embeddings` with RPM/TPM token buckets (capacity `burst_s`, in `budgets.json`) and three 429 styles. `/stats` counts **offered** load at receipt (every request, 429s included) in a per-second timeline and in 60 s and 10 s window maxima; accepted load is a second series. Requests whose model starts with `query-` are counted apart |
| `scenarios.py` | The scenarios: `a_fast-r4`, `a_fast-r16`, `a_slow-r1`, `run4-p1`, `run4-p4`, `t1e`, `low`, `rpm_search`, and the parity runs `local` and `no_rate_limit` |
| `driver.py` | The multi-process driver. P processes build their model and warm up, wait for a go signal, then run `records[k]` records at once for the duration. Also the query process of `rpm_search`. `python -m tests.perf.indexing_throughput.driver --scenario t1e --duration 90` from `backend/python` |
| `gates.py` | Evaluators returning `PASS`/`FAIL` with a reason code: `under_target`, `throttled`, `failed_records`, `over_limit_60s`, `query_throttled` |
| `budgets.json` | Gate numbers, the burst capacity, the parity bands and golden values, the expected-failure table, and `baselines` (null until measured on the CI runner) |
| `test_embed_throughput.py` | The cases, run only with `EMBED_PERF=1` (`speed.yml`, `embedding`). Self-tests of this harness are in `tests/unit/perf_tools/test_indexing_throughput_harness.py` |

## What a case measures

- **The window** is the middle 80% of the run, the same one for the rate and for the 429 share.
- **A throughput row** needs three numbers together: at least 80% of the binding limit (accepted requests and tokens), under 1% of the offered requests answered 429, and no failed record.
- **Never over the limit** (`gates.evaluate_window`): the load offered in every 60 s window is at most the limit. A 429 does not make an offered request disappear.
- **Records at once** per process and the number of processes are fixed by the scenario and printed in every result row.

## Before a limiter exists

Only the throughput rows (`T1_IDS` in `scenarios.py`) are expected to fail, each with a reason code (`expected_fail_before_limiter` in `budgets.json`). Parity rows, which run with no limit configured anywhere, are expected to pass. `t1e` (one loaded process among four live ones) is the same load as `run4-p1` today, because the three idle processes send nothing, so both read the same numbers; with a limit shared across processes the loaded one must still reach the fleet's target. `run4-p4` reads about 57-60% today, so it is allowed `under_target` or `throttled`. A row's `allowed` set in `budgets.json` is wider than its `any_of` set for `a_fast-*` and `run4-p4`; `expected_fail_note` there says why.

When a change makes a listed row pass, the test fails with `unexpected_pass`: delete that row's entry from `expected_fail_before_limiter`, and the row is a required PASS from then on.

## Not in this package yet

- A redelivery path in the driver: today a failed record is not run again, so `deliveries_max_per_record` is at most 1 by construction and its assertion cannot fail yet.
- `rpm_search` runs and counts queries apart from indexing, but its headroom numbers are only recorded until the query p95 baseline is measured.
- The query process uses the production embedding client on the same key, not the whole retrieval service.
- Fault injection (store stalls, partitions), the `token_packed` memory scenario and the vector-write driver arrive with the changes they test.
