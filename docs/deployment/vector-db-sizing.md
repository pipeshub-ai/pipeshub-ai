# Sizing the vector database (Qdrant)

Search stays fast only while the parts of the index that every query touches fit
in Qdrant's memory. This page says how much memory that is for a given corpus,
what happens below it, and how PipesHub warns you.

## Why memory decides search speed

In the disk-backed layouts (int8, and collections created before Qdrant 1.19), PipesHub stores every large Qdrant
structure on disk and memory-maps it, so a collection never makes Qdrant run out of memory; speed is the cost
instead. The balanced layout, the default for new collections on Qdrant 1.19+, pins its TurboQuant 2-bit codes in
Qdrant's memory: they cannot be reclaimed, so Qdrant needs room for them and is killed for running out of memory if
the limit is too small (see "Keeping the quantized vectors in RAM" below). Each
query walks four structures:

- the **quantized vectors**, a compact int8 copy of every vector that the
  nearest-neighbour search compares against;
- the **HNSW graph**, the links between neighbouring vectors;
- the **sparse (keyword) index**;
- the **payload indexes** on the fields every search filters on (organization,
  connector, record group, record).

The operating system keeps recently read file pages in its page cache. Under a
container memory limit, that cache shares the limit with Qdrant's own process
memory. When the four structures fit in what is left, queries are served from
memory. When they do not, each new query reads them back from disk, and queries
running at the same time wait on that disk.

The full-precision vectors are not part of this working set. A query reads only
the few dozen it rescores (about 1.5 times the requested depth; see
[tuning Qdrant search accuracy](qdrant-search-tuning.md)), so they can stay on
disk without slowing search.

## How much memory

```text
memory needed ≈ points × (dimensions + 374 bytes) + 2 GiB
```

- **points** is the number of chunks in the vector database. One record usually
  becomes several chunks. The warning described below reports the current count.
- **dimensions** is the embedding size: 1024 for the default local model
  (`BAAI/bge-large-en-v1.5`), 1536 for OpenAI `text-embedding-3-small` and
  `text-embedding-ada-002`, 3072 for `text-embedding-3-large`.
- **374 bytes per point** covers the rest of the working set: 4 bytes of scalar
  quantization overhead, about 60 for the HNSW graph (at the default `m=16`),
  about 50 for the sparse index, and about 260 for the payload indexes
  (about 65 bytes for each indexed field a point carries, four on average).
- **2 GiB** is Qdrant's own process memory on a large collection.

The per-point figures were measured on a 5.08 million-point collection with 1536
dimensions:

| Part of the working set | Size on disk | Per point |
| --- | --- | --- |
| Quantized vectors (int8) | 7.8 GiB | 1,640 bytes |
| Payload indexes | 1.24 GiB | 263 bytes |
| HNSW graph | 0.28 GiB | 58 bytes |
| Sparse index | 0.23 GiB | 48 bytes |
| Qdrant itself | about 2 GiB | — |
| **Total** | **about 11.5 GiB** | |

The full-precision vectors of the same collection took 31 GiB, and the whole
collection 46 GiB on disk; neither number decides speed. Those vectors were
float32; new collections store them as float16 by default, half that size (see
[dense vector datatype](#dense-vector-datatype)).

### Memory needed by corpus size

| Points (chunks) | 1024 dimensions | 1536 dimensions | 3072 dimensions |
| --- | --- | --- | --- |
| 100,000 | 2.1 GiB | 2.2 GiB | 2.3 GiB |
| 500,000 | 2.7 GiB | 2.9 GiB | 3.6 GiB |
| 1,000,000 | 3.3 GiB | 3.8 GiB | 5.2 GiB |
| 2,000,000 | 4.6 GiB | 5.6 GiB | 8.4 GiB |
| 5,000,000 | 8.5 GiB | 10.9 GiB | 18.0 GiB |
| 10,000,000 | 15.0 GiB | 19.8 GiB | 34.1 GiB |
| 20,000,000 | 28.0 GiB | 37.6 GiB | 66.2 GiB |

Set Qdrant's memory limit to at least this figure, and leave room for the corpus
to grow. Read it the other way to see what a limit holds:

| Qdrant memory limit | 1024 dimensions | 1536 dimensions | 3072 dimensions |
| --- | --- | --- | --- |
| 4 GiB | 1.5M points | 1.1M points | 0.6M points |
| 6 GiB | 3.1M points | 2.2M points | 1.2M points |
| 8 GiB | 4.6M points | 3.4M points | 1.9M points |
| 12 GiB | 7.7M points | 5.6M points | 3.1M points |
| 16 GiB | 10.7M points | 7.9M points | 4.4M points |

With more than one Qdrant node, each node needs memory for the shards it holds.
A collection with one shard sits whole on one node however many nodes there are.

## What happens below it

Nothing fails; search slows down, and it slows down more under load. Measured on
the 5.08 million-point collection above, which needs about 11.5 GiB:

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
  of points in each payload index, multiplied by the per-point figures above.
  It lands within about 5% of the files on disk, on the low side. Points deleted
  but not yet cleaned up are counted for the quantized copy and the graph when
  Qdrant reports its stored vectors (from its telemetry); without that figure
  they are not counted, and the estimate reads lower.
- **What Qdrant has** is `QDRANT_MEMORY_LIMIT` when the deployment states it. Without it, Qdrant's own figure is
  used, and what that is depends on the release. From 1.20 Qdrant reports its cgroup (container) limit when it runs
  under one, and the host's RAM otherwise: the figure is what Qdrant can actually use, so it can show that memory
  is enough (`available_source=reported`). Before 1.20 it reports the host's RAM even inside a container, and
  PipesHub cannot read another container's limit. That figure can prove a shortfall (the index is bigger than the
  whole machine) but never that memory is enough, so with only it the page warns or stays silent and never reports
  "enough" (`available_source=host`). A stated `QDRANT_MEMORY_LIMIT` above the figure Qdrant reports is lowered to
  it.

There is no warning while the index itself is under 1 GiB, unless the limit is
below the 2 GiB base figure: Qdrant needs that on its own, so a lower limit is
reported as `insufficient` whatever the index size. Small installs at the
shipped limit never see a warning.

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

A report that says memory is short also drives the layout autotuner, which moves the collection one step toward fitting: see [vector-storage-autotune.md](./vector-storage-autotune.md).

With several indexing worker processes, only the one holding cell 0 reports;
each indexing pod reports on its own. On a vector store without a memory report
(OpenSearch, Redis, pgvector) the check does nothing after its first tick.

With telemetry on, the same figures are gauges:
`pipeshub_vector_db_memory_needed_bytes`, `pipeshub_vector_db_memory_index_bytes`,
`pipeshub_vector_db_memory_available_bytes` (labelled with its `source`),
`pipeshub_vector_db_memory_points`, `pipeshub_vector_db_memory_insufficient`
(1 while short), `pipeshub_vector_db_memory_write_needed_bytes` and
`pipeshub_vector_db_memory_write_insufficient` (1 while `write_status` is
`insufficient`; 0 for `ok` and also for `unknown` or an index under 1 GiB with a limit of at least 2 GiB, so 0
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
page cache (`always_ram: true` in the collection's quantization config). They
then never leave memory, but that memory cannot be reclaimed: if the limit is
too small, Qdrant is killed for running out of memory instead of slowing down.
For that reason the disk-backed int8 layout (the default before Qdrant 1.19) creates collections with
`always_ram: false`. The balanced layout, the default for new collections on Qdrant 1.19+, pins its 2-bit codes
(`memory: pinned`) on purpose, because at 384 bytes a point at 1536 dimensions they are small enough to fit; size
`QDRANT_MEMORY_LIMIT` for them with the table above, or the memory report warns and the autotuner acts.

Turning it on with Qdrant's update-collection API makes Qdrant rebuild the
quantized data of every segment in the background: heavy disk I/O, and
temporarily more disk space while old and new segments coexist. If
`VECTOR_STORAGE_RECONCILE_ENABLED=true` is set, PipesHub resets the setting to
`false` on its next storage reconcile, keeping the quantization's type and
parameters. A copy placed with a Qdrant 1.19+ memory tier (`memory: pinned`)
is left alone unless `VECTOR_MEMORY_QUANTIZED` asks for another tier (see
[storage layout](qdrant-search-tuning.md#storage-layout-of-new-collections)).

With memory tiers the estimate follows them: a structure in `pinned` or
`cached` counts, full-precision vectors included when they are `cached`, and a
structure in `cold` does not, since it is read from disk by choice. A
structure without a tier counts as before. Binary and TurboQuant copies are
counted at their bits per dimension.

Raising the memory limit to the figure above gives the same speed without the
out-of-memory risk, so prefer that.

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
