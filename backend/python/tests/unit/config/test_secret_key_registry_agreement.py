"""The Python registry tables come from backend/config/secret_key_registry.json, as Node's do."""

import json
from pathlib import Path

from app.config.secret_keys import (
    COMPONENT_SEALED_KEYS,
    LEGACY_PLAINTEXT_KEYS,
    RECOVERY_DELETABLE_KEYS,
    RECOVERY_SECRET_FIELDS,
    UNENCRYPTED_KEYS,
    UNENCRYPTED_PREFIXES,
)
from app.edition import extra_unencrypted_keys

REGISTRY = Path(__file__).resolve().parents[4] / "config" / "secret_key_registry.json"


def test_the_python_lists_equal_the_shared_registry() -> None:
    data = json.loads(REGISTRY.read_text())
    assert sorted(UNENCRYPTED_KEYS) == sorted([*data["unencryptedKeys"], *extra_unencrypted_keys()])  # + this build's
    assert sorted(UNENCRYPTED_PREFIXES) == sorted(data["unencryptedPrefixes"])
    assert sorted(LEGACY_PLAINTEXT_KEYS) == sorted(data["legacyPlaintextKeys"])
    assert {k: list(v) for k, v in RECOVERY_SECRET_FIELDS.items()} == data["recoverySecretFields"]
    assert list(RECOVERY_DELETABLE_KEYS) == data["recoveryDeletableKeys"]
    assert sorted(COMPONENT_SEALED_KEYS) == sorted(data["componentSealedKeys"])
