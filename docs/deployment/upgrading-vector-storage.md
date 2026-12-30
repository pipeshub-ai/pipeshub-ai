# Upgrading: Qdrant 1.20 and the self-correcting vector layout

What changes for an existing deployment when it upgrades to this release, what to check before and after, and how to
opt out. The design and measurements are in [vector-storage-autotune.md](./vector-storage-autotune.md).

## What changes

- **Qdrant 1.15 → 1.20.2.** Qdrant migrates its storage one minor release at a time and cannot go back. Compose's
  `install.sh` and the Helm loop in the chart README walk the steps for you.
- **New collections** (a fresh install, or a collection created after the upgrade) get the balanced layout when no
  layout is configured: TurboQuant 2-bit vectors pinned in RAM and the HNSW graph cached. On a Qdrant older than 1.19
  they keep the old default (int8 in RAM).
- **New collections store their dense vectors as float16** instead of float32 (`QDRANT_DENSE_DATATYPE`, default
  `float16`; [vector-db-sizing.md](./vector-db-sizing.md#dense-vector-datatype)). The full-precision vectors take half
  the disk, and search results did not change measurably. Existing collections keep float32 until they are created
  again.
- **Existing collections are not rebuilt by the upgrade.** They keep their layout. The layout autotuner changes them
  only if the memory report says Qdrant is short of memory, one step at a time:
  1. write-path payload indexes to cold (in place, seconds);
  2. if still short at the next check: TurboQuant 2-bit, which rebuilds every segment in the background.
     Search keeps working throughout. On staging (9.7 M points, 74 segments, pd-balanced disk) it took about 4–5 h.
  Rebuilds run one at a time, and a new one starts at least 6 h after the last one started
  (`VECTOR_STORAGE_AUTOTUNE_MIN_INTERVAL_S`, at least 600 s); the in-place first step does not wait for it.
  A healthy deployment sees no change at all.

## Before you upgrade

- **Disk:** the Qdrant volume needs free space for a few segments being rebuilt at once, not a second copy of the
  collection. Keep at least 20% of the volume free. Staging needed about 2 GB extra at peak.
- **Memory limit:** keep `QDRANT_MEMORY_LIMIT` (Compose) or `qdrant.resources.limits.memory` (Helm) at what it is.
  The memory report compares against it, and raising it is no longer the fix for a large corpus.
- **Backup:** `install.sh` offers a copy of the volume before it walks Qdrant releases. Take it if you cannot
  re-index from the sources.

## Upgrading

- **Docker Compose:** `./install.sh --upgrade`. See
  [Qdrant storage upgrades](../../deployment/docker-compose/ADVANCED_DEPLOYMENT.md#qdrant-storage-upgrades).
  Starting `docker compose up -d` directly on an older volume refuses to start Qdrant (exit 78) instead of
  corrupting it.
- **Helm:** run the stepped loop in the chart README, "Upgrading Qdrant". A plain `helm upgrade` that skips more than
  one minor fails at the upgrade check before anything changes.

## After the upgrade: what to watch

| Log event | Meaning |
|---|---|
| `vector_db.memory_insufficient` | The search-critical data does not fit Qdrant's memory; the autotuner will act |
| `vector_storage.autotune.decision` | The step it chose (or why it waited) in `reason`, with the memory needed and available |
| `vector_storage.autotune.decision` with `reason=exhausted` (WARNING) | Every step is done and memory is still short: add memory or nodes |

While a rebuild runs, `GET /collections/records/optimizations?with=queued` on Qdrant lists the remaining segments
under the "config mismatch" optimizer.

## Opting out or taking control

| You want | Set |
|---|---|
| See what it would do, change nothing | `VECTOR_STORAGE_AUTOTUNE=plan` |
| No autotuning at all | `VECTOR_STORAGE_AUTOTUNE=off` |
| A fixed layout of your own | `VECTOR_QUANTIZATION` / `VECTOR_TURBO_BITS` / a `VECTOR_MEMORY_*` tier, or `VECTOR_STORAGE_PRESET` other than `default`. The autotuner then never changes it |
| Allow the lossy last step (TurboQuant 1-bit, about 1–2 points of recall) | `VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY=true` |

On Helm these are under `vectorDb.*` in `values.yaml`.

**Going back:** Qdrant storage cannot be downgraded, but the layout can change in either direction. Set the layout you
want explicitly and turn on reconcile, which is off by default because each change rebuilds every segment:
`VECTOR_STORAGE_RECONCILE_ENABLED=true` in the Compose `.env` (then `docker compose up -d`, which recreates the app so
it reads the new value), or `vectorDb.reconcileEnabled: "true"` on Helm. The next record indexed starts the change, one
step at a time. Each step logs `vector_db.storage_reconcile.applied` at INFO with the `field` it set and how many are
`remaining`; while Qdrant is still optimizing, a pending step waits and `vector_db.storage_reconcile.deferred` (with the
`pending` fields) is logged once per collection per process. Turn it off again only when the collection's config (Qdrant's
`GET /collections/<name>`) shows the layout you chose. `remaining=0` is not enough: it counts the steps that were pending
when that step ran, and a step can leave another one behind (a legacy scalar copy with `always_ram: true` changed to
binary keeps `always_ram: true`, and setting it to `false` is a second step). The autotuner itself never moves to a
heavier layout.

The dense vector datatype is the exception: reconcile cannot change it, because Qdrant fixes it when it creates a
collection. `QDRANT_DENSE_DATATYPE=float32` (`vectorDb.qdrantDenseDatatype: float32` on Helm) applies only to
collections created afterwards; a float16 collection becomes float32 only when it is created again (Workspace >
Connectors > "Clean up embeddings" and a reindex, or a new embedding model). Rolling the app back to the previous
release leaves float16 collections working; its memory report counts their full-precision vectors at 4 bytes per
dimension instead of 2, which only overstates the memory needed.
