"""Operator recovery after a lost or changed ``SECRET_KEY``: ``python -m app.config.recover_main <command>``.

Run with the service environment (key-value store connection and the ``SECRET_KEY`` you want the install to use); with a
PostgreSQL key-value store, use the Node API's login (``PG_CORE_URL``): only it may write the key fence and the
``/recovery/`` records under enforced per-service access (platform_0017). Named
``*_main.py`` so that compiled builds keep it as bytecode and ``python -m`` can run it.

Commands (see docs/deployment/lost-secret-key-recovery.md):

  list                         what this key cannot read, the key fence, live processes, quarantine records (read-only)
  adopt-key --replacing <fp8|none> [--old-key-lost] --yes
                               record this key as the install's key (the fence); nothing else changes
  regenerate --yes             move every unreadable start-up value that the services create again, and every
                               unreadable migration marker, to quarantine (a marker that must not run again is
                               written done)
  restore <ts> [--over-regenerated] --yes
                               put quarantined values back; run it with the key that wrote them (every value must read
                               with this key, or nothing is restored)
  set-strategy <name> --yes    set the vector collection strategy, checked against the vector store's collections

Every changing command refuses unless the fence names this key (``adopt-key`` excepted) and no live process holds
another key, writes an audit intent record under ``/recovery/audit/`` before it changes anything (and refuses if it
cannot), and never deletes a value: an unreadable one is copied to ``/recovery/quarantine/<ts>/`` first, byte for byte,
so the key that wrote it can restore it later. A quarantine record names its key path, the fingerprint of the fence
when it was written and the audit record of the run that wrote it; ``restore`` refuses a record that does not match
them, or a value this key cannot read, before it changes anything. Output names keys and fingerprint prefixes only,
never a value.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import json
import logging
import os
import socket
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config.key_fence import (
    FENCE_KEY,
    KeyFence,
    KeyFenced,
    accepted_fingerprints,
    fence_value,
    is_template_default,
    live_fingerprints,
    parse_fence,
)
from app.config.key_value_store import RawBytes
from app.config.secret_key_registry_data import REGISTRY
from app.config.secret_keys import (
    classify,
    deletion_allowed,
    holds_secret_key_secret,
    recovery_fields_for,
    unscoped_path,
    writes_encrypted,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import error_text

NO_HTTP_APP = "an operator command run once by hand; it opens no HTTP server"
AUDIT_PREFIX = "/recovery/audit/"
SECRET_KEYS = "/services/secretKeys"
USED_REGENERATION = "/recovery/usedRegeneration"
QUARANTINE_PREFIX = "/recovery/quarantine/"
EXIT_OK, EXIT_ERROR, EXIT_UNREADABLE, EXIT_REFUSED = 0, 2, 3, 4
STRATEGY_KEY = "/services/vectordb/collection_strategy"
# Migration markers an earlier release wrote encrypted. Unreadable, they stop their migration (node_relation_v1 stops the
# connectors service). ``regenerate`` quarantines them: those in MIGRATIONS_RERUN run again on the next start (each is
# idempotent); those in MIGRATIONS_MARK_DONE are written done under this key, because running them again would undo
# changes made since (team membership, OAuth scopes, Web identity) or reopen the plaintext tolerance. A ``*`` segment
# matches one path segment. Any other unreadable marker has no recovery action here.
MIGRATIONS_RERUN = (
    "/migrations/node_relation_v1", "/migrations/app_org_id_v1", "/migrations/record_link_v1",
    "/migrations/folder_mime_type_v1", "/migrations/hierarchy_backfill_v1", "/migrations/redundant_group_edges_v1",
    "/migrations/kh_listing_state_v1", "/migrations/kb_apps_v1", "/migrations/agent_hub_knowledge_v1",
    "/migrations/s3_created_date_filter_v1", "/migrations/code_block_name_folded_v1",
    "/migrations/nextcloud_user_app_edges_v1", "/migrations/service_account_kind_v1",
    "/migrations/class_units_backfill/*", "/migrations/file_type_requeue", "/migrations/file_type_requeue_outbox/*",
)
MIGRATIONS_MARK_DONE = (
    "/migrations/legacy_plaintext_secret_reencrypt_v1", "/migrations/web_sync_settings_backfill_v2",
    "/migrations/all_team_v1", "/migrations/connector_oauth_toolset_fields_v1", "/migrations/code_graph_backfill/*",
)
_OUTBOX = "/migrations/file_type_requeue_outbox/*"

log = logging.getLogger("recover")


class Refused(Exception):
    """A guard refused the command; nothing was changed."""


_STAMP = "%Y-%m-%dT%H-%M-%S.%fZ"


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_STAMP)


def _os_user() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):  # a container user with no passwd entry
        return f"uid {os.getuid()}"


def _quarantine_path(ts: str, key: str) -> str:
    """Where run ``ts`` keeps the value of ``key`` (an org-scoped key has no leading slash)."""
    return f"{QUARANTINE_PREFIX}{ts}/{key.lstrip('/')}"


def _boot(key: str) -> dict[str, Any] | None:
    return REGISTRY["bootKeys"].get(unscoped_path(key))


def _matches(pattern: str, key: str) -> bool:
    want, parts = pattern.split("/"), unscoped_path(key).split("/")
    return len(want) == len(parts) and all(w == p or (w == "*" and p) for w, p in zip(want, parts))


def _migration(key: str) -> str | None:
    """``rerun`` or ``mark-done`` for a migration marker ``regenerate`` recovers, else ``None``."""
    if any(_matches(p, key) for p in MIGRATIONS_RERUN):
        return "rerun"
    if any(_matches(p, key) for p in MIGRATIONS_MARK_DONE):
        return "mark-done"
    return None


def _effect(key: str) -> str | None:
    if _migration(key) == "mark-done":
        return "recorded as done under this key, because running it again would undo later changes"
    if _matches(_OUTBOX, key):
        return ("its migration runs again; the uploads this entry had not yet sent stay queued until reindexed by hand "
                "(the entry is kept in quarantine)")
    if _migration(key) == "rerun":
        return "its migration runs again on the next start and changes nothing already migrated"
    return (_boot(key) or {}).get("effect")


class Recovery:
    def __init__(self, encrypted_store: Any, out: Any = sys.stdout) -> None:  # noqa: ANN401
        self.kv = encrypted_store
        self.raw = encrypted_store.store
        self.fp = accepted_fingerprints(encrypted_store.encryption_service.secret_key)[0]
        # Every value recover writes back compares the fence in the same store operation, plain keys included.
        self.guard = KeyFence(self.raw, encrypted_store.encryption_service.secret_key)
        self.out = out

    def say(self, line: str) -> None:
        print(line, file=self.out)

    async def _new_stamp(self) -> str:
        """This run's stamp, later than that of every quarantine record there is, whatever this machine's clock says:
        a start takes only a record newer than the ones it has seen for leave to make the value again."""
        stamps = [k[len(QUARANTINE_PREFIX):].split("/", 1)[0] for k in await self.raw.get_all_keys()
                  if isinstance(k, str) and k.startswith(QUARANTINE_PREFIX)]
        now, newest = _now(), max(stamps, default="")
        if now > newest:
            return now
        last = datetime.strptime(newest, _STAMP).replace(tzinfo=timezone.utc)
        return (last + timedelta(microseconds=1)).strftime(_STAMP)

    # --- reading ---------------------------------------------------------------------------------------------------
    async def unreadable(self) -> dict[str, str]:
        """``{key: reason}`` of every stored value this key cannot read (recovery records excluded)."""
        found: dict[str, str] = {}
        for key in sorted(k for k in await self.raw.get_all_keys() if isinstance(k, str)):
            if key.startswith(("/recovery/", "/services/keyFence")) or classify(key) == "component-sealed":
                continue  # a component-sealed document is opened by its component's key, never SECRET_KEY
            raw = await self.raw.get_raw(key)
            if not raw:
                continue
            try:
                self.kv.decode_raw(key, bytes(raw))
            except SecretUnavailable as e:
                found[key] = e.reason
        return found

    async def readable_secret_count(self) -> tuple[int, int]:
        total = readable = 0
        for key in await self.raw.get_all_keys():
            if not isinstance(key, str) or not holds_secret_key_secret(key):
                continue
            raw = await self.raw.get_raw(key)
            if not raw:
                continue
            total += 1
            try:
                self.kv.decode_raw(key, bytes(raw))
                readable += 1
            except SecretUnavailable:
                pass
        return readable, total

    def _deserialize(self, raw: bytes) -> Any:  # noqa: ANN401
        deserializer = getattr(self.raw, "deserializer", None)
        return deserializer(raw) if callable(deserializer) else json.loads(raw)

    def _load(self, raw: bytes | None) -> dict[str, Any]:
        value = self._deserialize(raw) if raw is not None else None
        return json.loads(value) if isinstance(value, str) else value

    async def _load_record(self, key: str) -> Any:  # noqa: ANN401
        """A recovery record as stored, or ``None`` when there is none or it is not JSON (the caller refuses it)."""
        raw = await self.raw.get_raw(key)
        if not raw:
            return None
        try:
            return self._load(bytes(raw))
        except (ValueError, TypeError):
            return None

    @staticmethod
    def group(key: str) -> str:
        boot = _boot(key)
        if boot is not None:
            return f"start-up value, regenerable: {boot['regenerable']}"
        if _migration(key) is not None:
            return f"migration marker, regenerable: regenerate quarantines it; {_effect(key)}"
        if recovery_fields_for(key) is not None or deletion_allowed(key):
            return "admin page (replace or delete it in the product)"
        # Sign-in settings, users' and agents' sign-ins to tools and the like: no command or page here replaces them.
        return "other: no recovery action here (restore the key that wrote it, or reconfigure it once removed by hand)"

    async def fence(self) -> Any:  # noqa: ANN401
        return parse_fence(await self.raw.get_raw(FENCE_KEY))

    # --- guards ----------------------------------------------------------------------------------------------------
    async def require_fence_is_mine(self) -> None:
        record = await self.fence()
        if record.state != "ok":
            raise Refused(f"the key fence is {record.state}: run adopt-key first")
        if record.fp != self.fp:
            raise Refused(
                f"the key fence names key {record.fp[:8]}..., this is {self.fp[:8]}...: this command runs only with the "
                "install's key (adopt-key changes it)"
            )
        await self.guard.check()  # remembers the fence, so a fence deleted while this runs refuses the writes

    async def require_no_other_live_key(self) -> None:
        others = {fp8: who for fp8, who in (await live_fingerprints(self.raw)).items() if fp8 != self.fp[:8]}
        if others:
            names = "; ".join(f"{fp8}...: {', '.join(sorted(who))}" for fp8, who in sorted(others.items()))
            raise Refused(f"processes holding another key are still running ({names}); stop them first")

    async def audit(self, event: str, detail: dict[str, Any], *, ts: str) -> str:
        """The intent record, written before anything changes (refuses when it cannot be written); kept."""
        key = f"{AUDIT_PREFIX}{ts}/{event}"
        record = {"event": event, "at": ts, "fp8": self.fp[:8], "user": _os_user(), "host": socket.gethostname(),
                  **detail}
        if not await self.raw.create_key(key, json.dumps(record), overwrite=False):
            raise Refused(f"audit record {key} could not be written")
        log.warning("audit: %s", event, extra={"audit": True, "event": f"config.recover.{event}", "record": key})
        return key

    async def complete(self, audit_key: str, outcome: dict[str, Any]) -> None:
        await self.raw.create_key(f"{audit_key}/done", json.dumps(outcome), overwrite=False)

    # --- commands --------------------------------------------------------------------------------------------------
    async def list(self) -> int:
        record = await self.fence()
        self.say(f"this key: {self.fp[:8]}...")
        self.say(f"key fence: {record.state}" + (f" ({record.fp[:8]}...)" if record.fp else ""))
        for fp8, who in sorted((await live_fingerprints(self.raw)).items()):
            self.say(f"live processes with key {fp8}...: {', '.join(sorted(who))}")
        unreadable = await self.unreadable()
        for key, reason in unreadable.items():
            self.say(f"cannot read {key} ({reason}): {self.group(key)}")
        for key in sorted(k for k in await self.raw.get_all_keys() if isinstance(k, str) and k.startswith(QUARANTINE_PREFIX)):
            self.say(f"quarantined: {key}")
        self.say("not covered: secrets stored outside the key-value store (connector sync points, database fields)")
        return EXIT_UNREADABLE if unreadable else EXIT_OK

    async def adopt_key(self, replacing: str, *, old_key_lost: bool) -> int:
        record = await self.fence()
        expected = "none" if record.state == "absent" else (record.fp or "")[:8]
        if record.state == "invalid":
            raise Refused("the key fence cannot be read; it must be repaired by hand")
        if replacing != expected:
            raise Refused(f"--replacing must name the current fence ({expected}), not {replacing}")
        if record.state == "ok" and record.fp == self.fp:
            self.say("the fence already names this key")
            return EXIT_OK
        if is_template_default(self.fp):
            raise Refused("this SECRET_KEY is a template default: set a random one")
        await self.require_no_other_live_key()
        readable, total = await self.readable_secret_count()
        self.say(f"{readable} of {total} stored secret(s) are readable with this key")
        if readable < total and not old_key_lost:
            raise Refused("some stored secrets do not read with this key: pass --old-key-lost if the old key is gone")
        ts = _now()
        audit_key = await self.audit("adopt-key", {"replacing": expected, "readable": readable, "total": total}, ts=ts)
        new = json.dumps(fence_value(self.fp))
        if not await self.raw.compare_and_set(FENCE_KEY, record.raw, new):
            raise Refused("the key fence changed while this ran; nothing was changed")
        await self.complete(audit_key, {"fence": self.fp[:8]})
        self.say(f"the install's key is now {self.fp[:8]}...; processes holding another key now refuse to write secrets")
        return EXIT_OK

    async def regenerate(self) -> int:
        await self.require_fence_is_mine()
        await self.require_no_other_live_key()
        targets = {k: r for k, r in (await self.unreadable()).items()
                   if (_boot(k) or {}).get("regenerable") in ("generated", "env") or _migration(k) is not None}
        if not targets:
            self.say("no unreadable start-up value or migration marker can be regenerated")
            return EXIT_OK
        ts = await self._new_stamp()
        for key in targets:
            effect = _effect(key)
            self.say(f"will regenerate {key}" + (f": {effect}" if effect else ""))
        audit_key = await self.audit("regenerate", {"keys": sorted(targets)}, ts=ts)
        moved = await self._quarantine(ts, targets, audit_key)
        marked = []
        for key in moved:
            if _migration(key) != "mark-done":
                continue
            done = {"done": True, "recoveredAt": ts}
            value = json.dumps(done)
            if writes_encrypted(key, done):  # the form an earlier release reads
                value = self.kv.encryption_service.encrypt(value)
            if await self.guard.cas(self.raw, key, None, value):
                marked.append(key)
            else:
                self.say(f"{key} was written while this ran; it was left as it is")
        await self.complete(audit_key, {"quarantined": moved, "markedDone": marked})
        self.say(f"moved {len(moved)} value(s) to {QUARANTINE_PREFIX}{ts}/; restart the services to create them again")
        return EXIT_OK

    async def _quarantine(self, ts: str, keys: dict[str, str], audit_key: str) -> list[str]:
        """Copy each value to ``/recovery/quarantine/<ts><key>`` and then remove it. The record is bound to its key path,
        the fence it was written under (this key: every caller checked the fence first) and the run's audit record."""
        moved = []
        for key, reason in keys.items():
            raw = await self.raw.get_raw(key)
            if not raw:
                continue
            record = {"key": key, "at": ts, "readerFp8": self.fp[:8], "fenceFp": self.fp, "audit": audit_key,
                      "reason": reason, "raw": base64.b64encode(bytes(raw)).decode()}
            if not await self.raw.create_key(_quarantine_path(ts, key), json.dumps(record), overwrite=False):
                raise Refused(f"quarantine record for {key} already exists")
            # Fenced (the value is a stored secret, or a plain start-up value): a concurrent change is kept and reported.
            if await self.kv.compare_and_delete(key, bytes(raw)):
                moved.append(key)
            elif await self.raw.get_raw(key) == raw:
                # Not a concurrent change: the store refused the delete (a PostgreSQL login that may read the key but not
                # write it). Never reported as done; the quarantine copy stays, so a re-run with the right login is safe.
                raise Refused(f"the store refused to remove {key} with this login; run recover with a login that may write it "
                              "(see docs/deployment/lost-secret-key-recovery.md)")
            else:
                self.say(f"{key} changed while this ran; it was left as it is")
        return moved

    def _bound_original(self, record_key: str, ts: str, record: Any, audit: Any) -> tuple[str, bytes]:  # noqa: ANN401
        """``(key, original bytes)`` of a quarantine record that matches what wrote it, else ``Refused``: its path names
        its key, and the audit record it names belongs to the same run, was written under the fence the record names
        and lists the key. A record planted or edited by hand matches none of that."""
        if not isinstance(record, dict) or not all(isinstance(record.get(f), str) for f in ("key", "raw", "fenceFp", "audit")):
            raise Refused(f"{record_key} is not a quarantine record that recover wrote")
        key = record["key"]
        if record_key != _quarantine_path(ts, key) or record.get("at") != ts:
            raise Refused(f"{record_key} names another key or run than its path")
        if not record["audit"].startswith(f"{AUDIT_PREFIX}{ts}/") or not isinstance(audit, dict):
            raise Refused(f"{record_key} names no audit record of the run that wrote it")
        listed = audit.get("keys")
        if (audit.get("at") != ts or audit.get("fp8") != record["fenceFp"][:8] or not isinstance(listed, list)
                or key not in listed):
            raise Refused(f"{record_key} does not match the audit record of the run that wrote it")
        try:
            return key, base64.b64decode(record["raw"], validate=True)
        except ValueError:
            raise Refused(f"{record_key} is not a quarantine record that recover wrote") from None

    async def restore(self, ts: str, *, over_regenerated: bool) -> int:
        await self.require_fence_is_mine()
        await self.require_no_other_live_key()
        prefix = f"{QUARANTINE_PREFIX}{ts}/"
        records = sorted(k for k in await self.raw.get_all_keys() if isinstance(k, str) and k.startswith(prefix))
        if not records:
            raise Refused(f"no quarantine records under {prefix}")
        # Everything is checked before anything is written: a record that doesn't match the run that wrote it, or a
        # value this key cannot read, refuses the whole restore. Writing back another key's ciphertext would mix two
        # keys in a store whose fence names one.
        originals: list[tuple[str, bytes]] = []
        for record_key in records:
            record = await self._load_record(record_key)
            audit_key = record.get("audit") if isinstance(record, dict) else None
            audit = await self._load_record(audit_key) if isinstance(audit_key, str) and audit_key.startswith(AUDIT_PREFIX) else None
            key, original = self._bound_original(record_key, ts, record, audit)
            try:
                self.kv.decode_raw(key, original)
            except SecretUnavailable as e:
                raise Refused(
                    f"the quarantined value of {key} does not read with this key ({e.reason}); nothing was restored. "
                    "Restore it with the key that wrote it (adopt-key, then restore)"
                ) from None
            originals.append((key, original))
        now = await self._new_stamp()
        audit_key = await self.audit(
            "restore", {"from": ts, "overRegenerated": over_regenerated, "keys": sorted(k for k, _ in originals)}, ts=now)
        restored, refused = [], []
        for key, original in originals:
            current = await self.raw.get_raw(key)
            if current is not None and not over_regenerated:
                refused.append(key)
                self.say(f"{key} holds another value now (regenerated?); pass --over-regenerated to replace it")
                continue
            if current is not None:
                await self._quarantine(now, {key: "replaced by restore"}, audit_key)
                current = await self.raw.get_raw(key)
            if key == SECRET_KEYS:
                # before the entry: a run that stops between the two leaves a start that asks, not one that makes new ones
                await self._note_records_used(ts)
            # The exact bytes quarantined, written without the backend's serializer (this key reads them, checked above),
            # with the fence compared in the same store operation.
            if await self.guard.cas(self.raw, key, current, RawBytes(original)):
                restored.append(key)
            else:
                refused.append(key)
                self.say(f"{key} changed while this ran; it was left as it is")
        await self.complete(audit_key, {"restored": restored, "refused": refused})
        self.say(f"restored {len(restored)} value(s)")
        return EXIT_OK if not refused else EXIT_REFUSED

    async def _note_records_used(self, restored_from: str) -> None:
        """Tells the next start (nodejs empty-redis-guard.ts) that no quarantine record there is now says that the
        entry is meant to be missing: restore is putting it back. Stored as the bare stamp, which that start reads."""
        try:
            stamps = [k[len(QUARANTINE_PREFIX):-len(SECRET_KEYS)] for k in await self.raw.get_all_keys()
                      if isinstance(k, str) and k.startswith(QUARANTINE_PREFIX) and k.endswith(SECRET_KEYS)]
            current = await self.raw.get_raw(USED_REGENERATION)
            noted = await self.guard.cas(self.raw, USED_REGENERATION, current, RawBytes(max(stamps).encode()))
        except Exception as e:  # a note that fails must not stop the restore
            log.warning("could not write %s: %s", USED_REGENERATION, error_text(e))
            noted = False
        if not noted:
            self.say(
                f"warning: {USED_REGENERATION} could not be written. Until it is, losing "
                f"{SECRET_KEYS} lets the app create new signing secrets without asking. Run "
                f"`restore {restored_from} --over-regenerated --yes` again."
            )

    async def set_strategy(self, name: str, collections: list[str] | None) -> int:
        from app.services.vector_db.strategies import CollectionStrategyFactory

        await self.require_fence_is_mine()
        await self.require_no_other_live_key()
        if name not in CollectionStrategyFactory.registered_names():
            raise Refused(f"unknown strategy {name}; registered: {CollectionStrategyFactory.registered_names()}")
        if collections is None:
            raise Refused("the vector store's collections could not be listed")
        problem = strategy_mismatch(name, collections)
        if problem:
            raise Refused(problem)
        current = await self.raw.get_raw(STRATEGY_KEY)
        if current is not None:
            try:
                self.kv.decode_raw(STRATEGY_KEY, bytes(current))
            except SecretUnavailable:
                pass
            else:
                raise Refused("the strategy is readable already; it is never changed this way")
        ts = await self._new_stamp()
        audit_key = await self.audit("set-strategy", {"strategy": name, "keys": [STRATEGY_KEY]}, ts=ts)
        if current is not None:
            await self._quarantine(ts, {STRATEGY_KEY: "unreadable"}, audit_key)
        value = json.dumps(name)
        if writes_encrypted(STRATEGY_KEY, name):  # the form an earlier release reads (see writes_encrypted)
            value = self.kv.encryption_service.encrypt(value)
        if not await self.guard.cas(self.raw, STRATEGY_KEY, None, value):
            raise Refused("the strategy changed while this ran")
        await self.complete(audit_key, {"strategy": name})
        self.say(f"collection strategy set to {name}")
        return EXIT_OK


def strategy_mismatch(name: str, collections: list[str]) -> str | None:
    """Why ``name`` does not describe the vector store's existing record collections, or ``None``. With no record
    collection at all nothing is indexed yet and any registered strategy fits."""
    records = [c for c in collections if c == "records" or c.endswith("_records")]
    if not records:
        return None
    shared = "records" in records
    split = any(c != "records" for c in records)
    if name == "single" and split:
        return f"the store holds per-scope record collections ({', '.join(sorted(records))}), not one shared collection"
    if name != "single" and shared:
        return "the store holds the one shared 'records' collection, which is the 'single' strategy"
    return None


async def _collection_names(config_service: Any) -> list[str] | None:  # noqa: ANN401
    from app.services.vector_db.vector_db_provider_factory import (
        VectorDBProviderFactory,
    )

    try:
        provider = await VectorDBProviderFactory.create_provider(log, config_service)
        listed = await provider.get_collections()
    except Exception as e:
        log.error("Could not list the vector store's collections: %s", type(e).__name__)
        return None
    items = getattr(listed, "collections", listed)
    if isinstance(items, dict):
        items = items.get("collections", list(items))
    names = [
        item if isinstance(item, str) else getattr(item, "name", None) or (item.get("name") if isinstance(item, dict) else None)
        for item in items or []
    ]
    return [n for n in names if isinstance(n, str)]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.config.recover_main", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list")
    adopt = sub.add_parser("adopt-key")
    adopt.add_argument("--replacing", required=True, help="the current fence's first 8 hex characters, or none")
    adopt.add_argument("--old-key-lost", action="store_true")
    adopt.add_argument("--yes", action="store_true")
    regen = sub.add_parser("regenerate")
    regen.add_argument("--yes", action="store_true")
    restore = sub.add_parser("restore")
    restore.add_argument("ts")
    restore.add_argument("--over-regenerated", action="store_true")
    restore.add_argument("--yes", action="store_true")
    strategy = sub.add_parser("set-strategy")
    strategy.add_argument("name")
    strategy.add_argument("--yes", action="store_true")
    return parser


async def run(argv: list[str], encrypted_store: Any = None, config_service: Any = None, out: Any = sys.stdout) -> int:  # noqa: ANN401
    args = _parser().parse_args(argv)
    command = args.command or "list"
    if command != "list" and not args.yes:
        print("refused: pass --yes to change the store", file=out)
        return EXIT_REFUSED
    if encrypted_store is None:
        from app.config.configuration_service import ConfigurationService
        from app.config.providers.encrypted_store import EncryptedKeyValueStore

        encrypted_store = EncryptedKeyValueStore(log)
        config_service = ConfigurationService(log, encrypted_store)
    recovery = Recovery(encrypted_store, out)
    try:
        if command == "list":
            return await recovery.list()
        if command == "adopt-key":
            return await recovery.adopt_key(args.replacing, old_key_lost=args.old_key_lost)
        if command == "regenerate":
            return await recovery.regenerate()
        if command == "restore":
            return await recovery.restore(args.ts, over_regenerated=args.over_regenerated)
        if command == "set-strategy":
            names = await _collection_names(config_service) if config_service is not None else None
            return await recovery.set_strategy(args.name, names)
    except Refused as refused:
        print(f"refused: {refused}", file=out)
        return EXIT_REFUSED
    except KeyFenced as fenced:
        print(f"refused: {fenced.why}", file=out)
        return EXIT_REFUSED
    return EXIT_ERROR


def main() -> None:
    from app.utils.logger import disable_file_logs

    disable_file_logs()  # stderr only: never the services' logs/*.log
    for handler in logging.getLogger().handlers:  # stdout carries the report alone
        if isinstance(handler, logging.StreamHandler) and handler.stream is sys.stdout:
            handler.setStream(sys.stderr)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    sys.exit(asyncio.run(run(sys.argv[1:])))


if __name__ == "__main__":
    main()
