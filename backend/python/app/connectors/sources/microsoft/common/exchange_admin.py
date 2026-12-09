"""Exchange Online reads that Microsoft Graph does not offer: which mailboxes are shared, and who has Full Access.

Graph has no API for mailbox permissions. Exchange Online PowerShell (V3) reads them through this REST endpoint,
with an app-only token for ``outlook.office365.com`` that carries the ``Exchange.ManageAsApp`` application
permission, given to an app that also holds an Exchange read role (Global Reader is enough). The same client
secret as the Graph sign-in works for it.
"""

import base64
import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from app.sources.client.http.address_guard import guarded_async_client
from app.sources.client.resilience import ResiliencePolicy

EXCHANGE_SCOPE = "https://outlook.office365.com/.default"
MANAGE_AS_APP_ROLE = "Exchange.ManageAsApp"
# Exchange keeps a paged answer on the server that answered the first page. A follow-up sent with the same
# anchor and connection id reaches it; without them the next page fails with "Expired or Invalid pagination request".
_ANCHOR = "APP:SystemMailbox{{bb558c35-97f1-4cb9-8ff7-d53741dc928c}}@{tenant_id}"
_PAGE_SIZE = 1000
_TIMEOUT_S = 120.0
_SYSTEM_PRINCIPALS = ("NT AUTHORITY\\", "S-1-")  # SELF, SYSTEM, and unresolved SIDs of deleted accounts
_GROUP_TYPES = frozenset({
    "MailUniversalSecurityGroup", "MailUniversalDistributionGroup", "MailNonUniversalGroup",
    "GroupMailbox", "RoleGroup",
})


class ExchangeAdminError(Exception):
    """A failed Exchange read. ``status`` is the HTTP status, when there was an answer."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SharedMailbox:
    object_id: str  # the mailbox account's Entra id, which Graph uses as the user id
    address: str
    name: str


@dataclass(frozen=True)
class Trustee:
    object_id: str
    is_group: bool


@dataclass(frozen=True)
class FullAccess:
    """Who holds Full Access to one mailbox. A Deny entry wins over an allow, as in Exchange."""
    allowed: tuple[Trustee, ...]
    denied: tuple[Trustee, ...]


def token_roles(access_token: str) -> set[str]:
    """The application roles in an access token we were just issued (read only, not verified)."""
    try:
        payload = access_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return set()
    roles = claims.get("roles")
    return set(roles) if isinstance(roles, list) else set()


def _rights(entry: dict) -> set[str]:
    """Exchange answers AccessRights as a list of comma-joined names, e.g. ``["FullAccess, ReadPermission"]``."""
    raw = entry.get("AccessRights") or []
    if isinstance(raw, str):
        raw = [raw]
    return {right.strip() for item in raw for right in str(item).split(",") if right.strip()}


def full_access_entries(entries: list[dict]) -> tuple[list[str], list[str]]:
    """The explicit Full Access entries of ``Get-MailboxPermission``, as (allowed, denied) identities.

    Inherited entries are Exchange's own (admins, servers, and their inherited Deny); system principals and the
    SIDs of deleted accounts name nobody who can be matched.
    """
    allowed: list[str] = []
    denied: list[str] = []
    for entry in entries:
        user = str(entry.get("User") or "")
        if not user or user.startswith(_SYSTEM_PRINCIPALS) or entry.get("IsInherited"):
            continue
        if "FullAccess" not in _rights(entry):
            continue
        (denied if entry.get("Deny") else allowed).append(user)
    return allowed, denied


def _error_reason(response: httpx.Response) -> str:
    """The vendor's error code and exception class, without the message text: it names mailboxes and people."""
    try:
        error = response.json().get("error") or {}
    except ValueError:
        return f"HTTP {response.status_code}"
    code = error.get("code") or ""
    for detail in error.get("details") or []:
        parts = str(detail.get("message") or "").split("|")
        if len(parts) >= 2:
            return f"HTTP {response.status_code} {code} {parts[1].rsplit('.', 1)[-1]}".strip()
    return f"HTTP {response.status_code} {code}".strip()


class ExchangeAdminClient:
    """Read-only Exchange Online cmdlets over REST, signed in with the connector's own Microsoft credential."""

    def __init__(self, credential: Any, tenant_id: str, resilience: ResiliencePolicy | None = None) -> None:  # noqa: ANN401
        self._credential = credential  # an azure-identity async credential
        self._tenant_id = tenant_id
        self._resilience = resilience
        self._http: httpx.AsyncClient | None = None
        self._connection_id = str(uuid.uuid4())
        self._recipients: dict[str, Trustee | None] = {}

    async def _token(self) -> str:
        return (await self._credential.get_token(EXCHANGE_SCOPE)).token

    async def has_app_access(self) -> bool:
        """Whether the app was given ``Exchange.ManageAsApp``: without it, shared mailboxes are not set up."""
        return MANAGE_AS_APP_ROLE in token_roles(await self._token())

    async def _invoke(self, cmdlet: str, **parameters: object) -> list[dict]:
        """Run one cmdlet and return every row, following the pages to the end. Any failed page raises."""
        if self._http is None:
            self._http = guarded_async_client(resilience=self._resilience, timeout=_TIMEOUT_S)
        url: str | None = f"https://outlook.office365.com/adminapi/beta/{self._tenant_id}/InvokeCommand"
        body = {"CmdletInput": {"CmdletName": cmdlet, "Parameters": parameters}}
        rows: list[dict] = []
        while url:
            headers = {
                "Authorization": f"Bearer {await self._token()}",
                "X-AnchorMailbox": _ANCHOR.format(tenant_id=self._tenant_id),
                "connection-id": self._connection_id,
                "Prefer": f"odata.maxpagesize={_PAGE_SIZE}",
            }
            try:
                response = await self._http.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                raise ExchangeAdminError(f"{cmdlet}: {type(e).__name__}") from e
            if not response.is_success:
                raise ExchangeAdminError(f"{cmdlet}: {_error_reason(response)}", response.status_code)
            try:
                page = response.json()
            except ValueError as e:
                raise ExchangeAdminError(f"{cmdlet}: the answer is not JSON") from e
            value = page.get("value")
            if not isinstance(value, list):
                raise ExchangeAdminError(f"{cmdlet}: the answer has no rows")
            rows.extend(value)
            url = page.get("@odata.nextLink")
        return rows

    async def shared_mailboxes(self) -> list[SharedMailbox]:
        rows = await self._invoke("Get-Mailbox", RecipientTypeDetails="SharedMailbox", ResultSize="Unlimited")
        mailboxes = []
        for row in rows:
            object_id, address = row.get("ExternalDirectoryObjectId"), row.get("PrimarySmtpAddress")
            if not object_id or not address:
                # A mailbox with no Entra account cannot be read through Graph.
                continue
            mailboxes.append(SharedMailbox(object_id, address, row.get("DisplayName") or address))
        return mailboxes

    async def _recipient(self, identity: str) -> Trustee | None:
        """The Entra account or group an Exchange identity names, or None when Exchange no longer has it."""
        if identity not in self._recipients:
            try:
                rows = await self._invoke("Get-Recipient", Identity=identity)
            except ExchangeAdminError as e:
                if e.status != 404:
                    raise
                rows = []
            row = rows[0] if len(rows) == 1 else None
            if len(rows) > 1:
                raise ExchangeAdminError("Get-Recipient: an identity in a mailbox permission names several recipients")
            object_id = (row or {}).get("ExternalDirectoryObjectId")
            self._recipients[identity] = (
                Trustee(object_id, (row or {}).get("RecipientTypeDetails") in _GROUP_TYPES) if object_id else None
            )
        return self._recipients[identity]

    async def full_access(self, mailbox: SharedMailbox) -> FullAccess:
        """The people and groups with Full Access to ``mailbox``. A grant to an identity Exchange no longer
        has is left out: it names nobody."""
        allowed, denied = full_access_entries(await self._invoke("Get-MailboxPermission", Identity=mailbox.object_id))
        resolved_allowed = [t for t in [await self._recipient(i) for i in allowed] if t]
        resolved_denied = [t for t in [await self._recipient(i) for i in denied] if t]
        return FullAccess(tuple(resolved_allowed), tuple(resolved_denied))

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None
