"""One-time, audited re-encryption in place of the keys released builds wrote as plaintext.

Tags v0.1.0-alpha through v0.5.0 stored ``/services/metricsCollection`` unencrypted although the encrypted stores
encrypt every key outside their short plaintext list. Readers now refuse plaintext under an encrypted key
(``SecretUnavailable``, reason ``plaintext``) except for the keys in ``LEGACY_PLAINTEXT_KEYS``; this moves each of
those to the encrypted form with a compare-and-set against the bytes it read, so a concurrent writer is never overwritten,
and records the run under ``/migrations/`` (plaintext). On any failure it raises: the caller (connectors_main) logs an
ERROR and starts anyway, the key stays as it was (still read while the tolerance lasts), and the flag stays unset so the
next start tries again. It does not run on a key it cannot read, and never guesses.
"""

import json
import logging

from app.config.configuration_service import ConfigurationService
from app.config.secret_keys import LEGACY_PLAINTEXT_KEYS, end_legacy_plaintext_tolerance
from app.utils.encryption.encryption_service import SecretUnavailable

MIGRATION_FLAG_KEY = "/migrations/legacy_plaintext_secret_reencrypt_v1"
_ATTEMPTS = 3


class LegacyPlaintextMigrationFailed(RuntimeError):
    """A legacy plaintext key could not be re-encrypted; nothing was lost, the key is unchanged."""


def _is_encrypted(store: object, key: str, raw: bytes) -> bool:
    """True when ``raw`` is what the encrypted store writes: a string that decrypts."""
    parsed = store._parse_raw(raw)  # type: ignore[attr-defined]
    if not isinstance(parsed, str):
        return False
    try:
        store.encryption_service.decrypt(parsed)  # type: ignore[attr-defined]
    except SecretUnavailable:
        return False
    return True


async def reencrypt_legacy_plaintext_keys(config_service: ConfigurationService, logger: logging.Logger) -> dict[str, int]:
    """Re-encrypt every legacy plaintext key once. Returns ``{"reencrypted": n, "already_encrypted": n, "absent": n}``.

    The keys and the flag are install-wide, so this works on the unscoped service whatever service it is handed: a
    service that scopes keys per organisation exposes the one it wraps as ``get_raw_service()``.
    """
    if hasattr(config_service, "get_raw_service"):
        config_service = config_service.get_raw_service()
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY, use_cache=False, raise_on_error=True)
    except Exception as e:
        logger.error("Legacy plaintext re-encryption skipped: its flag could not be read (%s)", type(e).__name__)
        raise LegacyPlaintextMigrationFailed("flag unreadable") from e
    if isinstance(flag, dict) and flag.get("done") is True:
        end_legacy_plaintext_tolerance()
        return {"reencrypted": 0, "already_encrypted": 0, "absent": 0, "skipped": 1}

    store = config_service.store
    counts = {"reencrypted": 0, "already_encrypted": 0, "absent": 0}
    for key in LEGACY_PLAINTEXT_KEYS:
        for _ in range(_ATTEMPTS):
            value, raw = await store.get_for_update(key)
            if raw is None:
                counts["absent"] += 1
                break
            if _is_encrypted(store, key, raw):
                counts["already_encrypted"] += 1
                break
            if await store.compare_and_set(key, raw, value):
                if json.dumps(await store.get_key(key, raise_on_error=True), sort_keys=True) != json.dumps(value, sort_keys=True):
                    raise LegacyPlaintextMigrationFailed(f"read-back of {key} differs")
                counts["reencrypted"] += 1
                # The audit line names the key and the count only, never a value.
                logger.warning("Re-encrypted legacy plaintext key %s in place", key)
                break
        else:
            raise LegacyPlaintextMigrationFailed(f"{key} kept changing during re-encryption")

    if not await config_service.set_config(MIGRATION_FLAG_KEY, {"done": True, **counts}):
        raise LegacyPlaintextMigrationFailed("completion flag not saved")
    end_legacy_plaintext_tolerance()
    return counts
