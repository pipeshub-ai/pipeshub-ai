# Local Repository store: where to put it

The Local Repository connector keeps a server-side copy of each repository a client pushes: the staged and committed bytes, a SQLite manifest per repository, and the generations the sync reads. By default it sits under `/data/pipeshub/local-repos` (`PIPESHUB_LOCAL_REPO_STORE`), on the same volume as the rest of the service's data.

## Recommendation: give the store a volume of its own

Mount a separate volume (a Docker volume or a PersistentVolumeClaim) at the store's folder, or point `PIPESHUB_LOCAL_REPO_STORE` at one. Two things then work better, and neither needs a setting.

- **Durability costs only what a batch writes.** Before a batch of uploaded files is recorded, its bytes must be on disk. On a shared volume the server syncs the batch's own files one by one (`fdatasync` per file and a sync of each folder). When the store is a file system of its own (its folder is on a different device than its parent), the server makes a batch durable with one `syncfs` call instead, which is faster for large batches. `syncfs` flushes every dirty page of the file system, so on a volume shared with databases or a message broker one batch would wait for their writes too; that is why it is chosen automatically only for a store that has its volume to itself. `PIPESHUB_LOCAL_REPO_SYNCFS=1` forces it and `=0` turns it off.
- **The space a push may take is not guessed.** The server admits an upload only if the volume's free space, less a reserve, allows it. The reserve is derived from how much the other writers on the volume have been growing and from the largest step that must not fail. On a volume the store has to itself nothing else grows, so the reserve is small and a push can use almost all of it. On a shared volume the reserve is larger, and a push is refused (`insufficient_space`) sooner, so that the databases next to it do not run out of room.

Size the volume for the repositories you expect: about one copy of each repository's text. Uploaded bytes are kept once under their content hash, and paths with the same content share that object only until they are committed: the first path then takes the object over (a hard link) and every other path gets a file of its own, a clone where the file system has reflinks and a copy where it has not, so a repository of many identical small files takes one block-rounded file for each. A commit is refused with `insufficient_space`, before it writes anything, when the volume cannot take those files, plus room for a second generation while a commit builds, plus SQLite's write-ahead log. The status of a repository reports the budget and the terms it is made of (`budget` in the registration reply).

## Other settings

| Variable | Meaning |
|---|---|
| `PIPESHUB_LOCAL_REPO_STORE` | Folder of the store. |
| `PIPESHUB_LOCAL_REPO_SYNCFS` | `1` or `0` to force or forbid `syncfs`; unset: automatic as above. |
| `PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS` | How long a request waits for a repository another process is changing before it answers 503 `repository_busy` (default 60). |
| `PIPESHUB_LOCAL_REPO_CALL_BUDGET_SECONDS` | Time a resumable manifest page may work before it returns what it has judged (default 60). |
| `PIPESHUB_LOCAL_REPO_COMMIT_WAIT_SECONDS` | How long a commit call waits for its build before answering 202 (default 15). |
| `PIPESHUB_LOCAL_REPO_MAX_FILES`, `_MAX_FILE_BYTES`, `_MAX_TOTAL_BYTES`, `_MAX_USER_BYTES`, `_MAX_REPOS_PER_USER` | Operator limits. Unset, there is no fixed cap on the number of files. The byte quotas default to a share of the capacity of the volume the store sits on, read once when the service starts to use the store: one user's repositories together may take a quarter of it (`_MAX_USER_BYTES`), and one repository a tenth of it (`_MAX_TOTAL_BYTES`). That way one token cannot fill the volume; set the variables to raise them. |

The store must be on a local file system (a Docker volume, a local disk, or a PersistentVolumeClaim attached to one pod). SQLite's write-ahead log keeps its index in shared memory, so a network file system shared by several pods (NFS, a ReadWriteMany volume) can corrupt a repository's database.

The service runs one connectors worker. A second process on the same volume (a rolling restart, say) waits for a repository's file lock and is refused cleanly with `repository_busy` after the wait; it never writes at the same time as the first.

## Going back to an earlier release

The store counts each distinct object once, however many files and history entries name it. Every time a process opens a repository it checks whether an earlier release (one that does not count this way) wrote to it since the last check, and if so it sets the count again from the repository's rows (a full pass over them). So an earlier release that keeps writing while a counting process stays up is noticed on that process's next open of the repository, and the figure used to admit uploads is corrected then.

To go back to an earlier release and forward again, stop every process of the earlier release before you restart the release that counts: while an earlier release keeps writing, each open of the repository sets the count again from the rows, which costs time on a large repository.
