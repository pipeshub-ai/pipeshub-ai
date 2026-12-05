"""An unreadable stored value is replaced only by an explicit, audited, fully fresh write by an interactive admin
session, against the exact bytes found; every other write keeps answering 503. Also: /migrations/ flags are plain."""

import hashlib
import json
import logging
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from app.api.middlewares.token_policy import AuthTokenType
from app.config.configuration_service import (
    ConfigConflict,
    ConfigurationService,
    start_over_unless_readable,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore, KeyData
from app.config.replace_unreadable import ReplaceUnreadableGrant, _grant, grant_for
from app.config.secret_keys import is_secret_bearing
from app.connectors.api.router import _save_oauth_configs
from app.core.org_context import OrgContext, bind
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable

log = logging.getLogger("replace-unreadable")
KEY = "/services/smtp"
OLD = {"host": "old.example", "fromEmail": "old@example.com", "password": "old-pw"}
FRESH = {"host": "new.example", "port": 587, "fromEmail": "new@example.com", "username": "u", "password": "fresh-pw"}
GRANT = ReplaceUnreadableGrant(org_id="org1", user_id="admin1")


def service(inner: InMemoryKeyValueStore, secret: str) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


@pytest.fixture
async def lost_key() -> tuple[ConfigurationService, InMemoryKeyValueStore]:
    """SMTP settings written under key A, read by a process that now holds key B."""
    inner = InMemoryKeyValueStore(log)
    assert await service(inner, "key-A").create_config_if_absent(KEY, OLD)
    return service(inner, "key-B"), inner


@pytest.fixture(autouse=True)
def no_grant_by_default() -> Iterator[None]:
    token = _grant.set(None)
    yield
    _grant.reset(token)


async def replace(svc: ConfigurationService, value: dict) -> bool:
    return await svc.update_config(KEY, lambda _current: value, default={})


async def stored(inner: InMemoryKeyValueStore) -> bytes | None:
    return await inner.get_raw(KEY)


async def test_an_accidental_save_is_refused_and_changes_nothing(lost_key) -> None:
    svc, inner = lost_key
    before = await stored(inner)
    with pytest.raises(SecretUnavailable):
        await replace(svc, FRESH)  # no grant: the flag was not sent
    assert await stored(inner) == before


async def test_a_full_replace_by_an_admin_session_succeeds_and_is_audited(lost_key, caplog) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    with caplog.at_level(logging.WARNING, logger="replace-unreadable"):
        assert await replace(svc, FRESH)
    assert await svc.get_config(KEY, use_cache=False) == FRESH
    events = [r for r in caplog.records if getattr(r, "audit", False)]
    assert len(events) == 1
    event = events[0]
    assert (event.key, event.org_id, event.user_id) == (KEY, "org1", "admin1")
    assert event.reason
    assert "fresh-pw" not in caplog.text and "new.example" not in caplog.text


async def test_a_partial_replace_is_refused(lost_key) -> None:
    svc, inner = lost_key
    before = await stored(inner)
    _grant.set(GRANT)
    for partial in (
        {**FRESH, "password": "****************"},  # masked placeholder
        {**FRESH, "host": "•" * 8},
        {k: v for k, v in FRESH.items() if k != "host"},  # a required secret field missing
        {**FRESH, "fromEmail": ""},
    ):
        with pytest.raises(SecretUnavailable):
            await replace(svc, partial)
    assert await stored(inner) == before


async def test_a_key_without_a_listed_replacement_is_never_replaced(lost_key) -> None:
    _, inner = lost_key
    other = "/services/unlistedSecret"
    assert await service(inner, "key-A").create_config_if_absent(other, {"llm": []})
    svc = service(inner, "key-B")
    _grant.set(GRANT)
    before = await inner.get_raw(other)
    with pytest.raises(SecretUnavailable):
        await svc.update_config(other, lambda _c: {"llm": []}, default={})
    assert await inner.get_raw(other) == before


async def test_a_concurrent_change_is_a_conflict(lost_key) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)

    def mutate(_current: dict) -> dict:
        # Someone else saved first, with the right key, between our read and our write.
        inner.store[KEY] = KeyData("changed-by-someone-else", None)
        return FRESH

    with pytest.raises(ConfigConflict):
        await svc.update_config(KEY, mutate, default={})
    assert await stored(inner) == InMemoryKeyValueStore._raw_of("changed-by-someone-else")


def test_only_an_interactive_admin_session_is_granted() -> None:
    admin = {"userId": "u1", "orgId": "o1", "role": "admin", "token_type": AuthTokenType.REGULAR.value}
    with bind(OrgContext("o1", "u1", "user", "jwt", "req-test")):
        assert grant_for(admin) == ReplaceUnreadableGrant(org_id="o1", user_id="u1")
        assert grant_for({**admin, "isOAuth": True}) is None  # PAT and OAuth app tokens
        assert grant_for({**admin, "token_type": AuthTokenType.SCOPED.value}) is None  # service tokens
        assert grant_for({**admin, "role": "member"}) is None
        assert grant_for({}) is None and grant_for(None) is None
        # The org and user come from the bound context, never from the payload.
        assert grant_for({**admin, "orgId": "o2", "userId": "u2"}) == ReplaceUnreadableGrant(org_id="o1", user_id="u1")
    # No bound org (the token had none), a service context or a user context without a user id: no grant.
    assert grant_for(admin) is None
    with bind(OrgContext("o1", "svc", "service", "scoped_jwt", "req-test")):
        assert grant_for(admin) is None
    with bind(OrgContext("o1", None, "user", "jwt", "req-test")):
        assert grant_for(admin) is None


def test_migration_flags_are_not_secret_bearing() -> None:
    assert not is_secret_bearing("/migrations/kb_apps_v1")
    assert not is_secret_bearing("/migrations/legacy_plaintext_secret_reencrypt_v1")
    assert is_secret_bearing("/services/smtp")


async def test_migration_flags_are_stored_plain_and_a_legacy_encrypted_flag_is_still_read() -> None:
    inner = InMemoryKeyValueStore(log)
    svc = service(inner, "key-A")
    await svc.set_config("/migrations/new_v1", {"done": True})
    raw = await inner.get_raw("/migrations/new_v1")  # one JSON layer, readable without the key
    assert (json.loads(raw) if isinstance(raw, (str, bytes)) else raw) == {"done": True}
    # An earlier release stored a flag the registry lists encrypted.
    legacy = svc.store.encryption_service.encrypt(json.dumps({"done": True, "n": 1}))
    await inner.create_key("/migrations/kb_apps_v1", legacy)
    assert await svc.get_config("/migrations/kb_apps_v1", use_cache=False) == {"done": True, "n": 1}
    # The same ciphertext under a flag no release wrote encrypted is read as stored.
    await inner.create_key("/migrations/old_v1", legacy)
    assert await svc.get_config("/migrations/old_v1", use_cache=False) == legacy
    # A different SECRET_KEY changes nothing about a plain flag.
    assert await service(inner, "key-B").get_config("/migrations/new_v1", use_cache=False) == {"done": True}


async def test_a_grant_never_acts_on_another_organisations_key() -> None:
    """Org1's admin holds the grant; the primitive is handed org2's keys. Neither is replaced nor deleted."""
    inner = InMemoryKeyValueStore(log)
    old = service(inner, "key-A")
    assert await old.create_config_if_absent("org2/services/smtp", OLD)
    assert await old.create_config_if_absent("org2/services/mcp/instances/i-9", {"_id": "i-9"})
    before = {key: await inner.get_raw(key) for key in ("org2/services/smtp", "org2/services/mcp/instances/i-9")}
    new = service(inner, "key-B")
    token = _grant.set(GRANT)
    try:
        with pytest.raises(SecretUnavailable):
            await new.update_config("org2/services/smtp", lambda _current: dict(FRESH))
        with pytest.raises(SecretUnavailable):
            await new.delete_unreadable_config("org2/services/mcp/instances/i-9")
        # the grant's own org is still recoverable
        assert await new.create_config_if_absent("org1/services/smtp", OLD)
    finally:
        _grant.reset(token)
    assert {key: await inner.get_raw(key) for key in before} == before


@pytest.mark.parametrize("writer_key", ["key-A", "key-B"])
async def test_a_value_saved_after_the_failed_read_is_never_replaced(writer_key: str) -> None:
    """Between the read that failed and the swap, a process holding the old key (or this one's) saves a value. The swap
    is checked against the bytes that failed, so it is a conflict and that value is kept."""
    inner = InMemoryKeyValueStore(log)
    assert await service(inner, "key-A").create_config_if_absent(KEY, OLD)
    new = service(inner, "key-B")
    writer = service(inner, writer_key)
    real_get_raw = new.store.store.get_raw
    fired = {"n": 0}

    async def get_raw(key: str) -> bytes | None:
        raw = await real_get_raw(key)
        if key == KEY and fired["n"] == 0:
            fired["n"] += 1
            saved = {**OLD, "host": "saved-meanwhile"}
            # behind every read of this process: the other writer's swap lands right after our failed read
            await inner.compare_and_set(KEY, raw, writer.store.encryption_service.encrypt(json.dumps(saved)))
        return raw

    token = _grant.set(GRANT)
    try:
        with patch.object(new.store.store, "get_raw", get_raw), pytest.raises(ConfigConflict):
            await new.update_config(KEY, lambda _current: dict(FRESH))
    finally:
        _grant.reset(token)
    assert (await writer.get_config(KEY, use_cache=False))["host"] == "saved-meanwhile"


async def test_a_list_started_over_never_wipes_a_replacement_that_landed_meanwhile() -> None:
    """An app created over an unreadable list writes the new list alone; a list that reads by then (another admin's
    replacement) is a 409, not overwritten."""
    path = "/services/oauth/jira"
    app = [{"_id": "a1", "name": "Mine", "config": {"clientId": "c", "clientSecret": "fresh"}}]
    theirs = [{"_id": "b1", "name": "Theirs", "config": {"clientId": "c", "clientSecret": "theirs"}}]
    inner = InMemoryKeyValueStore(log)
    assert await service(inner, "key-A").create_config_if_absent(path, [{"_id": "x", "config": {"clientSecret": "s"}}])
    svc = service(inner, "key-B")
    _grant.set(GRANT)
    assert await svc.update_config(path, start_over_unless_readable(path, theirs), default=[])  # still unreadable
    with pytest.raises(ConfigConflict):
        await _save_oauth_configs(svc, path, None, app)  # the connector OAuth app create route's save
    assert await svc.get_config(path, use_cache=False) == theirs
