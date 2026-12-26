# Vector storage: layout, capacity and self-correction

How PipesHub keeps vector search fast as a deployment grows, on bounded memory, without breaking a
deployment that is already running. Read this before changing `app/services/vector_db/layout_autotune/`,
`storage_layout.py`, `memory_guardrail.py`, `qdrant/memory_sizing.py`, or a Qdrant collection's layout.

Sizing figures: [vector-db-sizing.md](./vector-db-sizing.md). Search knobs: [qdrant-search-tuning.md](./qdrant-search-tuning.md).

## First principles

A vector search costs **CPU on what is in RAM** plus **random disk reads × disk latency** for what is not.

1. **Latency is decided by disk reads per query, not by RAM size.** On staging (8M points, network disk at
   ~4,000 IOPS) a search whose structures were in RAM answered in 0.1 s; the same search reading them from
   disk took 3–55 s. CPU work is a few milliseconds.
2. **RAM is decided by bytes per point × points.** Points grow with data; bytes per point is ours to choose.
3. **The search-critical set must stay in RAM:** quantized vectors, the HNSW graph, the payload indexes that
   searches filter on, the ID tracker. Everything else can be cold: full vectors (read only to rescore the
   top candidates), payloads (read only for the hits), payload indexes used only by the write path, the
   sparse index.
4. **Accuracy is the floor, not a dial.** A layout change that measurably lowers recall@10 below the int8
   baseline is not made automatically.
5. **Memory is bounded by an explicit budget.** `QDRANT_MEMORY_LIMIT` is the budget. The layout is the heaviest
   tier whose part of the working set fits it; changes happen one step at a time, cheapest first, and are
   re-measured before the next step. A layout already at that tier is never touched.

When two goals conflict, they are ranked: **correctness and accuracy > availability > search latency >
memory > indexing throughput.** For example, a change that saves memory but costs recall is refused. A
rebuild that saves memory but slows search for a few hours is allowed, but only one at a time.

## Measurements behind the choices

These are recall@10 against exact search, on 20k real staging vectors (1536-dimensional, OpenAI
text-embedding-3-small) with 200 queries, on Qdrant 1.20.2. Two runs were made; when they differ, both
values are given. A difference of about one point is noise between graph builds.

| Quantization | Bytes/point | Rescore, oversampling 2 | Rescore, oversampling 3 | No rescore |
|---|---|---|---|---|
| int8 scalar (the default before this change) | 1,536 | 0.931–0.943 | 0.931–0.943 | 0.931–0.943 |
| TurboQuant 4-bit | 768 | 0.932 | 0.932 | 0.932 |
| **TurboQuant 2-bit** | **384** | **0.947** | **0.951** | 0.873 |
| binary 2-bit | 384 | 0.948 | 0.956 | 0.814 |
| TurboQuant 1-bit | 192 | 0.922 | 0.936 | 0.775 |
| binary 1-bit | 192 | 0.916–0.924 | 0.922–0.940 | 0.779–0.786 |

Behaviour checked on a scratch Qdrant 1.20.2:

- Changing a payload index to on-disk is **in place**: segments are not rewritten.
- Changing quantization or a quantization/HNSW memory tier **rewrites every segment**. That is hours of
  disk I/O on a large collection.

Search latency on staging (8–9M points, 8 vCPU, GCP pd-balanced, Qdrant in 12 GiB), for a new query vector
with the production `orgId` filter:

| State | Cold search | Disk I/O pressure |
|---|---|---|
| int8 codes on disk, 6 GiB (before) | 20–55 s, often timing out | ~50% |
| 1-bit codes pinned, graph cached, Qdrant 1.20 | 3–4 s | 15–40% |
| Plus io_uring, oversampling by quantization type, read/write lanes | **0.10–0.23 s** | 1–2% |

The last row held while indexing ran at about 290 jobs per 10 minutes, with no vector-search retries or
timeouts.

The point policy was also evaluated, on 100 staging records with the production embedding model. The
records split into 290 points per record under policy A and 90 under C. C kept hit@10, but on long-block
sentence queries hit@1 fell from 0.94 to 0.51. **The point policy stays A.** An opt-in middle policy, W
(at most 32 sentence points a block), cut points 2.2x on 300 staging records with hit@10 unchanged, but
long-block sentence hit@1 fell from 0.90 to 0.85 (95% CI of the drop: 1.3 to 10.0 points, against a 1-point gate), so it
is not the default either. The queries were verbatim sentence pieces, which favour one point per sentence; a paraphrase
question set is the fairer test before ruling W out.

## Decisions

| Decision | Chosen | Rejected and why |
|---|---|---|
| Quantization for large collections | **TurboQuant 2-bit, pinned, rescore at oversampling 2** | int8: 4× the RAM for no accuracy gain. 1-bit: about 2 points less recall. 4-bit without rescore: no disk reads, but twice the RAM of 2-bit for lower recall |
| Where codes live | Pinned (heap), so a restart, the optimizer or other I/O never evicts them | Cached: staging showed page-cache churn evicting them |
| Graph | Cached | Pinned would add heap use; the graph is read on every search and stays hot |
| Write-path payload indexes (`blockId`, `contentRev`, `embedKey`, `embedEpoch`, `embedPrecision`) | Cold, which is in place | Pinned: about 1.5 GB of staging's 3.6 GB of payload indexes, for fields no search filters on |
| Filter payload indexes (`orgId`, `virtualRecordId`, `connectorIds`, `recordGroupIds`, `rootRecordGroupIds`) | Pinned | Cold would add disk reads to filtered searches. Scoped and permission-filtered retrieval filters on `virtualRecordId` (`retrieval_service.py`, `selection_scope.py`) |
| Existing deployments | Their quantization is kept, unless `VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY=true` opts in to 1-bit (below). A TurboQuant or binary collection's copy and graph are placed for the budget's tier (below), which can rewrite it once after the upgrade if they were cold. An int8 or unquantized collection is left as it is; when it does not fit, the decision log says how to requantize it | A forced migration at upgrade rebuilds every collection at once and changes its recall, and pinning a large collection blindly can be killed for lack of memory |
| New collections | The balanced layout on Qdrant 1.19+ when no layout setting is set; int8 on an older or unreadable server. A chosen TurboQuant or binary quantization without a tier is pinned with the graph cached; a chosen int8 copy is cached, since the autotuner never moves it | A quantization alone leaving the copy and graph cold: Qdrant places an untiered copy with the on-disk originals, so every query read both from disk (measured on a 3.7M-point install: 1 MB of 2,014 MB of codes in memory) |
| Point policy | A | C loses ranking precision (above) |

## Self-correction: the layout autotuner

The autotuner is a level-triggered reconciler, the same shape as a Kubernetes controller. It runs after
each memory report (`memory_guardrail.py`, hourly in the indexing service, in one process). Each pass:

1. **Observe:** take the memory report, the collection's current layout, the server version, and whether
   a layout rebuild is still running.
2. **Decide:** a pure function, `plan_next_step`, picks the next rung of the ladder below, or nothing.
3. **Act:** apply that one step through `IVectorDBService`, then stop. The next report re-measures.

### Tiers and the budget

The budget is `QDRANT_MEMORY_LIMIT`, lowered to the figure Qdrant reports when that is smaller. Without
`QDRANT_MEMORY_LIMIT` the autotuner reports `no_budget` and changes nothing: Qdrant 1.20 reports its container limit
when it has one and the host's RAM when it does not, and PipesHub cannot tell the two apart. Each pass picks the first tier that fits:

| Tier | Quantized copy | Graph | Write-path indexes | Must fit the budget |
|---|---|---|---|---|
| 1 `codes_pinned` | pinned | cached | as they are | everything search walks |
| 2 `codes_cached` | cached | cached | as they are | graph, sparse index, payload indexes |
| 3 `write_indexes_cold` | cached | cached | cold | graph, sparse index, search filter indexes |
| 4 `all_cold` | cold | cold | cold | search filter indexes |

"Fits" is 1.2 × that part of the working set + Qdrant's base + one segment of it, which is what a rewrite holds
twice while it runs: a step fits the budget at the size the report measured (growth until the next report is not
counted, so keep headroom for it). A tier heavier than a collection's current one needs
10% to spare, so a store near a line is not rewritten back and forth. Figures per million points:
[vector-db-sizing.md](./vector-db-sizing.md#ram-per-million-points). The search filter indexes are never moved
cold: filtered search reads them on every query.

The steps toward the tier, one per pass:

| Step | Action | Cost |
|---|---|---|
| `cold_write_indexes` | Move write-path payload indexes to cold | In place, seconds |
| `dense_layout` | Place a TurboQuant or binary copy and the graph as the tier says, at the copy's own depth | One rebuild of every segment, Qdrant ≥ 1.19 |
| — | Nothing fits even tier 4: log `exhausted` with "raise QDRANT_MEMORY_LIMIT, or shard the collection across nodes" | — |

An int8 or unquantized collection keeps its layout. Its memory still counts against the budget, and when the store
does not fit, the decision log names the fix (`VECTOR_QUANTIZATION=turbo`, `VECTOR_TURBO_BITS=2` and
`VECTOR_STORAGE_RECONCILE_ENABLED=true`) and the Services page shows the shortfall. Without the lossy opt-in below,
PipesHub never changes a collection's quantization by itself.

TurboQuant 1-bit halves the 2-bit copy for about 1–2 points of recall. Without the opt-in it is never taken: the
decision log names it as an option whenever a tier below 1 is chosen. With `VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY=true` (and no
operator-chosen quantization) tier 1 at 1 bit is tried before tier 2; that opt-in is the only step that requantizes,
an int8 or unquantized collection included.

### Guards

- **Budget:** every report is read; a tier change runs only when the budget says the current layout is not the
  heaviest that fits. Without `QDRANT_MEMORY_LIMIT` nothing is triggered.
- **One step in flight:** a rebuild step that adds memory runs only when no layout rebuild is running or queued
  (Qdrant's `config mismatch` optimizer in `/collections/{name}/optimizations?with=queued`; other optimizer jobs
  such as vacuum do not hold it), and at least `VECTOR_STORAGE_AUTOTUNE_MIN_INTERVAL_S` (default 6 h) after the
  last such step.
- **A steady base:** Qdrant's base is its measured process memory outside the counted structures
  ([vector-db-sizing.md](./vector-db-sizing.md#how-much-memory)). It includes the optimizer's build memory, which
  comes and goes with ingest (256 to 672 MiB within minutes on a 500k-point store), so tiers are planned from the
  lowest base of the last 24 h of reports, seeded by the first. Without that, a busy hour moved the layout down and
  an idle one back up: two full rewrites at a flat point count.
  Pinned memory cannot be given back, so choosing or keeping tier 1 also counts how far the base rose above that
  low in the window, up to one segment's worth: the optimizer's memory is really in use at its peaks.
- **A lighter tier never waits:** a step that moves the copy to a lighter tier skips both, and does not count
  toward the interval. Pinned memory keeps growing with the points, so holding it back for hours could end in
  an out-of-memory kill; a rewrite already queued on the collection is re-targeted by Qdrant to the newest config.
- **Across pods and restarts:** every indexing pod runs the autotuner, so the interval is a claim in the
  configuration store (`/services/vectorStorage/autotune/rebuildClaim`, created with
  `create_config_if_absent` and the interval as its TTL). Only the pod that creates it rebuilds; a restart
  reads it back. If the store does not answer, nothing is rebuilt.
- **Operator wins:** a placement the operator chose (a tier env such as `VECTOR_MEMORY_QUANTIZED`, or a preset
  other than `default`) is never overridden; the autotuner only reports. A chosen quantization
  (`VECTOR_QUANTIZATION`, `VECTOR_TURBO_BITS`, the binary encodings) is kept, but its copy and graph are still
  placed by the budget. A product-quantized collection is left alone: its size depends on a compression ratio the
  planner does not compare.
- **Server support:** placement needs Qdrant 1.19 (memory tiers). An older server skips the step and logs why.
- **Bounded transient disk:** Qdrant rebuilds a few segments at a time and deletes each old segment once
  its replacement is built, so the extra disk is a few segments' worth, not a second copy of the
  collection (staging: two segments of about 1 GB at a time).

### Modes

`VECTOR_STORAGE_AUTOTUNE`:

- `auto` (default): plan and act.
- `plan`: log the decision, change nothing.
- `off`: do nothing.

Every decision is a structured event (`vector_storage.autotune.decision`) with the reason, the step, the chosen
`tier`, `projected_bytes_per_million_points` (what that tier keeps in memory, headroom included), the target
placement, a `hint` (the 1-bit option, or what to do past the budget) and the report's figures.

### What existing deployments see after upgrading

- **At the budget's tier:** nothing changes.
- **int8 or unquantized:** unchanged. If it does not fit, the log and the Services page say so.
- **Cold copy or graph** (a TurboQuant or binary quantization set without tiers before this change): the first report logs
  `vector_db.layout_cold_hot_path` and reports `layout_cold`, or `insufficient` or `unknown` as
  [vector-db-sizing.md](./vector-db-sizing.md#the-warning-on-the-services-page) describes: `layout_cold` warns about placement and
  does not prove the working set fits. If tier 1 fits the budget (with 10% to spare), the
  autotuner starts one rebuild that pins the copy and caches the graph; it finishes in a few hours on a large
  collection, during which searches are served from the segments not yet rebuilt. If it does not fit, it moves to
  the tier that does.
- **Growing past the budget:** the next report moves toward the tier that fits, which need not be the next one.
  The write-path indexes go cold first (in place), then one rebuild moves the copy and graph straight to that tier's
  placement: from tier 1 to tier 4 they go from pinned and cached straight to cold, with no cached step between. Search slows. This is best effort: what is ingested between reports (hourly by
  default) and while a rewrite runs grows the pinned copy before the next report sees it, so keep headroom under
  `QDRANT_MEMORY_LIMIT` for that growth.
- **Not Qdrant, or Qdrant older than 1.19:** reports only.

## Speed levers that are not layout

- **io_uring** (`QDRANT__STORAGE__PERFORMANCE__IO_URING=auto`, with the seccomp profile in
  `deployment/docker-compose/seccomp/`) issues rescoring reads in parallel.
- **Segment count:** rescoring reads `limit × oversampling` candidates per segment, so 75 segments cost
  75× one segment. Let the optimizer merge while ingestion is quiet; the indexing backpressure in
  `traffic.py` keeps ingestion from starving it.
- **Disk class:** Qdrant recommends local SSD or at least 50k IOPS for on-disk vectors. GCP pd-balanced
  (~4k IOPS) is the reason cold reads cost seconds on staging.
- **Read/write isolation** (`traffic.py`): indexing cannot take the store's whole capacity from search.

## On Helm

- **Settings:** `vectorDb.*` in the chart's `values.yaml` sets each variable above under the same meaning
  (`vectorDb.autotune.mode` is `VECTOR_STORAGE_AUTOTUNE`). Empty leaves it unset, so the code default applies.
- **Memory:** `qdrant.resources.limits.memory` is per Qdrant pod and reaches the app as `QDRANT_MEMORY_LIMIT`,
  the figure the memory report, and so the autotuner, compares with.
- **io_uring** is opt-in: a Localhost seccomp profile on each node and `qdrant.ioUring.localhostProfile`.
- **Qdrant upgrades** step one minor at a time, checked at `helm upgrade` and by an init container on each pod.

The chart README covers the last two ("Upgrading Qdrant", "Qdrant and io_uring").

## Roadmap

| Phase | Scope | Exit criterion |
|---|---|---|
| 0, done in this branch | Qdrant 1.20 with a stepped, guarded upgrade; configurable layout; write-amplification fixes; read/write isolation; memory guardrail; recall tool | Suites green; staging upgraded without data loss |
| 1, done | Layout autotuner with rungs 1–3 | Unit tests per rung and guard; a scratch Qdrant run from insufficient to settled |
| 1b, this change | The memory budget: tiers 1–4 picked from `QDRANT_MEMORY_LIMIT`; a chosen quantization no longer leaves the copy and graph cold | Unit tests per tier and guard; a scratch Qdrant run with RAM flat past the budget |
| 2, done | The balanced layout is the Qdrant default for **new** collections; staging moved to it | Recall ≥ int8 baseline on staging; p95 search < 1 s warm |
| 3 | Fewer points per record: a policy between A and C (W is the opt-in candidate) | A paraphrase-question eval where no query class loses more than 1 point of hit@1 |
| 4 | Scale out: alias-based blue/green rebuilds, distributed Qdrant with per-org shard keys, tenant-aware layout (`is_tenant`) | A layout change no longer rewrites a live collection in place |
