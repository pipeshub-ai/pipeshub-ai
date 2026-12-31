# Recovering from a lost or changed `SECRET_KEY`

Stored settings that hold credentials (SMTP, AI model keys, OAuth apps, connector credentials, and so on) are encrypted in the
key-value store with a key derived from `SECRET_KEY`. If a service starts with a different `SECRET_KEY` than the one the data was
written with, those values cannot be decrypted. PipesHub then fails closed: it never treats an unreadable value as "not
configured" and never overwrites it by accident.

## What you see

- API calls that need the value answer `503` with code `CONFIG_UNREADABLE`.
- The affected settings pages show a red banner ("Stored settings can't be read. Check that `SECRET_KEY` is the one these
  settings were saved with. Nothing was changed.") and their save button is disabled.
- Services log one WARN per key per minute: `Stored configuration cannot be read (key=<path>, reason=<tag_failure|unknown_format|plaintext>)`.
  The log names the key path, never a value.
- Migration markers under `/migrations/` that an earlier release stored encrypted cannot be read either. The connectors
  service then stops at start (`/migrations/node_relation_v1`), and other migrations are skipped on every start.
  `recover regenerate` recovers them (step 3 below).

## If the services do not start

Some values are read before a service can serve anything. When one of them cannot be read, the service exits (it never
starts on a default) and logs one ERROR line that names the keys and the command:

`Stored configuration cannot be read with this SECRET_KEY (keys: ...). Restore the previous SECRET_KEY, or run: python -m app.config.recover_main list`

These are the keys, and where each one comes back from (generated from the shared registry; do not edit by hand):

<!-- boot-keys:start -->
| Key | Read at start by | Regenerable | Comes back from | Effect |
|---|---|---|---|---|
| `/services/secretKeys` | nodejs, connectors, query, indexing | generated | created again by the service | every session ends; API tokens and service tokens signed with the old secrets, queued messages signed with the old envelope key, Knowledge Hub cursors and signed URLs stop working; LLM-gateway user pseudonyms change when identityPseudonymKey is not set |
| `/services/arangodb` | nodejs, connectors, query, indexing | env | the environment: `ARANGO_URL` |  |
| `/services/mongodb` | nodejs | env | the environment: `MONGO_URI` |  |
| `/services/redis` | nodejs, connectors, query, indexing | env | the environment: `REDIS_HOST` |  |
| `/services/kafka` | nodejs, connectors, query, indexing | env | the environment: `KAFKA_BROKERS` |  |
| `/services/qdrant` | nodejs, connectors, query, indexing | env | the environment: `QDRANT_HOST` |  |
| `/services/vectordb/collection_strategy` | connectors, query, indexing | no | the operator (restore the old SECRET_KEY or re-enter it) | names the vector collections that hold this install's data; set it with recover set-strategy, which checks it against the vector store's collections |
| `/services/indexing/spendGuard/hmacKey` | indexing, parsing, extraction | generated | created again by the service | the model providers' circuit breakers, rate windows and holds kept in Redis start afresh (the old entries expire) |
<!-- boot-keys:end -->

If you can restore the old key, do that (option 1). Otherwise use the `recover` command, with the **new** `SECRET_KEY` and
the services' environment (in the all-in-one container, see below; run it as the services' user, `pipeshub`, uid 1000, never as root. The command
logs to the terminal only).
Stop every service first: the commands refuse while a process holding another key is still running (each process keeps a
lease under `/services/keyFence/live/`; a process started before this version keeps none, so stop those too). A stopped
process's lease expires within 90 seconds; until then `adopt-key` and the other changing commands refuse and name it, so
wait and run them again.

In the all-in-one container, do not run `recover` with `docker exec` while the services cannot start: the container's
process monitor exits when the Node API fails, Docker's restart policy restarts the container about every minute, and that
kills a running `recover` (exit code 137). Stop the container and run `recover` in a one-off container from the same image,
with the same environment and network:

```bash
docker compose stop pipeshub-ai
docker compose run --rm --no-deps -u 1000:1000 -w /app/python --entrypoint python pipeshub-ai -m app.config.recover_main list
```

Keep `--entrypoint python`: without it the container starts the whole app instead of `recover`. Run each command below the
same way, then `docker compose start pipeshub-ai`. Reports go to standard output and logs to standard error.

Keep `KV_STORE_TYPE` and the store's connection settings as the services last ran with them. `recover` opens the store they
name; it does not check, as the services do at start, that it is the one this install used before.

With a PostgreSQL key-value store (`KV_STORE_TYPE=postgres`), run `recover` with the **Node API's login**: set
`PG_CORE_URL` (and `PG_RUNTIME_SERVICE`) to the Node API's values in the environment of the command above (`-e` on `docker compose run`). When the
per-service access rules are enforced (`PG_KV_ACCESS=enforce`), each login sees and changes only the values its service owns,
and only the Node API's login may read and change every value `recover` handles: the start-up values (`/services/secretKeys`
and the connection settings), the Node API's own settings (mail, chat bot, sign-in), the vector collection strategy, the key
fence, the leases and the recovery records (`/recovery/audit/`, `/recovery/quarantine/`). A Python service's login may not
write the recovery records, so every changing command refuses with it before it changes anything (it cannot write its audit
record); run the command again with the Node API's login. In shadow mode (the default) every login may change them.

1. `list` shows what this key cannot read, grouped (start-up values that can be regenerated, start-up values only you can
   supply, values an admin replaces on a settings page, the rest), the key fence and the live processes. It changes
   nothing. Exit code 0: nothing unreadable; 3: something is. Migration markers that `regenerate` recovers say so.
   "The rest" (for example the sign-in provider settings
   under `/services/auth/`, users' sign-ins to MCP servers under `/services/mcp/credentials/` and the install-wide
   embedding model list `/services/aiModels/embedding`) has no recovery action in this command or in the product: restore
   the old key, or remove the value by hand and configure it again (users then sign in again; for the embedding list, save
   the embedding model again on **AI models**).
2. `adopt-key --replacing <first 8 characters of the current fence, or none> --old-key-lost --yes` records this key as the
   install's key (see "Key fence"). It changes nothing else, and it is a separate step on purpose: when nothing reads with
   the new key, `--old-key-lost` says you know.
3. `regenerate --yes` moves every unreadable start-up value the services create again to quarantine
   (`/recovery/quarantine/<time>/...`, the original stored bytes, untouched) and prints what each one breaks.
   Let it finish: a run that is interrupted can leave a migration marker unwritten, and running it again does not write it.
   `/services/secretKeys` is replaced by an empty entry in the same write that takes the old value away. The
   services create them again on their next start: new signing secrets mean **every session ends**, API and service
   tokens and messages signed with the old ones stop working, Knowledge Hub cursors and signed URLs expire, and
   LLM-gateway user pseudonyms change unless `identityPseudonymKey` is set; connection settings are copied from the
   environment again. It also quarantines every unreadable migration marker an earlier release stored encrypted. Most
   migrations then run again on the next start; each of them changes nothing that is already migrated, but a large
   install may spend a while on its scans. A few must not run again, because they would undo changes made since (team
   membership, connector OAuth scopes, Web connector settings) or would reopen the plaintext check: those markers are
   written as done under the new key. An unreadable `/migrations/file_type_requeue_outbox/...` entry held uploads that
   were not yet sent for indexing; they stay queued, so reindex queued uploads by hand afterwards.
4. `set-strategy <name> --yes` sets the vector collection strategy when it cannot be read. It is refused unless the vector
   store's collections match that strategy (`single`: one shared `records` collection).
5. Restart the services. `regenerate` left `/services/secretKeys` in place but empty, and the Node API fills it; until
   it has, the other services cannot sign or check anything. Do not delete the entry: without it, an install that has
   an organisation does not start. Admins sign in again, and each settings page whose values cannot be read shows its banner and
   recovery action (option 2).

If the old key turns up later: run `adopt-key --replacing <new key's 8 characters> --old-key-lost --yes` with the old
key, then `restore <time> --over-regenerated --yes`, which quarantines the regenerated values and puts the originals
back. `restore` first checks every record of that run: each one must name its own key path, the fence it was written
under and that run's audit record, and its value must read with the key you run it with. If any check fails, it restores
nothing. Every command writes an audit record under `/recovery/audit/` before it changes anything and refuses if it cannot.
Secrets stored outside the key-value store (connector sync points, some database fields) are not covered.

### Key fence

The install records a fingerprint of the `SECRET_KEY` its data is encrypted with (`/services/keyFence`, a one-way HMAC;
only its first 8 characters are printed). A process started with a different key refuses every write and delete of a
stored secret and every recovery action (`503`, code `SECRET_KEY_MISMATCH`), so two keys never mix in one install. Only
`recover adopt-key` changes it.

## Option 1 (preferred): restore the old `SECRET_KEY`

1. Find the key the data was written with (the previous `.env`, Compose or Helm values, or your secret manager's history).
2. Set the same value on **every** service: the Node API and all Python services read the same `SECRET_KEY`.
3. Restart them.
4. Verify:
   - the `Stored configuration cannot be read` WARN lines stop;
   - the settings pages load without the red banner and show their values (masked);
   - `GET /api/v1/configurationManager/smtpConfig` answers `200` for an admin.

Nothing was overwritten while the wrong key was in place, so the old values read normally again.

## Option 2: replace the values through the explicit action

Use this only when the old key is gone for good. The old values are lost; you enter new ones.

Where it is available: the settings pages for **Mail (SMTP)**, **AI models**, **OAuth apps**, **Connectors**, **Actions
(toolsets)** and **Labs** (the platform settings: the upload size limit and the feature flags). For an admin, the banner shows
**Replace stored settings**. It opens the page's full form with every field
empty; enter every required secret again (an optional one, such as an AWS key where an IAM role is used, may stay empty) and
save. On **Labs** there is no secret: the form starts from each flag's default, so enter the upload size limit, turn on the
flags you had on and save. Until then every feature flag is enforced as its safe value (a capability stays off), and the
pages gated on one (MCP servers, Labs) answer `503`. What is replaced is the whole stored value of that page: for a list (AI models, OAuth apps of one connector type, action
instances) the unreadable list is replaced by what you enter, so add the rest again afterwards.

MCP servers are different: a server's id is generated when it is created, so its record cannot be replaced. On **MCP servers**
an admin's banner shows **Delete unreadable servers** instead. It deletes every MCP server record of the organisation that
cannot be read (organisation servers and everyone's personal ones), with the credentials and OAuth app settings stored for
them; servers that can be read are not touched. Add the servers again afterwards; agents that had one attached lose it.
The page then lists those agents (the API answers them in `deleted[].referencingAgents`), so you can attach the new server
to them. The API is `POST /api/v1/mcp-servers/instances/delete-unreadable` with the body `{"replaceUnreadable": true}`.

Anything else that cannot be read stays `503`: restore the key (option 1), or, as a last resort, an operator removes the
unreadable key from the key-value store (back it up first; for Redis the key is `<prefix><key path>`, the default prefix is
`pipeshub:kv:`) so the page starts empty and an admin enters the settings again.

A replacement is accepted only when all of these hold; otherwise the save is refused as before (`503`, nothing changed):

- the request carries `replaceUnreadable: true`, which only the **Replace stored settings** form sends;
- the caller is an interactive admin session. Personal access tokens, OAuth app tokens and service tokens are refused;
- every required secret field is supplied fresh in the same request: no masked placeholder anywhere, and the required fields
  are not empty (a deletion of unreadable MCP servers supplies nothing, it only removes them);
- nobody changed the stored value since it was read. If someone did, the save answers `409` (`CONFIG_CONFLICT`); reload and try again.

An ordinary save of a page whose values are unreadable is still refused.

### Audit

Each replacement writes one structured WARN log line, `audit: unreadable stored configuration replaced`, with `audit=true`,
`event=config.replace_unreadable`, the key path, the organisation id, the admin's user id and the reason. Each deleted MCP server
record writes `audit: unreadable stored configuration deleted` with `event=config.delete_unreadable`, the same fields and
`referencing_agents` (the id and name of each agent of the organisation that had the server attached). Neither ever contains a
value. Ship them to your log store and alert on `audit=true` with either event.
