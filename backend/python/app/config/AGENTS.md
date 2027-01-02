# Configuration and file types (`app/config`) — agent guide

This folder holds `ConfigurationService`, which every Python service uses to read and write the key-value config store; the key-value store providers behind it; and `file_types.py`, the one table of file types PipesHub knows. Read it before you change any of them, or before you write code that acts on a config value being absent. The rule that config goes through `ConfigurationService` is in the root [AGENTS.md](../../../../AGENTS.md) ("Conventions"). Failure logging follows [docs/logging.md](../../../../docs/logging.md), "Failures".

## How it fits

```mermaid
flowchart LR
  Caller["Feature code"] --> CS["ConfigurationService<br/>cache + invalidation"]
  CS --> Enc["EncryptedKeyValueStore<br/>providers/encrypted_store.py"]
  Enc -->|KV_STORE_TYPE| R["redis/redis_store.py"]
  Enc --> E["etcd/etcd3_store.py"]
  Enc --> P["postgres_store.py<br/>platform.kv_entries"]
```

- **Store.** `EncryptedKeyValueStore` reads `KV_STORE_TYPE` and builds its backend through `KeyValueStoreFactory`. `redis` and `postgres` pick those stores, and any other value picks etcd. It encrypts each value with AES-256-GCM, using a key derived from `SECRET_KEY`. Keys in `UNENCRYPTED_KEYS` or under `UNENCRYPTED_PREFIXES` are stored as plain JSON.
- **Cache.** `ConfigurationService` keeps an in-process LRU of up to 1000 values. A write publishes the key through `store.publish_change`, and every process drops its cached copy when `subscribe_changes` delivers that key. On `KV_STORE_TYPE=postgres` the cache is a `TTLCache` that also expires entries after `CONFIG_CACHE_TTL_SECONDS` (default 60), because a NOTIFY can be lost.
- **File types.** `file_types.py` imports nothing from the app but `app/edition.py`, which itself imports nothing, so any service can import it. The types a build reads besides the table's (`edition.extra_file_types`, none here) are in `EXTRA_TYPES`, asked for only where nothing in the table reads the file. `constants/arangodb.py` re-exports lists derived from it. The Node upload table, `backend/nodejs/apps/src/modules/storage/mimetypes/file-types.generated.ts`, is generated from it.

## Files

| File | What it does |
| --- | --- |
| `configuration_service.py` | `ConfigurationService` (`get_config`, `set_config`, `create_config_if_absent`, `compare_and_set_config`, `update_config`, `delete_config`, `delete_config_if_unchanged`) and `delete_config_confirmed` |
| `key_value_store.py` | `KeyValueStore`: the contract every backend implements |
| `key_value_store_factory.py` | `KeyValueStoreFactory`: builds a backend by `StoreType` |
| `providers/encrypted_store.py` | `EncryptedKeyValueStore`: picks the backend, encrypts values, lists the plaintext keys |
| `providers/redis/`, `providers/etcd/`, `providers/postgres_store.py`, `providers/in_memory_store.py` | The backends |
| `file_types.py` | `FILE_TYPES`, `REGISTRY_VERSION`, and every extension and mime list derived from them (`tier`, `kind`, `parse_format`, `labels_route`, `node_upload_table`, ...). A per-consumer flag stays on the entry: `packs_source_lines` is the repository lines route's packed set (`source_text.PACKED_SOURCE_EXTENSIONS`) |
| `custom_source_stores.py` | The graph stores custom sources are offered on, and what is answered on any other. In the code, not a setting; reads no database |
| `redaction.py` | `REDACTED_PLACEHOLDER` and the `HIDE_SECRET_CONFIG` / `?reveal=true` checks for config routes |

## Rules

**`get_config` hides a store failure unless you pass `raise_on_error=True`.**
By default, "the store could not be read" and "the key is not set" give the same answer. With `raise_on_error=True`, a failed read raises. It doesn't fall back to an env value either. A missing key still answers `default`. Any caller that acts on absence must pass it: a delete, a list rewrite, or a "not configured" answer. A missing key that has an env fallback (`_get_env_fallback`: Kafka, Arango, Redis, Qdrant, OpenSearch) answers the env-derived config instead of `default` when those variables are set, with or without the flag; so does a failed read without the flag. Pinned by `TestGetConfig` in `tests/unit/config/test_configuration_service.py`. On Redis and etcd, a stored value the store cannot parse also raises as `ConnectionError`, so `error_class.retry_later` reads it as an outage (a 503, not a 500).

**Writes report failure differently, so pick the call that tells you what you need.**
`set_config`, `update_config` and `delete_config` catch a store failure, log it once (`config.set.failed`, `config.update.failed`, `config.delete.failed`) and return `False`. A caller that answers the failure itself (a route, so an outage answers 503) passes `set_config(..., raise_on_error=True)`: the store's error is raised unlogged, and a store that answers `False` without raising is still `False`. `delete_config` also returns `False` for a key that wasn't there. If you need to know the key is gone, call `delete_config_confirmed`. It re-reads with `raise_on_error=True` when the delete answered `False`, so a key with an env fallback that was already gone answers `False` while those variables are set. A `True` from the delete is returned without a re-read, so a later `get_config` can still answer the env fallback. `create_config_if_absent` doesn't catch failures: it raises. Pinned by `TestDeleteConfig` and `TestDeleteConfigConfirmed`.

**Claim a key with `create_config_if_absent`.**
`create_config_if_absent` creates the key only if nobody has. `True` means this call created it, and `False` means another value is already there. With `ttl_seconds` it is a lease a crashed holder can't keep, not a fence: a holder that runs past the TTL loses the key to the next caller and can't tell, and its delete then removes that caller's claim. So it cannot guard work that must never overlap; keep the work well inside the TTL, which a long pause can still outrun. To delete a key only while it still holds what you read, read it with `read_config_for_update` and pass that snapshot to `delete_config_if_unchanged`: a value written since is kept and the call raises `ConfigConflict` (409), an outage raises `ConfigStoreUnavailable` (503), and a snapshot of an absent key deletes nothing. The compare and the delete are one store operation (`KeyValueStore.compare_and_delete`: a Lua script on Redis, one etcd transaction, one conditional `DELETE` on PostgreSQL), so no write can land between them. That makes a release safe, but not the work before it: a holder still cannot confirm it owns the key while it acts. Pinned by `tests/unit/config/test_delete_config_if_unchanged.py`. Pinned by `tests/unit/config/test_key_value_store_contract.py`, which runs `create_key(..., overwrite=False)` against the stores in its `ALL_STORES`.

**Rewrite a stored value with `compare_and_set_config`.**
A read, a change and `set_config` can lose another process's write made in between. Read with `get_config(key, use_cache=False, raise_on_error=True)`, build the new value from a `copy.deepcopy` of it, then call `compare_and_set_config(key, expected, new)`; `False` means another writer got there first, so read again and retry (`expected=None` means the key must be absent). `get_config` returns the object it caches, so changing it in place changes the cache and makes `expected` equal `new`. A key with an env fallback (`_get_env_fallback`) reads as the env-derived value while it is absent, and a swap from that value never succeeds: call `create_config_if_absent` before each read in the loop, not only the first, in case the key was deleted meanwhile, and seed it with the env-derived value `get_config` answers, so the stored value keeps every env-supplied field. A swapped value has no TTL on any store (PostgreSQL clears `expires_at`), so never rewrite a lease made with `ttl_seconds` through this. Every store makes the swap atomic: a Lua script or `SET NX` on Redis, one transaction on etcd, one conditional statement on PostgreSQL. A store first checks the decoded value against `expected` (plaintext, for the encrypted stores), then swaps only if the stored bytes are still the ones it read: a value put back with the same bytes in between is not noticed, and an encrypted key's same-plaintext rewrite gets new bytes, so it can still read as a change. A store failure raises `ConnectionError`, never `False`, so a retry loop cannot spin on an outage; it can hide a swap that landed, so retry only a change that is safe to apply twice. When the store answers, the key is evicted from this process's cache, `True` or `False`; a raised failure leaves the cached value until a later read or `max_age_seconds`. On a win an invalidation is published, best effort: a failed publish is logged and the call still answers `True`, so another process acting on a cached value still needs `max_age_seconds`. `TestCompareAndSetContract` in `tests/unit/config/test_key_value_store_contract.py` covers the swap's outcomes for the stores in its `CAS_STORES` (in-memory, Redis, etcd and the encrypted wrappers; not PostgreSQL), and `TestCompareAndSetConfig` in `tests/unit/config/test_configuration_service.py` covers eviction, the publish and error propagation over a mocked store. On a live PostgreSQL and a fake Redis, `tests/integration/pg_runtime/test_kv_contract.py` runs the swap (`test_compare_and_set_semantics`) and pins that it writes no TTL (`test_compare_and_set_treats_an_expired_key_as_absent_and_writes_no_ttl`).

**Cache only what every writer invalidates.**
`use_cache=True` is safe for org-level config, because writes from Python and from the Node admin API publish an invalidation for the key. Don't cache credential paths whose tokens are refreshed out of band. Pass `keep_in_cache=False` for keys that are many, large or short-lived, so they don't push org config out of the LRU. For a cached key you act on, pass `max_age_seconds`, which bounds how stale a hit may be if the invalidation subscription has died.

**A read in flight across an invalidation is returned but not cached.**
`get_config` notes the key's invalidation generation before it awaits the store and caches the value only if no invalidation of that key (a change notification, `__CLEAR_ALL__`, a local write or delete) arrived meanwhile. Without this, a read that started before a change and finished after it put the old value back in the cache for every later caller. Pinned by `tests/unit/config/test_config_cache_generation.py`.

**Whether the change subscription is alive is a fact you can ask.**
`change_feed_seen_at()` is the monotonic time the subscription last delivered anything; `publish_change_heartbeat()` publishes `CHANGE_HEARTBEAT_KEY` so a quiet deployment still has something to deliver. A caller that falls back to a cached value when the store fails (`app/ai_mode/resolver.py`) does so only while the subscription has delivered recently, since a dead one would leave it trusting a value that has changed.
On etcd, where only a write reaches the watch, the heartbeat is a put. A subscriber that reconnects delivers `__CLEAR_ALL__` to its own process only, since what was published while it was down is lost; never publish `__CLEAR_ALL__` for that, which would flush every process.
A caller that keeps an answer computed from several keys (each org's named-entities setting in `app/modules/indexing/entity_index_rebuild.py`) records the keys the computation read with `recording_reads()`, recomputes when a change notification names one of them, and recomputes everything on a schedule while the feed is not shown to deliver.

**`/services/endpoints` follows `PIPESHUB_NODE_ENDPOINT` in a pod that runs no Node.**
Node writes its own address (`http://localhost:3001`) into the endpoints document, so a pod without Node (a parsing pod) would call itself. When the variable is a valid origin (`http(s)`, a name or canonical IP, no user information, path, query or fragment, no link-local, unspecified, multicast or metadata address, no decimal/hex/octal IP form), `get_config` returns a copy of the document with the Node-served entries (`nodejs`, `iam`, `cm`, `storage`, `es`, `tokenBackend`) set to it. The cache keeps the stored value, other services' entries are untouched, and a component with sealed endpoints ignores it. A refused value is logged once per process as `node_endpoint.override_refused` with `variable` and `reason` fields (never the value) and the stored address is used; an accepted one is logged once as `node_endpoint.override_used` with its `endpoint_host`. `rewrite_node_served_url` applies the same override to a file URL Node signed with its own stored `storage` origin, and only to that origin; a URL on any other host is returned unchanged. Pinned by `tests/unit/config/test_node_endpoint_override.py`.

**An etcd client that got no answer is replaced, never waited for.**
The `etcd3` library refuses an endpoint for 300 s after one unanswered call, and connections to one address share gRPC's back-off, so a client kept after a freeze or a restart leaves a healthy etcd unread for minutes. `Etcd3ConnectionManager.get_client` therefore replaces a client whose endpoint was set aside, with a connection of its own, and `Etcd3DistributedKeyValueStore._run` raises the unanswered call instead of repeating it. The old client is closed only after its calls can no longer be waiting. Two event loops share the store, so a lock in these files is a thread lock taken through `held(...)`, never an `asyncio.Lock`. Pinned by `test_etcd3_connection_manager.py`, `test_etcd3_store.py` and, on a real etcd, `tests/integration/kv/test_etcd_no_answer_it.py`.

**Every backend keeps the same contract.**
`delete_key` returns `True` if it deleted the key and `False` if the key was absent, and raises when the store is unavailable. `create_key(..., overwrite=False)` returns `False` for an existing key and raises on failure, so "already exists" never stands for an outage. `get_key(..., raise_on_error=True)` raises instead of answering `None`. A backend with cross-process notification overrides `subscribe_changes`, `publish_change` and `unsubscribe_changes`, so `ConfigurationService` never branches on store type. Pinned by `test_key_value_store_contract.py` and `test_etcd3_store.py` (`test_delete_key_absent_returns_false`, `test_delete_key_failure_raises`).

**Never list keys on a short timer, or once per record or batch.**
On Redis, `list_keys_in_directory` and `get_all_keys` walk every key in the database (`SCAN` only filters what it returns), so a listing costs what the database holds, not what it finds. A check that runs every few seconds in every process reads the keys it knows by name and lists rarely: the weight-precision poll keeps the collection names for a minute (`CollectionManifestStore.list(known_names=True)`) and asks for epoch keys only when their answer is used. A path that drops or deletes still lists. Pinned by `TestKnownNames` in `tests/unit/services/vector_db/test_collection_manifest.py` and `test_the_poll_lists_no_keys_for_an_index_without_tagged_points` in `test_precision_scope.py`.

**Stores raise; the caller that handles the error logs it once.**
A backend and `EncryptedKeyValueStore` raise without logging. `ConfigurationService._log_store_failure` writes the one line through `log_failure`. No log line carries a stored value, because values hold credentials. Pinned by `tests/unit/config/test_kv_store_log_hygiene.py`, which runs every store at DEBUG with a secret in the value.

**A key Node reads as plaintext must be listed as unencrypted.**
`EncryptedKeyValueStore` encrypts every value except keys in `UNENCRYPTED_KEYS` and `UNENCRYPTED_PREFIXES`. A new key that Node reads without the Python encryption belongs in one of them. Both lists live in the shared registry (`backend/config/secret_key_registry.json`); a build may add exact keys through its extension points (`extra_unencrypted_keys` in `app/edition.py`, `EXTRA_UNENCRYPTED_KEYS` in Node), never one the registry already classifies. Every write of such a key stores one JSON layer (a string or null value aside, which is still encoded twice), `compare_and_set` (so `update_config` too) as well as `create_key`. A value written before that can still be encoded twice, so Node reads these keys with `readConfig` or `parseStored`, not with one `JSON.parse`. Pinned by `TestUnencryptedKeysAreOneJsonLayer` in `tests/unit/config/test_encrypted_store_behaviour.py`.

**`file_types.py` is the one table of file types. Never keep a second extension or mime list.**
Derive the list from `file_types`. `tests/unit/config/file_types/test_single_source.py` fails on any new literal list of three or more known extensions or mimes outside the registry, apart from an exact allowlist.

**A connector that files by extension asks the registry first.**
`mime_for_extension` gives the mime to store: `text/plain` for a type with `plain_text` or `code_language`, the type's canonical mime otherwise, and `None` for an extension the registry does not know, which is the only case an OS mime guess (`mimetypes`) may decide. `code_language` names a source language with no tree-sitter grammar (Objective-C, GN, Mojom, IDL, Protobuf, PDL, GRDP): `detect_language` returns it, so a repository file becomes a CODE_FILE, and the code parser reads it as line-spanned `statements` blocks (`engine.LINE_LANGUAGES`) with no symbols. Pinned by `tests/unit/connectors/sources/local_folder/test_extension_first.py`.

**The Node upload table is generated, never edited by hand.**
After changing a type's `upload`, `upload_mime`, mimes or extensions, run `python -m app.config.file_types --emit node` from `backend/python`. `tests/unit/config/file_types/test_node_parity.py` fails when the generated file and the registry differ.

**Making a type indexable or routed bumps `REGISTRY_VERSION`.**
Set the type's `since` (indexable) or `route_since` (dispatch branch) to the new version. The file-type requeue migration (`app/migrations/file_type_requeue/`) runs once per version and takes back records the gate refused before. `test_the_registry_version_is_the_one_that_made_the_newest_type_indexable` (`test_registry_invariants.py`) checks that the version equals the highest `since` or `route_since`.

**The mail mime does not make a web archive a mail.**
`mimetypes` answers `message/rfc822` for `.mht`, `.mhtml` and `.nws` as well as `.eml`, and connectors store what it answers. `gate_decision` and `parse_format` ignore that mime on those extensions (`_NOT_MAIL_EXTENSIONS`), so the indexer and the parsing service keep refusing them, and the requeue leaves them alone. An `.eml` FILE row stored as exactly `text/plain` keeps the text path it had (`wins_over_text_plain=False`, as for `.log` and `.cfg`); any other spelling (`text/plain; charset=utf-8`) is read as the mail it is, and so is a repository's CODE_FILE, which is judged on its extension. A mail that cannot be read raises `NeverTextFileError` and stays unread: indexed as text, its source would put its encoded attachments in the index. Pinned by `test_a_web_archive_labelled_as_a_mail_is_still_refused` (`tests/unit/services/messaging/test_record_handler_file_types.py`) and `test_new_text_files_stored_mime.py`.

**A signed envelope (`.p7m`) is not a type of its own.**
An entry with `envelope` is a signature around another file. `inside_envelope` reads the type of the file it holds from the rest of the name (`contract.pdf.p7m`, or an upload stored as `contract.pdf` with the extension `p7m`), and `gate_decision` and `parser_identity` judge that type. The indexer unwraps the bytes in `EventProcessor._dispatch_event` (`app/modules/parsers/signed_envelope.py`) before it picks a reader, so the envelope entry itself stays not indexable and has no route. The signature is not checked. An envelope whose name does not say what it holds is refused. Its extension is in `EXTENSION_ADDED_IN`, so the requeue takes back the ones refused before. Pinned by `tests/unit/config/file_types/test_signed_envelope.py` and `tests/unit/events/test_events_signed_envelope.py`.

**Parse tier and kind follow the reader the labels select, not the extension.**
`tier` and `kind` first ask `labels_route` which in-process reader the extension and mime select. Only labels that select no reader fall back to extension, then mime, then heavy. A CSV sent as `application/vnd.ms-excel` is read by the XLS reader, so it is heavy. Pinned by `test_labels_follow_the_reader.py`. [docs/indexing-service.md](../../../../docs/indexing-service.md) explains how the tier picks a parse pool.

## Decisions

- **`raise_on_error` on `get_config`.** A delete read an unreadable store as "nothing to delete". The encrypted store had also been swallowing the error before the flag could reach it (#3477).
- **One delete contract.** etcd used to answer `True` for a key that wasn't there. It now answers `False` like the other stores (#5692).
- **Log once, where handled.** The Redis, etcd and encrypted stores used to log a failure and then raise, so one failure produced several lines. They now raise without logging (#5649, #5651).
- **One file-type registry.** Each consumer (the indexing gate, the parsing format, tiers and kinds, the sync filter, the Node upload table) used to keep its own list, and the lists drifted. `file_types.py` replaced them all (#5749). `test_pinned_decisions.py` compares every decision with a snapshot pinned on main, so a refactor can't change behaviour by accident.
- **Tier and kind by reader.** A record's labels used to get their tier from the extension even when the mime chose another reader (#6326).

## Changing this code

### Adding a config key

1. Name it in `constants/service.py` (`config_node_constants`) if more than one module reads it.
2. If Node reads it as plaintext, add it to `UNENCRYPTED_KEYS` or `UNENCRYPTED_PREFIXES`.
3. If two processes may create it at once, use `create_config_if_absent`.
4. If two processes may rewrite it (a list or an object), use `compare_and_set_config`.

### Adding a key-value backend

1. Implement every abstract method of `KeyValueStore` with the contract above, and override the three change-notification methods if the store can notify other processes.
2. Add it to `StoreType`, `KeyValueStoreFactory.create_store` and `EncryptedKeyValueStore._create_store`.
3. Add it to `ALL_STORES` in `test_key_value_store_contract.py`, and give it a case in `test_kv_store_log_hygiene.py`.

### Adding or changing a file type

1. Edit its `FileType` entry in `FILE_TYPES`. The module checks the table when it is imported (`_validate`), and an inconsistent entry fails at import.
2. If it becomes indexable or gets a route, bump `REGISTRY_VERSION` and set `since` or `route_since`.
3. Regenerate the Node table (`--emit node`).
4. A change to how an existing extension or mime is decided fails `test_pinned_decisions.py`. Each change must match a reason in `delta_rules.REASONS`. Regenerate `allowed_deltas.json` with `gen_pinned_decisions --replay` and `delta_rules` (their module docstrings give the commands).

### Removing a file type or a key

- Never re-add a hand-kept list for a removed type. Derive the list from the registry.
- `test_single_source.py`'s allowlist is exact both ways: when you remove an allowlisted list, remove its entry too.

## Tests

From `backend/python` with the venv active:

```bash
pytest tests/unit/config                      # configuration service, every store, file types
pytest tests/unit/config/file_types           # the registry, Node parity, pinned decisions
pytest tests/unit/config/test_key_value_store_contract.py tests/unit/config/test_kv_store_log_hygiene.py
```

None of these need running services.

## Keeping this file true

Update this file in the same PR when you change a rule, a decision, a file name or a checklist here. Examples: a new `get_config` flag, a change to a store's return contract, a new plaintext prefix, or a new derived file-type list. Cite files and symbols, not line numbers.
