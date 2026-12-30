"""Every ``/migrations/*`` value an earlier release stored encrypted is read under its own family's shape and left
as stored, so an earlier release still reads it after a rollback (registry ``legacyEncryptedPlain``: exact keys, a ``*`` segment matches one path segment).

Families: done flags, the file-type re-queue record and its outbox entries, and the service-account kind hand-over
document. A value of any other shape under those keys (ciphertext copied there from another key) is read as stored, and
so is ciphertext under any ``/migrations/`` key the registry does not list, whatever its shape. A census test fails
when code gains a ``/migrations/`` key the registry does not list.

Real ``ConfigurationService`` and ``EncryptedKeyValueStore`` over the in-memory backend.
"""

import hashlib
import json
import logging
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.secret_keys import (
    LEGACY_ENCRYPTED_PLAIN,
    _legacy_shape,
    has_legacy_shape,
)
from app.migrations.file_type_requeue.migration import (
    FLAG_KEY,
    OUTBOX_DIRECTORY,
    _flag_wants_run,
)
from app.migrations.service_account_kind_migration import (
    ServiceAccountKindMigrationService,
)
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("test-legacy-migration-families")
BACKEND = Path(__file__).resolve().parents[4]
CASES = json.loads((BACKEND / "config" / "legacy_encrypted_plain_cases.json").read_text())["cases"]


def _service(inner: InMemoryKeyValueStore, secret: str = "key-A") -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, kv)


async def _plant_encrypted(inner: InMemoryKeyValueStore, service: ConfigurationService, key: str, value: object) -> None:
    """What an earlier release left: the value encrypted under a key that is plain now."""
    await inner.create_key(key, service.store.encryption_service.encrypt(json.dumps(value)), overwrite=True)


@pytest.mark.parametrize("case", CASES, ids=[f"{c['key']}:{c['shaped']}" for c in CASES])
def test_shared_family_vectors(case: dict) -> None:
    assert has_legacy_shape(case["key"], case["value"]) is case["shaped"]


REQUEUE = {"version": file_types.REGISTRY_VERSION, "skipped_disabled": [], "requeued": 3, "parked": 1, "timestamp": 1}
OUTBOX = {"orgId": "o1", "connectorId": "c1", "connectorType": "drive", "parked": False, "ids": ["r1"], "sent": True}
SA_STATE = {"version": 1, "userIds": ["u1", "u2"], "disabledUserIds": ["u2"], "stampedUserIds": [], "stagedAt": 1}
FAMILIES = [
    ("requeueRecord", FLAG_KEY, REQUEUE),
    ("requeueOutboxEntry", f"{OUTBOX_DIRECTORY}9f2c", OUTBOX),
    ("serviceAccountKindState", ServiceAccountKindMigrationService.MIGRATION_FLAG_KEY, SA_STATE),
    ("migrationFlag", "/migrations/kb_apps_v1", {"done": True, "timestamp": 1}),
]


@pytest.mark.parametrize("family,key,value", FAMILIES, ids=[f[0] for f in FAMILIES])
async def test_each_legacy_family_reads_under_its_shape_and_stays_ciphertext(family: str, key: str, value: dict) -> None:
    assert _legacy_shape(key) == family
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    await _plant_encrypted(inner, service, key, value)
    before = await inner.get_raw(key)

    assert await service.get_config(key, use_cache=False, raise_on_error=True) == value  # first boot
    assert await _service(inner).get_config(key, use_cache=False, raise_on_error=True) == value  # second boot
    assert await inner.get_raw(key) == before  # never rewritten: a rolled-back pod still decrypts it


@pytest.mark.parametrize("family,key,value", FAMILIES, ids=[f[0] for f in FAMILIES])
async def test_ciphertext_of_another_shape_under_a_family_key_is_read_as_stored(family: str, key: str, value: dict) -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    smtp = {"host": "smtp.example", "password": "TOP-SECRET"}
    await _plant_encrypted(inner, service, key, smtp)
    before = await inner.get_raw(key)

    got = await service.get_config(key, use_cache=False)

    assert isinstance(got, str) and "TOP-SECRET" not in got
    assert await inner.get_raw(key) == before


@pytest.mark.parametrize("key", ["/migrations/not_a_listed_flag", "org1/migrations/not_a_listed_flag",
                                 "/migrations/kb_apps_v1/extra", "/migrations/file_type_requeue_outbox/a/b"])
async def test_a_flag_shaped_secret_copied_under_an_unlisted_migrations_key_is_never_decrypted(key: str) -> None:
    """Only the listed keys are read through the cipher: a secret whose own value looks like a done flag, copied under
    any other ``/migrations/`` key, is answered as the ciphertext it is and never rewritten as plaintext."""
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    assert await service.create_config_if_absent("/services/qaShaped", {"done": True, "password": "TOP-SECRET"})
    await inner.create_key(key, json.loads(await inner.get_raw("/services/qaShaped")), overwrite=True)
    before = await inner.get_raw(key)

    got = await service.get_config(key, use_cache=False)

    assert "TOP-SECRET" not in json.dumps(got)
    assert await inner.get_raw(key) == before


async def test_the_requeue_does_not_run_again_on_its_legacy_encrypted_record() -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    await _plant_encrypted(inner, service, FLAG_KEY, REQUEUE)
    flag = await service.get_config(FLAG_KEY, use_cache=False, raise_on_error=True)
    assert _flag_wants_run(flag, {}) is False


async def test_the_service_account_kind_state_is_read_from_its_legacy_encrypted_document() -> None:
    inner = InMemoryKeyValueStore(log)
    service = _service(inner)
    await _plant_encrypted(inner, service, ServiceAccountKindMigrationService.MIGRATION_FLAG_KEY, SA_STATE)
    migration = ServiceAccountKindMigrationService.__new__(ServiceAccountKindMigrationService)
    migration.config_service = service
    assert await migration._read_state() == SA_STATE


# Every /migrations/ key literal in today's code (both languages), with the family its writers' values belong to, or
# None for a key no release wrote encrypted. A literal ending in "/" is a family prefix: its keys add one segment.
# The writers of the migrationFlag keys all store ``true`` or an object with a boolean ``done``.
KNOWN = {
    "/migrations/file_type_requeue": "requeueRecord",
    "/migrations/file_type_requeue_outbox/": "requeueOutboxEntry",
    "/migrations/service_account_kind_v1": "serviceAccountKindState",
    "/migrations/agent_versions_v1": "migrationFlag",
    # Their writers compose the key, so the scan of literals below does not see them.
    "/migrations/agent_toolset_instances_v1": "appliedLedger",
    "/migrations/control_plane_credential_bindings_v1": "importLedger",
    "/migrations/etcd_to_redis": None,  # Node writes the bare text true straight to Redis, never through a cipher
    "/migrations/legacy_plaintext_secret_reencrypt_v1": "migrationFlag",
    **{f"/migrations/{name}": "migrationFlag" for name in (
        "agent_hub_knowledge_v1", "all_team_v1", "app_org_id_v1", "class_units_backfill/", "code_block_name_folded_v1",
        "code_graph_backfill/", "connector_oauth_toolset_fields_v1", "folder_mime_type_v1", "hierarchy_backfill_v1",
        "kb_apps_v1", "kh_children_order_v1", "kh_listing_state_v1", "local_repo_browse_v1", "nextcloud_user_app_edges_v1", "node_relation_v1", "record_link_v1",
        "redundant_group_edges_v1", "s3_created_date_filter_v1", "web_sync_settings_backfill_v2", "admin_role_v1",
        "chat_kb_filters_v1", "chat_sessions_v1", "connector_sync_scheduled_jobs_v2", "document_orgid_v1",
        "sign_in_methods_removal_v1", "web_search_duckduckgo_default_v1",
        # Written encrypted by builds before the registry made /migrations/ plain.
        "agent_org_id_v1", "artifactDeletedAtBackfill", "dangling_team_edges_v1", "department_relink_v1",
    )},
    # The PDF page-limit audit's marker, resume cursor and pass count: plain, never written encrypted by a release.
    **{f"/migrations/{name}": None for name in (
        "pdf_page_limit_audit", "pdf_page_limit_audit_cursor", "pdf_page_limit_audit_reruns",
        "skill_resources_blob_v1",
        # The GitLab system-notes requeue: new with the registry in place, so never written encrypted.
        "gitlab_system_notes_requeue", "gitlab_system_notes_requeue_outbox/", "gitlab_system_notes_requeue_progress",
        # The saved filter rows' done flag (``done`` and a count): new with the registry in place too.
        "strict_filter_rows_v1",
        # The note that custom sources came back from a restore: new with the registry in place too.
        "custom_sources_restored_v1",
        # The generated-code requeue's per-org records and outbox: unreleased, so never written encrypted.
        "generated_code_requeue/", "generated_code_requeue_outbox/",
        # The Linear "No priority" rewrite's done flag (``done`` and a count): new with the registry in place too.
        "linear_no_priority_v1",
        # The code-graph backfill's per-org lists of repos asked per language version: new with the registry in place too.
        "code_graph_backfill_asked/",
    )},
}
# String literals only (comments quote example keys in backticks).
_LITERAL = re.compile(r"""["'](/migrations/[A-Za-z0-9_./-]+)["']""")


def _code_literals() -> set[str]:
    found: set[str] = set()
    for root, pattern in ((BACKEND / "python" / "app", "*.py"), (BACKEND / "nodejs" / "apps" / "src", "*.ts")):
        for path in root.rglob(pattern):
            if "ee" in path.relative_to(root).parts:
                continue  # edition code: its own census
            found.update(m.group(1) for m in _LITERAL.finditer(path.read_text(encoding="utf-8", errors="replace")))
    return {k for k in found if k != "/migrations/"}


def _registry_entry(literal: str) -> str:
    return literal + "*" if literal.endswith("/") else literal


def test_every_migrations_key_in_the_code_is_recorded() -> None:
    literals = _code_literals()
    assert "/migrations/file_type_requeue" in literals  # the scan sees the code
    missing = sorted(literals - KNOWN.keys())
    assert not missing, f"/migrations/ keys not recorded here (and in legacyEncryptedPlain if a release wrote them encrypted): {missing}"


def test_the_registry_lists_exactly_the_recorded_legacy_keys() -> None:
    """Exact keys only: a prefix entry would let any key under it decrypt a value of its shape."""
    listed = {k for k in LEGACY_ENCRYPTED_PLAIN if k.startswith("/migrations/")}
    assert listed == {_registry_entry(k) for k, family in KNOWN.items() if family is not None}
    assert not any(k.endswith("/") for k in LEGACY_ENCRYPTED_PLAIN)


@pytest.mark.parametrize("key,family", sorted(KNOWN.items()))
def test_each_known_key_resolves_to_its_family(key: str, family: str | None) -> None:
    assert _legacy_shape(key + "x" if key.endswith("/") else key) == family
    if key.endswith("/"):
        assert _legacy_shape(key + "x/y") is None and _legacy_shape(key) is None and _legacy_shape(key[:-1]) is None


@pytest.mark.parametrize("pattern", sorted(k for k in LEGACY_ENCRYPTED_PLAIN if "*" in k.split("/")))
def test_a_star_segment_matches_exactly_one_non_empty_segment(pattern: str) -> None:
    """``<family>/*`` names one id: never a key one level deeper, an empty id, or the family path itself."""
    family = LEGACY_ENCRYPTED_PLAIN[pattern]
    assert _legacy_shape(pattern.replace("*", "9f2c")) == family
    assert _legacy_shape("org1" + pattern.replace("*", "9f2c")) == family
    for key in (pattern.replace("*", "9f2c/extra"), pattern.replace("*", "a/b"), pattern.replace("*", ""),
                pattern.replace("/*", ""), pattern.replace("*", "9f2c/")):
        assert _legacy_shape(key) is None, key
