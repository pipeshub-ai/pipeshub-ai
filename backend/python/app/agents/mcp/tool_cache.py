"""MCP servers' tool lists, kept between chats, so a turn doesn't connect to every attached server
just to learn what it offers.

Two kinds of key (`mcp_server_constants`):

- a **pointer** per instance and sign-in (`credential_owner_id`): which catalog that sign-in's own
  discovery produced, against which server target and which credential record;
- a **blob** per catalog, keyed by its content hash, so identical catalogs are stored once.

A reader follows its own pointer first, then the instance's `_public` one when the server declared
its list the same for everyone (and an admin set the instance up). A blob is reached only through a
pointer whose discovery produced exactly those bytes, so nothing crosses between sign-ins.

The `_public` entry never holds a server's instructions: they come from each sign-in's own session
and can be written for that user, so a list that carries them stays with its sign-in.

Nothing here raises: a store that doesn't answer is a miss, and a write that fails is logged.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from pydantic import Field, ValidationError

from app.agents.constants.mcp_server_constants import (
    get_mcp_refused_credential_path,
    get_mcp_tool_catalog_blob_path,
    get_mcp_tool_catalog_pointer_path,
)
from app.agents.mcp.models import MCPCamelModel
from app.agents.mcp.service import credential_owner_id, is_personal
from app.config.configuration_service import delete_config_or_raise
from app.utils.env_utils import env_int
from app.utils.error_class import error_text, log_failure

if TYPE_CHECKING:
    from app.agents.mcp.models import MCPServerConfig, MCPToolInfo
    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

TTL_ENV = "MCP_TOOL_CACHE_TTL_SECONDS"
STALE_TTL_ENV = "MCP_TOOL_CACHE_STALE_TTL_SECONDS"
DEFAULT_STALE_TTL_SECONDS = 15 * 60
DEFAULT_TTL_SECONDS = 86400
# The owner key of a list the server says is the same for every caller.
PUBLIC_OWNER = "_public"
# etcd takes 1.5 MB per request; encryption and base64 add about 40%.
MAX_CATALOG_BYTES = 512 * 1024


class CachedTool(MCPCamelModel):
    name: str
    description: Optional[str] = None
    input_schema: dict[str, Any] = Field(default_factory=dict)
    annotations: Optional[dict[str, Any]] = None


class CachedCatalog(MCPCamelModel):
    tools: list[CachedTool]
    instructions: Optional[str] = None
    # Not part of the digest: when this copy of the blob was written.
    stored_at: float = 0.0


class CatalogPointer(MCPCamelModel):
    digest: str
    target: str
    credential_stamp: Optional[int] = None
    discovered_at: float
    expires_at: float
    tool_count: int


@dataclass(frozen=True)
class CacheHit:
    catalog: CachedCatalog
    pointer: CatalogPointer
    # The pointer it came from: the sign-in's own, or `PUBLIC_OWNER`.
    owner_key: str


def ttl_seconds() -> int:
    """`MCP_TOOL_CACHE_TTL_SECONDS`, 24 h by default; 0 turns the cache off."""
    return env_int(TTL_ENV, DEFAULT_TTL_SECONDS, lo=0) or 0


def stale_ttl_seconds() -> int:
    """How long a list a server calls "immediately stale" (`ttlMs: 0`) is kept:
    `MCP_TOOL_CACHE_STALE_TTL_SECONDS`, 15 minutes by default; 0 doesn't keep it."""
    return env_int(STALE_TTL_ENV, DEFAULT_STALE_TTL_SECONDS, lo=0) or 0


def enabled() -> bool:
    return ttl_seconds() > 0


def owner_key(instance: dict[str, Any], owner_id: str) -> str:
    """The sign-in a pointer belongs to: the shared slot for a shared admin credential, otherwise
    the user or agent key."""
    return credential_owner_id(instance, owner_id)


def public_allowed(instance: dict[str, Any]) -> bool:
    """A server's claim that its list is the same for everyone is trusted only for an org
    instance, which an admin set up. A personal one is run by whoever added it."""
    return not is_personal(instance)


def entry_owner(instance: dict[str, Any], owner_id: str, catalog: "CachedCatalog", *, public: bool) -> str:
    """The pointer a listing is kept under: `PUBLIC_OWNER` when the server said its list is the
    same for everyone, it may (`public_allowed`) and its session sent no instructions; the
    sign-in's own otherwise."""
    if public and public_allowed(instance) and not catalog.instructions:
        return PUBLIC_OWNER
    return owner_key(instance, owner_id)


def target_fingerprint(config: "MCPServerConfig") -> str:
    """What the server is and how it's reached: a template release or an edit that changes it
    makes every pointer to the old target a miss."""
    target = [
        config.type_id, config.transport.value, config.url, config.command, list(config.args or []),
        config.auth_mode.value, config.header_name, bool(config.use_admin_auth),
    ]
    return hashlib.sha256(json.dumps(target, separators=(",", ":")).encode()).hexdigest()


def credential_stamp(auth: Optional[dict[str, Any]]) -> Optional[int]:
    """When the credential record was created (`connectedAt`). A reconnect or a new token makes a
    new record, so a pointer discovered with the old one is a miss; a token refresh keeps it."""
    stamp = auth.get("connectedAt") if isinstance(auth, dict) else None
    return stamp if isinstance(stamp, int) else None


def catalog_from_tools(tools: "list[MCPToolInfo]", instructions: Optional[str]) -> CachedCatalog:
    return CachedCatalog(
        tools=[
            CachedTool(name=t.name, description=t.description, input_schema=t.input_schema, annotations=t.annotations)
            for t in tools
        ],
        instructions=instructions,
    )


def tool_listing(catalog: CachedCatalog) -> list[dict[str, Any]]:
    """The catalog's tools as a listing `discovery.tool_infos_from_listing` reads."""
    return [tool.model_dump(by_alias=True, exclude_none=True) for tool in catalog.tools]


def digest(catalog: CachedCatalog) -> str:
    content = {
        "tools": sorted((t.model_dump(by_alias=True) for t in catalog.tools), key=lambda t: t["name"]),
        "instructions": catalog.instructions,
    }
    return hashlib.sha256(_canonical(content).encode()).hexdigest()


def _canonical(value: Any) -> str:  # noqa: ANN401
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


async def read(
    config_service: "ConfigurationService",
    *,
    instance: dict[str, Any],
    config: "MCPServerConfig",
    owner_id: str,
    auth: Optional[dict[str, Any]],
) -> Optional[CacheHit]:
    """The cached catalog this sign-in may use for the instance, or None. Its own entry comes
    first: it carries the instructions its own session was sent."""
    if not enabled():
        return None
    keys = [owner_key(instance, owner_id)]
    if public_allowed(instance):
        keys.append(PUBLIC_OWNER)
    try:
        pointers = await asyncio.gather(*(
            config_service.get_config(
                get_mcp_tool_catalog_pointer_path(config.id, key), default=None, use_cache=False, keep_in_cache=False,
            )
            for key in keys
        ))
        target, stamp, now = target_fingerprint(config), credential_stamp(auth), time.time()
        for key, raw in zip(keys, pointers):
            pointer = _valid_pointer(raw)
            if pointer is None or pointer.target != target or pointer.expires_at <= now:
                continue
            # A public list doesn't depend on whose credentials discovered it.
            if key != PUBLIC_OWNER and pointer.credential_stamp != stamp:
                continue
            catalog = await _read_blob(config_service, pointer.digest)
            # A public entry written before instructions stayed with their sign-in can hold another user's.
            if catalog is not None and key == PUBLIC_OWNER and catalog.instructions:
                continue
            if catalog is not None:
                return CacheHit(catalog=catalog, pointer=pointer, owner_key=key)
    except Exception as e:
        logger.warning(f"MCP tool cache: couldn't read the cached tools of {config.id}: {error_text(e)}")
    return None


async def _read_blob(config_service: "ConfigurationService", catalog_digest: str) -> Optional[CachedCatalog]:
    raw = await config_service.get_config(
        get_mcp_tool_catalog_blob_path(catalog_digest), default=None, use_cache=False, keep_in_cache=False,
    )
    if not isinstance(raw, dict):
        return None
    try:
        catalog = CachedCatalog.model_validate(raw)
    except ValidationError:
        return None
    # A blob that doesn't hash to its own key is corrupt.
    return catalog if digest(catalog) == catalog_digest else None


def _valid_pointer(raw: Any) -> Optional[CatalogPointer]:  # noqa: ANN401
    if not isinstance(raw, dict):
        return None
    try:
        return CatalogPointer.model_validate(raw)
    except ValidationError:
        return None


def entry_ttl(server_ttl_seconds: Optional[float]) -> int:
    """How long a new entry lives: ours, or the server's own hint when shorter. 0 means don't
    cache: a store TTL of 0 would mean no expiry at all.

    A hint of exactly 0 is the 2026-07-28 default, sent by every server that set nothing
    ("immediately stale"). Such a list is kept briefly: a turn that reads it lists again before
    its first call, and a tool whose arguments or hints changed isn't called (`mcp_session`)."""
    ttl = float(ttl_seconds())
    if server_ttl_seconds == 0:
        server_ttl_seconds = float(stale_ttl_seconds())
    if server_ttl_seconds is not None:
        ttl = min(ttl, server_ttl_seconds)
    return math.ceil(ttl) if ttl >= 1 else 0


async def write(
    config_service: "ConfigurationService",
    *,
    instance: dict[str, Any],
    config: "MCPServerConfig",
    owner_id: str,
    auth: Optional[dict[str, Any]],
    catalog: CachedCatalog,
    server_ttl_seconds: Optional[float] = None,
    public: bool = False,
) -> Optional[CatalogPointer]:
    """Remembers what this sign-in's discovery found. Returns the pointer written, or None when
    nothing was cached (off, empty, too big, the server said not to, or the store failed)."""
    if not enabled() or not catalog.tools:
        return None
    sign_in = owner_key(instance, owner_id)
    ttl = entry_ttl(server_ttl_seconds)
    try:
        if ttl == 0:
            # The server asked for no caching: what an earlier discovery left mustn't be served.
            await forget(config_service, instance_id=config.id, owner_key=sign_in)
            if public_allowed(instance):
                await forget(config_service, instance_id=config.id, owner_key=PUBLIC_OWNER)
            return None
        catalog_digest = digest(catalog)
        now = time.time()
        if not await _blob_fresh(config_service, catalog_digest, now, ttl):
            blob = catalog.model_copy(update={"stored_at": now}).model_dump(by_alias=True)
            if len(_canonical(blob).encode()) > MAX_CATALOG_BYTES:
                logger.info(f"MCP tool cache: the tools of {config.id} are too large to cache; it stays live")
                return None
            if not await _save_blob(config_service, catalog_digest, blob, now, ttl):
                return None
        pointer = CatalogPointer(
            digest=catalog_digest, target=target_fingerprint(config), credential_stamp=credential_stamp(auth),
            discovered_at=now, expires_at=now + ttl, tool_count=len(catalog.tools),
        )
        written_for = entry_owner(instance, owner_id, catalog, public=public)
        if not await config_service.set_config(
            get_mcp_tool_catalog_pointer_path(config.id, written_for), pointer.model_dump(by_alias=True),
            ttl_seconds=ttl, keep_in_cache=False,
        ):
            return None
        if written_for == PUBLIC_OWNER:
            # This sign-in's own entry is read first: one left from when the list was private would hide this one.
            await forget(config_service, instance_id=config.id, owner_key=sign_in)
        elif not public and public_allowed(instance):
            # A server that went from public to private must not keep being served the public list.
            await forget(config_service, instance_id=config.id, owner_key=PUBLIC_OWNER)
        return pointer
    except Exception as e:
        logger.warning(f"MCP tool cache: couldn't save the tools of {config.id}: {error_text(e)}")
        return None


async def _save_blob(
    config_service: "ConfigurationService", catalog_digest: str, blob: dict[str, Any], now: float, ttl: int,
) -> bool:
    """Stores the blob, or finds that another listing of the same tools just did.

    Two copies of a list still differ in `storedAt`, and the store reads a write back and compares
    all of it, so overwriting a copy saved at the same moment makes that save read as failed. Hence
    create first, and overwrite only a copy that can't be used."""
    path = get_mcp_tool_catalog_blob_path(catalog_digest)
    # The blob outlives every pointer written while it is fresh, one of a longer life than this listing's too: servers
    # with the same tools share it, and each may ask for a shorter life than ours, never a longer one (`entry_ttl`).
    blob_ttl = 2 * max(ttl, ttl_seconds())
    if await config_service.create_config_if_absent(path, blob, ttl_seconds=blob_ttl, keep_in_cache=False):
        return True
    if await _blob_fresh(config_service, catalog_digest, now, ttl):
        return True
    if await config_service.set_config(path, blob, ttl_seconds=blob_ttl, keep_in_cache=False):
        return True
    # Two listings can replace the same old copy at once: the other one's is as good.
    return await _blob_fresh(config_service, catalog_digest, now, ttl)


async def _blob_fresh(config_service: "ConfigurationService", catalog_digest: str, now: float, ttl: int) -> bool:
    """Whether the blob is stored and will outlive a pointer written now."""
    raw = await config_service.get_config(
        get_mcp_tool_catalog_blob_path(catalog_digest), default=None, use_cache=False, keep_in_cache=False,
    )
    stored_at = raw.get("storedAt") if isinstance(raw, dict) else None
    return isinstance(stored_at, (int, float)) and now - stored_at < ttl


def needs_refresh(pointer: CatalogPointer) -> bool:
    """Past half its life: a listing that found the same tools rewrites it."""
    return time.time() > pointer.discovered_at + (pointer.expires_at - pointer.discovered_at) / 2


async def forget(config_service: "ConfigurationService", *, instance_id: str, owner_key: str) -> None:
    """Drops one pointer. Read first: deleting a missing key logs an error."""
    path = get_mcp_tool_catalog_pointer_path(instance_id, owner_key)
    try:
        if await config_service.get_config(path, default=None, use_cache=False, keep_in_cache=False) is not None:
            await config_service.delete_config(path)
    except Exception as e:
        logger.warning(f"MCP tool cache: couldn't forget the cached tools of {instance_id}: {error_text(e)}")


def _refused_path(instance: dict[str, Any], owner_id: str, auth: dict[str, Any]) -> str:
    return get_mcp_refused_credential_path(instance["_id"], owner_key(instance, owner_id), credential_stamp(auth))


async def set_refused(
    config_service: "ConfigurationService",
    *,
    instance: dict[str, Any],
    owner_id: str,
    auth: dict[str, Any],
    refused: bool,
) -> bool:
    """Remembers that the server refused this credential record, or drops that once it works. Kept beside
    the record, never in it, so a token saved at the same moment can't be overwritten.

    Clearing raises when the store can't confirm the mark is gone, so a Refresh can't report success
    while the listing still says "Reconnect needed". Setting is best effort, since the caller is already
    raising the 401: False when the mark was not written, and the next 401 writes it again."""
    path = _refused_path(instance, owner_id, auth)
    if not refused:
        # One delete, no read first: an absent mark counts as cleared.
        await delete_config_or_raise(config_service, path)
        return True
    try:
        # A store that answers False without raising is logged by set_config itself.
        return await config_service.update_config(path, lambda _current: {"refused": True}, keep_in_cache=False)
    except Exception as e:
        # No error text: a store's can carry what it was writing.
        log_failure(
            logger, "mcp.refused_credential.write", e, level=logging.WARNING, include_error_text=False,
            mcp_server_id=instance["_id"],
        )
        return False


async def is_refused(
    config_service: "ConfigurationService", *, instance: dict[str, Any], owner_id: str, auth: dict[str, Any],
) -> bool:
    """Whether the server refused this very record."""
    try:
        mark = await config_service.get_config(
            _refused_path(instance, owner_id, auth), default=None, use_cache=False, keep_in_cache=False,
        )
    except Exception as e:
        log_failure(
            logger, "mcp.refused_credential.read", e, level=logging.WARNING, include_error_text=False,
            mcp_server_id=instance["_id"],
        )
        return False
    return isinstance(mark, dict) and mark.get("refused") is True
