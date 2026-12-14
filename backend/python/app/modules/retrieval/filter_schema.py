"""Which keys a client may send in a retrieval request's ``filters``.

An unknown key used to be lowercased into a metadata term, which forced the
slow record-id permission path and was then ignored. It is refused instead.

The Node gateway validates the same keys (``es_validators.ts``) and the
OpenAPI ``Filters`` schema documents them; a test in each language compares its
list with that schema, so the three cannot drift apart.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.modules.retrieval.person_roles import ROLE_NAMES
from app.services.graph_db.interface.graph_db_provider import (
    ALLOWED_FILTER_KEYS,
    PEOPLE_FILTER_KEY,
    SELECTION_APPS_FILTER_KEY,
)

# Id lists that scope the search to apps, record groups, folders or records.
SCOPE_FILTER_KEYS = ("apps", "kb", "recordGroups", "records", "recordsExact")
# Classification names (not ids) a record must carry. Internal only: they force
# the uncapped record-id permission path, so they stay out of the public API
# (and the gateway refuses them) until scoped search can serve them cheaply.
TAXONOMY_FILTER_KEYS = (
    "departments",
    "categories",
    "subcategories1",
    "subcategories2",
    "subcategories3",
    "topics",
    "languages",
)
ENTITY_FILTERS_KEY = "entityFilters"
# Set by this service for a project chat or a dated "outside" search, never by a client (the gateway refuses it).
STRICT_SCOPE_KEY = "strictScope"

# What the gateway accepts: the OpenAPI ``Filters`` schema.
PUBLIC_REQUEST_FILTER_KEYS = (*SCOPE_FILTER_KEYS, ENTITY_FILTERS_KEY, PEOPLE_FILTER_KEY)
# What this service accepts: the public keys plus the internal ones.
ALLOWED_REQUEST_FILTER_KEYS = (*PUBLIC_REQUEST_FILTER_KEYS, *TAXONOMY_FILTER_KEYS, STRICT_SCOPE_KEY)
# Bounds the server sets itself (a saved agent's, a project's, a connected app's). A client
# may send them, but the retrieval entry points drop them before use, so they are accepted
# here (as id lists) and never listed to a client as keys it may use.
SERVER_SET_REQUEST_FILTER_KEYS = (*ALLOWED_FILTER_KEYS, SELECTION_APPS_FILTER_KEY)

# Most ids one request may select, counted across the id lists and the people clauses (the gateway's cap).
MAX_FILTER_IDS = 200
MAX_PEOPLE_CLAUSES = 5
MAX_CLAUSE_ENTRIES = 20
MAX_PERSON_ID_LENGTH = 256
MAX_EMAIL_LENGTH = 320
# Both gateways trim exactly these characters: JS ``trim`` and ``str.strip`` differ on the rest (BOM, \x1c-\x1f, \x85).
_TRIM = " \t\n\r\f\v"
_CLAUSE_KEYS = ("roles", "ids", "emails", "self")
# The gateway's email check (zod's default pattern); fullmatch, since ``$`` would accept a trailing newline.
_EMAIL = re.compile(r"(?:[A-Za-z0-9_'+\-]+\.)*[A-Za-z0-9_'+\-]*[A-Za-z0-9_+-]@(?:[A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}")


def _norm(value: str) -> str:
    return value.strip(_TRIM).lower()


def _utf16(value: str) -> bytes:
    """Sort key matching JS's default string order (UTF-16 code units)."""
    return value.encode("utf-16-be", "surrogatepass")


def _entries(value: object, path: str, *, max_items: int) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be a list")
    if not value:
        raise ValueError(f"{path} must not be empty")
    if len(value) > max_items:
        raise ValueError(f"{path} takes at most {max_items} entries")
    return value


def _people_clause(clause: object, path: str) -> dict[str, Any]:
    if not isinstance(clause, dict):
        raise ValueError(f"{path} must be an object")
    if set(clause) - set(_CLAUSE_KEYS):
        raise ValueError(f"{path} takes only {', '.join(_CLAUSE_KEYS)}")
    if "roles" not in clause:
        raise ValueError(f"{path}.roles is required")
    roles: list[str] = []
    for i, role in enumerate(_entries(clause["roles"], f"{path}.roles", max_items=len(ROLE_NAMES))):
        name = _norm(role) if isinstance(role, str) else None
        if name not in ROLE_NAMES:
            raise ValueError(f"{path}.roles[{i}] is not a known role; expected any of {', '.join(ROLE_NAMES)}")
        roles.append(name)
    if len(set(roles)) != len(roles):
        raise ValueError(f"{path}.roles must not repeat a role")

    out: dict[str, Any] = {"roles": sorted(roles)}
    if "ids" in clause:
        ids = _entries(clause["ids"], f"{path}.ids", max_items=MAX_CLAUSE_ENTRIES)
        for i, person_id in enumerate(ids):
            if not isinstance(person_id, str) or not 1 <= len(person_id) <= MAX_PERSON_ID_LENGTH:
                raise ValueError(f"{path}.ids[{i}] must be a string of 1 to {MAX_PERSON_ID_LENGTH} characters")
        out["ids"] = sorted(set(ids), key=_utf16)
    if "emails" in clause:
        emails = _entries(clause["emails"], f"{path}.emails", max_items=MAX_CLAUSE_ENTRIES)
        cleaned: list[str] = []
        for i, email in enumerate(emails):
            address = _norm(email) if isinstance(email, str) else ""
            if len(address) > MAX_EMAIL_LENGTH:
                raise ValueError(f"{path}.emails[{i}] must be at most {MAX_EMAIL_LENGTH} characters")
            if not _EMAIL.fullmatch(address):
                raise ValueError(f"{path}.emails[{i}] must be an email address")
            cleaned.append(address)
        out["emails"] = sorted(set(cleaned), key=_utf16)
    if "self" in clause:
        if not isinstance(clause["self"], bool):
            raise ValueError(f"{path}.self must be true or false")
        if clause["self"]:
            out["self"] = True
    if "ids" not in out and "emails" not in out and "self" not in out:
        raise ValueError(f"{path} needs ids, emails or self: true")
    return out


def _clause_key(clause: dict[str, Any]) -> bytes:
    return _utf16(
        json.dumps(
            [clause["roles"], clause.get("ids"), clause.get("emails"), clause.get("self") is True],
            separators=(",", ":"),
            ensure_ascii=False,
        )
    )


def validate_people_clauses(value: object) -> list[dict]:
    """The ``filters.people`` clauses in the form the cache key is built from; ValueError (naming the field) otherwise.

    Roles, ids and emails are sorted and de-duplicated, emails lower-cased, ``self`` kept only when true, and the
    clauses sorted. The gateway applies the same rules (``libs/validators/request-filters.ts``); a shared case
    table keeps the two equal. The message names the field and never repeats a value the caller sent.
    """
    clauses = _entries(value, "filters.people", max_items=MAX_PEOPLE_CLAUSES)
    return sorted(
        (_people_clause(clause, f"filters.people[{i}]") for i, clause in enumerate(clauses)),
        key=_clause_key,
    )


def _people_id_count(clauses: list[dict]) -> int:
    return sum(len(c.get("ids", ())) + len(c.get("emails", ())) for c in clauses)


def validate_request_filters(filters: dict[str, Any] | None) -> dict[str, Any] | None:
    """``filters`` if every key is known and typed; ValueError otherwise.

    ``people`` is replaced in place by its normalised form; other values are left as sent.
    """
    if not filters:
        return filters
    allowed = ", ".join(ALLOWED_REQUEST_FILTER_KEYS)
    unknown = sorted(set(filters) - set(ALLOWED_REQUEST_FILTER_KEYS) - set(SERVER_SET_REQUEST_FILTER_KEYS))
    if unknown:
        raise ValueError(f"Unknown filter key(s): {', '.join(unknown)}. Allowed keys: {allowed}.")
    for key, value in filters.items():
        if value is None:
            # The gateway refuses a null people; the older keys keep reading null as absent.
            if key == PEOPLE_FILTER_KEY:
                raise ValueError(f"filters.{key} must not be null")
            continue
        if key == ENTITY_FILTERS_KEY:
            ok = isinstance(value, dict)
            expected = "an object"
        elif key == PEOPLE_FILTER_KEY:
            continue
        elif key == STRICT_SCOPE_KEY:
            ok = isinstance(value, bool)
            expected = "true or false"
        else:
            ok = isinstance(value, list) and all(isinstance(i, str) for i in value)
            expected = "a list of strings"
        if not ok:
            raise ValueError(f"Filter '{key}' must be {expected}. Allowed keys: {allowed}.")
    if filters.get(PEOPLE_FILTER_KEY) is not None:
        people = validate_people_clauses(filters[PEOPLE_FILTER_KEY])
        # Only requests that use `people` are capped here: the gateway caps the public lists for every request, and
        # internal callers of this validator send longer lists that must keep working.
        selected = _people_id_count(people) + sum(
            len(filters[k]) for k in SCOPE_FILTER_KEYS if isinstance(filters.get(k), list)
        )
        if selected > MAX_FILTER_IDS:
            raise ValueError(f"filters: at most {MAX_FILTER_IDS} ids may be selected in one request")
        filters[PEOPLE_FILTER_KEY] = people
    return filters
