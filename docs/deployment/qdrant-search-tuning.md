# Tuning Qdrant search accuracy

PipesHub searches Qdrant with two legs, a dense (embedding) leg and a keyword
leg, and fuses them with reciprocal rank fusion. The dense leg is approximate:
it walks an HNSW graph and scores candidates on an int8 copy of the vectors
before re-scoring the best ones with the full-precision originals. Three
settings control how much accuracy that approximation gives up. The defaults
are the values that measured best; the environment variables below change them
without a rebuild.

## Query-time settings

| Variable | Default | What it does |
| --- | --- | --- |
| `QDRANT_HNSW_EF` | `256` | How many graph candidates a search keeps (the HNSW beam). Higher is more accurate and a little slower. `0` uses the collection's own default, which is the `ef_construct` it was built with (100 on collections built before this setting existed). |
| `QDRANT_OVERSAMPLING` | per quantization (below) | How many times the requested depth the quantized scan passes to the full-precision re-score. `1` re-scores only the requested depth. Set, it applies to every collection with re-scoring on. |

Unset, the oversampling and re-scoring follow the collection's own
quantization, read from Qdrant and cached for five minutes:

| Quantization | Oversampling | Re-score | Why |
| --- | --- | --- | --- |
| int8 scalar (the default before Qdrant 1.19), product | 1.5 | on | measured below |
| binary `one_bit` | 3 | on | Qdrant's guidance for 1-bit binary; staging needed it too |
| binary `one_and_half_bits` / `two_bits` | 2.5 / 2 | on | more bits keep more of the order; not measured |
| TurboQuant `bits1` / `bits1_5` / `bits2` | 3 / 2.5 / 2 | on | Qdrant re-scores these by default; same reasoning as binary |
| TurboQuant `bits4` / `bits8`, none | Qdrant's default | Qdrant's default | the query is scored at full precision |

Both apply to the dense leg only and take effect on the next search. A value that
is not a finite number in range (`QDRANT_HNSW_EF` 0-4096, `QDRANT_OVERSAMPLING`
1-4, `QDRANT_HNSW_EF_CONSTRUCT` 4-4096) is ignored with a warning and the default
is used.

What changed, measured on 100,785 block-level points of five public retrieval
benchmarks (1024-dimensional `bge-large-en-v1.5`, three independently built
collections, 3,677 queries):

- The dense leg recovered 99.9% of the exact top 40 (97.1% before). On the
  hardest benchmark slice the dense-only nDCG@10 loss against exact search
  fell from about 10% to about 3.7%.
- The fused (hybrid) ranking, which is what users see, was already within
  0.1-0.2% of exact search and stays there: no setting lost accuracy.
- Searches restricted to one organization or scope are exact in practice.
  Qdrant scans a filtered set of up to about 20,000 vectors directly instead
  of walking the graph, and the larger candidate pool removes the remaining
  int8 ordering errors (recall 0.97-0.98 before, 1.000 after).
- Latency: about +1 % warm p95 at one client and about +5 % at 16 concurrent
  clients. On a cold cache the one-client p95 rose from 8.9 ms to 10.4 ms
  (+17 %), because the wider beam and the extra re-scored vectors are read from
  disk.

Memory: re-scoring reads about 50% more full-precision vectors per query. They
are memory-mapped, so this shows up as page cache, not process memory, but
under a tight memory limit it means a few more disk reads per search (see
[sizing the vector database](vector-db-sizing.md)). Set `QDRANT_OVERSAMPLING=1`
to turn it off.

### One re-score for the collection

Qdrant re-scores inside each segment: with 12 segments and a depth of 102 at an
oversampling of 2, one search reads about 2,450 full-precision vectors at random.
Segments are capped (below), so these reads grow with the collection, and once
the vectors no longer fit the page cache a search waits for the disk.

In a collection with an int8 or a TurboQuant `bits2` copy (the default) and more
than a few segments, the dense leg is therefore sent in two steps of one request:
the quantized copy picks a single pool over all segments, and only that pool is
scored at full precision. The pool is four times what one segment re-scored, and
at least 400. The filter applies to both steps. `QDRANT_OVERSAMPLING` still scales
the pool.

The second step costs about 2 ms of CPU, so it is used only where it saves disk
reads: when the filter admits about 150,000 points or more, told by Qdrant's own
estimate (under a millisecond, kept for five minutes per filter), or lists 5,000
records or more. Narrower searches, and any whose size cannot be told, are sent
as before.

Measured on 1M synthetic 1536-dimensional points in 12 segments, Qdrant 1.20.2
with 4 CPUs and 2 GiB: a query not seen before took 0.16 s instead of 0.53 s, a
search sent as four phrasings 0.87 s instead of 2.5 s, and with eight such
searches at once 8.7 s instead of 24 s. Searches over 2% or 0.2% of the points
took as long as before. Recall against exact search was the same, and 200 of 200
result lists were identical. On 200,000 vectors built to be nearly tied,
recall@102 was 0.927 against 0.928 (`bits2`) and 0.940 against 0.940 (int8).

Binary copies and the coarser TurboQuant ones keep the re-score per segment: on
the nearly tied vectors a 1-bit copy lost 16 to 22 points of recall with one pool.

### Filtered searches (ACORN)

On Qdrant 1.16 or later the dense leg asks for ACORN (`max_selectivity` 0.7, a
constant, not a setting). Qdrant scans a segment's filtered points directly
while fewer than its `full_scan_threshold` pass the filter (5,000 points of
1024-dimensional float16 vectors); above that it walks the graph through
passing points only. A record-level filter admitting a quarter of a segment
leaves islands that walk cannot leave: recall@50 fell to 0.76 on average, and
to 0.14 for one query. ACORN also steps through a failing neighbour's
neighbours. On a 21k-point test corpus with such a filter it brought recall@50
to 0.98–0.99 on average, with 0.86–0.92 for the worst query (0.79 and as low
as 0.02 without it), at 4 to 8 ms (p50) where it acts.

Qdrant decides per segment, and only on the graph walk above: it uses ACORN
when its estimate of the segment's points that pass the filter is 70 % of the
segment's points or less. Unfiltered searches, and filters small enough for the
direct scan, are unchanged. A filter on the organisation alone is not exempt:
by default every organisation shares one `records` collection, so an
organisation holding 70 % of a segment or less takes ACORN there too.

On an older server the leg is sent as before, and the service logs
`vector_db.qdrant.acorn_off` once. So does a server whose release cannot be
read within 2 seconds; the service reads it again after 30 seconds and logs
`vector_db.qdrant.acorn_on` when it turns on.

## Build-time setting

| Variable | Default | What it does |
| --- | --- | --- |
| `QDRANT_HNSW_EF_CONSTRUCT` | `256` | Candidates considered per link when the graph is built. A better graph finds more of the true neighbours at no cost per search. |

This applies to collections created after it is set. A collection that already
exists keeps the value it was built with; a new embedding model or a rebuild of
the vector store creates the collection again and picks up the new value. On
the benchmark above the same collection built with 256 instead of 100 lost
about 1.5% dense-only nDCG on the hardest slice, against about 10% before,
with the same build time, disk size and search latency. Going to 32 links per
node (`m`) gave no further gain.

## Stable result order

Reciprocal rank fusion gives equal scores to a dense-only hit and a
keyword-only hit of the same rank, and Qdrant returns equal scores in a
different order on each call. In a test of 300 queries run twice against the
same collection, 84% returned a different top 20 order and 13% a different top
20 set, although each leg alone was identical across runs. PipesHub now asks
Qdrant for two extra results, sorts by score and then point id, and keeps the
requested number. After that the two runs were identical for all 300 queries.
This makes the order of ties stable; it is not a guarantee. The extra margin covers
ties that reach two results past the cut, and a longer run of equal scores at the
cut is still trimmed by Qdrant in its own order before the sort.

## Storage layout of new collections

These settings choose how collections created after they are set are
quantized and where each structure lives. They are read by the indexing and
query services; set them on both.

Unset, Qdrant 1.19 and later create a collection with the balanced layout:
TurboQuant 2-bit pinned in RAM, the HNSW graph `cached`, the originals, sparse
index and payload on disk (recall and sizing in
[vector-storage-autotune.md](vector-storage-autotune.md)). An older or
unreadable server gets int8 scalar with every bulk structure on disk, as
before. Any of the settings below means the operator chose the layout, and the
default is not applied; `VECTOR_QUANTIZATION=scalar` keeps int8. A chosen
quantization without `VECTOR_MEMORY_QUANTIZED` or `VECTOR_MEMORY_HNSW` still gets
the graph cached on 1.19+, and the copy pinned for TurboQuant or binary and cached
for int8, which the layout autotuner never moves (otherwise Qdrant would put the
copy on disk with the originals); set those tiers to choose otherwise. Existing
collections are never changed by the default; the layout autotuner moves them
within the memory budget ([vector-storage-autotune.md](vector-storage-autotune.md)).

| Variable | Values | What it does |
| --- | --- | --- |
| `VECTOR_STORAGE_PRESET` | `default`, `balanced`, `low_memory` | `default` is the store's own default above. `balanced` chooses that layout explicitly, on any server that can build it. `low_memory` is the layout staging ran before TurboQuant: 1-bit binary quantization pinned in RAM and scored with an 8-bit query, the HNSW graph `cached`, the originals, sparse index and payload on disk. The variables below override single parts of it. |
| `VECTOR_QUANTIZATION` | `none`, `scalar`, `product`, `binary`, `turbo` | Quantization type. Choosing another type than the preset's drops the preset's encodings. |
| `VECTOR_BINARY_ENCODING` | `one_bit`, `one_and_half_bits`, `two_bits` | Bits per dimension of a binary copy (Qdrant 1.15+). |
| `VECTOR_BINARY_QUERY_ENCODING` | `default`, `binary`, `scalar4bits`, `scalar8bits` | How the query is encoded against a binary copy (Qdrant 1.15+). |
| `VECTOR_TURBO_BITS` | `1`, `1.5`, `2`, `4`, `8` (or `bits1` ... `bits8`) | TurboQuant bits (Qdrant 1.18+, `8` needs 1.20). |
| `VECTOR_MEMORY_ORIGINALS`, `_QUANTIZED`, `_HNSW`, `_PAYLOAD`, `_PAYLOAD_INDEXES`, `_SPARSE_INDEX` | `pinned`, `cached`, `cold` | Qdrant 1.19+ memory tier of that structure. `pinned` is not allowed for the originals or the payload. |

A value outside the list is ignored with a warning. A combination no store can
build (an encoding without its quantization type, `pinned` originals) makes
collection creation fail with the reason.

**Datatype of the originals.** `QDRANT_DENSE_DATATYPE` is `float16` (default)
or `float32`; any other value is ignored with a warning and gives float16. It
stores the full-precision dense vectors of a new Qdrant collection at 2 or 4
bytes per dimension; the quantized copy is built from them either way. It is not
a layout choice: setting it does not stop the autotuner, and reconcile never
changes it, because Qdrant fixes it at creation. Measurements and what happens
to existing collections: [vector-db-sizing.md](vector-db-sizing.md#dense-vector-datatype).

**One optimization at a time.** Every new Qdrant collection is created with
`optimizers_config.max_optimization_threads = 1`: it runs one optimization job
at a time instead of as many as the CPUs allow. On a large first index several
jobs at once saturated a small Qdrant's disk and stalled every write behind
them; one at a time keeps peak disk traffic to one job. The cost is a slower
backlog: segments not yet indexed wait longer for their index build, and until
then search scans them in full, so search on that collection is slower until
the backlog drains. The limit is per shard, not server-wide: several
collections indexing at once run one job each, and so does each shard of one
collection. PipesHub does not set `shard_number`, so a standalone Qdrant gives a
collection one shard, while a distributed (cluster) Qdrant defaults to one shard
per node, and each of those shards can run its own job. It is not a setting.
An existing collection keeps the value it was created with (the server default
of as many jobs as the CPUs allow for most collections; the record index was
already created with 1) until the storage reconcile below changes it, when
needed.

**Segment size cap.** Every new Qdrant collection is created with
`optimizers_config.max_segment_size = 300000` (KB of vector data, about 50k
points at 3072-dim float16, about 200k at 768-dim). Left unset, Qdrant picks
about 256 MB per CPU. A merge reads every vector of the segments it joins, at
random, while it builds the new segment's graph, so the page cache has to hold
the merge's vectors. Under a 4 GiB limit, with about 2.4 GiB taken by the
pinned quantized copy, the keyword payload indexes and the process itself, only
about 1.6 GiB of cache was left, and merges into 0.6-0.85 GiB segments evicted
what they were about to read: the same write load (6 rounds of 30k deletes and
30k upserts on a 1.05M-point copy of a live collection, 4 CPU / 4 GiB) read
15-23 GiB back from disk and hit the memory limit 46-64k times on the defaults,
against 0.1 GiB and 782 times with the cap, and finished in 534 s instead of
1,443-1,978 s. A 600000 cap helped only partly (3.4 GiB, 15k). Top-10 search
results against the defaults: 92 of 100 queries identical, 98.8% of the score
slots equal. The cost is more, smaller segments (10 became 14-17 on that copy),
which each query searches; idle search latency stayed within noise.
`QDRANT_MAX_SEGMENT_SIZE_KB` sets another cap; a large collection on a Qdrant
with plenty of memory may want a larger cap and fewer segments. `0` leaves the
cap to Qdrant for new collections and stops reconcile from setting one; it does
not remove a cap an existing collection already has. An existing collection gets
the cap from the storage reconcile below, the default 300000 too when the
variable is unset; Qdrant applies it in seconds without a rebuild, and existing
larger segments are not split, they stop growing.

**Keyword payload indexes on disk.** The keyword payload indexes created with a
new collection, when it gets no payload index tier (`VECTOR_MEMORY_PAYLOAD_INDEXES`
unset), are created with `on_disk: true`: memory-mapped, so the parts filters read
stay in the page cache and the rest is reclaimable, instead of the whole index in
process memory. On the copy above, 11 keyword indexes held about 0.6 GiB of
process memory; on disk, peak process memory fell from 2.33 to 1.79 GiB with the
same search results. A tier, when set, goes on a new collection's indexes in the
same way. An index added later to an existing collection (a missing one the index
check creates) gets neither and keeps Qdrant's default placement, and an existing
index keeps its placement: storage reconcile does not move payload indexes. On
Qdrant 1.20.2 sending the index again with other parameters moves it in place, as
the layout autotuner does for a cold tier ([vector-storage-autotune.md](vector-storage-autotune.md)).

**How Qdrant gets them.** A structure with a tier is sent its `memory` field
and the legacy flag beside it: `on_disk: false` only for `pinned`, so `cached`
stays memory-mapped on a server that ignores `memory`. A structure without a
tier is sent only the legacy flag, as before. Over gRPC an older server drops
fields it does not know without an error, so PipesHub reads the server version
first and refuses tiers before 1.19, TurboQuant before 1.18 and binary
encodings before 1.15. While the version cannot be read it sends none of these
either: the create fails and is tried again, rather than risk a server that
ignores them. A payload index tier is set on the indexes of a new
collection only.

**Other stores.** OpenSearch builds `none` and `scalar`; a `cached` tier on the
originals, quantized vectors or HNSW graph preloads their Lucene files
(`index.store.preload`), `cold` is how it reads them anyway, and anything else
is refused. Redis keeps everything in RAM: it accepts only `none` and `pinned`
tiers; its own `dense_dtype` (FLOAT16 by default, as Qdrant's originals now
are) is the lever for size.
pgvector stores every space as halfvec with a 1-bit copy searched with a
1-bit query and re-ranked; it accepts only `binary` with `one_bit` and a
`default` or `binary` query, and no tier. A quantization left at its default is
not checked on any store, as before.

**Existing collections.** None of this changes a collection that exists. With
`VECTOR_STORAGE_RECONCILE_ENABLED=true` the storage reconcile moves one setting
per pass toward the layout. On Qdrant its first step, when needed, is one
optimization thread (above), then the segment cap (above: `QDRANT_MAX_SEGMENT_SIZE_KB`,
or 300000 when it is unset; nothing at `0`); after that, only settings that were chosen: the
quantization type and encodings only when the preset or `VECTOR_QUANTIZATION`
and its encodings name them, and a tier only when its variable is set. A
structure that already has a tier nobody chose here keeps it, and a quantized
copy whose `always_ram` is reset keeps its type and parameters. Every change
of a quantization, its tier or the HNSW tier rewrites every segment, so run it
with disk headroom. Payload index tiers are not reconciled.
