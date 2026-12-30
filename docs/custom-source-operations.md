# Custom sources: watching, pausing, switching off and purging

## Graph stores

Custom sources need Neo4j or PostgreSQL as the graph store; ArangoDB is not supported yet. `DATA_STORE` must be set to `neo4j` or
`postgres` for the API and the Python services alike: without it they count as running on ArangoDB, and every push, new source and
new credential is answered `not_supported_yet`.

An organisation that already has a custom source on ArangoDB must delete that source before a user can be removed for good. Until
then an email change that joins two accounts counts for sign-in only, and the graph keeps the old address: once the source is
deleted, open the link of the change again, or ask for the change again if the link has expired.

## What is measured

With `PIPESHUB_METRICS_ENABLED=true`, port 9091 serves the series `pipeshub_custom_source_*`: requests and their time by route,
requests in work, waiting for a place, writing transactions, their time and retries, refusals by code, delete events not yet
sent, closings that failed, sources closed without a stored reason, and the age of the oldest item not indexed and of the oldest
expired row. Average times are a rate of the `_seconds_total`
series divided by a rate of the matching count. The alert rules are in `deployment/monitoring/prometheus/custom-source.rules.yml`.

Each push, sweep and backlog writes one log line, `custom_source.write`, `custom_source.sweep` or `custom_source.backlog`, with the
source id, counts, bytes and time. They hold no names or e-mail addresses.

## Running the commands of this page

The `python -m` commands below run from `/app/python`. `docker exec` starts in `/app`, where they end with `ModuleNotFoundError`.
In the Docker Compose setup, run them in a one-off container of the same image, with the same environment and network. Keep
`--entrypoint python`: without it the service's own entrypoint ignores your command and starts the whole application.

```bash
docker compose run --rm --no-deps -u 1000:1000 -w /app/python --entrypoint python pipeshub-ai -m app.connectors.sources.custom_source.restore mark
```

`mark` prints only log lines when it succeeds: check that it ended with exit code 0 (`echo $?`) before you start the services.

The `restore` commands need the graph store and the configuration store running; `--no-deps` starts neither. `busiest` reads
standard input, so add `-T`:

```bash
docker compose run --rm -T --no-deps -u 1000:1000 -w /app/python --entrypoint python pipeshub-ai -m app.connectors.sources.custom_source.busiest < connectors.log
```

## The ten busiest sources

    python -m app.connectors.sources.custom_source.busiest < connectors.log

lists the source ids with the most entries written, the most entries refused and the largest number of items not indexed, over
the lines given to it. To find who owns a source, look its id up in the connector list of the workspace.

## Who sees the attributes of a source

While the data explorer is switched on, an organization's admins see the attributes a custom source stored, with their names and values, and can filter on them there, as they can on every stored row; no other page, search or assistant of PipesHub shows them yet.

## Accounts that are brought back

An account brought back while its removal is still being cleaned up has no access in a source until the application sends its
access lists again.

## Pausing one source

Turn the source off in its connector settings. It then takes only what takes access away (removals and deletes); every other
entry is answered `source_paused`, and uploads are refused; clients keep what was refused and, after the source is
turned on again, send it as it is then (never an old list under a new number). What is indexed
stays readable to those who could still read it. To shut out one client only, delete its credential on the source's page.
If two administrators create a credential for one source at the same moment, the later one replaces the earlier without
asking: check that the client ID on the page is the one your program uses.

## Alerts

### An item is not indexed

**Means:** an item of some source has waited more than 24 hours. **Find it:** the `custom_source.backlog` lines with a large
`oldest_s`. **Do:** check that the indexing service runs and that its queue moves; the source's page shows how many items are
waiting. **Pause:** turn the source off if it floods the queue. **Over when:** the alert clears, or `not_indexed` for the source reaches 0.

### Expired rows are not removed

**Means:** the janitor task `customSourceCleanup` has not removed a row two days after its date. **Find it:** its warnings "expired
rows of a source are left for later", and `custom_source.sweep` lines with `failed` above 0. **Do:** check the graph store's
health and the janitor task's state. Pausing the source does not help: the rows are already there. **Over when:** the gauge
`pipeshub_custom_source_oldest_expired_row_seconds` falls below two days.

### Files stay on a storage that is no longer in use

**Means:** the file storage of the installation was changed, and files of a source are on the old one. After five tries they
stay there, and the product keeps no list of them. **Find it:** the warning `custom_source.files_left`, with the source, the
number of files and their upload ids. **Do:** keep those lines, and delete the files on the old storage, under
`<organization id>/PipesHub/ingest/<source id>/`. For a source that was not removed, delete only the files of the upload ids
named, each in the folder of its id. A name of the form `tmp_<upload id>_<number>` stands for the file as it was sent: delete
only `<upload id>/pending`, because the checked copy beside it can still be in use. **Over when:** they are gone.

### A source is closed without a reason

**Means:** a source had to be closed to everybody, after a restore from backup for example, and the reason could not be
stored with it. It stays closed, also after a restart: only a source whose reason is known is ever opened again. If the closing
itself failed too, it may still be open to readers. **Find it:** the error lines `custom_source.close_failed` and
`custom_source.closed_without_reason` name the source; the first alert is about a source the running service could not close in
the last 15 minutes, the second about sources that are closed now. The `restore mark` command raises no alert: see
"After a restore from a backup". **Do:** repair what refuses the write (the graph store's log says so; after an upgrade
it is usually a schema that was not brought up to date). After a restore, run
`python -m app.connectors.sources.custom_source.restore mark` again, before clients send anything: it stores the reason. Every
run of `mark` closes every custom source again, and a push with its old credential is refused, so then do steps 5 to 7 of "After a restore from a
backup" for each of them.
If a source still has no reason after the second run of `mark`, that run took its limit for one from before the restore, and `open`
would never lift it. When the first run named the source as not finished, set `closedForResync` to true on its document in `apps`
(this opens nothing), and run `mark` a third time. Do not lift the limit by hand in the database: access that was taken away
meanwhile would come back. **Over when:** both alerts clear.

### The change log does not move

**Means:** on PostgreSQL the oldest change waiting to be projected has been the same one for 30 minutes. It is not specific to
custom sources. **Find it:** the logs of the connectors service for the drainer (`kg`), and rows it cannot read. **Do:** restart
the connectors service; if a row is unreadable, look at it before dropping it. **Over when:** the gauge
`pipeshub_change_log_head_age_seconds` is below 1800.

### A search filter is refused

**Means:** a search listed more records than the search index takes, and returned nothing. **Find it:** the query service's log
line for the refused filter. **Do:** for a custom source, give access on containers or groups rather than item by item; on the
record-scoped path, set `SEARCH_CONTAINER_FILTER=on`. **Over when:** no new refusals for 15 minutes.

## After a restore from a backup

A restore brings back access that was taken away since the backup. Do these steps in order.

1. Keep every service of PipesHub stopped (Docker Compose: `docker compose stop pipeshub-ai`). Restore the databases, and
   have the graph store and the configuration store running for step 2.
2. Run `python -m app.connectors.sources.custom_source.restore mark`. It closes every custom source. It also leaves a note in the
   configuration store, because the restored user service may say "never had a custom source" about an organisation that has one in
   the graph.
3. **Start no service before it has ended with exit code 0.** With any other exit code it names each source it could not
   finish (`<organisation>/<source>`). Such a source may still be open, with the access of the backup. Repair what the
   graph store's log reports and run the same command again. Repeating it is safe: a source that is closed stays closed.
   Nothing alerts you to this; the command's output and exit code are the only signal.
4. Start the services (`docker compose start pipeshub-ai`). The Node API reads the note before it answers anything and takes every "never" back: until a source is noted
   again, every return of a removed or deactivated account asks the graph first, which is one short call to the connectors service.
   Without an answer the account stays off. This holds for a backup from an earlier release too, whether its schema is upgraded before or
   after step 2. If the note cannot be read, the Node API does not start. A note left while it runs is found within the hour; restart
   it to be sure.
5. A source holds no push credential after step 2. The old one may still get a token, but every push with it is refused
   (404). On the page of each source, an
   administrator creates a new credential and sets each client up with it. Every run of `mark` takes the credentials off the sources again,
   also those created since the run before.
6. Each client sends every entry again, and repeats its deletions with their versions. A source with an entry that was
   neither sent nor deleted again does not open.
7. Run `python -m app.connectors.sources.custom_source.restore open --org <organisation> --source <source>` for each source.

## Switching custom sources off

Turn off the platform setting `ENABLE_CUSTOM_SOURCES`.

- Every push is answered `401`, even with a new token, so no new content or access arrives. **Removals pushed by a client are refused
  too.** To take access away while the setting is off, delete the source, or turn the setting on again.
- What is already indexed keeps its permissions and stays searchable.
- The janitor tasks keep running.

## Before going back to an earlier release

On ArangoDB an earlier release puts its own schema of `users` back, which refuses every change to a person who carries a door
field, a rename and a deactivation included. Before the rollback, remove `pushOpenFor`, `pushCheck`, `pushOwnerAccount`,
`pushOwnerLife` and `pushAddresses` from every person in one write each:

    FOR u IN users
      UPDATE u WITH {pushOpenFor: null, pushCheck: null, pushOwnerAccount: null, pushOwnerLife: null, pushAddresses: null}
      IN users OPTIONS {keepNull: false}

On PostgreSQL the earlier release runs on the new schema; do not run the down migrations. They refuse while an organisation has used
a custom source, because the holds, the used addresses and what the sources were sent would be lost.

`identity_0014` also refuses when it is not known whether an organisation had one, and names the organisations. That happens to one
that was copied from MongoDB by an earlier release, or is older than this release there, and after the steps for a restored backup. To run the down migrations all the same, find out for each of them. First ask the graph:

    python -m app.connectors.sources.custom_source.restore sources

prints every custom source as `<organisation>/<source>`, one to a line among its log lines. Then look in the database, as a superuser:

    SELECT o.org_id, EXISTS (SELECT 1 FROM oauth.apps a WHERE a.org_id = o.org_id AND 'connector:ingest' = ANY(a.allowed_scopes))
        OR EXISTS (SELECT 1 FROM ingest.ingest_ledger l WHERE l.org_id = o.org_id) AS had_one
      FROM identity.orgs o WHERE o.had_custom_source IS NULL;

An organisation had one when either answer names it. Neither look-up is enough alone: a deleted push client leaves the database after
its days of grace, and what sources sent is in PostgreSQL only when the graph is. When both say no but you cannot rule out that a
source was there and has been deleted, treat it as one that had one. Where it had none, note it as below and run the down migrations
again. Otherwise stay on the new schema.

    UPDATE identity.orgs SET had_custom_source = false WHERE org_id = '<id>' AND had_custom_source IS NULL;

**Do not move the store back to MongoDB with an earlier release once a custom source was used.** Its tool does not know the holds, the
used addresses or the mark, so they would be lost. Move it with this release, which copies all three.

Under the earlier release on PostgreSQL an organisation that has used a custom source cannot bring back an account that was removed or
deactivated: inviting the person again or turning the account on answers 400 "A value broke a database rule",
and the account stays as it was. The earlier release cannot take back what that person had from the sources, so the database refuses.

- Before the rollback, bring back the accounts you need, or wait until this release runs again.
- When such a person is in an invite with others, send the invite again without that person: new accounts of the first try may
  already exist, without groups and without a mail.
- An organisation that never had a custom source is not affected.

The same holds for accounts that the earlier release itself removes or deactivates: the database puts them on hold and remembers
their address, also when the earlier release gives an account another address. A person whose address was used before gets nothing
new from custom sources until an administrator confirms it.

On MongoDB the database does nothing for the earlier release, so this release looks for what it did. The earlier release stores an entry
in the activity log before it removes, deactivates or brings back anybody; this release marks its own entries and looks for others at
every start and then every minute. All accounts are looked at every start and every hour, for what the log does not say.

- An account the earlier release removed, deactivated or brought back is put on hold, and its address counts as used. What the person had
  from the sources before is taken away, also when both happened between two looks. Until this release has looked, the sources give the
  person nothing new and nobody can confirm the account ("This account is still being checked").
- An account it removed and erased leaves nothing but the address: this release remembers whose an address was when a source first asked
  for it, as a hash, so another account at that address is put on hold.
- An account it made or moved to another address is looked up before any source gives it something, and the address it was moved from
  counts as used.
- The entry is stored first, so a removal that failed after it also puts the person on hold. The person is then in **People on hold** on
  the source's page, for an administrator to confirm.
- When the connectors service does not answer, nothing is marked and the step is tried again for that organisation, after one minute, then
  two, and so on up to five minutes (an hour for the look at all accounts; `user.older_release_not_settled` in the log). One of the
  organisations that wait is tried every minute, and as soon as one succeeds the others follow.
- After a start, an organisation with such an entry gets no answer to who has an address until it has been looked at (503, and the
  connectors service asks again). Other organisations are answered at once. The server itself starts without the connectors service.
- An organisation counts as one that had a custom source unless this release made it, because an earlier release does not say so. After an
  update, people who were removed or deactivated and brought back earlier are therefore on hold too. That matters only when a custom source
  is added: an administrator then confirms them once.
- The entry of an account that has been erased is deleted, so its address and IP address do not stay in the log.

What this does not cover:

- For as long as only the earlier release runs, nobody looks. When this release runs again, it does so within its first minute.
- Between a return under the earlier release and the next look, for up to a minute, the person can still read what the sources gave before.
  A removed account is closed in the graph as soon as the connectors service of this release hears of the removal.
- Turning the sample accounts of a demo workspace on or off stores no entry.

A move to PostgreSQL waits until such an organisation (one that had a custom source, or may have had one) has no such entry open and every
address its accounts gave up is noted (`open_account_changes` in the preflight, and once more before the switch). Keep this release
running on MongoDB for up to an hour, or restart the application, and try again.

## Purging a source

1. Turn the source off (above), so nothing new arrives.
2. Delete the source on its connector page. Its content and access are removed and its push credentials are revoked. The rows
   that record what was pushed (ids, versions, access lists) are not removed by this step yet.
3. Check the connectors service log for "Could not revoke the push clients of a deleted source".
