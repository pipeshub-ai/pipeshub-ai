# Backup and restore (Docker Compose)

`scripts/pipeshub-backup.sh` backs up and restores a whole Compose install. Run it from `deployment/docker-compose`,
as a user who can run `docker`.

```bash
scripts/pipeshub-backup.sh create                  # writes backups/pipeshub-backup-<project>-<host>-<time>/
scripts/pipeshub-backup.sh verify  backups/pipeshub-backup-<project>-<host>-<time>
scripts/pipeshub-backup.sh list
scripts/pipeshub-backup.sh prune   --keep 7
scripts/pipeshub-backup.sh restore backups/pipeshub-backup-<project>-<host>-<time> --overwrite
```

## What is in a backup

- Every data volume of the Compose project: all volumes declared by the compose files in use (all profiles), plus any
  other volume on disk labelled with the project's name. Only `pg_backup_socket`, a runtime socket, is left out.
- `.env`, the secret files the compose project names, and the pgBackRest settings file (`pgbackrest.env`, or the one
  `PGBACKREST_ENV_FILE` names).
- `manifest.txt` (image tag, id and digest, images, volumes) and `SHA256SUMS`.

Not included: your own compose override files, custom CA files, data in host directories you mounted into containers
(`create` refuses when it finds a writable one, until you pass `--allow-bind-mounts`), and any database or object store
you run outside this Compose project. Anonymous volumes are not included either. Back those up separately.

`create` stops the stack while it copies, then starts the services that were running, and runs again the one-off setup
services they wait for. A service that was stopped stays stopped, even when a running one depends on it. It checks free
space first, for the uncompressed size of the volumes. While it runs, it holds the lock of the one-click upgrade, and it
discards the backup if a container was started during the copy.

`./install.sh`, `./rollback.sh` and the one-line installer take the same lock, so while a backup or restore runs they
stop and change nothing (`./install.sh --status`, `--logs` and `--support-bundle` only read, and still run). Do not run
`docker compose` yourself meanwhile. A `docker run --rm` of your own that writes to a volume and exits during the copy is not noticed.

## Backup format

`manifest.txt` starts with `format=1`. A script that meets a higher number says the backup was written by a newer
`pipeshub-backup.sh`: use the script from that release. `prune` leaves such a backup alone and does not count it.

For whoever changes the script: any new manifest line or encryption value means a new format number, every later script
keeps reading format 1, and the meaning of `encryption=openssl` (AES-256-CBC, PBKDF2 with 600000 iterations) never
changes.

## Encryption and off-host copies

A backup holds your secrets. Without encryption it is readable by anyone who can read the files.

```bash
scripts/pipeshub-backup.sh create --encrypt age --recipient age1...
scripts/pipeshub-backup.sh create --encrypt openssl --passphrase-file /root/backup.pass
scripts/pipeshub-backup.sh create --offsite-cmd /usr/local/bin/copy-backup   # called with the backup directory
```

Keep the key or passphrase somewhere other than this host: without it the backup cannot be restored.

**Neither mode proves who made a backup.** `manifest.txt` and `SHA256SUMS` are plain text, so they catch damage, not
tampering. `age` detects a change inside an encrypted file, but anyone who has your public recipient can write a whole
new backup. `openssl` mode does not authenticate at all. A backup holds `.env` and database files that the stack will
run with, so restore only backups from a place that others cannot write to. When you pass a key to `verify` or
`restore`, a backup that is not encrypted is refused (`--allow-unencrypted` overrides).

`verify` checks the checksums, then decrypts and reads every archive. It does not touch the stack. Pass `--identity`
(age) or `--passphrase-file` (openssl) for encrypted backups. It does not prove that the databases will start: test a
restore on another host.

## Restore

**Restore only a backup you made and kept where others cannot write. A changed backup can take over this host.**

Take a fresh backup before `restore --overwrite`, and disable any scheduled backup job until you have checked the
result.

`restore` verifies the backup, then refuses when:

- the project name differs between this install, the backup and the backup's `.env`;
- the app's tag or image, or a database image, differs from the one backed up (`--force-version`);
- a target volume holds data, or `.env` differs (`--overwrite`; the old `.env` is kept as `.env.before-restore-<time>`);
- the project has data in volumes the backup does not contain (`--keep-newer-volumes` leaves them as they are).

Before it writes any data, `restore` removes the stack's containers (never the volumes). Until it has finished, this
script does not start the stack, `docker compose start` has nothing to start, and neither does a reboot. After it
finishes, it creates and starts the services that were running, in the same way as `create`.

**Until a restore has finished, do not run `docker compose up`.** It does not check for an unfinished restore: it creates
new containers and starts PipesHub on half-restored data. `./install.sh`, `./rollback.sh` and the one-line installer do
check, and refuse.

Removing the containers also removes their logs and any file a container kept outside a volume, so save `docker logs`
first if you need them. The new containers come from the current compose files and `.env`, also after a restore that
failed: edits you had not yet applied, or a newer image you had pulled, take effect then.

| Reboot or power cut while restore is | After the reboot | What to do |
|---|---|---|
| checking the backup, or stopping the stack | nothing has changed; Docker starts the stack as before | run `restore` again |
| unpacking, replacing data, or writing `.env` | the stack does not start | run `restore` again with `--overwrite` |
| finished, but not yet started | the data is restored; containers may be missing | `./install.sh --no-pull` |

Volumes that hold data are first unpacked into temporary volumes, so a bad archive leaves them as they were. Free Docker
disk space is checked first: one unpacked copy, plus however much larger the backup is than the data it replaces. The
check cannot reserve that space. If replacing the data fails part way, fix the cause and run the same restore again.
Until a restore finishes, `create` refuses to run (`.restore-incomplete`).

Outside the volumes and `.env`, `restore` writes only `local-ai/api-key` and a `NAME.env` settings file directly in this
directory (where the restored `.env` puts them), never a file or `local-ai` folder that is a link. A secret or settings file kept anywhere else is not
restored: `restore` ends with the command that copies it from the backup. A new key file is readable by its owner only; `./install.sh --no-pull` sets the owner the services
need.

On a new host: install the same PipesHub version's files, pull its images, then run `restore` (no `--overwrite` needed)
and `./install.sh --no-pull`. The install must use the backup's Compose project name. With the PostgreSQL backup
overlay, `restore` puts `pgbackrest.env` back first when it belongs directly in this directory; a file elsewhere must be
decrypted to its path by hand before you run `restore`:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass file:/root/backup.pass -in BACKUP/pgbackrest.env.enc -out PATH
age -d -i key.txt -o PATH BACKUP/pgbackrest.env.age
```

## After a power cut or a killed run

Run the same command again. A lock left behind is recognised and taken over (if the power cut hit that very moment, the
command says so and names the lock directory to remove; a lock cut short before its owner was written is taken over after
a minute), and the next run first starts the services
a killed `create` had stopped, even if it then refuses to go on. A service that no longer exists is skipped with a
warning. A temporary folder `pipeshub-backup.*` under `TMPDIR` holds secrets; the next run removes it.

After a killed `restore`, run it again with `--overwrite` (needed once some data or `.env` is in place). While
`.restore-incomplete` exists neither this script nor the installer starts the stack; do not run `docker compose up`.

## Scheduling

```cron
PATH=/usr/local/bin:/usr/bin:/bin
MAILTO=admin@example.com
0 2 * * * cd /opt/pipeshub/deployment/docker-compose && scripts/pipeshub-backup.sh create --encrypt age --recipient age1... && scripts/pipeshub-backup.sh prune --keep 7
```

`PATH` must reach `docker` and `age`. Make sure a failed run alerts someone.

Backup names carry the project and the host name, so several hosts can share one folder as long as their host names
differ. `prune` does not run while a backup or restore from this install is running. It keeps N backups per project and host. It counts only those whose checksums pass and never removes the newest of them.
Damaged backups are reported and left for you to inspect.

## PostgreSQL point-in-time recovery

If the stack uses `docker-compose.postgres-backup.yml`, pgBackRest keeps its own continuous backups; restore to a point
in time with `scripts/pg-restore.sh` (`postgres/README.md`). When the pgBackRest repository is outside the project (a
host directory, S3, Azure, GCS or another server), `restore` will not put an older PostgreSQL data volume back under it,
because the WAL history would conflict. That covers the repository the backup was made with, the one selected now and the
one the restored `.env` and settings would select. It also refuses when the repository is a volume of the project that would not be
restored with the data.

- **`--skip-volume postgres_data`** keeps the database, and with it the repository settings of this install: the
  PostgreSQL repository lines of `.env` (`PG_BACKUP_REPO`, `PGBACKREST_*`) and `pgbackrest.env` stay as they are.
- **`--force-pg-archive`** restores the data into the repository you have selected. First point `pgbackrest.env` (or
  `PG_BACKUP_REPO`) at an empty repository; `.env` and the `pgbackrest.env` it names must be in place. `restore` then
  keeps those settings and writes nothing into the repository, also when it is the project's `pg_backup_repo` volume.

In both cases `restore` stops before it changes anything if the backup's `.env` or your compose files would still give
another repository than the selected one.
