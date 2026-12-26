from __future__ import annotations

import asyncio
import contextlib
import time
from enum import Enum
from typing import TYPE_CHECKING, Any

import httpx

from app.connectors.sources.atlassian.jira.enrichment.field_registry import (
    CUSTOM_FIELD_SCHEMAS,
    SKIPPED_CUSTOM_SCHEMAS,
)
from app.connectors.sources.atlassian.jira.enrichment.site_fields import (
    forget_site_fields,
    remember_site_fields,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.sources.client.http.address_guard import AddressNotAllowedError
from app.sources.external.jira.jira import JiraDataSource
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from app.sources.client.http.http_response import HTTPResponse

logger = create_logger("jira_field_discovery")

# connector_id -> (monotonic time stored, ids). Entries expire so renamed or
# recreated fields are picked up without a restart.
_discovery_cache: dict[str, tuple[float, dict[str, list[str]]]] = {}
DISCOVERY_TTL_S = 24 * 3600.0
#: How long reading a list takes at most, the account check included.
READ_LIMIT_S = 30.0
#: How long a confirmed account answers for a check that is slow.
ACCOUNT_REMEMBERED_S = 600.0
# The time stored with a list whose account was not confirmed: older than any.
_UNCONFIRMED = float("-inf")
# connector_id -> when Jira last confirmed its account, with the credentials now in use
_confirmed_at: dict[str, float] = {}
# connector_id -> how many times its credentials have changed.
_sign_ins: dict[str, int] = {}


def sign_in_of(connector_id: str) -> int:
    """Which credentials the connector now uses. Two answers judge one another only when this is the same before the
    first call and after the last: Cloud answers an expired token as an anonymous visitor, and a new token may arrive
    between them."""
    return _sign_ins.get(connector_id, 0)


def note_new_credentials(connector_id: str) -> None:
    """Called with the client's token already replaced and nothing awaited in between."""
    _sign_ins[connector_id] = sign_in_of(connector_id) + 1
    _confirmed_at.pop(connector_id, None)


def _field_schema_custom(field_def: dict[str, Any]) -> str | None:
    schema = field_def.get("schema") or {}
    custom = schema.get("custom")
    return str(custom) if custom else None


def _matches_schema_rule(field_def: dict[str, Any], rule: str | dict[str, Any]) -> bool:
    if isinstance(rule, str):
        return _field_schema_custom(field_def) == rule
    schema_custom = rule.get("schema")
    if _field_schema_custom(field_def) != schema_custom:
        return False
    name_in = rule.get("name_in")
    if name_in:
        name = field_def.get("name") or field_def.get("untranslatedName") or ""
        return name in name_in
    return True


def _parse_fields_response(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [f for f in payload if isinstance(f, dict)]
    return []


class FieldListNotRead(Exception):
    """Jira answered, but not with this site's field list for the connector's account."""


class Account(Enum):
    """Whose answer it is. Cloud answers an expired or revoked token as an anonymous visitor: every private issue looks
    gone, and the field list holds only what public projects use."""

    CONFIRMED = "confirmed"
    SIGNED_OUT = "signed out"
    UNKNOWN = "unknown"


def _account_of(response: HTTPResponse) -> Account:
    """The account an answer names itself: Cloud its id in ``X-AAccountId``, Data Center the name, or ``anonymous``, in
    ``X-AUSERNAME``. A proxy may drop either."""
    headers = response.headers
    named = [headers.get(name) for name in ("x-aaccountid", "x-ausername")] if isinstance(headers, dict) else []
    named = [value.strip().lower() for value in named if isinstance(value, str) and value.strip()]
    if not named:
        return Account.UNKNOWN
    return Account.SIGNED_OUT if "anonymous" in named else Account.CONFIRMED


class Answer:
    """The answer to one request, made just before it is sent. Every answer of Jira is noted here, so that one that is
    signed out always ends an earlier confirmation; one to credentials since replaced says nothing of the new ones."""

    def __init__(self, connector_id: str) -> None:
        self.connector_id, self.signed_in = connector_id, sign_in_of(connector_id)
        self.account = Account.UNKNOWN

    def is_current(self) -> bool:
        return sign_in_of(self.connector_id) == self.signed_in

    def note(self, account: Account) -> None:
        self.account = account
        if account is Account.CONFIRMED and self.is_current():
            _confirmed_at[self.connector_id] = time.monotonic()
        elif account is Account.SIGNED_OUT and self.is_current():
            _confirmed_at.pop(self.connector_id, None)

    def __call__(self, response: HTTPResponse) -> None:
        self.note(_account_of(response))


async def check_account(data_source: JiraDataSource, *, is_cloud: bool, connector_id: str) -> Account:
    """Ask Jira whose account the connector uses. Only a 401 says it is signed out: a site can refuse this read to an
    account that is not, or leave it unanswered. An answer to credentials since replaced says nothing."""
    answer = Answer(connector_id)
    try:
        async with asyncio.timeout(READ_LIMIT_S):
            response = await (data_source.get_current_user() if is_cloud else data_source.get_current_user_v2())
        account = Account.UNKNOWN
        if response.status == HttpStatusCode.UNAUTHORIZED.value:
            # A live token without the scope for this read also gets a 401.
            account = Account.CONFIRMED if "scope" in response.text().lower() else Account.SIGNED_OUT
        elif response.status == HttpStatusCode.OK.value:
            profile = response.json()
            if isinstance(profile, dict) and any(profile.get(k) for k in ("accountId", "key", "name")):
                account = Account.CONFIRMED
        if account is Account.UNKNOWN:
            account = _account_of(response)
    except Exception as exc:
        logger.warning("Could not ask Jira which account the connector uses: %s", exc or type(exc).__name__)
        return Account.UNKNOWN
    answer.note(account)
    return account if answer.is_current() else Account.UNKNOWN


def account_confirmed_lately(connector_id: str) -> bool:
    return time.monotonic() - _confirmed_at.get(connector_id, float("-inf")) < ACCOUNT_REMEMBERED_S


async def _read_field_list(
    data_source: JiraDataSource, *, is_cloud: bool, connector_id: str,
) -> tuple[list[dict[str, Any]], Account]:
    """The site's fields and whose answer they are, asked of ``GET /myself`` when the answer does not say. Raises when the
    credentials were replaced meanwhile: the list is then the old ones', and nothing of it is kept."""
    answer = Answer(connector_id)
    deadline = asyncio.get_running_loop().time() + READ_LIMIT_S
    async with asyncio.timeout_at(deadline):
        response = await (data_source.get_fields() if is_cloud else data_source.get_fields_v2())
    answer(response)
    if response.status != HttpStatusCode.OK.value:
        raise FieldListNotRead(f"HTTP {response.status}")
    fields_list = _parse_fields_response(response.json())
    if not fields_list:
        raise FieldListNotRead("no fields in the answer")
    account = answer.account
    if account is Account.UNKNOWN and answer.is_current():
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(deadline):
                account = await check_account(data_source, is_cloud=is_cloud, connector_id=connector_id)
    if not answer.is_current():
        raise FieldListNotRead("the connector signed in again meanwhile")
    if account is Account.SIGNED_OUT:
        if list_is_unconfirmed(connector_id):  # then it was read signed out as well
            _discovery_cache.pop(connector_id, None)
            forget_site_fields(connector_id)
        raise FieldListNotRead("the connector is signed out")
    return fields_list, account


def known_field_ids(connector_id: str) -> dict[str, list[str]] | None:
    """The ids from the last list kept, however old; None when there is none."""
    cached = _discovery_cache.get(connector_id)
    return cached[1] if cached is not None else None


def list_is_fresh(connector_id: str) -> bool:
    cached = _discovery_cache.get(connector_id)
    return cached is not None and time.monotonic() - cached[0] < DISCOVERY_TTL_S


def list_is_unconfirmed(connector_id: str) -> bool:
    """Whether the list known may be an anonymous visitor's, and so incomplete."""
    return _discovery_cache.get(connector_id, (0.0,))[0] == _UNCONFIRMED


async def discover_custom_field_ids(
    data_source: JiraDataSource,
    *,
    is_cloud: bool,
    connector_id: str,
) -> dict[str, list[str]]:
    """Map CUSTOM_FIELD_SCHEMAS keys to every matching ``customfield_XXXXX`` id for this connector.

    ``filled_field_ids`` picks the one an issue fills. A list from a confirmed account is kept for a day, and used until a
    newer one is read. One from an account that could not be confirmed is kept only while there is no other, and is due
    at once. One read signed out is never kept."""
    cached = _discovery_cache.get(connector_id)
    if cached is not None and list_is_fresh(connector_id):
        return cached[1]

    try:
        fields_list, account = await _read_field_list(data_source, is_cloud=is_cloud, connector_id=connector_id)
    except AddressNotAllowedError:
        raise
    except Exception as exc:
        if cached is None and isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            raise  # Jira is not answering, and a search would wait as long again
        logger.warning("Jira field discovery failed for connector %s: %s", connector_id, exc or type(exc).__name__)
        # Keep the stale mapping (timestamp untouched, so the next call retries).
        return known_field_ids(connector_id) or {}

    discovered = custom_field_ids_by_key(fields_list)

    if account is Account.CONFIRMED or cached is None or list_is_unconfirmed(connector_id):
        stored = time.monotonic() if account is Account.CONFIRMED else _UNCONFIRMED
        remember_site_fields(connector_id, fields_list)  # first: if it raises, the list is not kept and is read again
        _discovery_cache[connector_id] = (stored, discovered)
    return discovered


def custom_field_ids_by_key(
    fields_list: list[dict[str, Any]],
    keys: tuple[str, ...] | None = None,
) -> dict[str, list[str]]:
    """Every field matching each CUSTOM_FIELD_SCHEMAS key, in the order Jira lists them.

    A site can have more than one match (Story Points on company-managed projects
    and Story point estimate on team-managed ones), and an issue fills only one.
    """
    found: dict[str, list[str]] = {}
    for registry_key, rules in CUSTOM_FIELD_SCHEMAS.items():
        if keys is not None and registry_key not in keys:
            continue
        rule_list = rules if isinstance(rules, list) else [rules]
        for field_def in fields_list:
            if not isinstance(field_def, dict):
                continue
            schema_custom = _field_schema_custom(field_def)
            if not schema_custom or schema_custom in SKIPPED_CUSTOM_SCHEMAS:
                continue
            if any(_matches_schema_rule(field_def, rule) for rule in rule_list):
                field_id = field_def.get("id") or field_def.get("key")
                if field_id and str(field_id) not in found.get(registry_key, []):
                    found.setdefault(registry_key, []).append(str(field_id))
    return found


def filled_field_ids(issue: dict[str, Any], field_ids: dict[str, list[str]]) -> dict[str, str]:
    """For each registry key, the first of its fields that this issue fills, else the first.

    A site can have two fields of one name, one of them never used."""
    values = issue.get("fields") or {}
    return {
        key: next((i for i in ids if values.get(i) not in (None, "", [])), ids[0])
        for key, ids in field_ids.items() if ids
    }
