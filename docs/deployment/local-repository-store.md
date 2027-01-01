# Local Repository store: where to put it

The Local Repository connector keeps a server-side copy of each repository a client pushes: the staged and committed bytes, a SQLite manifest per repository, and the generations the sync reads. By default it sits under `/data/pipeshub/local-repos` (`PIPESHUB_LOCAL_REPO_STORE`), on the same volume as the rest of the service's data.

## Recommendation: give the store a volume of its own

Mount a separate volume (a Docker volume or a PersistentVolumeClaim) at the store's folder, or point `PIPESHUB_LOCAL_REPO_STORE` at one. Two things then work better, and neither needs a setting.

- **Durability costs only what a batch writes.** Before a batch of uploaded files is recorded, its bytes must be on disk. On a shared volume the server syncs the batch's own files one by one (`fdatasync` per file and a sync of each folder). When the store is a file system of its own (its folder is on a different device than its parent), the server makes a batch durable with one `syncfs` call instead, which is faster for large batches. `syncfs` flushes every dirty page of the file system, so on a volume shared with databases or a message broker one batch would wait for their writes too; that is why it is chosen automatically only for a store that has its volume to itself. `PIPESHUB_LOCAL_REPO_SYNCFS=1` forces it and `=0` turns it off.
- **The space a push may take is not guessed.** The server admits an upload only if the volume's free space, less a reserve, allows it. The reserve is derived from how much the other writers on the volume have been growing and from the largest step that must not fail. On a volume the store has to itself nothing else grows, so the reserve is small and a push can use almost all of it. On a shared volume the reserve follows what the other writers have been seen to take: it is an estimate from observed growth, not a guarantee. Until the server has seen some growth (right after it starts to use the store) the reserve is only the largest single step, so sharing a volume alone does not make it larger. A push is refused (`insufficient_space`) once it would eat into the reserve, which makes it unlikely, not impossible, that the databases next to the store run out of room. A replacement of a file with different content of the same size counts as new bytes, because the old copy stays until it is reclaimed; the exception is a staged file whose old bytes no other path names while no build runs, where the room of the old bytes is credited against the replacement (never more than the replacement needs).

Size the volume for the repositories you expect: about one copy of each repository's text. Uploaded bytes are kept once under their content hash, and paths with the same content share that object only until they are committed: the first path then takes the object over (a hard link) and every other path gets a file of its own, a clone where the file system has reflinks and a copy where it has not, so a repository of many identical small files takes one block-rounded file for each. A commit that is accepted can still fail with `insufficient_space` (the status then says so and the build is repeated by a later commit): the worker checks, before it writes any file of the new generation, whether the volume can take those files, plus room for a second generation while a commit builds, plus SQLite's write-ahead log. The status of a repository reports the budget and the terms it is made of (`budget` in the registration reply).

## Other settings

| Variable | Meaning |
|---|---|
| `PIPESHUB_LOCAL_REPO_STORE` | Folder of the store. |
| `PIPESHUB_LOCAL_REPO_SYNCFS` | `1` or `0` to force or forbid `syncfs`; unset: automatic as above. |
| `PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS` | How long a request waits for a repository another process is changing before it answers 503 `repository_busy` (default 60). 0 tries once; a negative or non-finite value is ignored, with a warning. |
| `PIPESHUB_LOCAL_REPO_REGISTRATION_LOCK_WAIT_SECONDS` | How long a registration or a deletion waits while another registration or deletion of the same user is under way (default 10; 0 tries once; a negative or non-finite value is ignored, with a warning). It then answers 503 `repository_busy`, or 202 for a deletion whose connector is already being deleted. A registration also waits no longer than this for its own repository before it makes the connector. |
| `PIPESHUB_LOCAL_REPO_CALL_BUDGET_SECONDS` | Time a resumable manifest page may work before it returns what it has judged (default 60). |
| `PIPESHUB_LOCAL_REPO_COMMIT_WAIT_SECONDS` | How long a commit call waits for its build before answering 202 (default 15). |
| `PIPESHUB_LOCAL_REPO_MAX_FILES`, `_MAX_FILE_BYTES`, `_MAX_TOTAL_BYTES`, `_MAX_USER_BYTES`, `_MAX_REPOS_PER_USER` | Operator limits. Unset, there is no fixed cap on the number of files. The byte quotas default to a share of the capacity of the volume the store sits on, read once when the service starts to use the store: one user's repositories together may take a quarter of it (`_MAX_USER_BYTES`), and one repository a tenth of it (`_MAX_TOTAL_BYTES`). That way one token cannot fill the volume; set the variables to raise them. |

The store must be on a local file system (a Docker volume, a local disk, or a PersistentVolumeClaim attached to one pod). SQLite's write-ahead log keeps its index in shared memory, so a network file system shared by several pods (NFS, a ReadWriteMany volume) can corrupt a repository's database.

The service runs one connectors worker. A second process on the same volume (a rolling restart, say) waits for a repository's file lock and is refused cleanly with `repository_busy` after the wait; it never writes at the same time as the first. A user's registrations and repository removals also take turns across processes, on a file beside the user's folder (`.<user>.register.lock`), so two processes that register the same new repository at the same moment make one connector, a removal never takes a registration under way, and the repositories-per-user limit holds. This holds only when every process that shares the store takes that lock: when you upgrade from a release that does not, stop its processes before the new ones serve registrations or removals. The cleanup after a connector is deleted runs in the background. It waits up to a minute for that lock and then, if the repository is being changed, up to `PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS` for the repository (about two minutes in all by default). When it cannot take them, or the service restarts, the storage-release pass resumes the deletion: it looks every few minutes, waits at least 5 minutes after a failed attempt (longer after each one), and leaves a deletion alone while another process works on it. A user's upload batches (and so the user's quota) are serialised across processes.

## Going back to an earlier release

The store counts each staged object once, however many staged files name it: staged paths with the same content share one object. Once committed, each path is a file of its own in the generation the sync reads, so identical committed paths (and the versions kept in history) are charged an inode each until they are collected. Every time a process opens a repository it checks whether an earlier release (one that does not count this way) wrote to it since the last check, and if so it sets the count again from the repository's rows (a full pass over them). So an earlier release that keeps writing while a counting process stays up is noticed on that process's next open of the repository, and the figure used to admit uploads is corrected then.

To go back to an earlier release and forward again, stop every process of the earlier release before you restart the release that counts: while an earlier release keeps writing, each open of the repository sets the count again from the rows, which costs time on a large repository.

### Switching back to the release with a JSON manifest

Each repository's manifest is a SQLite database. The release before it kept a JSON file, `files.json`, and treats a missing or unreadable one as an empty repository, so it must never be started on a store this release has written without the steps below. To protect against it, every repository this release writes has a `files.json` that holds only a marker; the older release refuses to commit such a repository (`state_unreadable`) instead of publishing an empty tree.

To switch back deliberately:

1. While the service still runs, commit what is staged in each repository (a commit publishes the staged files and the deletions) or discard it: the export is refused while any file is staged or any deletion is not yet committed, and a repository with unpublished work is not exported.
2. Stop every process of this release that writes to the store, so that nothing is uploaded or committed meanwhile.
3. Export each repository's manifest (`Repo.export_for_downgrade`). It writes the committed rows as `files.json` in the older format, clears the database's record of what it imported, and lists the rows it had to leave out because their bytes were not held (the older release's next commit drops those files until they are pushed again).
4. Start the older release.

When this release is started again on such a store, it takes in whatever manifest the older release left, classifying each entry by where its bytes are, and replaces it with the marker.

### A build cut off by a restart

A commit is built in the background, and the build is resumable. If the process stops while a build runs (a restart or a redeploy; the build thread is not waited for), the epoch it was building stays requested. The next status read or janitor pass in the restarted process, or the next commit, builds it again from a fresh snapshot of the rows, so it publishes what is staged when it restarts, as any build that starts late does. No second commit is needed.
