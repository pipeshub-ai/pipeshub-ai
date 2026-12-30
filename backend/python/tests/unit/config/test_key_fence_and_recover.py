"""The key fence and the ``recover`` command, over the real encrypted store and ConfigurationService (in-memory backend).

Key A wrote the data; key B is what an operator has after losing A. The fence refuses every secret write and delete by a
process whose key is not the install's; ``recover`` never deletes a value (it quarantines the exact bytes), refuses
unless the fence names its key and no process holding another key is alive, and audits before it changes anything.
"""

import contextlib
import hashlib
import io
import json
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.key_fence import (
    FENCE_KEY,
    KeyFence,
    KeyFenced,
    accepted_fingerprints,
    ensure_key_fence,
    fence_value,
    fingerprint_of_secret,
    instance_id,
    parse_fence,
    write_lease,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.recover_main import (
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNREADABLE,
    run,
    strategy_mismatch,
)
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable
from app.utils.encryption.secret_key_ring import (
    deployment_cipher_key,
    platform_cipher_key,
)
from tests.support.log_capture import assert_not_logged

log = logging.getLogger("test-key-fence")
A, B = "key-A-random-enough", "key-B-random-enough"
SMTP = {"host": "smtp.example", "fromEmail": "a@example.com", "password": "pw"}
SECRET_KEYS = {"jwtSecret": "j", "scopedJwtSecret": "s", "cookieSecret": "c"}


def _store(inner: InMemoryKeyValueStore, secret: str) -> EncryptedKeyValueStore:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    return kv


def _service(inner: InMemoryKeyValueStore, secret: str) -> ConfigurationService:
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, _store(inner, secret))


async def _install_written_with_a() -> InMemoryKeyValueStore:
    inner = InMemoryKeyValueStore(log)
    a = _service(inner, A)
    assert await a.create_config_if_absent("/services/secretKeys", SECRET_KEYS)
    assert await a.create_config_if_absent("/services/arangodb", {"url": "http://arango:8529", "password": "p"})
    assert await a.create_config_if_absent("org1/services/smtp", SMTP)
    await ensure_key_fence(a.store, "connectors", log)
    return inner


async def _snapshot(inner: InMemoryKeyValueStore) -> dict[str, bytes | None]:
    return {k: await inner.get_raw(k) for k in sorted(await inner.get_all_keys())}


async def _recover(inner: InMemoryKeyValueStore, secret: str, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = await run(list(argv), encrypted_store=_store(inner, secret), config_service=None, out=out)
    return code, out.getvalue()


def test_the_fingerprint_is_the_shared_vector() -> None:
    """Node's keyFence.test.ts checks the same value."""
    assert fingerprint_of_secret("pipeshub-fence-vector") == "dfe5876eac07b70a1f426f2ca9ab0128"
    assert len(fingerprint_of_secret("x")) == 32 and fingerprint_of_secret("x") != fingerprint_of_secret("y")


async def test_a_fresh_install_and_a_proven_key_establish_the_fence_and_a_wrong_key_does_not() -> None:
    fresh = InMemoryKeyValueStore(log)
    assert (await ensure_key_fence(_store(fresh, A), "connectors", log)).state == "ok"

    inner = InMemoryKeyValueStore(log)
    assert await _service(inner, A).create_config_if_absent("/services/smtp", SMTP)
    assert (await ensure_key_fence(_store(inner, B), "connectors", log)).state == "absent"  # B proves nothing
    record = await ensure_key_fence(_store(inner, A), "connectors", log)
    assert record.state == "ok" and record.fp == fingerprint_of_secret(A)


COMPONENT_KEY = "c0a1b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d3e4f5061728394a5b6c7d8e9"
SEALED = "/services/agentHarness/components/sandboxBroker"


async def _install_with_a_component_document(inner: InMemoryKeyValueStore) -> None:
    """Node seals the broker's document under the broker's own key, so SECRET_KEY can never open it."""
    assert await _service(inner, COMPONENT_KEY).create_config_if_absent(SEALED, {"role": "x"})
    assert await _service(inner, A).create_config_if_absent("/services/arangodb", {"url": "http://a", "password": "p"})


async def test_a_component_sealed_document_does_not_stop_the_fence_but_a_wrong_key_still_does() -> None:
    inner = InMemoryKeyValueStore(log)
    await _install_with_a_component_document(inner)
    with pytest.raises(SecretUnavailable):  # the premise: SECRET_KEY cannot open it
        _store(inner, A).decode_raw(SEALED, bytes(await inner.get_raw(SEALED)))
    # the wrong key fails the tag on the one real secret: still no fence
    assert (await ensure_key_fence(_store(inner, B), "connectors", log)).state == "absent"
    record = await ensure_key_fence(_store(inner, A), "connectors", log)
    assert record.state == "ok" and record.fp == fingerprint_of_secret(A)


async def test_a_store_holding_only_component_sealed_documents_is_a_fresh_install() -> None:
    """Nothing in the store is a SECRET_KEY secret, so the proof set is empty: the fence is created under the key in use
    (before, the sealed document counted as a tag failure and the fence was never created)."""
    inner = InMemoryKeyValueStore(log)
    assert await _service(inner, COMPONENT_KEY).create_config_if_absent(SEALED, {"role": "x"})
    record = await ensure_key_fence(_store(inner, A), "connectors", log)
    assert record.state == "ok" and record.fp == fingerprint_of_secret(A)
    assert await inner.get_raw(FENCE_KEY) is not None
    # once established, the fence names key A, so a replica started with key B reads a fence that is not its own
    assert (await ensure_key_fence(_store(inner, B), "connectors", log)).fp == fingerprint_of_secret(A)


async def test_recover_list_does_not_report_a_component_sealed_document_as_unreadable() -> None:
    inner = InMemoryKeyValueStore(log)
    await _install_with_a_component_document(inner)
    code, out = await _recover(inner, A, "list")
    assert SEALED not in out and "tag_failure" not in out, out


@pytest.mark.parametrize("service", ["query", "indexing"])
async def test_only_the_connectors_service_creates_the_fence_the_others_read_it(service: str) -> None:
    """Under PostgreSQL only the connectors role may write the fence (platform_0012), so the others never try."""
    inner = InMemoryKeyValueStore(log)
    assert (await ensure_key_fence(_store(inner, A), service, log)).state == "absent"
    assert await inner.get_raw(FENCE_KEY) is None
    await ensure_key_fence(_store(inner, A), "connectors", log)
    record = await ensure_key_fence(_store(inner, A), service, log)
    assert record.state == "ok" and record.fp == fingerprint_of_secret(A)


async def test_the_fence_proof_looks_past_forty_skipped_keys_for_a_readable_one() -> None:
    inner = InMemoryKeyValueStore(log)
    for i in range(45):  # plaintext under a secret key: skipped (not a tag failure), and sorted before the readable one
        await inner.create_key(f"/services/aa{i:02d}", json.dumps({"x": i}), overwrite=True)
    assert await _service(inner, A).create_config_if_absent("/services/zz", SMTP)
    record = await ensure_key_fence(_store(inner, A), "connectors", log)
    assert record.state == "ok" and record.fp == fingerprint_of_secret(A)


async def test_a_refused_fence_proof_names_the_keys_that_do_not_decrypt(caplog: pytest.LogCaptureFixture) -> None:
    inner = InMemoryKeyValueStore(log)
    assert await _service(inner, A).create_config_if_absent("/services/smtp", {**SMTP, "password": "Fence-pw-7c1"})
    assert await _service(inner, B).create_config_if_absent("/services/zz", SMTP)
    with caplog.at_level(logging.ERROR, logger="fence-proof-test"):
        record = await ensure_key_fence(_store(inner, B), "connectors", logging.getLogger("fence-proof-test"))
    assert record.state == "absent"
    lines = [r for r in caplog.records if r.name == "fence-proof-test"]
    [message] = [r.getMessage() for r in lines]
    assert message.startswith("Key fence not established: 1 stored secret(s) do not decrypt with this SECRET_KEY")
    assert "/services/smtp" in message and "/services/zz" not in message  # the lost one, not the one that reads
    assert_not_logged(lines, "smtp.example", "Fence-pw-7c1")  # a key path, never a stored value


async def test_a_template_default_key_never_establishes_the_fence() -> None:
    assert (await ensure_key_fence(_store(InMemoryKeyValueStore(log), "my-secret"), "connectors", log)).state == "absent"


async def test_a_process_holding_another_key_refuses_every_secret_write_and_delete() -> None:
    inner = await _install_written_with_a()
    before = await _snapshot(inner)
    b = _service(inner, B)
    for attempt in (
        b.update_config("org1/services/smtp2", lambda _current: SMTP),
        b.set_config("/services/newSecret", {"x": 1}),
        b.create_config_if_absent("/services/other", {"x": 1}),
        b.delete_config("/services/arangodb"),
    ):
        with pytest.raises(KeyFenced):
            await attempt
    assert await _snapshot(inner) == before
    assert await b.set_config("/services/deployment", {"mode": "x"})  # plain keys are not fenced


@pytest.mark.parametrize("other", ["SECRET_KEY_PREVIOUS", "SECRET_KEY_NEXT"])
async def test_while_the_key_is_rotated_a_fence_naming_the_rings_other_key_is_accepted(
    other: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner = await _install_written_with_a()
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")
    monkeypatch.setenv("SECRET_KEY", B)
    service = _store(inner, B)
    with pytest.raises(KeyFenced):
        await KeyFence(inner, service.encryption_service.secret_key).check()
    monkeypatch.setenv(other, A)
    fence = KeyFence(inner, service.encryption_service.secret_key)
    assert fence.accepted == (fingerprint_of_secret(B), fingerprint_of_secret(A))
    assert await fence.check() is not None


def test_the_fingerprint_is_of_the_secret_whatever_key_the_ciphers_write_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """Node fingerprints the secret's SHA-256 key; a Python service that writes under the HKDF key names the same one."""
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")
    monkeypatch.setenv("SECRET_KEY", A)
    monkeypatch.setenv("SECRET_KEY_KDF", "hkdf")
    assert deployment_cipher_key() == platform_cipher_key(A)
    assert accepted_fingerprints(deployment_cipher_key()) == (fingerprint_of_secret(A),)


async def test_an_unreadable_or_vanished_fence_refuses() -> None:
    inner = await _install_written_with_a()
    a = _service(inner, A)
    assert await a.update_config("/services/x", lambda _c: {"v": 1})  # seen, equal: allowed
    await inner.delete_key(FENCE_KEY)
    with pytest.raises(KeyFenced):
        await a.update_config("/services/x", lambda _c: {"v": 2})  # seen, now absent
    await inner.create_key(FENCE_KEY, json.dumps({"v": 9, "fp": "zz"}), overwrite=True)
    with pytest.raises(KeyFenced):
        await _service(inner, A).update_config("/services/x", lambda _c: {"v": 3})
    assert parse_fence(await inner.get_raw(FENCE_KEY)).state == "invalid"


async def test_a_cli_holding_the_wrong_key_changes_nothing_and_fences_nobody_out() -> None:
    inner = await _install_written_with_a()
    await write_lease(inner, fingerprint_of_secret(A), instance_id("nodejs"))
    before = await _snapshot(inner)

    assert (await _recover(inner, B, "list"))[0] == EXIT_UNREADABLE
    assert (await _recover(inner, B, "regenerate", "--yes"))[0] == EXIT_REFUSED
    code, out = await _recover(inner, B, "adopt-key", "--replacing", fingerprint_of_secret(A)[:8], "--old-key-lost", "--yes")
    assert code == EXIT_REFUSED and "still running" in out
    assert (await _recover(inner, B, "restore", "x", "--yes"))[0] == EXIT_REFUSED

    assert await _snapshot(inner) == before
    assert await _service(inner, A).update_config("/services/x", lambda _c: {"v": 1})  # A is not fenced out


async def test_the_lost_key_path_then_restoring_under_the_found_key() -> None:
    inner = await _install_written_with_a()
    originals = {k: await inner.get_raw(k) for k in ("/services/secretKeys", "/services/arangodb", "org1/services/smtp")}
    fp_a, fp_b = fingerprint_of_secret(A)[:8], fingerprint_of_secret(B)[:8]

    code, out = await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--yes")
    assert code == EXIT_REFUSED and "--old-key-lost" in out  # nothing reads with B
    assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK
    assert parse_fence(await inner.get_raw(FENCE_KEY)).fp[:8] == fp_b
    with pytest.raises(KeyFenced):
        await _service(inner, A).update_config("/services/x", lambda _c: {"v": 1})  # A is fenced out now

    code, out = await _recover(inner, B, "regenerate", "--yes")
    assert code == EXIT_OK and "every session ends" in out
    # never a moment without an entry: a start takes a missing one for lost settings
    assert await _service(inner, B).get_config("/services/secretKeys") == {}
    assert await inner.get_raw("/services/arangodb") is None
    assert await inner.get_raw("org1/services/smtp") == originals["org1/services/smtp"]  # an admin page's value stays
    quarantined = sorted(k for k in await inner.get_all_keys() if k.startswith("/recovery/quarantine/"))
    assert len(quarantined) == 2 and any(k.startswith("/recovery/audit/") for k in await inner.get_all_keys())
    ts = quarantined[0].split("/")[3]

    b = _service(inner, B)
    assert await b.update_config("/services/secretKeys", lambda _c: {"jwtSecret": "new"})  # Node fills it

    # The operator finds key A again.
    assert (await _recover(inner, A, "adopt-key", "--replacing", fp_b, "--old-key-lost", "--yes"))[0] == EXIT_OK
    code, out = await _recover(inner, A, "restore", ts, "--yes")
    assert code == EXIT_REFUSED and "--over-regenerated" in out
    assert (await _recover(inner, A, "restore", ts, "--over-regenerated", "--yes"))[0] == EXIT_OK
    assert await inner.get_raw("/services/secretKeys") == originals["/services/secretKeys"]
    assert await inner.get_raw("/services/arangodb") == originals["/services/arangodb"]
    assert await _service(inner, A).get_config("/services/secretKeys") == SECRET_KEYS


async def test_regenerate_with_a_login_the_store_refuses_to_delete_with_is_refused_not_reported_done() -> None:
    """A PostgreSQL login that may read a start-up key but not write it (the access matrix in enforce): the delete removes
    no row, which must not be mistaken for a concurrent change and reported as done."""
    inner = await _install_written_with_a()
    fp_a = fingerprint_of_secret(A)[:8]
    assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK
    before = await inner.get_raw("/services/secretKeys")

    async def refused(key: str, expected_raw: bytes, **_kwargs: object) -> bool:
        return False  # no row deleted, nothing changed

    async def not_written(key: str, *args: object, **kwargs: object) -> bool:
        return False

    with patch.object(inner, "compare_and_delete", refused), patch.object(inner, "compare_and_set", not_written):
        code, out = await _recover(inner, B, "regenerate", "--yes")

    assert code == EXIT_REFUSED and "refused to remove" in out
    assert await inner.get_raw("/services/secretKeys") == before


async def test_regenerate_and_restore_audit_first() -> None:
    inner = await _install_written_with_a()
    await _recover(inner, B, "adopt-key", "--replacing", fingerprint_of_secret(A)[:8], "--old-key-lost", "--yes")
    await _recover(inner, B, "regenerate", "--yes")
    audits = sorted(k for k in await inner.get_all_keys() if k.startswith("/recovery/audit/"))
    assert [k.rsplit("/", 1)[-1] for k in audits].count("done") == 2  # adopt-key and regenerate, each completed
    for key in audits:
        assert b"password" not in await inner.get_raw(key) and b"jwtSecret" not in await inner.get_raw(key)


async def test_set_strategy_replaces_only_an_unreadable_strategy_and_checks_the_collections() -> None:
    inner = InMemoryKeyValueStore(log)
    legacy = _store(inner, A).encryption_service.encrypt(json.dumps("single"))
    await inner.create_key("/services/vectordb/collection_strategy", legacy, overwrite=True)
    await inner.create_key(FENCE_KEY, json.dumps(fence_value(fingerprint_of_secret(B))), overwrite=True)
    b = _store(inner, B)
    from app.config.recover_main import Recovery

    out = io.StringIO()
    recovery = Recovery(b, out)
    with pytest.raises(Exception, match="per-scope"):
        await recovery.set_strategy("single", ["conn_records"])
    assert await recovery.set_strategy("single", ["records"]) == EXIT_OK
    assert await _service(inner, B).get_config("/services/vectordb/collection_strategy") == "single"
    with pytest.raises(Exception, match="readable already"):
        await recovery.set_strategy("single", ["records"])


@pytest.mark.parametrize(
    ("name", "collections", "ok"),
    [("single", [], True), ("single", ["records"], True), ("single", ["a_records"], False),
     ("per_connector_type", ["jira_records"], True), ("per_connector_type", ["records"], False)],
)
def test_strategy_mismatch(name: str, collections: list[str], ok: bool) -> None:
    assert (strategy_mismatch(name, collections) is None) is ok


async def test_a_legacy_encrypted_strategy_reads_under_its_key_and_stays_ciphertext() -> None:
    inner = InMemoryKeyValueStore(log)
    legacy = _store(inner, A).encryption_service.encrypt(json.dumps("single"))
    await inner.create_key("/services/vectordb/collection_strategy", legacy, overwrite=True)
    before = await inner.get_raw("/services/vectordb/collection_strategy")
    assert await _service(inner, A).get_config("/services/vectordb/collection_strategy") == "single"
    assert await inner.get_raw("/services/vectordb/collection_strategy") == before
    with pytest.raises(SecretUnavailable):
        inner2 = InMemoryKeyValueStore(log)
        await inner2.create_key("/services/vectordb/collection_strategy", legacy, overwrite=True)
        await _service(inner2, B).get_config("/services/vectordb/collection_strategy")


async def test_a_start_up_that_cannot_read_its_keys_names_them_and_the_command(caplog: pytest.LogCaptureFixture) -> None:
    import contextlib

    from app.config.boot_keys import boot_guard

    inner = await _install_written_with_a()
    b = _store(inner, B)

    @contextlib.asynccontextmanager
    async def failing_lifespan(app: object) -> object:
        await _service(inner, B).get_config("/services/arangodb")
        yield

    guarded = boot_guard("connectors", failing_lifespan, lambda app: b, logging.getLogger("boot-test"))
    with caplog.at_level(logging.ERROR, logger="boot-test"), pytest.raises(SecretUnavailable):
        async with guarded(object()):
            pass
    message = " ".join(r.getMessage() for r in caplog.records if r.name == "boot-test")
    assert "/services/arangodb" in message and "/services/secretKeys" in message
    assert "python -m app.config.recover_main" in message
    assert "smtp" not in message  # an admin page's value is not a start-up key


async def test_a_started_service_establishes_the_fence_and_keeps_a_lease() -> None:
    import contextlib

    from app.config.boot_keys import boot_guard
    from app.config.key_fence import live_fingerprints

    inner = InMemoryKeyValueStore(log)
    a = _store(inner, A)

    @contextlib.asynccontextmanager
    async def ok_lifespan(app: object) -> object:
        yield

    async with boot_guard("connectors", ok_lifespan, lambda app: a, log)(object()):
        import asyncio

        await asyncio.sleep(0.05)
        assert parse_fence(await inner.get_raw(FENCE_KEY)).fp == fingerprint_of_secret(A)
        assert fingerprint_of_secret(A)[:8] in await live_fingerprints(inner)


@pytest.mark.parametrize("hidden", [False, True])
async def test_a_failed_lease_renewal_says_why_and_the_next_one_tries_again(
    hidden: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every store wraps a failed write in ConnectionError: the line names the cause, and leaves out a text the database
    client marked as hidden."""
    from app.config import key_fence
    from app.utils.error_class import mark_error

    class Stopped(Exception):
        pass

    writes = 0

    async def refused(*_args: object, **_kwargs: object) -> bool:
        nonlocal writes
        writes += 1
        if writes > 1:
            return True
        cause = OSError("no space left at db-host-7c1")
        if hidden:
            mark_error(cause, hide_text=True)
        raise ConnectionError(f"Failed to create key: {cause}") from cause

    sleep = AsyncMock(side_effect=[None, Stopped])  # one renewal fails, the next succeeds, then the loop is stopped
    inner = InMemoryKeyValueStore(log)
    monkeypatch.setattr(inner, "create_key", refused)
    monkeypatch.setattr(key_fence, "asyncio", SimpleNamespace(sleep=sleep))
    with caplog.at_level(logging.WARNING, logger="lease-test"), pytest.raises(Stopped):
        await key_fence.keep_lease(_store(inner, A), "connectors", logging.getLogger("lease-test"))

    assert writes == 2
    [line] = [r for r in caplog.records if r.name == "lease-test"]
    assert line.levelno == logging.WARNING and line.getMessage() == "Could not renew the key fence lease"
    assert (line.error_type, line.cause_type) == ("ConnectionError", "OSError")
    if hidden:
        assert_not_logged([line], "db-host-7c1")
    else:
        assert "Failed to create key: no space left" in line.error_message


async def _quarantined_by_b(inner: InMemoryKeyValueStore) -> str:
    """The lost-key path under B (adopt-key, regenerate) and the time of the run that quarantined A's start-up values."""
    fp_a = fingerprint_of_secret(A)[:8]
    assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK
    assert (await _recover(inner, B, "regenerate", "--yes"))[0] == EXIT_OK
    return sorted({k.split("/")[3] for k in await inner.get_all_keys() if k.startswith("/recovery/quarantine/")})[0]


async def test_restore_under_a_key_that_cannot_read_the_quarantined_bytes_is_refused_and_writes_nothing() -> None:
    """The fence's rule: two keys never mix. Under fence B, A's ciphertext is never written back, with or without
    --over-regenerated, and nothing is written at all (no partial restore, no audit record)."""
    inner = await _install_written_with_a()
    ts = await _quarantined_by_b(inner)
    assert await _service(inner, B).update_config("/services/secretKeys", lambda _c: {"jwtSecret": "new-under-B"})
    before = await _snapshot(inner)

    for argv in (("restore", ts, "--over-regenerated", "--yes"), ("restore", ts, "--yes")):
        code, out = await _recover(inner, B, *argv)
        assert code == EXIT_REFUSED and "does not read with this key" in out and "nothing was restored" in out, out

    assert await _snapshot(inner) == before
    for key in ("/services/secretKeys", "/services/arangodb"):
        raw = await inner.get_raw(key)
        assert raw is None or _store(inner, B).decode_raw(key, bytes(raw)) is not None  # only B's own values remain


async def test_restore_writes_through_the_fenced_compare_and_set() -> None:
    """A fence that moves between restore's checks and its write refuses the write in the same store operation."""
    inner = await _install_written_with_a()
    ts = await _quarantined_by_b(inner)
    fp_b = fingerprint_of_secret(B)[:8]
    assert (await _recover(inner, A, "adopt-key", "--replacing", fp_b, "--old-key-lost", "--yes"))[0] == EXIT_OK
    left = await inner.get_raw("/services/secretKeys")
    real = InMemoryKeyValueStore.compare_and_set

    async def fence_moves_first(self: InMemoryKeyValueStore, key: str, expected: object, value: object, **kw: object) -> bool:
        if key != FENCE_KEY:
            await real(self, FENCE_KEY, await self.get_raw(FENCE_KEY), json.dumps(fence_value(fingerprint_of_secret(B))))
        return await real(self, key, expected, value, **kw)

    with patch.object(InMemoryKeyValueStore, "compare_and_set", fence_moves_first):
        code, out = await _recover(inner, A, "restore", ts, "--yes")
    assert code == EXIT_REFUSED and "fence" in out, out
    assert await inner.get_raw("/services/secretKeys") == left and await inner.get_raw("/services/arangodb") is None


async def test_regenerate_stopped_at_the_entry_leaves_the_old_value_to_be_done_again(monkeypatch: pytest.MonkeyPatch) -> None:
    inner = await _install_written_with_a()
    fp_a = fingerprint_of_secret(A)[:8]
    assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK
    before = await inner.get_raw("/services/secretKeys")
    cas = inner.compare_and_set

    async def stop_at_the_entry(key: str, *args: object, **kwargs: object) -> bool:
        if key == "/services/secretKeys":
            raise ConnectionError("store went away")
        return await cas(key, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(inner, "compare_and_set", stop_at_the_entry)
        with contextlib.suppress(ConnectionError):
            await _recover(inner, B, "regenerate", "--yes")
    assert await inner.get_raw("/services/secretKeys") == before

    assert (await _recover(inner, B, "regenerate", "--yes"))[0] == EXIT_OK
    assert await _service(inner, B).get_config("/services/secretKeys") == {}


async def test_restore_takes_a_still_empty_entry_for_one_not_regenerated() -> None:
    inner = await _install_written_with_a()
    original = await inner.get_raw("/services/secretKeys")
    ts = await _quarantined_by_b(inner)
    assert (await _recover(inner, A, "adopt-key", "--replacing", fingerprint_of_secret(B)[:8], "--old-key-lost", "--yes"))[0] == EXIT_OK

    code, out = await _recover(inner, A, "restore", ts, "--yes")

    assert code == EXIT_OK, out
    assert await inner.get_raw("/services/secretKeys") == original


def _tamper_planted(record: dict, ts: str) -> tuple[str, dict]:
    planted = {**record, "key": "org1/services/smtp"}
    return f"/recovery/quarantine/{ts}/org1/services/smtp", planted


def _tamper_moved(record: dict, ts: str) -> tuple[str, dict]:
    return f"/recovery/quarantine/{ts}/services/aiModels", record  # a real record copied under another key's path


def _tamper_other_key(record: dict, ts: str) -> tuple[str, dict]:
    return f"/recovery/quarantine/{ts}/services/aiModels", {**record, "key": "/services/aiModels"}  # audit doesn't list it


def _tamper_fence(record: dict, ts: str) -> tuple[str, dict]:
    return f"/recovery/quarantine/{ts}{record['key']}", {**record, "fenceFp": fingerprint_of_secret("key-C-random-enough")}


def _tamper_audit(record: dict, ts: str) -> tuple[str, dict]:
    return f"/recovery/quarantine/{ts}{record['key']}", {**record, "audit": f"/recovery/audit/{ts}/forged"}


def _tamper_unbound(record: dict, ts: str) -> tuple[str, dict]:
    return f"/recovery/quarantine/{ts}{record['key']}", {k: v for k, v in record.items() if k not in ("fenceFp", "audit")}


@pytest.mark.parametrize(
    "tamper", [_tamper_planted, _tamper_moved, _tamper_other_key, _tamper_fence, _tamper_audit, _tamper_unbound],
    ids=["planted-target", "moved-record", "key-not-audited", "other-fence", "forged-audit", "unbound"],
)
async def test_restore_refuses_a_quarantine_record_that_does_not_match_the_run_that_wrote_it(tamper: object) -> None:
    """A record is bound to its key path, the fence it was written under and the audit record of its run. Someone with
    write access to the store who plants or edits one (here with bytes the restoring key can read) restores nothing."""
    inner = await _install_written_with_a()
    ts = await _quarantined_by_b(inner)
    fp_b = fingerprint_of_secret(B)[:8]
    assert (await _recover(inner, A, "adopt-key", "--replacing", fp_b, "--old-key-lost", "--yes"))[0] == EXIT_OK
    genuine_key = f"/recovery/quarantine/{ts}/services/secretKeys"
    raw = json.loads(await inner.get_raw(genuine_key))
    record = json.loads(raw) if isinstance(raw, str) else raw
    path, forged = tamper(record, ts)  # type: ignore[operator]
    if path != genuine_key:
        await inner.delete_key(genuine_key)
    await inner.create_key(path, json.dumps(forged), overwrite=True)
    before = await _snapshot(inner)

    code, out = await _recover(inner, A, "restore", ts, "--over-regenerated", "--yes")

    assert code == EXIT_REFUSED, out
    assert "quarantine record" in out or "audit record" in out or "another key or run" in out, out
    assert await _snapshot(inner) == before


@pytest.mark.parametrize("command", ["adopt-key", "regenerate", "restore", "set-strategy"])
async def test_a_failed_audit_write_means_no_change(command: str) -> None:
    """The audit record comes first: when the store refuses it, the command changes nothing."""
    inner = await _install_written_with_a()
    fp_a, fp_b = fingerprint_of_secret(A)[:8], fingerprint_of_secret(B)[:8]
    if command == "adopt-key":
        argv, who = ["adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"], B
    elif command == "regenerate":
        assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK
        argv, who = ["regenerate", "--yes"], B
    elif command == "restore":
        ts = await _quarantined_by_b(inner)
        assert (await _recover(inner, A, "adopt-key", "--replacing", fp_b, "--old-key-lost", "--yes"))[0] == EXIT_OK
        argv, who = ["restore", ts, "--yes"], A
    else:
        assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK
        await inner.create_key("/services/vectordb/collection_strategy",
                               _store(inner, A).encryption_service.encrypt(json.dumps("single")), overwrite=True)
        argv, who = ["set-strategy", "single", "--yes"], B
    before = await _snapshot(inner)
    real = InMemoryKeyValueStore.create_key

    async def refuse_audit(self: InMemoryKeyValueStore, key: str, value: object, overwrite: bool = True,
                           ttl: int | None = None) -> bool:
        if key.startswith("/recovery/audit/"):
            return False
        return await real(self, key, value, overwrite, ttl)

    with patch.object(InMemoryKeyValueStore, "create_key", refuse_audit), \
            patch("app.config.recover_main._collection_names", return_value=[]):
        out = io.StringIO()
        code = await run(argv, encrypted_store=_store(inner, who), config_service=object(), out=out)
    assert code == EXIT_REFUSED and "audit record" in out.getvalue(), out.getvalue()
    assert await _snapshot(inner) == before, f"{command} changed the store although its audit could not be written"


async def test_regenerate_recovers_unreadable_migration_markers() -> None:
    """After a lost key the markers an earlier release wrote encrypted are unreadable; node_relation_v1 stops the
    connectors service. regenerate quarantines them: an idempotent migration runs again, one that must not is marked done."""
    inner = await _install_written_with_a()
    a = _store(inner, A)
    for key in ("/migrations/node_relation_v1", "/migrations/all_team_v1"):
        await inner.create_key(key, a.encryption_service.encrypt(json.dumps({"done": True})), overwrite=True)
    fp_a = fingerprint_of_secret(A)[:8]
    assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK

    code, out = await _recover(inner, B, "list")
    assert code == EXIT_UNREADABLE
    assert "cannot read /migrations/node_relation_v1 (tag_failure): migration marker, regenerable" in out
    assert "no recovery action" not in out.split("/migrations/all_team_v1")[1].splitlines()[0]

    code, out = await _recover(inner, B, "regenerate", "--yes")
    assert code == EXIT_OK and "runs again" in out and "recorded as done" in out
    assert await inner.get_raw("/migrations/node_relation_v1") is None  # the migration runs again
    b = _service(inner, B)
    assert (await b.get_config("/migrations/all_team_v1", use_cache=False))["done"] is True
    stored = json.loads(await inner.get_raw("/migrations/all_team_v1"))
    assert json.loads(_store(inner, B).encryption_service.decrypt(stored))["done"] is True  # the earlier release's form
    assert "cannot read /migrations/" not in (await _recover(inner, B, "list"))[1]
    quarantined = [k for k in await inner.get_all_keys() if k.startswith("/recovery/quarantine/") and "/migrations/" in k]
    assert len(quarantined) == 2


async def _load_spend_guard_secret(service: ConfigurationService) -> None:
    from app.services.llm_gateway import fleet_breaker

    with patch.object(fleet_breaker, "_install_secret", fleet_breaker._install_secret):
        await fleet_breaker.load_install_secret(service)


# Every generated install secret a service reads at start, raising when it cannot: (key, the boot loader).
BOOT_LOADERS = [("/services/indexing/spendGuard/hmacKey", _load_spend_guard_secret)]


@pytest.mark.parametrize(("key", "loader"), BOOT_LOADERS)
async def test_after_the_recovery_steps_every_boot_loader_starts(key: str, loader: object) -> None:
    inner = await _install_written_with_a()
    await loader(_service(inner, A))  # written under the lost key
    assert await inner.get_raw(key) is not None
    assert (await _recover(inner, B, "adopt-key", "--replacing", fingerprint_of_secret(A)[:8], "--old-key-lost",
                           "--yes"))[0] == EXIT_OK
    with pytest.raises(SecretUnavailable):
        await loader(_service(inner, B))  # the crash-loop the recovery must end
    code, out = await _recover(inner, B, "list")
    assert f"cannot read {key} (tag_failure): start-up value, regenerable: generated" in out
    assert (await _recover(inner, B, "regenerate", "--yes"))[0] == EXIT_OK

    await loader(_service(inner, B))  # the service creates it again and starts
    assert await _service(inner, B).get_config(key, use_cache=False) is not None


async def test_unreadable_platform_settings_are_recovered_on_their_admin_page() -> None:
    """The Labs flags hold no secret: an admin replaces them by saving the Labs form, so list names that page."""
    inner = await _install_written_with_a()
    a = _store(inner, A)
    key = "org1/services/platform/settings"
    await inner.create_key(key, a.encryption_service.encrypt(json.dumps({"featureFlags": {}})), overwrite=True)
    fp_a = fingerprint_of_secret(A)[:8]
    assert (await _recover(inner, B, "adopt-key", "--replacing", fp_a, "--old-key-lost", "--yes"))[0] == EXIT_OK

    _, out = await _recover(inner, B, "list")
    line = next(row for row in out.splitlines() if f"cannot read {key} " in row)
    assert "admin page" in line and "no recovery action" not in line


@pytest.mark.parametrize(("key", "stored", "refused"), [
    ("my-secret", False, True), ("your_random_encryption_secret_key", False, True),
    ("my-secret", True, False), (A, False, False),
])
async def test_a_published_key_is_refused_on_a_new_store_only(
    monkeypatch: pytest.MonkeyPatch, key: str, stored: bool, refused: bool
) -> None:
    from app.config import boot_keys
    from app.utils.encryption.secret_key_ring import SecretKeyRingError

    inner = InMemoryKeyValueStore(log)
    if stored:
        await inner.create_key("/services/aiModels", "x", overwrite=True)
    monkeypatch.setenv("SECRET_KEY", key)
    monkeypatch.delenv("PIPESHUB_HARDENED", raising=False)
    monkeypatch.setattr("app.config.providers.encrypted_store.EncryptedKeyValueStore", lambda _log: _store(inner, key))
    started = []

    @contextlib.asynccontextmanager
    async def lifespan(_app: object) -> AsyncIterator[None]:
        started.append(True)
        yield

    guard = boot_keys.boot_guard("query", lifespan, lambda _app: None, log)
    if refused:
        with pytest.raises(SecretKeyRingError, match="published placeholder"):
            async with guard(object()):
                pass
    else:
        async with guard(object()):
            pass
    assert started == ([] if refused else [True])


@pytest.mark.parametrize("stored", [[], ["/services/aiModels"]])
async def test_the_mark_of_a_copy_from_etcd_is_no_data(monkeypatch: pytest.MonkeyPatch, stored: list[str]) -> None:
    from app.config.boot_keys import refuse_published_key_on_new_store
    from app.utils.encryption.secret_key_ring import SecretKeyRingError

    inner = InMemoryKeyValueStore(log)
    for key in ["/migrations/etcd_to_redis", *stored]:
        await inner.create_key(key, "true", overwrite=True)
    monkeypatch.setattr("app.config.providers.encrypted_store.EncryptedKeyValueStore", lambda _log: _store(inner, "x"))
    monkeypatch.setenv("SECRET_KEY", "my-secret")
    monkeypatch.delenv("PIPESHUB_HARDENED", raising=False)
    if stored:
        await refuse_published_key_on_new_store(log)
    else:
        with pytest.raises(SecretKeyRingError, match="published placeholder"):
            await refuse_published_key_on_new_store(log)


async def test_a_store_that_cannot_be_listed_is_not_taken_for_one_with_data(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config.boot_keys import refuse_published_key_on_new_store

    inner = InMemoryKeyValueStore(log)
    monkeypatch.setattr(inner, "get_all_keys", AsyncMock(side_effect=ConnectionError("store down")))
    monkeypatch.setattr("app.config.providers.encrypted_store.EncryptedKeyValueStore", lambda _log: _store(inner, "x"))
    monkeypatch.setenv("SECRET_KEY", "my-secret")
    with pytest.raises(ConnectionError):
        await refuse_published_key_on_new_store(log)
    monkeypatch.setenv("SECRET_KEY", A)  # a random key asks the store nothing
    await refuse_published_key_on_new_store(log)


async def test_a_service_that_writes_the_first_secret_asks_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parsing, extraction and the paid calls start through here, without the boot guard."""
    from app.services.llm_gateway import fleet_breaker, fleet_redis
    from app.utils.encryption.secret_key_ring import SecretKeyRingError

    inner, write = InMemoryKeyValueStore(log), AsyncMock()
    monkeypatch.setattr("app.config.providers.encrypted_store.EncryptedKeyValueStore", lambda _log: _store(inner, "x"))
    monkeypatch.setattr(fleet_breaker, "load_install_secret", write)
    monkeypatch.setenv("SECRET_KEY", "my-secret")
    monkeypatch.delenv("PIPESHUB_HARDENED", raising=False)
    with pytest.raises(SecretKeyRingError, match="published placeholder"):
        await fleet_redis.bind_service_fleet(None, log)
    write.assert_not_awaited()
