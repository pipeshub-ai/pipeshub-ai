# Sizing the vector database (Qdrant)

Search stays fast only while the parts of the index that every query touches fit
in Qdrant's memory. This page says how much memory that is for a given corpus,
what happens below it, and how PipesHub warns you.

## Why memory decides search speed

Each query walks four structures:

- the **quantized vectors**, a compact copy of every vector (2 bits a dimension in
  the default layout) that the nearest-neighbour search compares against;
- the **HNSW graph**, the links between neighbouring vectors;
- the **sparse (keyword) index**;
- the **payload indexes** on the fields every search filters on (organization,
  connector, record group, record).

The full-precision vectors are not part of this working set. A query reads only
the few dozen it rescores (see [tuning Qdrant search accuracy](qdrant-search-tuning.md)),
so PipesHub creates them cold (on disk) unless `VECTOR_MEMORY_ORIGINALS` sets a tier.
With `VECTOR_MEMORY_ORIGINALS=cached` they are preloaded as well, and the report counts
them in memory: add their bytes (`dimensions × 2` a point at float16) to the figures below.

Qdrant 1.19+ places each structure in a memory tier
([Memory tiers](https://qdrant.tech/documentation/ops-configuration/memory-tiers/)):

- **pinned**: loaded into Qdrant's own memory and never evicted. Fast, but the
  memory cannot be reclaimed, so it must fit at all times.
- **cached**: preloaded into the page cache at start; the kernel may evict it under
  memory pressure.
- **cold**: read from disk on demand.

The recommended layout, and the default for new collections, pins the quantized
copy and caches the graph, with the full vectors cold. Qdrant's capacity guide says
the same: "Explicitly setting the quantized vectors to `pinned` keeps them in RAM
even when the originals are `cold`", and "avoid moving [the HNSW graph] to `cold`
if you can, since graph traversal does many small random reads"
([Capacity planning](https://qdrant.tech/documentation/capacity-planning/)). Setting
only `VECTOR_QUANTIZATION` or `VECTOR_TURBO_BITS` no longer leaves them cold: when no
`VECTOR_MEMORY_QUANTIZED` or `VECTOR_MEMORY_HNSW` is set, the graph is cached and a
TurboQuant or binary copy is pinned. An int8 or product copy is cached instead: preloaded,
but the kernel can reclaim it under memory pressure, since the autotuner never moves that
copy out of memory. Before, a quantization setting alone left the copy and the graph
cold, because Qdrant places a quantized copy without a tier where the on-disk originals are.

## How much memory

```text
memory needed ≈ 1.2 × points × (dimensions × bits / 8 + 80 + 50 + 33 × indexed fields) + 2 GiB
```

- **points** is the number of chunks in the vector database. One record usually
  becomes several chunks. The report below gives the current count.
- **dimensions × bits / 8** is the quantized copy: 384 bytes a point at 1536
  dimensions and 2 bits (the default), 1,536 at int8.
- **80** bytes a point is the HNSW graph at the default `m=16`; **50** the sparse
  index; **33** each keyword payload index a point carries (nine on a typical
  collection). Measured on Qdrant 1.20 collections of 3.7M and 5.3M points with
  `GET /collections/{name}/memory`.
- **1.2** is Qdrant's "~20% headroom" (capacity guide): the optimizer builds
  segments in it.
- **2 GiB** is Qdrant's own process memory on a large collection, for planning. The report and the autotuner
  measure it instead: the memory Qdrant's allocator holds (`memory.resident_bytes` in its telemetry) less the
  pinned structures counted above (copies, payload indexes, and a pinned graph or sparse index), and at least 256 MiB. A fresh Qdrant 1.20 holds about 160 MiB.
  Only when the telemetry cannot be read do they use the 2 GiB.

### RAM per million points

At 1536 dimensions, nine indexed fields, headroom included. The tiers are the ones
the layout autotuner picks from (below):

| Tier | What stays in memory | Per 1M points | Points in 6 GiB | Points in 16 GiB |
| --- | --- | --- | --- | --- |
| 1. Codes pinned, graph cached (default) | everything search walks | 0.91 GiB | 4.4M | 15.4M |
| 2. Codes cached, graph cached | graph, sparse index, payload indexes (the codes are preloaded but evictable) | 0.48 GiB | 8.4M | 29.3M |
| 3. As 2, write-path indexes cold | graph, sparse index, the four search filter indexes | 0.29 GiB | 13.7M | 47.8M |
| 4. Everything cold | the search filter indexes | 0.15 GiB | 27.1M | 94.9M |

The full-precision vectors are not in these figures: a query reads only the few it
rescores, and they are cold unless `VECTOR_MEMORY_ORIGINALS` places them (above). New collections store them as float16 by default, half the disk of float32 (see
[dense vector datatype](#dense-vector-datatype)).

Tier 1 by corpus size:

| Points (chunks) | 1024 dimensions | 1536 dimensions | 3072 dimensions |
| --- | --- | --- | --- |
| 1,000,000 | 2.8 GiB | 2.9 GiB | 3.3 GiB |
| 2,000,000 | 3.5 GiB | 3.8 GiB | 4.7 GiB |
| 5,000,000 | 5.8 GiB | 6.5 GiB | 8.7 GiB |
| 10,000,000 | 9.6 GiB | 11.1 GiB | 15.4 GiB |
| 20,000,000 | 17.3 GiB | 20.1 GiB | 28.7 GiB |

1-bit codes (`VECTOR_TURBO_BITS=1`) halve the 2-bit copy (192 bytes a point at
1536 dimensions) for about two points of recall@10
([vector-storage-autotune.md](./vector-storage-autotune.md)). PipesHub switches to them
only with `VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY=true` and no quantization setting of your own:
the autotuner then tries 1-bit pinned codes before a smaller tier. Without that opt-in it
only names them in its log when a smaller tier is chosen.

### The memory budget

`QDRANT_MEMORY_LIMIT` is the budget. With the autotuner on (the default), it
reconciles the layout with the budget after each memory report (hourly by
default): it keeps the heaviest tier whose part of the working set fit at that
report, and moves toward the tier that fits as points are added. It can skip tiers: from
tier 1 to tier 4 it first moves the write-path indexes cold, then the copy and the graph
straight to cold. It counts one segment
being rewritten next to its old copy, so a move planned from a report fits the
budget at that report's size, and it moves back up only with 10% to spare. This
is best effort, not a hard bound: points ingested between reports, and while a
move's rewrite runs, grow the pinned structures before the next report sees them,
so leave headroom under the limit for that growth. From tier 2 on nothing pinned
grows with the corpus except the payload indexes, so past the budget search gets
slower, and what does not fit is read from disk. Qdrant: "if you store half as many vectors in RAM, search latency will
roughly double" (capacity guide).

### When to shard

One Qdrant node "typically tops out around 100 million vectors" (capacity guide).
Well before that, if tier 1 no longer fits the largest memory you can give one
node, add nodes and shard the collection rather than accept tier 3 or 4. Qdrant
fixes a collection's shard count at creation ("create at least two shards per node
so you can add nodes without having to reshard"), so plan shards when the corpus is
expected to outgrow a node. With more than one Qdrant node, each node needs memory
for the shards it holds; a collection with one shard sits whole on one node however
many nodes there are.

## What happens below it

With nothing pinned, nothing fails; search slows down, and it slows down more under
load. Measured on a 5.08 million-point int8 collection on disk, which needed about
11.5 GiB:

| Qdrant memory limit | One search at a time | Three at once | Six at once |
| --- | --- | --- | --- |
| 4 GiB | 2.28 s | 6.35 s | 14.7 s |
| 12 GiB | 0.86 s | 1.44 s | — |

These are the times of the semantic search stage alone. At 4 GiB only about
2 GiB of page cache was left, and every new query read about 400 MB from disk.

## Memory for indexing

Indexing needs more than search. Qdrant's optimizer merges small segments into
larger ones, and a merge reads every full-precision vector of the segment it
builds, at random, while it builds that segment's graph. Those vectors have to
fit in the page cache next to the search working set; when they do not, the merge
reads them back from disk again and again, the indexer's calls time out, and the
indexing governor slows everything down.

The report judges this on its own, as `writeStatus` / `write_status`, from
`writeNeededBytes` / `write_needed_bytes`: the search figure above plus the
vectors of the largest merge, which is the collection's segment cap
(`max_segment_size`) or, without one, about 200 MB per Qdrant CPU. The CPU count
comes from Qdrant's telemetry and is read when Qdrant starts; without it the
estimate assumes one CPU (about 200 MB), which can understate a larger Qdrant's
merges, never overstate them. The search verdict (`status`) keeps its rules: a
deployment that rarely indexes can be fine for search and short only during a
large sync. Its figure can still rise: points deleted but not yet vacuumed hold
their quantized vector and graph links, so the quantized copy and the graph are
now counted for every stored vector (per dense vector name, from the answering
node's telemetry), which can turn `status` from `ok` to `insufficient` while
many deleted vectors wait for vacuum.

Measured on a collection with 1.23M points (1.33M stored 3072-dim float16
vectors, TurboQuant 2-bit pinned) at 4 CPU / 4 GiB:

| Segment cap | Search needs | Indexing needs | What happened |
| --- | --- | --- | --- |
| none (Qdrant's choice) | 3.6 GiB | 4.4 GiB | merges read 15-23 GiB back from disk per test run |
| 300000 KB | 3.6 GiB | 3.9 GiB | 0.1 GiB read back; same search results |

When indexing would not fit only because merges are uncapped, and the cap
PipesHub creates new collections with (300000 KB, `QDRANT_MAX_SEGMENT_SIZE_KB`,
which needs [#7478](https://github.com/pipeshub-ai/pipeshub-ai/pull/7478)) can be
shown to fit, `recommendation` is `cap_segments`. With only the host's RAM known
the report recommends nothing: that figure can show a shortfall, never that the
capped one fits. An existing collection gets the cap
from the storage reconcile (`VECTOR_STORAGE_RECONCILE_ENABLED`):
[qdrant-search-tuning.md](qdrant-search-tuning.md).

## Setting the limit

### Docker Compose

`docker-compose.yml` reads Qdrant's limit from `QDRANT_MEMORY_LIMIT` and passes
the same value to the PipesHub container, so the warning below knows the real
figure. Set it in `.env`:

```bash
QDRANT_MEMORY_LIMIT=12G
```

then recreate the containers (`docker compose up -d`). If you change the limit by
editing the compose file or an override instead, set `QDRANT_MEMORY_LIMIT` to the
same value, or the warning compares against the wrong figure.

### Helm

Set `qdrant.resources.limits.memory`. The chart passes the same value to the
PipesHub pod as `QDRANT_MEMORY_LIMIT`. The limit applies to each Qdrant pod.

## The warning on the Services page

**Workspace → Services** shows a warning under the vector database when the
estimate above is larger than the memory Qdrant has:

> The search index needs about X GB of memory to stay fast; the vector database
> has about Y GB, so searches read from disk and slow down further when several
> run at once.

The same report is at `GET /api/v1/health/vector-db/memory` (org admins only; an OAuth or personal
access token also needs `config:read`). It
never changes any service's health status.

Where the figures come from:

- **What the index needs** comes from Qdrant's collection information: the point
  count, the vector size, the quantization settings, the HNSW `m` and the number
  of points in each payload index, multiplied by the per-point figures above,
  plus 20% headroom. Points deleted but not yet cleaned up are counted for the
  quantized copy and the graph when Qdrant reports its stored vectors (from its
  telemetry); without that figure they are not counted, and the estimate reads
  lower.
- **What Qdrant has** is `QDRANT_MEMORY_LIMIT` when the deployment states it. Without it, Qdrant's own figure is
  used, and what that is depends on the release. From 1.20 Qdrant reports its cgroup (container) limit when it runs
  under one, and the host's RAM otherwise: the figure is what Qdrant can actually use, so it can show that memory
  is enough (`available_source=reported`). Before 1.20 it reports the host's RAM even inside a container, and
  PipesHub cannot read another container's limit. That figure can prove a shortfall (the index is bigger than the
  whole machine) but never that memory is enough, so with only it the page warns or stays silent and never reports
  "enough" (`available_source=host`). A stated `QDRANT_MEMORY_LIMIT` above the figure Qdrant reports is lowered to
  it.

There is no warning while the index itself is under 1 GiB, unless the limit is
below the base (the measured base, or 2 GiB when Qdrant's resident memory is
unknown): Qdrant needs that on its own, so a lower limit is reported as
`insufficient` whatever the index size. Small installs at the shipped limit
never see a warning.

**A cold working set is never "ok".** When a collection's quantized copy or graph
sits in the cold tier, every query reads it from disk, and a container that is
reclaiming page cache evicts exactly those pages. The report then counts them all
the same, with `coldHotPathBytes` giving their size. Its status is `insufficient` when
the working set does not fit (for an index of 1 GiB or more), `unknown` when the memory
Qdrant has is not known (or only the host's RAM is, before 1.20), and `layout_cold`
otherwise. `layout_cold` warns about placement; it does not prove the working set fits:
below 1 GiB of index it is shown even when `neededBytes` exceeds `availableBytes`. The indexing log says so once, at
start-up, as `vector_db.layout_cold_hot_path` (WARNING), naming each collection, the
bytes that pinning would add, and the fix. On Qdrant 1.19+, with
`QDRANT_MEMORY_LIMIT` set, the autotuner on and no tier or preset chosen, the
autotuner pins a TurboQuant or binary copy and caches the graph once the budget
holds them (below); their quantization is kept unless
`VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY=true` opts in to 1-bit codes. To place them yourself on
1.19+, set `VECTOR_MEMORY_QUANTIZED=pinned`, `VECTOR_MEMORY_HNSW=cached` and
`VECTOR_STORAGE_RECONCILE_ENABLED=true`. An older Qdrant has no tiers: upgrade it
first.

## The warning in the indexing log

The indexing service runs the same report when it starts and then every hour,
and writes it to its log as `vector_db.memory_report` (status, `needed_bytes`,
`index_bytes`, `available_bytes`, `available_source`, `points`). When the
estimate first exceeds the memory Qdrant has, it writes one WARNING,
`vector_db.memory_insufficient`, naming the setting to raise
(`limit_env=QDRANT_MEMORY_LIMIT`, `helm_value=qdrant.resources.limits.memory`)
and this page. It does not repeat the warning every hour: the next one comes
only after the index has fitted again (`vector_db.memory_recovered`, INFO) and
then outgrown the memory once more. With no `QDRANT_MEMORY_LIMIT` and an index of
1 GiB or more, it writes `vector_db.memory_limit_unknown` once, at INFO.

Indexing is reported the same way on its own: `vector_db.memory_insufficient_for_writes`
(WARNING, once, with `write_needed_gib`, `available_gib`, `recommendation` and,
when the segment cap would fix it, `cap_env=QDRANT_MAX_SEGMENT_SIZE_KB`), and
`vector_db.memory_recovered_for_writes` (INFO) when it fits again. The layout
autotuner still follows the search verdict only.

| Variable | Default | Effect |
| --- | --- | --- |
| `VECTOR_DB_MEMORY_CHECK_INTERVAL_S` | `3600` | Seconds between reports. `0` turns the check off; values under 60 are raised to 60. |

Every report also drives the layout autotuner, which keeps the layout at the heaviest tier the budget holds, one step at a time: see [vector-storage-autotune.md](./vector-storage-autotune.md).

With several indexing worker processes, only the one holding cell 0 reports;
each indexing pod reports on its own. On a vector store without a memory report
(OpenSearch, Redis, pgvector) the check does nothing after its first tick.

With telemetry on, the same figures are gauges:
`pipeshub_vector_db_memory_needed_bytes`, `pipeshub_vector_db_memory_index_bytes`,
`pipeshub_vector_db_memory_available_bytes` (labelled with its `source`),
`pipeshub_vector_db_memory_points`, `pipeshub_vector_db_memory_insufficient`
(1 while short), `pipeshub_vector_db_memory_write_needed_bytes` and
`pipeshub_vector_db_memory_write_insufficient` (1 while `write_status` is
`insufficient`; 0 for `ok` and also for `unknown` or an index under 1 GiB with a limit of at least the base, so 0
alone does not prove indexing fits),
each labelled with the `store`.

## Write-ahead log

Qdrant keeps a write-ahead log (WAL) on disk for every shard of every
collection, in segments of a fixed size: the segment it is writing, the next
one, and the last closed one. The files are sparse, so a shard that has taken
few writes uses little. Once it has taken a few segments of writes it keeps
about 1.2 to 1.6 times the segment size for as long as it exists. A collection
uses that once per shard, and once per replica on a cluster.

| Segment size | Shards | WAL on disk after 600 MB of writes (Qdrant 1.20.2) |
| --- | --- | --- |
| 256 MB | 1 | 322 MB |
| 32 MB | 1 | 38 MB |
| 32 MB | 2 | 101 MB (49 + 52) |

PipesHub creates every collection with 32 MB segments (Qdrant's own default),
except the `entities` collection (knowledge-graph entity vectors), which gets
8 MB: its writes are batches of at most 64 points, about 1 MB at 3,072
dimensions. Set `QDRANT_WAL_CAPACITY_MB` (1-1024; anything else falls back to
32 with a warning) on the PipesHub services to change it: in the Compose
`.env`, or `vectorDb.qdrantWalCapacityMb` in Helm. `entities` takes the smaller
of that value and 8: with 3,350 entity points its log, once Qdrant has flushed,
takes 10.5 MB instead of 40.9 MB; during a write burst it peaks at about
107-110 MB at either size, until Qdrant flushes. It replaces the Qdrant server's
`QDRANT__STORAGE__WAL__WAL_CAPACITY_MB`, which no longer applies to collections
PipesHub creates.

Qdrant fixes a collection's WAL size when it creates the collection, and has no
API to change it: an update that sets it answers `ok` and changes nothing, also
after a restart. Collections created before this setting keep their old size
(256 MB segments on earlier installs) until they are created again, for example
by a new embedding model or a rebuild of the vector store.

## Dense vector datatype

By default PipesHub creates every new collection with its dense vectors stored as float16 (2 bytes per dimension) instead of
Qdrant's default float32 (4 bytes). The full-precision vectors are usually most of a collection's disk, so they take
half as much: at 3072 dimensions that was about 40% less disk for the whole collection, measured on a 249k-point code
index and on a document set. In the same measurement search results did not change beyond rebuild noise
(code queries: hybrid hit@1 -0.3 points over 640 queries; documents: the same top result for all 820 queries). The
quantized copy, the HNSW graph and the memory needed for fast search (above) do not change, unless the
full-precision vectors are part of the working set (`cached` originals, or no quantization): then they count at half.

Set `QDRANT_DENSE_DATATYPE` on the PipesHub services to `float16` (the default) or `float32`; any other value is
ignored with a warning and gives float16. In Helm it is `vectorDb.qdrantDenseDatatype`. PipesHub's search already
requires Qdrant 1.10 or later, and every such release supports float16.

Qdrant fixes a collection's datatype when it creates the collection and has no way to change it. The setting applies
to collections created after it is set; existing collections keep their datatype until they are created again, for
example by a new embedding model or by "Clean up embeddings" and a reindex. Qdrant's size thresholds (when a segment
gets an HNSW index, when a filtered search scans instead of walking the graph) are in kilobytes of vectors, so with
float16 they are reached at about twice as many points. Without quantization a scan near the threshold reads about
the same bytes; with quantization it reads the quantized copy, which float16 does not shrink, so up to about twice
as many bytes.

## Disk and io_uring

Memory decides speed while the working set fits. A query that rescores reads the
full-precision vectors it rescores, and whatever of them (or of anything else)
is not in memory or in the page cache is read from disk, so the disk's
random-read rate (IOPS) sets the floor once memory runs short.

- **Disk class.** Qdrant recommends local SSDs with at least 50,000 IOPS for
  on-disk vector storage, and measured a network-mounted disk with about 6,400
  IOPS as too slow
  ([capacity planning](https://qdrant.tech/documentation/capacity-planning/)).
  Default cloud volumes are a baseline, not a target: AWS gp3 starts at 3,000
  IOPS, and a GCP `pd-balanced` volume of a few hundred GB gives about 4,000.
  On such a disk, size memory to hold the whole working set above and treat
  the disk as a fallback; if that is not possible, use local NVMe or an SSD
  class provisioned for IOPS (`pd-ssd`, Hyperdisk, gp3/io2 with provisioned
  IOPS). Measure a disk with `fio` before relying on it
  ([optimizing Qdrant](https://qdrant.tech/documentation/ops-optimization/optimize/)).
- **io_uring.** From Qdrant 1.19, `storage.performance.io_uring: auto` reads
  every structure with a cold (on-disk) placement through io_uring, so a query's
  disk reads are issued together instead of one page fault at a time; structures
  meant to sit in RAM keep using mmap
  ([Qdrant and io_uring](https://qdrant.tech/articles/io_uring/)). It helps only
  when reads actually reach the disk, most on a network disk with high latency.
  Compose sets it from `QDRANT_IO_URING` (`auto` when unset or blank, through
  the `:-auto` default; `disabled` turns it off) and Helm sets it in
  `qdrant.env`. Qdrant 1.15 to 1.18 ignore the key, so it takes effect once the
  bundled image is 1.19 or later. A value that reaches Qdrant empty or unknown
  (for example an empty `QDRANT__STORAGE__PERFORMANCE__IO_URING` in Helm's
  `qdrant.env`) stops Qdrant 1.20 at start (`enum IoUringMode does not have
  variant constructor`).
- **Seccomp.** Docker's default seccomp profile refuses `io_uring_setup`,
  `io_uring_enter` and `io_uring_register` (they fail with EPERM). Qdrant then
  falls back to mmap without a word: nothing in its log, even at trace level,
  and nothing in its telemetry. Compose therefore runs Qdrant, and only Qdrant,
  with `deployment/docker-compose/seccomp/qdrant-io-uring.json`: Docker's default
  profile (from `moby/profiles`) plus those three calls. Every other service keeps
  Docker's own profile. The profile is a copy, so a later Docker release that
  changes its default does not change it.
- **Kubernetes.** Under `hardened`, the chart gives Qdrant `seccompProfile:
  RuntimeDefault`. The container runtime's default profile may refuse io_uring
  as Docker's does, and some node images turn it off in the kernel
  (`/proc/sys/kernel/io_uring_disabled` set to 2). To allow it, copy the chart's
  profile for the node's architecture
  (`deployment/helm/pipeshub-ai/seccomp/qdrant-io-uring-amd64.json` or `-arm64`)
  to each node under the kubelet's seccomp root (usually
  `/var/lib/kubelet/seccomp/`) and set `qdrant.ioUring.localhostProfile` to its
  file name. These are the Compose profile in the OCI format the runtime reads
  (containerd reads a `Localhost` profile as OCI JSON, which has no field for
  Docker's per-capability and per-architecture conditions, so Docker's file
  would allow more than it says). That applies the profile to the Qdrant
  container only and keeps the rest of its hardened security context (chart
  README, "Qdrant and io_uring"). A `qdrant.securityContext.seccompProfile` you
  set yourself wins over `qdrant.ioUring.localhostProfile`: remove it, or set it
  to `type: Localhost` with the same `localhostProfile` yourself.
  `Unconfined` removes every syscall filter; do not use it. Neither it nor a
  `Localhost` profile overrides the node's kernel setting: with
  `kernel.io_uring_disabled` at 2 the kernel refuses every new ring.

To check whether Qdrant uses io_uring, look for io_uring file descriptors in its
process; their submission counters grow as searches read from disk:

```bash
docker compose exec qdrant sh -c 'for f in /proc/[0-9]*/fd/*; do
  case "$(readlink "$f")" in *io_uring*)
    echo "io_uring ring: $f $(grep -h SqHead "${f%/fd/*}/fdinfo/${f##*/}" 2>/dev/null)";; esac; done'
```

Each line is one ring, with its submission counter where the kernel reports one
(Linux 5.15 does not show `SqHead`; the line is still printed). No line means no
ring was open when you looked: most likely Qdrant reads through mmap (the image
is older than 1.19, the setting is `disabled`, or seccomp or the kernel refuses
io_uring), but it is not proof, so check again while searches run.

## Measuring search recall

A memory or disk change is only safe if search still finds what exact search
finds. `app/scripts/vector_recall.py` samples stored points as queries and
compares each search setting's top k with exact search's, read-only and one
request at a time:

```bash
docker compose exec pipeshub-ai python -m app.scripts.vector_recall \
  --collection records --samples 20 --k 10 \
  --config default --config ef=128 --config ef=256,oversampling=2
```

It reads Qdrant's address and key from the container's `QDRANT_HOST`,
`QDRANT_PORT` and `QDRANT_API_KEY`. Exact search reads every vector the filter
admits once per query, which on a large collection is a full scan from disk
that also evicts the page cache, so the command refuses a scan above 2 GiB per
query unless given `--allow-large-scan`. Run it off-peak, with few samples, a
`--filter`, or `--truth quantized`.

## Keeping the quantized vectors in RAM (`always_ram`)

Qdrant can hold the quantized vectors in its own process memory instead of the
page cache (`memory: pinned`, or the older `always_ram: true`). They then never
leave memory, but that memory cannot be reclaimed: if the limit is too small,
Qdrant is killed for running out of memory instead of slowing down. The default
layout pins the 2-bit codes on purpose, because at 384 bytes a point at 1536
dimensions they are small, and the autotuner moves them to `cached` at the first
report that finds them outgrowing `QDRANT_MEMORY_LIMIT`; keep headroom for what is
ingested between reports. With the autotuner off (`VECTOR_STORAGE_AUTOTUNE=off`)
or a tier set by hand, size the limit with the tables above.

Changing a tier with Qdrant's update-collection API makes Qdrant rebuild every
segment in the background: heavy disk I/O, and temporarily more disk space while
old and new segments coexist. With `VECTOR_STORAGE_RECONCILE_ENABLED=true` and no
tier chosen, PipesHub resets a legacy `always_ram` to `false` on its next storage
reconcile, keeping the quantization's type and parameters; a copy with a Qdrant
1.19+ memory tier is left alone unless `VECTOR_MEMORY_QUANTIZED` asks for another
tier (see [storage layout](qdrant-search-tuning.md#storage-layout-of-new-collections)).

## Datastore memory settings on small machines

The Compose deployment reads these optional variables from `.env`. Leaving one
unset keeps the default below.

| Variable | Default | Controls |
|---|---|---|
| `MONGO_CACHE_GB` | `1` | WiredTiger cache size (GB) |
| `MONGO_MEMORY_LIMIT` / `MONGO_MEMORY_RESERVATION` | `2G` / `512M` | MongoDB container limit and reservation (`docker-compose.yml` only; `docker-compose.build.neo4j.yml` sets no MongoDB limit or reservation) |
| `QDRANT_MEMORY_LIMIT` / `QDRANT_MEMORY_RESERVATION` | `6G` / `2G` (`4G` / `2G` in `docker-compose.build.neo4j.yml`) | Qdrant container limit and reservation |
| `NEO4J_HEAP_INITIAL` / `NEO4J_HEAP_MAX` | derived | Neo4j JVM heap at start and at most. Set one only to pin it |
| `NEO4J_PAGECACHE` | derived | Neo4j page cache. Set it only to pin it |
| `NEO4J_MEMORY_LIMIT` / `NEO4J_MEMORY_RESERVATION` | `4G` / `2G` | Neo4j container limit and reservation. The heap, page cache, direct memory and transaction memory are derived from the limit when Neo4j starts, and Neo4j refuses to start in less than 3977M unless you pin the heap |

- Neo4j also uses memory outside the heap and page cache (thread stacks,
  metaspace, code cache, network buffers). The start-up script (`neo4j/memory-entrypoint.sh`)
  budgets for it and derives the heap (half of what remains) and the page cache
  (the other half) from `NEO4J_MEMORY_LIMIT`, so raising the limit is the
  normal way to give Neo4j more memory.
- A size you pin is used as given. If the pinned heap, page cache and the
  memory the script budgets for exceed the container limit, Neo4j starts with a
  warning in its log and can be killed by the kernel for memory: the old
  defaults (a 2G heap and a 1G page cache in a 4G container) are such a split,
  so remove old `NEO4J_HEAP_*` and `NEO4J_PAGECACHE` lines from `.env` unless
  you chose them on purpose.
- A reservation is not a cap. The container limit is what protects the rest of
  the machine, so lower the limit and let the heap follow it.
- The Neo4j page cache holds the graph store. If the store outgrows it, graph
  queries read from disk and slow down; raise `NEO4J_MEMORY_LIMIT` first.
- Transaction memory is derived too: 30 % of the heap is shared by every running
  transaction, and one transaction may take at most half of it, so a heavy
  statement is refused with a memory error instead of ending the server.
  `NEO4J_dbms_memory_transaction_total_max` and `NEO4J_db_memory_transaction_max`
  override it (`0` means no limit).
- Neo4j does not start if the initial heap is larger than the maximum.

If your override file already sets the `NEO4J_dbms_memory_*` keys, it keeps
working: those key names are unchanged.
