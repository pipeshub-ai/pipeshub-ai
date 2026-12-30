"""The key fence: which ``SECRET_KEY`` this install's stored secrets are encrypted with.

``/services/keyFence`` holds a one-way fingerprint of that key (a plain, install-wide record). A process whose own
fingerprint differs refuses every write and delete of a stored secret and every recovery action
(``KeyFenced``, 503 ``SECRET_KEY_MISMATCH``), so two keys never mix in one install. Each process also keeps a short
lease under ``/services/keyFence/live/<fp8>/<instance>`` so that ``recover`` can see whether a process holding another
key is still running. While ``SECRET_KEY`` is rotated (ADR-KEY-01) a process also accepts a fence naming the ring's other
key, and ``rotate-secret-key rotate`` moves the fence to the new key last; otherwise only ``recover adopt-key`` changes it.

The fingerprint is ``HMAC-SHA256(derived key, "pipeshub key fence v1")``, the first 32 hex characters; the derived key is
the hex SHA-256 of ``SECRET_KEY``, whichever key ``SECRET_KEY_KDF`` makes the ciphers write with. Node computes the same (``libs/secrets/keyFence.ts``).
Every stored AES-GCM value already lets someone with read access to the store test a guessed key offline, so the
fingerprint discloses nothing new; only its first 8 characters are ever printed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException

from app.utils.encryption.secret_key_ring import SecretKeyRingError, secret_key_ring

if TYPE_CHECKING:
    from app.config.key_value_store import WriteGuard

# A by-value write or delete of a secret is a compare-and-set under the fence; this many lost races and it gives up.
_GUARDED_ATTEMPTS = 5
FENCE_KEY = "/services/keyFence"
LEASE_PREFIX = "/services/keyFence/live/"
# The one service that creates the fence on a fresh install; the others read it (under PostgreSQL only its role may write it).
FENCE_ESTABLISHER = "connectors"
FENCE_VERSION = 1
LEASE_TTL_SECONDS = 90
LEASE_RENEW_SECONDS = 30
_MESSAGE = b"pipeshub key fence v1"

# SECRET_KEY values the shipped templates and compose files carry: a fence is never established or adopted for them.
TEMPLATE_DEFAULT_SECRETS: tuple[str, ...] = (
    "my-secret",
    "your_random_encryption_secret_key",
    "your-secret-key",
    "changeme",
)

logger = logging.getLogger(__name__)


def fingerprint_of_derived_key(hex_key: str) -> str:
    """The fingerprint of a derived key (the hex SHA-256 of ``SECRET_KEY``)."""
    return hmac.new(bytes.fromhex(hex_key), _MESSAGE, hashlib.sha256).hexdigest()[:32]


def fingerprint_of_secret(secret: str) -> str:
    return fingerprint_of_derived_key(hashlib.sha256(secret.encode()).hexdigest())


def accepted_fingerprints(hex_key: str) -> tuple[str, ...]:
    """The fingerprints a fence may name for a process whose cipher key is ``hex_key``: its own first, then the key ring's
    other key's. A cipher key that is not the deployment's (a test's, a component's) is its own fingerprint."""
    try:
        ring = secret_key_ring()
    except SecretKeyRingError:
        return (fingerprint_of_derived_key(hex_key),)
    if hex_key not in ring.cipher_keys()[:2]:
        return (fingerprint_of_derived_key(hex_key),)
    return tuple(fingerprint_of_derived_key(hashed) for hashed in ring.hashed())


def is_template_default(fp: str) -> bool:
    return any(fp == fingerprint_of_secret(secret) for secret in TEMPLATE_DEFAULT_SECRETS)


class KeyFenced(HTTPException):
    """This process holds a different ``SECRET_KEY`` than the install's fence (or the fence cannot be trusted)."""

    def __init__(self, why: str) -> None:
        self.why = why
        super().__init__(
            status_code=503,
            detail={
                "code": "SECRET_KEY_MISMATCH",
                "message": "This process runs with a different SECRET_KEY than the one this install's stored secrets are "
                "encrypted with, so writes are refused and two keys never mix. Restart it with the right key, or see "
                "docs/deployment/lost-secret-key-recovery.md.",
            },
        )


FenceState = Literal["absent", "ok", "invalid"]


@dataclass(frozen=True)
class FenceRecord:
    state: FenceState
    fp: str | None = None
    raw: bytes | None = None


def parse_fence(raw: bytes | None) -> FenceRecord:
    """The fence as stored. Anything that is not a version-1 record with a 32-hex fingerprint is ``invalid`` (a newer
    build's record, damage, or a planted value): every check then refuses, never "absent"."""
    if raw is None:
        return FenceRecord("absent")
    try:
        value = json.loads(raw)
        if isinstance(value, str):
            value = json.loads(value)
    except (ValueError, TypeError, UnicodeDecodeError):
        return FenceRecord("invalid", raw=raw)
    fp = value.get("fp") if isinstance(value, dict) else None
    if not isinstance(value, dict) or value.get("v") != FENCE_VERSION or not isinstance(fp, str) or len(fp) != 32:
        return FenceRecord("invalid", raw=raw)
    try:
        int(fp, 16)
    except ValueError:
        return FenceRecord("invalid", raw=raw)
    return FenceRecord("ok", fp=fp, raw=raw)


def fence_value(fp: str) -> dict[str, Any]:
    return {"v": FENCE_VERSION, "fp": fp, "since": datetime.now(timezone.utc).isoformat()}


class KeyFence:
    """The check a store runs before writing or deleting a stored secret. ``raw_store`` is the backend under the
    encrypted wrapper; the fence key is plain, so it is read raw."""

    def __init__(self, raw_store: Any, hex_key: str) -> None:  # noqa: ANN401
        self._raw_store = raw_store
        self.accepted = accepted_fingerprints(hex_key)
        self.fp = self.accepted[0]
        self._seen = False

    async def check(self) -> WriteGuard | None:
        """Refuse unless the fence names a key of this process's ring. Answers the fence's exact bytes as a write guard, so the
        write that follows compares them in the same store operation; ``None`` on an install with no fence yet."""
        record = parse_fence(await self._raw_store.get_raw(FENCE_KEY))
        if record.state == "absent":
            if self._seen:
                # It was there and is gone: deleting it must not switch fencing off.
                raise KeyFenced("the key fence disappeared")
            return None
        if record.state == "invalid":
            raise KeyFenced("the key fence cannot be read")
        self._seen = True
        if record.fp not in self.accepted:
            raise KeyFenced("the key fence names another key")
        return (FENCE_KEY, bytes(record.raw))

    async def cas(self, store: Any, key: str, expected_raw: bytes | None, value: Any) -> bool:  # noqa: ANN401
        """``store.compare_and_set`` with the fence compared in the same operation. A write the fence stopped is refused
        (``KeyFenced``) on the re-check; otherwise ``False`` is a plain conflict."""
        guard = await self.check()
        if guard is None:
            return await store.compare_and_set(key, expected_raw, value)
        if await store.compare_and_set(key, expected_raw, value, guard=guard):
            return True
        await self.check()
        return False

    async def compare_and_delete(self, store: Any, key: str, expected_raw: bytes) -> bool:  # noqa: ANN401
        guard = await self.check()
        if guard is None:
            return await store.compare_and_delete(key, expected_raw)
        if await store.compare_and_delete(key, expected_raw, guard=guard):
            return True
        await self.check()
        return False

    async def put(self, store: Any, key: str, value: Any, *, overwrite: bool) -> bool:  # noqa: ANN401
        """A secret's write by value, as compare-and-sets under the fence. ``False``: it exists (``overwrite=False``) or
        kept changing under the write."""
        if await self.check() is None:  # no fence on this install yet: nothing to compare, the store's own write
            return await store.create_key(key, value, overwrite)
        if not overwrite:
            return await self.cas(store, key, None, value)
        for _ in range(_GUARDED_ATTEMPTS):
            if await self.cas(store, key, await store.get_raw(key), value):
                return True
        return False

    async def delete(self, store: Any, key: str) -> bool:  # noqa: ANN401
        """A secret's delete as a compare-and-delete under the fence. ``False`` when nothing is stored."""
        if await self.check() is None:
            return await store.delete_key(key)
        for _ in range(_GUARDED_ATTEMPTS):
            raw = await store.get_raw(key)
            if raw is None:
                return False
            if await self.compare_and_delete(store, key, raw):
                return True
        raise ConnectionError(f"Failed to delete key {key}: it kept changing")


def instance_id(service: str) -> str:
    return f"{service}-{socket.gethostname()}-{os.getpid()}"


def lease_key(fp: str, instance: str) -> str:
    return f"{LEASE_PREFIX}{fp[:8]}/{instance}"


async def write_lease(raw_store: Any, fp: str, instance: str) -> None:  # noqa: ANN401
    await raw_store.create_key(
        lease_key(fp, instance),
        json.dumps({"fp8": fp[:8], "at": datetime.now(timezone.utc).isoformat()}),
        overwrite=True,
        ttl=LEASE_TTL_SECONDS,
    )


async def live_fingerprints(raw_store: Any) -> dict[str, list[str]]:  # noqa: ANN401
    """``{fp8: [instance, ...]}`` of every live lease."""
    live: dict[str, list[str]] = {}
    for key in await raw_store.get_all_keys():
        if isinstance(key, str) and key.startswith(LEASE_PREFIX):
            fp8, _, instance = key[len(LEASE_PREFIX):].partition("/")
            if await raw_store.get_raw(key) is not None:
                live.setdefault(fp8, []).append(instance)
    return live


async def ensure_key_fence(encrypted_store: Any, service: str, log: logging.Logger) -> FenceRecord:  # noqa: ANN401
    """At start: create the fence when it is absent and this key is proven (``FENCE_ESTABLISHER`` only), and say what was
    found.

    Proof: no secret is stored at all (a fresh install), or at least one stored secret decrypts with this key and none
    fails its tag check (legacy plaintext keys and the documents sealed under a sandbox component's own key are not SECRET_KEY secrets and are skipped; other unreadable reasons are logged). A boot that cannot
    establish the fence logs an ERROR and leaves it absent.
    """
    from app.config.secret_keys import holds_secret_key_secret
    from app.utils.encryption.encryption_service import SecretUnavailable

    raw_store = encrypted_store.store
    fence = KeyFence(raw_store, encrypted_store.encryption_service.secret_key)
    record = parse_fence(await raw_store.get_raw(FENCE_KEY))
    if record.state == "absent" and service != FENCE_ESTABLISHER:
        log.info("Key fence absent: the %s service creates it at its start", FENCE_ESTABLISHER)
    elif record.state == "absent":
        if is_template_default(fence.fp):
            log.error("Key fence not established: SECRET_KEY is a template default. Set a random SECRET_KEY.")
        else:
            secret_keys = sorted(k for k in await raw_store.get_all_keys()
                                 if isinstance(k, str) and holds_secret_key_secret(k))
            readable = 0
            tag_failures: list[str] = []  # the key paths, never a value: the operator has to know which secrets are lost
            for checked, key in enumerate(secret_keys):
                # 40 keys decide, unless every one of them was skipped: then the first that reads (or fails its tag) does
                if checked >= 40 and (readable or tag_failures):
                    break
                raw = await raw_store.get_raw(key)
                if not raw:
                    continue
                try:
                    encrypted_store.decode_raw(key, bytes(raw))
                    readable += 1
                except SecretUnavailable as unreadable:
                    if unreadable.reason == "tag_failure":
                        tag_failures.append(key)
                    else:
                        log.warning("Key fence proof skipped %s (%s)", key, unreadable.reason)
            if not secret_keys or (readable and not tag_failures):
                await raw_store.create_key(FENCE_KEY, json.dumps(fence_value(fence.fp)), overwrite=False)
                log.info("Key fence established for this install (key %s...)", fence.fp[:8])
            else:
                log.error(
                    "Key fence not established: %d stored secret(s) do not decrypt with this SECRET_KEY%s. "
                    "See docs/deployment/lost-secret-key-recovery.md.",
                    len(tag_failures), f" ({', '.join(tag_failures)})" if tag_failures else "",
                )
        record = parse_fence(await raw_store.get_raw(FENCE_KEY))
    if record.state == "ok" and record.fp not in fence.accepted:
        log.error(
            "This process's SECRET_KEY (%s...) is not the install's (%s...): writes of stored secrets are refused.",
            fence.fp[:8], record.fp[:8],
        )
    return record


async def keep_lease(encrypted_store: Any, service: str, log: logging.Logger) -> None:  # noqa: ANN401
    """Renew this process's lease until cancelled. A failed renewal is logged; the next one tries again."""
    raw_store = encrypted_store.store
    fp = accepted_fingerprints(encrypted_store.encryption_service.secret_key)[0]
    instance = instance_id(service)
    while True:
        try:
            await write_lease(raw_store, fp, instance)
        except Exception as e:
            # Imported here: at top level it cycles (error_class -> base_client -> jwt -> configuration_service -> here).
            from app.utils.error_class import innermost_type, log_failure

            # Every store raises ConnectionError whatever went wrong, so the line needs the cause. WARNING: it is tried again.
            log_failure(log, "Could not renew the key fence lease", e, level=logging.WARNING, cause_type=innermost_type(e))
        await asyncio.sleep(LEASE_RENEW_SECONDS)
