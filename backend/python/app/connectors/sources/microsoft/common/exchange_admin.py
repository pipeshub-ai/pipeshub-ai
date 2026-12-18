"""Exchange Online reads that Microsoft Graph does not offer: which mailboxes are shared, who has Full Access, and
who may read each mail folder.

Graph has no API for mailbox permissions. Exchange Online PowerShell (V3) reads them through this REST endpoint,
with an app-only token for ``outlook.office365.com`` that carries the ``Exchange.ManageAsApp`` application
permission, given to an app that also holds an Exchange read role (Global Reader is enough). The same client
secret as the Graph sign-in works for it.
"""

import base64
import json
import uuid
from dataclasses import dataclass
from typing import Any, cast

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
# The connector's policy retries nothing itself (the Graph SDK retries Graph calls); these calls bypass that SDK.
_MAX_RETRIES = 3
_SYSTEM_PRINCIPALS = ("NT AUTHORITY\\", "S-1-")  # SELF, SYSTEM, and unresolved SIDs of deleted accounts
_GROUP_TYPES = frozenset({
    "MailUniversalSecurityGroup", "MailUniversalDistributionGroup", "MailNonUniversalGroup",
    "GroupMailbox", "RoleGroup",
})


# The folder rights that decide whether a person can read a folder's mail in Outlook, by role
# (Add-MailboxFolderPermission). Every role that includes ReadItems also includes FolderVisible. A role or right
# not listed here, such as None, AvailabilityOnly or LimitedDetails, gives neither.
READ_ITEMS = "ReadItems"
FOLDER_VISIBLE = "FolderVisible"
_ROLE_RIGHTS = {
    **dict.fromkeys(
        ("Owner", "PublishingEditor", "Editor", "PublishingAuthor", "Author", "NonEditingAuthor", "Reviewer"),
        frozenset({READ_ITEMS, FOLDER_VISIBLE}),
    ),
    "Contributor": frozenset({FOLDER_VISIBLE}),
    FOLDER_VISIBLE: frozenset({FOLDER_VISIBLE}),
    READ_ITEMS: frozenset({READ_ITEMS}),
}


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
class ExchangeFolder:
    """One folder of a mailbox. ``entry_id`` is the folder's MAPI entry id, which Graph translates its own folder
    ids to; ``store_id`` names the folder to the folder cmdlets."""
    store_id: str
    entry_id: bytes
    parent_entry_id: bytes | None
    folder_type: str


@dataclass(frozen=True)
class FullAccess:
    """Who holds Full Access to one mailbox. A Deny entry wins over an allow, as in Exchange. ``unresolved_denied``
    names the Deny entries on someone who is not an Exchange recipient (an account with no mailbox)."""
    allowed: tuple[Trustee, ...]
    denied: tuple[Trustee, ...]
    unresolved_denied: tuple[str, ...] = ()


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


def folder_rights(entry: dict) -> frozenset[str]:
    """Which of ReadItems and FolderVisible a ``Get-MailboxFolderPermission`` entry gives."""
    return frozenset().union(*(_ROLE_RIGHTS.get(right, frozenset()) for right in _rights(entry)))


def store_entry_id(store_id: str) -> bytes:
    """The MAPI entry id inside an Exchange folder StoreId: a length byte, the entry id, then a folder-type byte."""
    raw = base64.b64decode(store_id)
    if not raw or len(raw) < 1 + raw[0]:
        raise ExchangeAdminError("a folder id is not an Exchange StoreId")
    return raw[1:1 + raw[0]]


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


class _WithRetries:
    """``policy`` with its own retry count: its rate limit, backoff gate and shared budget are the same objects."""

    def __init__(self, policy: ResiliencePolicy, max_retries: int) -> None:
        self._policy = policy
        self.max_retries = max_retries

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._policy, name)


class ExchangeAdminClient:
    """Read-only Exchange Online cmdlets over REST, signed in with the connector's own Microsoft credential."""

    def __init__(self, credential: Any, tenant_id: str, resilience: ResiliencePolicy | None = None) -> None:  # noqa: ANN401
        self._credential = credential  # an azure-identity async credential
        self._tenant_id = tenant_id
        if resilience is not None and resilience.max_retries < _MAX_RETRIES:
            resilience = cast(ResiliencePolicy, _WithRetries(resilience, _MAX_RETRIES))
        self._resilience = resilience
        self._http: httpx.AsyncClient | None = None
        self._connection_id = str(uuid.uuid4())
        self._recipients: dict[str, dict | None] = {}
        self._display_names: dict[str, Trustee | None] = {}  # folder permission entries, by display name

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

    async def _recipient_row(self, identity: str) -> dict | None:
        """Exchange's recipient for an identity, or None when Exchange does not have it."""
        if identity not in self._recipients:
            try:
                rows = await self._invoke("Get-Recipient", Identity=identity)
            except ExchangeAdminError as e:
                if e.status != 404:
                    raise
                rows = []
            if len(rows) > 1:
                raise ExchangeAdminError("Get-Recipient: an identity in a mailbox permission names several recipients")
            self._recipients[identity] = rows[0] if rows else None
        return self._recipients[identity]

    async def _recipient(self, identity: str) -> Trustee | None:
        """The Entra account or group an Exchange identity names, or None when it has none."""
        row = await self._recipient_row(identity) or {}
        object_id = row.get("ExternalDirectoryObjectId")
        return Trustee(object_id, row.get("RecipientTypeDetails") in _GROUP_TYPES) if object_id else None

    async def full_access(self, mailbox_id: str) -> FullAccess:
        """The people and groups with Full Access to a mailbox, by its account's Entra id. A grant to an identity
        Exchange does not have is left out. A Deny on someone Exchange does not have is returned by name, for the
        caller to match; a Deny on a recipient with no Entra account raises: who it shuts out cannot be told."""
        allowed, denied = full_access_entries(await self._invoke("Get-MailboxPermission", Identity=mailbox_id))
        resolved_allowed = [t for t in [await self._recipient(i) for i in allowed] if t]
        resolved_denied, unresolved_denied = [], []
        for identity in denied:
            trustee = await self._recipient(identity)
            if trustee:
                resolved_denied.append(trustee)
            elif await self._recipient_row(identity) is not None:
                raise ExchangeAdminError("Get-MailboxPermission: a Full Access Deny names a recipient with no Entra account")
            else:
                unresolved_denied.append(identity)
        return FullAccess(tuple(resolved_allowed), tuple(resolved_denied), tuple(unresolved_denied))

    async def user_mailbox_ids(self) -> set[str]:
        """The Entra ids of the people who have a mailbox: only they can open another person's mail in Outlook."""
        rows = await self._invoke("Get-Mailbox", RecipientTypeDetails="UserMailbox", ResultSize="Unlimited")
        return {row["ExternalDirectoryObjectId"] for row in rows if row.get("ExternalDirectoryObjectId")}

    async def folders(self, mailbox_id: str) -> dict[bytes, ExchangeFolder]:
        """Every folder of a mailbox's own folder tree (the archive is not in it), by entry id."""
        folders = {}
        for row in await self._invoke(
            "Get-MailboxFolderStatistics", Identity=mailbox_id, FolderScope="All", ResultSize="Unlimited",
        ):
            store_id = row.get("FolderId")
            if not store_id:
                continue
            parent = row.get("ParentFolderId")
            folder = ExchangeFolder(
                store_id, store_entry_id(store_id), store_entry_id(parent) if parent else None, row.get("FolderType") or "",
            )
            folders[folder.entry_id] = folder
        return folders

    async def folder_permissions(self, mailbox_id: str, folder: ExchangeFolder) -> list[tuple[str, frozenset[str]]]:
        """Each entry on a folder's permission list, as (who, rights). Who is "Default", "Anonymous", a recipient's
        display name, or a deleted account's SID. Every folder lists Default, so an empty answer raises."""
        rows = await self._invoke("Get-MailboxFolderPermission", Identity=f"{mailbox_id}:{folder.store_id}")
        if not rows:
            raise ExchangeAdminError("Get-MailboxFolderPermission: a folder came back with no permission entries")
        return [(str(row.get("User") or ""), folder_rights(row)) for row in rows]

    async def folder_principal(self, name: str) -> Trustee | None:
        """The account or group a folder permission entry names, or None when it cannot be told who it is. The entry
        gives a display name, which Exchange does not keep unique, so it is looked up by display name (an Identity
        lookup matches names and aliases, and could find someone else) and trusted only when one recipient has it."""
        if name not in self._display_names:
            quoted = name.replace("'", "''")
            rows = await self._invoke("Get-Recipient", Filter=f"DisplayName -eq '{quoted}'", ResultSize="Unlimited")
            row = rows[0] if len(rows) == 1 and rows[0].get("DisplayName") == name else {}
            object_id = row.get("ExternalDirectoryObjectId")
            self._display_names[name] = Trustee(object_id, row.get("RecipientTypeDetails") in _GROUP_TYPES) if object_id else None
        return self._display_names[name]

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None
