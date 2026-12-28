"""Which configuration keys hold secrets.

The encrypted stores encrypt every key except a short list of plaintext ones, so a key is secret-bearing exactly when it is
not on that list. This module is the one place the list lives; the stores, ``ConfigurationService`` and the Node side
(``libs/secrets``) all answer from it, so "is this key encrypted" and "may this key be written without compare-and-set" are one question.
"""

import json
import logging
import re
from collections.abc import Callable
from typing import Literal

from app.config.secret_key_registry_data import REGISTRY
from app.edition import extra_unencrypted_keys


def merged_unencrypted_keys(extra: tuple[str, ...]) -> tuple[str, ...]:
    """The shared registry's ``unencryptedKeys`` plus the plain keys this build adds (``extra_unencrypted_keys`` in ``app/edition.py``).
    An extra key must be an unscoped path the shared registry does not already classify (plain, legacy-plaintext or
    component-sealed): one key has one class, listed in one place. Node's ``mergedUnencryptedKeys`` is the same rule."""
    refused = sorted(
        key for key in extra
        if not key.startswith("/")
        or key in REGISTRY["unencryptedKeys"]
        or key.startswith(tuple(REGISTRY["unencryptedPrefixes"]))
        or key in REGISTRY["legacyPlaintextKeys"]
        or key in REGISTRY["componentSealedKeys"]
    )
    if refused:
        raise RuntimeError(f"plain keys this build adds must be unscoped paths the shared registry does not classify: {refused}")
    return (*REGISTRY["unencryptedKeys"], *extra)


# The lists below are the shared registry (backend/config/secret_key_registry.json, embedded by
# scripts/gen_secret_key_registry.py); Node reads the same data. Nothing here is a hand-kept copy.
UNENCRYPTED_KEYS: tuple[str, ...] = merged_unencrypted_keys(tuple(extra_unencrypted_keys()))
UNENCRYPTED_PREFIXES: tuple[str, ...] = tuple(REGISTRY["unencryptedPrefixes"])
# Keys released builds stored as plaintext although the stores encrypt them; re-encrypted once at startup
# (``app.config.legacy_plaintext``). Anywhere else plaintext under an encrypted key is an error.
LEGACY_PLAINTEXT_KEYS: tuple[str, ...] = tuple(REGISTRY["legacyPlaintextKeys"])
# Documents Node seals for a sandbox-plane component under that component's own key (``component_key.COMPONENT_DOCUMENTS``;
# a test pins the two equal). The stores still encrypt them, but ``SECRET_KEY`` never opens them.
COMPONENT_SEALED_KEYS: tuple[str, ...] = tuple(REGISTRY["componentSealedKeys"])

_logger = logging.getLogger(__name__)

KeyClass = Literal["plain", "secret", "legacy-plaintext", "component-sealed"]

_SCOPED = re.compile(r"[^/]+(/(?:services|migrations)/.*)", re.DOTALL)
# Control characters (C0, DEL, C1) and the Unicode line and paragraph separators: never part of a key name.
_FORBIDDEN_KEY_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class InvalidConfigKey(ValueError):
    """A configuration key name holds a control or line-terminator character; refused before any store call."""

    def __init__(self, key: str) -> None:
        super().__init__(f"configuration key {key!r} contains a control character")


def check_key_name(key: str) -> str:
    """``key`` unchanged, or ``InvalidConfigKey``: the two languages could otherwise classify it differently."""
    if not isinstance(key, str) or _FORBIDDEN_KEY_CHARS.search(key):
        raise InvalidConfigKey(str(key))
    return key


def unscoped_path(key: str) -> str:
    """``<orgId>/services/smtp`` -> ``/services/smtp`` (and ``<orgId>/migrations/x`` -> ``/migrations/x``): an
    org-scoped key is judged by its unscoped path. Node's ``unscopedPath`` is the same rule; a shared test pins it."""
    match = _SCOPED.fullmatch(key)
    return match.group(1) if match else key


def key_org(key: str) -> str | None:
    """The organisation an org-scoped key belongs to (``<orgId>/services/...``), or ``None`` for an unscoped key."""
    match = _SCOPED.fullmatch(key)
    return key.split("/", 1)[0] if match else None


def org_matches(key: str, org_id: str | None) -> bool:
    """Whether a recovery granted to ``org_id`` may act on ``key``: an org-scoped key must be that org's own."""
    owner = key_org(key)
    return owner is None or owner == org_id


def attributed_to_org(key: str, org_id: str, *, sole_org: bool) -> bool:
    """Whether a record listed under a prefix every org shares is ``org_id``'s without reading it (it may be
    unreadable): its org-scoped key names that org, or it is unscoped and ``org_id`` is the install's only org."""
    owner = key_org(key)
    return owner == org_id if owner is not None else sole_org


def classify(key: str) -> KeyClass:
    """How the stores hold ``key``: ``plain`` JSON, ``secret`` (encrypted), or ``legacy-plaintext`` (encrypted, but
    released builds wrote it plain), or ``component-sealed`` (encrypted under a sandbox component's own key, never
    ``SECRET_KEY``: the key fence proof and lost-key recovery leave it out). The one rule both languages use (backend/config/secret_key_classification_cases.json)."""
    path = unscoped_path(key)
    if path in UNENCRYPTED_KEYS or path.startswith(UNENCRYPTED_PREFIXES):
        return "plain"
    if path in LEGACY_PLAINTEXT_KEYS:
        return "legacy-plaintext"
    if path in COMPONENT_SEALED_KEYS:
        return "component-sealed"
    return "secret"


def is_unencrypted_key(key: str) -> bool:
    return classify(key) == "plain"


def is_secret_bearing(key: str) -> bool:
    """True for every key the encrypted store encrypts."""
    return classify(key) != "plain"


def holds_secret_key_secret(key: str) -> bool:
    """True only for a key whose stored value ``SECRET_KEY`` seals: what the key fence proof and lost-key recovery
    check. A legacy-plaintext key may still be plain, and a component-sealed one is opened by its component's key."""
    return classify(key) == "secret"


_legacy_tolerance_active = True


def legacy_plaintext_allowed(key: str) -> bool:
    """Whether plaintext under ``key`` is still read as a value: only the legacy keys, and only until the one-time
    re-encryption has run (or was found already done) in this process."""
    return _legacy_tolerance_active and classify(key) == "legacy-plaintext"


def end_legacy_plaintext_tolerance() -> None:
    global _legacy_tolerance_active  # noqa: PLW0603 - one process-wide switch, turned off once at startup
    _legacy_tolerance_active = False


# What the ciphers write: ``<iv hex>:<ciphertext hex>:<tag hex>`` (Node's ``CIPHERTEXT`` is the same pattern).
_CIPHERTEXT = re.compile(r"^[0-9a-fA-F]+:[0-9a-fA-F]*:[0-9a-fA-F]+$")


# The exact plain keys that released builds wrote encrypted, with the shape their decrypted value must have: only there
# is stored ciphertext read through the cipher, and only when it decrypts to that shape (it is left as stored, so an
# earlier release still reads it after a rollback). A ``*`` segment matches one path segment (a family whose keys carry an id); there are no prefixes, so no other
# key under ``/migrations/`` qualifies. Under every other plain key a value is returned as stored, so ciphertext copied
# there by someone with write access to the store never reads back, or is rewritten, as plaintext.
LEGACY_ENCRYPTED_PLAIN: dict[str, str] = dict(REGISTRY["legacyEncryptedPlain"])

_STRATEGY_NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")


def _legacy_shape(key: str) -> str | None:
    """The shape of the ``legacyEncryptedPlain`` entry that names ``key`` exactly (or through ``*`` segments)."""
    path = unscoped_path(key)
    exact = LEGACY_ENCRYPTED_PLAIN.get(path)
    if exact is not None:
        return exact
    for pattern, shape in LEGACY_ENCRYPTED_PLAIN.items():
        if "*" in pattern.split("/") and _matches(pattern, path):
            return shape
    return None


def is_migration_flag_shaped(value: object) -> bool:
    """What a migration flag holds: ``true``, or an object whose ``done`` is a boolean (plus counts and a timestamp)."""
    return value is True or (isinstance(value, dict) and isinstance(value.get("done"), bool))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_str(value: object) -> bool:
    return isinstance(value, str)


def _is_list(value: object) -> bool:
    return isinstance(value, list)


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


# The records released builds wrote encrypted under ``/migrations/`` that are not done flags, by the fields every one
# of their writers sets (``app/migrations/file_type_requeue/migration.py`` and the service-account kind hand-over):
# a field-type schema of a stored record, checked field by field (no field decides anything here).
_LEGACY_RECORD_FIELDS: dict[str, dict[str, Callable[[object], bool]]] = {
    "requeueRecord": {"version": _is_int, "requeued": _is_int},
    "requeueOutboxEntry": {"orgId": _is_str, "connectorId": _is_str, "ids": _is_str_list, "sent": _is_bool},
    "serviceAccountKindState": {"version": _is_int, "userIds": _is_str_list},
    "importLedger": {"migration": _is_str, "imported": _is_list},
    "appliedLedger": {"migration": _is_str, "applied": _is_list},
}


def has_legacy_shape(key: str, value: object) -> bool:
    """Whether ``value`` has the shape a legacy encrypted value under ``key`` must decrypt to."""
    shape = _legacy_shape(key)
    if shape == "migrationFlag":
        return is_migration_flag_shaped(value)
    if shape == "strategyName":
        return isinstance(value, str) and bool(_STRATEGY_NAME.fullmatch(value))
    fields = _LEGACY_RECORD_FIELDS.get(shape or "")
    return fields is not None and isinstance(value, dict) and all(ok(value.get(name)) for name, ok in fields.items())


def writes_encrypted(key: str, value: object) -> bool:
    """Whether a write of ``value`` under ``key`` stores ciphertext: every secret-bearing key, and a ``legacyEncryptedPlain``
    key whose value has that key's shape (an earlier release reads only the encrypted form there; reads take both)."""
    # shortcut: legacy-family keys are still written encrypted so a rollback reads them; write them plain in a later release.
    return not is_unencrypted_key(key) or has_legacy_shape(key, value)


def read_legacy_encrypted_plain(key: str, stored: object, decrypt: Callable[[str], str]) -> tuple[bool, object]:
    """``(True, value)`` for a value an earlier release wrote encrypted under a key that is plain now (registry
    ``legacyEncryptedPlain``) and that decrypts to that key's shape; ciphertext that does not decrypt raises
    ``SecretUnavailable``. Anything else is ``(False, None)`` and is read as stored."""
    if not isinstance(stored, str) or not _CIPHERTEXT.match(stored) or not is_unencrypted_key(key) or not _legacy_shape(key):
        return False, None
    value = json.loads(decrypt(stored))
    if not has_legacy_shape(key, value):
        _logger.warning("Ciphertext under %s does not have the shape its key holds; it is read as stored", key)
        return False, None
    return True, value


def is_legacy_encrypted_plain(key: str, raw: bytes) -> bool:
    """Whether the bytes stored under ``key`` are ciphertext under a key ``legacyEncryptedPlain`` lists."""
    if not is_unencrypted_key(key) or not _legacy_shape(key):
        return False
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        parsed = raw.decode("utf-8", errors="replace")
    return isinstance(parsed, str) and bool(_CIPHERTEXT.match(parsed))


# The only keys an admin may replace while the stored value is unreadable (explicit recovery, ``replace_unreadable``),
# with the fields the replacement must supply fresh. Any other key keeps answering 503. Mirrored from the shared
# registry ``backend/config/secret_key_registry.json``; a test checks it. Grammar (also in the registry's ``_comment``):
#
#   key     an unscoped key path; a ``*`` segment matches exactly one path segment (``/services/connectors/*/config``).
#   field   dotted path (a key that stores a list starts with ``[]`` / ``[k=a|b]``: the stored list itself); each segment is ``name`` | ``name[]`` | ``name[k=a|b]``, and the head ``*`` stands for every
#           list-valued member of an object (``*[]``, ``*[provider=a|b]``):
#             ``name``         an object member; it must be a non-empty string (a missing member is a problem);
#             ``name[]``       every element of the list at ``name`` (the list must exist; an empty list requires nothing);
#             ``name[k=a|b]``  only the elements whose member ``k`` is one of ``a``, ``b`` (``[k=a,j=c]``: all conditions hold);
#             as the LAST segment a filter is an assertion: every element must have ``k`` in ``a|b``, so an element of a
#             kind the table does not know is refused instead of passing unchecked.
RECOVERY_SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    key: tuple(fields) for key, fields in REGISTRY["recoverySecretFields"].items()
}

# What the config routes show in place of a stored secret (Node ``CONFIG_SECRET_PLACEHOLDER``, Python ``REDACTED_PLACEHOLDER``).
MASK_PLACEHOLDERS: frozenset[str] = frozenset({"*" * 16, "•" * 8})


def recovery_fields_for(key: str) -> tuple[str, ...] | None:
    """The secret fields a replacement of ``key`` must supply, or ``None`` when the key has no explicit replacement.

    An exact entry wins over a ``*`` pattern; a pattern segment ``*`` matches exactly one path segment.
    """
    path = unscoped_path(key)
    exact = RECOVERY_SECRET_FIELDS.get(path)
    if exact is not None:
        return exact
    for pattern, fields in RECOVERY_SECRET_FIELDS.items():
        if "*" in pattern.split("/") and _matches(pattern, path):
            return fields
    return None


def _matches(pattern: str, path: str) -> bool:
    """``pattern`` names ``path``: equal segment counts, and each ``*`` segment matches one non-empty segment."""
    pattern_parts, parts = pattern.split("/"), path.split("/")
    return len(pattern_parts) == len(parts) and all(
        want == "*" and have != "" or want == have for want, have in zip(pattern_parts, parts, strict=True)
    )


# Per-instance records with no replace path: their id is server-generated, so a new value cannot be written under the
# same key. An admin may delete one while it is unreadable (``ConfigurationService.delete_unreadable_config``: the same
# grant as a replacement, one compare-and-delete against the unreadable bytes, an audit event) and then recreate it.
# Mirrored from ``recoveryDeletableKeys`` in ``backend/config/secret_key_registry.json``; same key grammar as above.
RECOVERY_DELETABLE_KEYS: tuple[str, ...] = tuple(REGISTRY["recoveryDeletableKeys"])


def deletion_allowed(key: str) -> bool:
    """True when ``key`` names a per-instance record an admin may delete while it is unreadable."""
    path = unscoped_path(key)
    return any(_matches(pattern, path) for pattern in RECOVERY_DELETABLE_KEYS)


def _contains_placeholder(value: object) -> bool:
    if isinstance(value, str):
        return value in MASK_PLACEHOLDERS
    if isinstance(value, dict):
        return any(_contains_placeholder(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_placeholder(v) for v in value)
    return False


_FILTER = r"[\w-]+=[^\[\]=,]+"
_SEGMENT = re.compile(rf"^(?P<head>\*|[A-Za-z_][\w-]*|)(?P<suffix>\[\]|\[(?P<filters>{_FILTER}(?:,{_FILTER})*)\])?$")


def _parse_filters(spec: str) -> list[tuple[str, list[str]]]:
    return [(name, values.split("|")) for name, _, values in (part.partition("=") for part in spec.split(","))]


def _passes(element: object, filters: list[tuple[str, list[str]]]) -> bool:
    return isinstance(element, dict) and all(element.get(name) in allowed for name, allowed in filters)


def field_problem(value: object, path: str) -> str | None:
    """Why ``value`` does not supply the secret field ``path`` (see the grammar above), or ``None`` when it does."""
    segments = path.split(".")
    nodes: list[object] = [value]
    for index, segment in enumerate(segments):
        match = _SEGMENT.match(segment)
        if match is None or (match["head"] in ("*", "") and match["suffix"] is None):
            return f"required field {path} is not a valid path"
        last = index == len(segments) - 1
        expanded: list[object] = []
        for node in nodes:
            if match["head"] == "":
                lists = [node]  # the value itself (a stored list): the path starts with ``[]`` or ``[k=a|b]``
            elif not isinstance(node, dict):
                return f"required field {path} is missing"
            elif match["head"] == "*":
                lists = [member for member in node.values() if isinstance(member, list)]
            else:
                member = node.get(match["head"])
                if member is None and match["head"] not in node:
                    return f"required field {path} is missing"
                lists = [member]
            for member in lists:
                if match["suffix"] is None:
                    expanded.append(member)
                    continue
                if not isinstance(member, list):
                    return f"required field {path} is missing"
                if match["filters"] is None:
                    expanded.extend(member)
                    continue
                filters = _parse_filters(match["filters"])
                if last:
                    if not all(_passes(el, filters) for el in member):
                        return f"an entry is not one {path} knows"
                else:
                    expanded.extend(el for el in member if _passes(el, filters))
        nodes = expanded
    if segments and (m := _SEGMENT.match(segments[-1])) and m["filters"] is not None:
        return None
    for leaf in nodes:
        if not isinstance(leaf, str) or not leaf.strip():
            return f"required field {path} is missing"
    return None


def replacement_problem(key: str, value: object) -> str | None:
    """Why ``value`` may not replace an unreadable ``key``; ``None`` when every secret field is supplied fresh.

    No masked placeholder anywhere, and every field the key lists is supplied (grammar above). A key with no entry
    fails closed.
    """
    fields = recovery_fields_for(key)
    if fields is None:
        return "this key has no explicit replacement"
    if not isinstance(value, dict | list):
        return "the value is not an object or a list"
    if _contains_placeholder(value):
        return "a masked placeholder was sent"
    for path in fields:
        problem = field_problem(value, path)
        if problem is not None:
            return problem
    return None
