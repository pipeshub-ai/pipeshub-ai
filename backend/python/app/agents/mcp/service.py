"""Shared MCP data-access helpers — etcd instance/credential resolution.

Extracted from `api/routes/mcp_servers.py` (Phase 1 duplicated these as module-private
`_`-prefixed helpers). Pure data-access, no FastAPI dependency, so this module can be
imported by the agent-loop runtime (query service) and the connectors-service routes
without pulling in HTTP framework concerns.

Single shared implementation of "which credential record actually backs an instance for
a given caller" — used by routes, the agent-loop's `MCPAccessResolver`/`MCPToolProvider`,
and (via `get_authenticated_mcp_servers`) the assistant/placeholder agent's auto-attach path.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

from app.agents.constants.mcp_server_constants import (
    get_mcp_credentials_path,
    get_mcp_credentials_prefix,
    get_mcp_instance_path,
    get_mcp_instances_prefix,
    get_mcp_oauth_client_config_path,
    get_mcp_org_user_instances_prefix,
    get_mcp_user_instance_path,
    get_mcp_user_instances_prefix,
)
from app.agents.credential_target import (
    FINGERPRINT_FIELD,
    fingerprint,
    judge,
    normalise_url,
    purge_if_refused,
    stamp_if_unstamped,
)
from app.agents.mcp.models import MCPAuthMode, MCPServerConfig, MCPServerTemplate
from app.agents.mcp.naming import (
    assign_namespaces,
    build_namespaced_tool_name,
    namespace_key,
)
from app.agents.mcp.registry import get_mcp_registry
from app.agents.mcp.runner_fields import DECLARED_EGRESS_HOSTS, runner_fields
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.core.org_context import org_of
from app.services.featureflag.platform_settings import is_mcp_enabled
from app.utils.concurrency import gather_with_concurrency
from app.utils.encryption.encryption_service import SecretUnavailable
from harness_core.refusals import HarnessRefusal

logger = logging.getLogger(__name__)

__all__ = [
    "MCPInstancesUnavailable",
    "SCOPE_ORG",
    "SCOPE_PERSONAL",
    "belongs_to_org",
    "instance_record_path",
    "instance_scope",
    "is_personal",
    "load_org_instances",
    "load_user_instances",
    "load_visible_instances",
    "load_personal_instances_for_admin",
    "get_instance",
    "find_personal_instance_for_admin",
    "SHARED_CREDENTIAL_OWNER",
    "SHARED_CREDENTIAL_SLOT_MARKER",
    "adopt_legacy_shared_credential",
    "credential_owner_id",
    "legacy_shared_credential",
    "resolve_effective_user_auth",
    "uses_shared_credential",
    "catalog_template",
    "instance_config_from_dict",
    "template_connection_fields",
    "credentials_to_discovery_dict",
    "is_effective_auth_authenticated",
    "get_authenticated_mcp_servers",
    "server_namespace",
    "mcp_tool_full_name",
    "is_mcp_enabled",
]


# ---------------------------------------------------------------------------
# Instance storage
# ---------------------------------------------------------------------------


class MCPInstancesUnavailable(HarnessRefusal, ConfigStoreUnavailable):
    """The instance store could not be read: the org's MCP servers are unknown, not absent (CPD-7 FB-3). An empty
    list here made a config-store outage look like "no MCP servers": their tools vanished from runs unannounced.
    A ``ConfigStoreUnavailable`` too, so a route that does not name it answers 503."""

    reason_code = "mcp_instances_unavailable"
    http_status = 503

    def __init__(self, message: str) -> None:
        ConfigStoreUnavailable.__init__(self, get_mcp_instances_prefix(), read=True)
        self.message = message

    def __str__(self) -> str:
        return self.message


SCOPE_ORG = "org"
SCOPE_PERSONAL = "personal"


def belongs_to_org(instance: dict[str, Any], org_id: Optional[str]) -> bool:
    """Instance keys carry no org, so every read must compare the record's own `orgId`.
    A record without one fails closed — every create path sets it."""
    return bool(org_id) and instance.get("orgId") == org_id


def instance_scope(instance: dict[str, Any]) -> str:
    """`personal` for a user's own instance; anything else — including records saved
    before scopes existed — is an org-wide instance."""
    return SCOPE_PERSONAL if instance.get("scope") == SCOPE_PERSONAL else SCOPE_ORG


def is_personal(instance: dict[str, Any]) -> bool:
    return instance_scope(instance) == SCOPE_PERSONAL


def instance_record_path(instance: dict[str, Any]) -> str:
    if is_personal(instance):
        return get_mcp_user_instance_path(instance["orgId"], instance["createdBy"], instance["_id"])
    return get_mcp_instance_path(instance["_id"])


def _owned_by(instance: dict[str, Any], user_id: Optional[str]) -> bool:
    return bool(user_id) and instance.get("createdBy") == user_id


# Records read at once when listing a directory of instances.
_PREFIX_READ_CONCURRENCY = 16


# `strict` raises a failed read instead of leaving the record out: a check that must see every
# record (no two servers share a name) can't pass on a partial list.
async def _load_instance_key(
    config_service: ConfigurationService, key: str, failures: Optional[list[Exception]] = None, *,
    strict: bool = False, skip_unreadable: bool = False,
) -> Optional[dict[str, Any]]:
    try:
        data = await config_service.get_config(key, default=None, use_cache=False, raise_on_error=True)
    except SecretUnavailable:
        # Stored but unreadable: the list must not quietly lose the instance. Only a removal of what is readable
        # (the owner was deleted) skips it; it deals with the unreadable keys itself.
        if skip_unreadable:
            logger.warning(f"Skipping the unreadable MCP instance at {key}")
            return None
        raise
    except ConfigStoreUnavailable as e:
        if strict:
            raise
        raise MCPInstancesUnavailable("The MCP instances could not be read: the store is unavailable") from e
    except Exception as e:
        if strict:
            raise
        logger.warning(f"Failed to load MCP instance at {key}: {e}")
        if failures is not None:
            failures.append(e)
        return None
    return data if isinstance(data, dict) else None


async def _load_prefix(
    config_service: ConfigurationService, prefix: str, *, strict: bool = False, skip_unreadable: bool = False,
) -> list[dict[str, Any]]:
    """Raises ``MCPInstancesUnavailable`` when the store cannot be listed, or when it lists instances none of
    which can be read; one unreadable record among readable ones is skipped. A store outage raises it
    for a record too; a record stored but undecryptable raises as itself, unless ``skip_unreadable``. ``strict`` raises the store's own error for either
    instead."""
    try:
        keys = await config_service.list_keys_in_directory(prefix)
    except SecretUnavailable:
        raise
    except Exception as e:
        if strict:
            raise
        # An outage is never "no instances". Callers that must carry on regardless (background cleanup) catch this
        # themselves; see app/agents/mcp/lifecycle.py and the Kafka/agent-delete handlers that log it.
        logger.error(f"Failed to list MCP instance keys under {prefix}: {e}", exc_info=True)
        raise MCPInstancesUnavailable(f"MCP instances could not be listed: {type(e).__name__}") from e
    failures: list[Exception] = []
    records = await gather_with_concurrency(
        _PREFIX_READ_CONCURRENCY,
        *[
            _load_instance_key(config_service, key, failures, strict=strict, skip_unreadable=skip_unreadable)
            for key in keys
        ],
    )
    loaded = [record for record in records if record is not None]
    if failures and not loaded:
        raise MCPInstancesUnavailable(f"No MCP instance could be read: {type(failures[0]).__name__}") from failures[0]
    return loaded


async def load_org_instances(
    config_service: ConfigurationService, org_id: str, *, strict: bool = False, skip_unreadable: bool = False,
) -> list[dict[str, Any]]:
    """Every org-wide MCP instance of `org_id` (no secrets)."""
    records = await _load_prefix(
        config_service, get_mcp_instances_prefix(), strict=strict, skip_unreadable=skip_unreadable,
    )
    return [r for r in records if belongs_to_org(r, org_id) and not is_personal(r)]



async def load_user_instances(
    config_service: ConfigurationService, org_id: str, user_id: str, *, strict: bool = False,
    skip_unreadable: bool = False,
) -> list[dict[str, Any]]:
    """`user_id`'s own personal instances. Stored under the user, so this reads only theirs."""
    records = await _load_prefix(
        config_service, get_mcp_user_instances_prefix(org_id, user_id), strict=strict,
        skip_unreadable=skip_unreadable,
    )
    return [r for r in records if belongs_to_org(r, org_id) and is_personal(r) and _owned_by(r, user_id)]


async def load_visible_instances(
    config_service: ConfigurationService, org_id: str, user_id: Optional[str], *, strict: bool = False,
) -> list[dict[str, Any]]:
    """What `user_id` may see and use: the org's instances plus their own personal ones."""
    if not user_id:
        return await load_org_instances(config_service, org_id, strict=strict)
    org_instances, own = await asyncio.gather(
        load_org_instances(config_service, org_id, strict=strict),
        load_user_instances(config_service, org_id, user_id, strict=strict),
    )
    return [*org_instances, *own]


# A person's id has the shape of a MongoDB ObjectId in either document store (`newObjectId`);
# an agent's own credential is keyed by its UUID, and the shared slot by `_shared`.
_PERSON_ID = re.compile(r"[0-9a-f]{24}")


async def count_signed_in_people(config_service: ConfigurationService) -> dict[str, int]:
    """How many people keep their own sign-in, per instance id. Never says who.

    One listing for every instance: a listing costs as much as the store's whole keyspace on
    Redis, so one per instance made the count slower with every server an org added.
    """
    marker = get_mcp_credentials_prefix()
    try:
        keys = await config_service.list_keys_in_directory(marker)
    except Exception as e:
        logger.warning(f"Failed to list MCP credential keys: {e}")
        return {}
    owners: dict[str, set[str]] = {}
    for key in keys:
        if marker not in key:
            continue
        parts = key.split(marker, 1)[1].split("/")
        # One owner can have several keys (the credential, its OAuth tokens, a registered client).
        if len(parts) >= 2 and _PERSON_ID.fullmatch(parts[1]):
            owners.setdefault(parts[0], set()).add(parts[1])
    return {instance_id: len(people) for instance_id, people in owners.items()}


async def popular_org_servers(
    config_service: ConfigurationService, visible: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Of the `visible` instances, the org's servers that people signed in to, most used first,
    with how many people."""
    instances = [i for i in visible if not is_personal(i)]
    counts = await count_signed_in_people(config_service) if instances else {}
    rows = [
        {"instanceId": i["_id"], "typeId": i.get("typeId"), "name": i.get("name") or "", "people": counts.get(i["_id"], 0)}
        for i in instances
        if counts.get(i["_id"], 0) > 0
    ]
    rows.sort(key=lambda r: (-r["people"], r["name"].casefold()))
    return rows


async def load_personal_instances_for_admin(
    config_service: ConfigurationService, org_id: str, *, skip_unreadable: bool = False,
) -> list[dict[str, Any]]:
    """Every user's personal instances in `org_id`, for org-wide work: cleanup when the org goes,
    and checks that span users (an agent shared with others mustn't use one)."""
    records = await _load_prefix(
        config_service, get_mcp_org_user_instances_prefix(org_id), skip_unreadable=skip_unreadable,
    )
    return [r for r in records if belongs_to_org(r, org_id) and is_personal(r)]


async def get_instance(
    instance_id: str, config_service: ConfigurationService, org_id: str, user_id: Optional[str] = None,
    *, raise_on_error: bool = False,
) -> Optional[dict[str, Any]]:
    """The instance `user_id` can see: an org instance, or their own personal one. None when
    it doesn't exist, belongs to another org, or is someone else's personal instance."""
    strict = {"raise_on_error": True} if raise_on_error else {}  # passed only when set, as get_config's callers do
    data = await config_service.get_config(get_mcp_instance_path(instance_id), default=None, use_cache=False, **strict)
    if isinstance(data, dict) and belongs_to_org(data, org_id) and not is_personal(data):
        return data
    if not user_id:
        return None
    data = await config_service.get_config(
        get_mcp_user_instance_path(org_id, user_id, instance_id), default=None, use_cache=False, **strict,
    )
    if isinstance(data, dict) and belongs_to_org(data, org_id) and is_personal(data) and _owned_by(data, user_id):
        return data
    return None


async def find_personal_instance_for_admin(
    instance_id: str, config_service: ConfigurationService, org_id: str, *, raise_on_error: bool = False,
) -> Optional[dict[str, Any]]:
    """Any user's personal instance by id, for administrators and for checks that must see
    every user's. `raise_on_error` makes a store failure raise rather than read as "none", for
    a caller that would otherwise let something through on it."""
    prefix = get_mcp_org_user_instances_prefix(org_id)
    try:
        keys = await config_service.list_keys_in_directory(prefix)
    except Exception as e:
        logger.error(f"Failed to list MCP instance keys under {prefix}: {e}", exc_info=True)
        if raise_on_error:
            raise
        return None
    for key in keys:
        if not key.endswith(f"/{instance_id}"):
            continue
        if raise_on_error:
            data = await config_service.get_config(key, default=None, use_cache=False, raise_on_error=True)
            record = data if isinstance(data, dict) else None
        else:
            record = await _load_instance_key(config_service, key)
        if record and record.get("_id") == instance_id and belongs_to_org(record, org_id) and is_personal(record):
            return record
    return None


# ---------------------------------------------------------------------------
# Effective auth resolution (shared by discovery + routes + agent-loop runtime)
# ---------------------------------------------------------------------------


def uses_shared_credential(instance: dict[str, Any]) -> bool:
    """`useAdminAuth` only applies to api_token/headers — OAuth is always per-caller."""
    return bool(instance.get("useAdminAuth")) and instance.get("authMode") in (
        MCPAuthMode.API_TOKEN.value, MCPAuthMode.HEADERS.value,
    )


# The owner id of an instance's one shared admin credential. Not a user id or agent key, so the
# shared credential can never be someone's personal one.
SHARED_CREDENTIAL_OWNER = "_shared"
# Set on records saved since the shared credential got its own slot. Older shared records kept
# it at the creator's credential path; see `adopt_legacy_shared_credential`.
SHARED_CREDENTIAL_SLOT_MARKER = "sharedCredentialSlot"


def credential_owner_id(instance: dict[str, Any], caller_id: str) -> str:
    """Whose credential record backs `instance` for `caller_id`: the instance's shared slot
    for a shared admin credential, otherwise the caller's own. Reads and writes must both use
    this, or a shared credential is saved where nobody reads it."""
    if uses_shared_credential(instance):
        return SHARED_CREDENTIAL_OWNER
    return caller_id


async def _load_credential(
    instance: dict[str, Any], owner_id: str, config_service: ConfigurationService, *, raise_on_error: bool = False,
) -> Optional[dict[str, Any]]:
    """`owner_id`'s credential record for `instance`; with CONTROL_PLANE_CREDENTIALS on, through its binding
    (CPD-8), where a revoked binding is final: no record."""
    from app.harness.credentials.read_through import credentials_switch_on

    if not credentials_switch_on():
        record = await config_service.get_config(
            get_mcp_credentials_path(instance.get("_id"), owner_id), default=None, use_cache=False, raise_on_error=True,
        )
        return record if isinstance(record, dict) else None
    from app.harness.credentials.legacy_records import legacy_records
    from harness_core.credentials.errors import CredentialRevoked

    try:
        return await legacy_records(config_service).load(
            "mcp", org_of(instance) or "", instance.get("_id"), owner_id, raise_on_error=True,
        )
    except CredentialRevoked:
        return None


async def legacy_shared_credential(
    instance: dict[str, Any], config_service: ConfigurationService, *, raise_on_error: bool = False,
) -> Optional[dict[str, Any]]:
    """A shared credential saved before it had its own slot, still at the creator's credential path; read only."""
    instance_id, creator = instance.get("_id"), instance.get("createdBy")
    if instance.get(SHARED_CREDENTIAL_SLOT_MARKER) or not instance_id or not creator:
        return None
    # The creator's current material: with CONTROL_PLANE_CREDENTIALS on, its binding, not a frozen old path.
    legacy = await _load_credential(instance, creator, config_service, raise_on_error=raise_on_error)
    return legacy if isinstance(legacy, dict) else None


async def adopt_legacy_shared_credential(
    instance: dict[str, Any], config_service: ConfigurationService, *, raise_on_error: bool = False,
) -> Optional[dict[str, Any]]:
    """Move a shared credential saved before it had its own slot (at the creator's credential
    path) into the shared slot, and return it. Moving rather than copying means an admin who
    later disconnects it can't have the old copy found again. A no-op for records saved since
    (they carry the slot marker), so it never adopts anyone's personal credential."""
    legacy = await legacy_shared_credential(instance, config_service, raise_on_error=raise_on_error)
    if legacy is None:
        return None
    instance_id, creator = instance.get("_id"), instance.get("createdBy")
    from app.harness.credentials.legacy_records import legacy_records
    from app.harness.credentials.read_through import credentials_switch_on

    seam, org_id = legacy_records(config_service), org_of(instance) or ""
    adopted = {"done": False}

    def adopt(current: Any) -> Any:  # noqa: ANN401
        # Only into an empty slot: a shared credential saved there meanwhile is newer than the legacy copy.
        adopted["done"] = not isinstance(current, dict)
        return legacy if adopted["done"] else NO_CHANGE

    try:
        if credentials_switch_on():
            if await seam.save("mcp", org_id, instance_id, SHARED_CREDENTIAL_OWNER, legacy, user_id=creator):
                await seam.remove("mcp", org_id, instance_id, creator, user_id=creator)
            return legacy
        shared_path = get_mcp_credentials_path(instance_id, SHARED_CREDENTIAL_OWNER)
        await config_service.update_config(shared_path, adopt)
        if adopted["done"]:
            await seam.remove("mcp", org_id, instance_id, creator, user_id=creator)
        else:
            current = await config_service.get_config(shared_path, default=None, use_cache=False)
            return current if isinstance(current, dict) else legacy
    except Exception as e:
        logger.warning(f"Could not move the legacy shared credential of MCP instance {instance_id}: {e}")
    return legacy


async def resolve_effective_user_auth(
    instance: dict[str, Any],
    user_id: str,
    config_service: ConfigurationService,
    *,
    adopt: bool = True,
    raise_on_error: bool = False,
) -> Optional[dict[str, Any]]:
    """Resolve which credential record actually backs `instance` for `user_id`.

    `adopt=False` reads a legacy shared credential where it is instead of moving it, for a check that must not write.

    - authMode == none: no record needed; returns {} (trivially authenticated).
    - otherwise the record of `credential_owner_id` — the creator's for a shared admin
      credential, else the caller's own (a plain user, or an agentKey for a
      service-account agent — the credential path treats both as opaque owner ids).
    """
    if instance.get("authMode") == MCPAuthMode.NONE.value:
        return {}

    owner_id = credential_owner_id(instance, user_id)
    record = await _load_credential(instance, owner_id, config_service, raise_on_error=raise_on_error)
    if not isinstance(record, dict) and owner_id == SHARED_CREDENTIAL_OWNER:
        if not adopt:
            record = await legacy_shared_credential(instance, config_service, raise_on_error=raise_on_error)
        else:
            record = await adopt_legacy_shared_credential(instance, config_service, raise_on_error=raise_on_error)
    if not isinstance(record, dict):
        return None
    path = get_mcp_credentials_path(instance.get("_id"), owner_id)
    return await _credential_for_current_target(instance, record, path, config_service, settle=adopt)


def effective_connection(instance: dict[str, Any], registry: Optional[Any] = None) -> dict[str, Any]:  # noqa: ANN401
    """Everything that decides where a credential of `instance` goes, as the runtime connects: a catalog server takes its
    launch and OAuth settings from its template, except the URL an administrator supplies (``url_editable``); any other
    instance, and a catalog server whose template is gone, from its own record. The stored copy of a template's fields can
    trail a release, so it does not count when the template decides."""
    type_id = instance.get("typeId")
    if instance.get("isCustom") or not type_id:
        template = None
    else:
        template = registry.get_template(type_id) if registry is not None else catalog_template(type_id)
    if template is None:
        return {field: instance.get(field) for field in _CONNECTION_FIELDS}
    fields = template_connection_fields(template)
    if template.url_editable is True:
        fields["url"] = instance.get("url")
    return {**fields, "authMode": instance.get("authMode")}


# The runner hands a STDIO server's secrets to every host it may reach, so a new declared host is a new target too.
_CONNECTION_FIELDS = (
    "transport", "url", "command", "args", "authMode", "tokenUrl", "authorizationUrl", DECLARED_EGRESS_HOSTS,
)
_URL_FIELDS = ("url", "tokenUrl", "authorizationUrl")


def connection_target(instance: dict[str, Any], registry: Optional[Any] = None) -> list[Any]:  # noqa: ANN401
    """What the credentials of `instance` are tied to, in a form that compares equal when the target is the same: the
    effective server URL, the token and authorization URLs, the transport, the launch command and the auth mode, whatever
    their source (template or administrator). Never the template's identity alone."""
    connection = effective_connection(instance, registry)
    return [normalise_url(connection.get(f)) if f in _URL_FIELDS else (connection.get(f) or None) for f in _CONNECTION_FIELDS]


async def static_oauth_client_id(config_service: ConfigurationService, instance_id: Optional[str]) -> Optional[str]:
    """The client ID of the OAuth app an administrator configured for the instance, if any."""
    if not instance_id:
        return None
    config = await config_service.get_config(get_mcp_oauth_client_config_path(instance_id), default=None, use_cache=False)
    if not isinstance(config, dict) or not config.get("clientId"):
        # An inherited instance has its OAuth app with the org that owns it.
        from app.edition_config import resolve_instance_owner_config_service

        owner_svc = await resolve_instance_owner_config_service(instance_id, config_service)
        if owner_svc is not None and owner_svc is not config_service:
            config = await owner_svc.get_config(get_mcp_oauth_client_config_path(instance_id), default=None, use_cache=False)
    client_id = config.get("clientId") if isinstance(config, dict) else None
    return client_id if isinstance(client_id, str) and client_id else None


async def current_target_fingerprint(instance: dict[str, Any], config_service: ConfigurationService) -> str:
    """The fingerprint to stamp on a credential saved now, and to compare a stored one with: the connection target, plus
    the OAuth client for an OAuth server."""
    client = await static_oauth_client_id(config_service, instance.get("_id")) if instance.get("authMode") == MCPAuthMode.OAUTH.value else None
    return fingerprint(connection_target(instance), client)


async def credential_verdict(
    instance: dict[str, Any], record: dict[str, Any], config_service: ConfigurationService,
) -> tuple[str, str]:
    """``("match" | "adopt" | "refuse", the instance's current fingerprint)`` for a stored credential record."""
    current = await current_target_fingerprint(instance, config_service)
    verdict = judge(
        record.get(FINGERPRINT_FIELD), current,
        target_changed_at=instance.get("targetChangedAt"),
        credential_obtained_at=_obtained_at(record),
    )
    return verdict, current


UNKNOWN = object()  # `instance_record`: the credential does not say which org it is in, so its instance cannot be found


async def instance_record(
    instance_id: str, owner_id: str, org_id: Optional[str], config_service: ConfigurationService,
) -> Optional[dict[str, Any]] | object:
    """The stored instance a credential of `owner_id` belongs to, read directly (no scan): the org instance, else the
    owner's own personal one under `org_id`. None when it does not exist; ``UNKNOWN`` when it is not an org instance and
    `org_id` (the credential's, else the caller's) is not known, so a personal one cannot be looked for."""
    data = await config_service.get_config(get_mcp_instance_path(instance_id), default=None, use_cache=False)
    if isinstance(data, dict):
        return data
    if not org_id:
        return UNKNOWN
    personal = await config_service.get_config(
        get_mcp_user_instance_path(org_id, owner_id, instance_id), default=None, use_cache=False,
    )
    return personal if isinstance(personal, dict) else None


def _obtained_at(record: dict[str, Any]) -> Optional[int]:
    """When the credential was obtained: ``connectedAt``, set by a sign-in and moved by no refresh. ``updatedAt`` is not it:
    a refresh, a strike or a de-authentication writes it too."""
    connected = record.get("connectedAt")
    return connected if isinstance(connected, int) and not isinstance(connected, bool) else None


async def _credential_for_current_target(
    instance: dict[str, Any], record: dict[str, Any], path: str, config_service: ConfigurationService, *, settle: bool = True,
) -> Optional[dict[str, Any]]:
    """`record`, unless it was obtained for another target than the instance's current one: then None (as if absent).
    ``settle=False`` writes nothing. With CONTROL_PLANE_CREDENTIALS on nothing is stamped or purged either: the record is
    a binding's, and writing the old path would only make the binding's copy look stale."""
    from app.harness.credentials.read_through import credentials_switch_on

    settle = settle and not credentials_switch_on()
    verdict, current = await credential_verdict(instance, record, config_service)
    if verdict == "match":
        return record
    if verdict == "adopt":
        if settle:
            await stamp_if_unstamped(config_service, path, current)
        return record
    logger.warning(f"MCP instance {instance.get('_id')}: a stored credential was obtained for another target and is not used")
    if settle:
        await purge_if_refused(config_service, path, current)
    return None


def is_effective_auth_authenticated(effective_auth: Optional[dict[str, Any]]) -> bool:
    """`effective_auth` from `resolve_effective_user_auth` -> whether the instance is
    usable: `{}` (authMode == none) counts as authenticated; a stored record must have
    `isAuthenticated` set."""
    return effective_auth is not None and (effective_auth == {} or bool(effective_auth.get("isAuthenticated")))


def catalog_template(type_id: Optional[str]) -> Optional[MCPServerTemplate]:
    if not type_id:
        return None
    registry = get_mcp_registry()
    registry.auto_discover_templates()
    return registry.get_template(type_id)


def template_connection_fields(template: MCPServerTemplate) -> dict[str, Any]:
    """The stored-record fields a catalog server always takes from its template."""
    return {
        "transport": template.transport.value,
        "command": template.command,
        "args": list(template.args),
        "requiredEnv": list(template.required_env),
        "optionalEnv": list(template.optional_env),
        "url": template.default_url,
        "authorizationUrl": template.authorization_url,
        "tokenUrl": template.token_url,
        "scopes": list(template.default_scopes),
    }


def instance_config_from_dict(instance: dict[str, Any]) -> MCPServerConfig:
    """Build the typed `MCPServerConfig` the discovery/client layer expects, from the stored dict.

    A catalog instance's launch fields come from its template even if the stored record
    says otherwise — records saved before that rule could carry a request-chosen command.

    Uses `.get()` rather than direct indexing for required fields so a malformed/stale etcd
    record surfaces as a normal Pydantic `ValidationError` (missing field) instead of an
    unhandled `KeyError` from this function.
    """
    template = catalog_template(instance.get("typeId"))
    if template:
        launch = template_connection_fields(template)
        locked = ["transport", "command", "args", "requiredEnv", "optionalEnv"]
        if template.url_editable is not True:
            locked.append("url")
        instance = {**instance, **{k: launch[k] for k in locked}}
    runner = runner_fields(instance, template)
    return MCPServerConfig(
        _id=instance.get("_id"),
        org_id=instance.get("orgId"),
        created_by=instance.get("createdBy"),
        name=instance.get("name"),
        type_id=instance.get("typeId"),
        transport=instance.get("transport"),
        auth_mode=instance.get("authMode"),
        use_admin_auth=bool(instance.get("useAdminAuth")),
        description=instance.get("description"),
        command=instance.get("command"),
        args=instance.get("args") or [],
        required_env=instance.get("requiredEnv") or [],
        optional_env=instance.get("optionalEnv") or [],
        egress_hosts=list(runner.egress_hosts),
        runner_image=runner.runner_image,
        url=instance.get("url"),
        header_name=instance.get("headerName"),
        authorization_url=instance.get("authorizationUrl"),
        token_url=instance.get("tokenUrl"),
        scopes=instance.get("scopes") or [],
        is_custom=bool(instance.get("isCustom")),
        scope=instance_scope(instance),
        connect_timeout_seconds=instance.get("connectTimeoutSeconds"),
        call_timeout_seconds=instance.get("callTimeoutSeconds"),
        created_at=instance.get("createdAt") or 0,
        updated_at=instance.get("updatedAt") or 0,
    )


def credentials_to_discovery_dict(auth_mode: str, credential_record: dict[str, Any]) -> dict[str, Any]:
    """Flatten a stored credential record into the shape `discovery.build_auth_env_and_headers` expects."""
    if auth_mode == MCPAuthMode.OAUTH.value:
        tokens = credential_record.get("oauthTokens") or {}
        return {"accessToken": tokens.get("accessToken") or tokens.get("access_token")}
    return credential_record.get("credentials") or {}


# ---------------------------------------------------------------------------
# Assistant / placeholder agent support
# ---------------------------------------------------------------------------


def server_namespace(mcp_server: dict[str, Any]) -> str:
    """The namespace a chat names this server's tools with: the one assigned over the user's
    visible set when the route stamped it, else the untagged key."""
    return mcp_server.get("namespace") or namespace_key(mcp_server.get("typeId"), mcp_server.get("name"))


def mcp_tool_full_name(instance: dict[str, Any], tool_name: str) -> str:
    """The name live discovery gives one of an instance's tools."""
    return build_namespaced_tool_name(server_namespace(instance), tool_name)


async def get_authenticated_mcp_servers(
    owner_id: str,
    config_service: ConfigurationService,
    instances: Optional[list[dict[str, Any]]] = None,
    *,
    org_id: Optional[str] = None,
    resolved: Optional[dict[str, dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Of ``instances``, those `owner_id` (a user, or an agentKey for a service-account agent) has
    completed authentication for — the MCP analog of
    `api/routes/toolsets.py::get_authenticated_toolsets`.

    `resolved`, when given, receives `{instanceId: {"instance", "auth"}}` for every returned
    server (SENSITIVE: holds credentials), so the chat handler needn't read them again.

    Used by the assistant/placeholder agent (`get_assistant_agent` in `api/routes/agent.py`)
    to auto-attach every authenticated MCP server with no graph edges involved. Two
    instances of one type are both returned; `MCPToolProvider` gives the newer one tagged
    tool names for the request.

    ``instances``, when provided, is used as-is (the caller already org-scoped them);
    otherwise `org_id`'s instances are loaded, and with no `org_id` there are none.
    """
    if instances is None:
        if not org_id:
            return []
        try:
            instances = await load_visible_instances(config_service, org_id, owner_id)
        except (SecretUnavailable, ConfigStoreUnavailable, MCPInstancesUnavailable):
            raise
        except Exception as e:
            logger.error(f"Failed to load MCP instances: {e}", exc_info=True)
            return []
    if not instances:
        return []

    async def _auth_for(instance: dict[str, Any]) -> Optional[dict[str, Any]]:
        try:
            return await resolve_effective_user_auth(instance, owner_id, config_service)
        except (SecretUnavailable, ConfigStoreUnavailable):
            raise  # an unreadable or unreachable store is not "not authenticated"
        except Exception as e:
            logger.warning(f"Failed to resolve MCP auth for instance {instance.get('_id')}: {e}")
            return None

    auths = await asyncio.gather(*[_auth_for(instance) for instance in instances])
    # Over every visible instance, as `/my-mcp-servers` names them.
    namespaces = assign_namespaces(instances)
    authenticated: list[dict[str, Any]] = []
    for instance, effective_auth in zip(instances, auths):
        if not is_effective_auth_authenticated(effective_auth):
            continue
        if resolved is not None:
            resolved[instance["_id"]] = {"instance": instance, "auth": effective_auth or {}}
        authenticated.append({
            "instanceId": instance.get("_id"),
            "name": instance.get("name"),
            "typeId": instance.get("typeId"),
            "displayName": instance.get("name"),
            "transport": instance.get("transport"),
            "authMode": instance.get("authMode"),
            "namespace": namespaces[instance["_id"]],
        })

    return authenticated

