# GitHub code sync over git

The GitHub connector reads a repository's file list and file contents over git smart HTTP (a shallow, tree-only fetch, then the
needed blobs by id) instead of one REST call per file. Per-file REST stays as the fallback: any failure of git, of its startup
probe, or a repository git cannot list is served by REST, and a sync never fails because git was unavailable.

At index time a file is read from the cache by its blob id. A file the cache does not hold (a chunk of blobs the sync could
not fetch and left to REST, or an evicted one) is fetched from git by its id first; reads that miss at the same time share
one fetch, which starts once no other miss has joined it for 25 ms (at most 150 ms). Each such fetch adds one pack to the cache until the next full sync of the
repository evicts it; the next fetch counts that pack against `PIPESHUB_CONNECTOR_CACHE_MAX_BYTES`, and a fetch heartbeats its staging folder's owner file while it runs, so a replica sharing the volume does not sweep it. The cache repository has no refs: never consolidate its packs with a plain `git repack -a -d` (it
deletes every object); use `--keep-unreachable`. Only when that fetch fails, is refused, or takes longer than 60 s does the read use REST. After a fetch fails or
stalls at the host, reads of that repository use REST at once for 60 s, doubling with each further failure up to 30 minutes, and a
fetch that succeeds ends the wait. These fetches are not counted in the measurements that choose between git and REST for
a sync. A file found over the content limit only then is
stored with content indexing off and the same reason a sync gives, not as a failure.

## Settings

| Variable | Compose / Helm value | Default | Meaning |
| --- | --- | --- | --- |
| `GITHUB_FULL_SYNC_CONTENT_SOURCE` | `config.githubFullSyncContentSource` | `auto` | `auto`: git when it is cheaper than REST for that sync, REST otherwise or on failure. `api`: git off (the kill switch). `git`: git whenever it can run. In both `auto` and `git`, a chunk whose host stalls is left to the next full sync (at most four waits for the host per repository and sync), and once a repository's host has stalled three full syncs running, its files still to be read are read per file by REST once (and its index-time reads back off to REST, as after a failed fetch); a full sync with no stall ends the count. |
| `PIPESHUB_CONNECTOR_CACHE_DIR` | `config.connectorCacheDir` | `/data/pipeshub/connector-cache` | Where fetched repositories are cached. It holds source code of private repositories: keep it on the persistent data volume, readable by the service user only. |
| `PIPESHUB_CONNECTOR_SCRATCH_DIR` | `config.connectorScratchDir` | `/data/pipeshub/connector-scratch` | Per-sync scratch indexes (created with mode 0700). Unset, a private directory in the temp directory is used. |
| `PIPESHUB_CONNECTOR_CACHE_MAX_BYTES` | `config.connectorCacheMaxBytes` | empty | The most bytes the cache may use, as a number of bytes. Empty: the free space of the volume. A value that is not a byte count turns git mode off and logs it. |

## Deployment

- **Compose:** the directories are inside the `pipeshub_data` volume the application already mounts at `/data/pipeshub`; nothing
  more to declare. To use another disk, mount it and set the two directories.
- **Helm:** with `persistence.enabled` (the default) the directories are on the persistent volume. Without persistence they would
  be in the pod's writable layer, and a large first sync could get the pod evicted for ephemeral storage: set
  `config.githubFullSyncContentSource=api` then, or mount a volume and point the directories at it.
- Replicas that share the volume share the cache; a cache entry is private to the organisation and connector that wrote it.

## What it costs on disk

Per repository, the cache keeps the listing (the trees of the head, compacted every few syncs) and the blobs of files whose
records are still waiting to be indexed; both are evicted as soon as they are not needed, and an idle repository's cache is
removed after a multiple of the longest gap between two of its syncs. Deleting a connector removes its cache: on
every host, the connectors service looks for caches of deleted connectors two minutes after it starts and then every hour.

File dates: when more than 100 files of a repository have no created/modified date yet (its first sync), the date backfill
fetches the repository's commit history without file contents (`history.git`, commits and trees only) and reads the dates from
it. For a repository the size of torvalds/linux that is a one-time download of about 1.8 GiB, about 2.2 GB on disk per
repository per connector while the backfill runs, and about 2.2 GB of memory at the peak of the fetch. It is removed once every
file is dated, and first when the cache runs short of space. When the disk budget or free memory cannot hold it, or git mode is
off, the dates come from the GitHub API as before. Incremental syncs never fetch it: they date their changed files over the API.
