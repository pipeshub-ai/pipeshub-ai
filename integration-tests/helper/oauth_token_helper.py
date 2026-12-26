"""
Generic OAuth refresh-token helper for integration tests.

Exchanges a stored refresh token for fresh credentials and writes them
directly into the backend KV store (Redis by default, etcd fallback)
using the same AES-256-GCM encryption scheme as the backend's
EncryptedKeyValueStore.  No backend API changes are required.

After this helper runs, the subsequent ``toggle_sync`` call reads the
fresh credentials, verifies the connection, and sets ``isAuthenticated``
automatically — the helper never touches the connector registry.

Required env vars (in .env.local or .env.refresh_tokens):
  SECRET_KEY       — same value used by the backend (for AES-256-GCM key derivation)
  KV_STORE_TYPE    — "redis" (default) or "etcd"
  REDIS_HOST / REDIS_PORT / REDIS_PASSWORD / REDIS_DB / REDIS_KV_PREFIX
    (reuse the same vars already in env.local.template)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Coroutine, Optional

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dotenv import load_dotenv, set_key

logger = logging.getLogger("oauth-token-helper")

_INTEGRATION_TESTS_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_REFRESH_TOKENS_FILE = _INTEGRATION_TESTS_DIR / ".env.refresh_tokens"

# Redis Pub/Sub channel the backend listens on for cache invalidation.
# The actual channel name may be prefixed by REDIS_KEY_NAMESPACE (R9);
# see _namespaced_channel() below.
_CACHE_INVALIDATION_CHANNEL = "pipeshub:cache:invalidate"


# ---------------------------------------------------------------------------
# Encryption helpers  (mirror backend EncryptionService exactly)
# ---------------------------------------------------------------------------

def _derive_key(secret_key: str) -> bytes:
    """SHA-256 hash of SECRET_KEY → 32-byte AES key (hex round-trip)."""
    return hashlib.sha256(secret_key.encode()).digest()


def _encrypt(key: bytes, text: str) -> str:
    """AES-256-GCM encrypt *text*. Returns ``iv_hex:ciphertext_hex:auth_tag_hex``."""
    iv = os.urandom(12)
    encrypted = AESGCM(key).encrypt(iv, text.encode("utf-8"), None)
    ciphertext, auth_tag = encrypted[:-16], encrypted[-16:]
    return f"{iv.hex()}:{ciphertext.hex()}:{auth_tag.hex()}"


def _decrypt(key: bytes, encrypted_text: str) -> str:
    """AES-256-GCM decrypt from ``iv_hex:ciphertext_hex:auth_tag_hex``."""
    iv_hex, ct_hex, tag_hex = encrypted_text.split(":")
    combined = bytes.fromhex(ct_hex) + bytes.fromhex(tag_hex)
    return AESGCM(key).decrypt(bytes.fromhex(iv_hex), combined, None).decode("utf-8")


# ---------------------------------------------------------------------------
# KV store write helpers
# ---------------------------------------------------------------------------

def _config_path(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/config"


async def _write_credentials_to_redis(
    connector_id: str,
    access_token: str,
    refresh_token: str,
    key_bytes: bytes,
) -> None:
    """Read-modify-write credentials in the Redis KV store.

    Replicates the serialization used by EncryptedKeyValueStore + RedisDistributedKeyValueStore:
      stored bytes  =  json.dumps(encrypted_string).encode("utf-8")
    where encrypted_string is ``iv_hex:ciphertext_hex:auth_tag_hex``.

    Goes through ``IRedisConnectionProvider`` (T6), not a bare
    ``redis.Redis(...)``, so this helper keeps working when the target
    deployment is Redis Cluster / MemoryDB rather than standalone Redis.
    """
    # Imported lazily (keep top-level import light) and after
    # integration-tests/conftest.py has put backend/python on sys.path.
    from app.services.redis.config import ClientOptions, RedisConnectionConfig  # noqa: PLC0415
    from app.services.redis.connection_provider_factory import (  # noqa: PLC0415
        get_prepared_redis_provider,
    )

    redis_host = os.getenv("REDIS_HOST", "localhost")
    redis_port = int(os.getenv("REDIS_PORT", "6379"))
    redis_password = os.getenv("REDIS_PASSWORD") or None
    redis_db = int(os.getenv("REDIS_DB", "0"))
    key_prefix = os.getenv("REDIS_KV_PREFIX", "pipeshub:kv:")

    provider = await get_prepared_redis_provider(
        RedisConnectionConfig.from_host_port(
            host=redis_host,
            port=redis_port,
            password=redis_password,
            db=redis_db,
        )
    )
    client = provider.create_client(ClientOptions(decode_responses=False))

    # REDIS_KEY_NAMESPACE (R9): from_host_port() already reads the env var,
    # and the provider exposes it.  Prefix key and channel the same way
    # RedisDistributedKeyValueStore._build_key / _invalidation_channel do.
    ns = provider.key_namespace
    ns_prefix = f"{ns}:" if ns else ""

    path = _config_path(connector_id)
    redis_key = f"{ns_prefix}{key_prefix}{path}"

    try:
        # Read + decrypt existing config so we preserve auth/sync/filters blocks
        existing_config: dict = {}
        raw = await client.get(redis_key)
        if raw:
            encrypted_str = _stored_ciphertext(raw, "Redis", connector_id)
            try:
                existing_config = json.loads(_decrypt(key_bytes, encrypted_str))
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to decrypt existing Redis KV config for connector {connector_id!r}. "
                    "Aborting to prevent accidental data loss. "
                    "Verify that SECRET_KEY matches the backend's value."
                ) from exc

        # Merge — only replace the credentials block
        existing_config["credentials"] = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
        }

        # Encrypt → JSON-serialize → store
        encrypted = _encrypt(key_bytes, json.dumps(existing_config))
        serialized = json.dumps(encrypted).encode("utf-8")
        await client.set(redis_key, serialized)

        # Publish cache-invalidation so the backend drops its in-process LRU cache
        channel = f"{ns_prefix}{_CACHE_INVALIDATION_CHANNEL}"
        await client.publish(channel, path)
    finally:
        # `create_client()` clients are caller-owned (T6); the provider only
        # tracks them so its own `close()` can sweep up stragglers, there is
        # no per-client `release()` on `IRedisConnectionProvider`.
        await client.aclose()

    logger.info("Wrote OAuth credentials to Redis for connector %s", connector_id)


def _stored_ciphertext(raw: bytes, store: str, connector_id: str) -> str:
    """The encrypted text of a stored config. The app now keeps it as its own text (iv:ciphertext:tag); entries written
    before that hold it JSON-encoded, with the quotes. Both forms are read, as the app reads them."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"Existing {store} KV config for connector {connector_id!r} is not text. Aborting to prevent data loss."
        ) from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(value, str):
        return value
    raise RuntimeError(
        f"Existing {store} KV config for connector {connector_id!r} is not an encrypted value. "
        "Aborting to prevent data loss."
    )


def _write_credentials_to_etcd(
    connector_id: str,
    access_token: str,
    refresh_token: str,
    key_bytes: bytes,
) -> None:
    """Read-modify-write credentials in the etcd KV store.

    Replicates the serialization used by EncryptedKeyValueStore + Etcd3DistributedKeyValueStore:
      stored bytes  =  json.dumps(encrypted_string).encode("utf-8")
    """
    try:
        import etcd3  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "KV_STORE_TYPE=etcd requires the 'etcd3' package. "
            "Install it with: pip install etcd3  "
            "— or switch to KV_STORE_TYPE=redis."
        ) from exc

    etcd_url = os.getenv("ETCD_URL", "localhost:2379")
    # Strip scheme if present
    for scheme in ("http://", "https://"):
        if etcd_url.startswith(scheme):
            etcd_url = etcd_url[len(scheme):]
    parts = etcd_url.split(":")
    etcd_host = parts[0]
    etcd_port = int(parts[1]) if len(parts) > 1 else 2379
    etcd_user = os.getenv("ETCD_USERNAME") or None
    etcd_pass = os.getenv("ETCD_PASSWORD") or None

    client = etcd3.client(
        host=etcd_host,
        port=etcd_port,
        user=etcd_user,
        password=etcd_pass,
    )

    path = _config_path(connector_id)

    # Read + decrypt existing config
    existing_config: dict = {}
    raw, _ = client.get(path)
    if raw:
        encrypted_str = _stored_ciphertext(raw, "etcd", connector_id)
        try:
            existing_config = json.loads(_decrypt(key_bytes, encrypted_str))
        except Exception as exc:
            raise RuntimeError(
                f"Failed to decrypt existing etcd KV config for connector {connector_id!r}. "
                "Aborting to prevent accidental data loss. "
                "Verify that SECRET_KEY matches the backend's value."
            ) from exc

    existing_config["credentials"] = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
    }

    encrypted = _encrypt(key_bytes, json.dumps(existing_config))
    serialized = json.dumps(encrypted).encode("utf-8")
    client.put(path, serialized)
    logger.info("Wrote OAuth credentials to etcd for connector %s", connector_id)


async def delete_backend_kv_key(path: str) -> None:
    """Delete ``path`` from the KV store the backend reads (not the test-only namespace the
    ``config_service`` fixture writes to), and tell the backend to drop its cached copy."""
    kv_type = os.getenv("KV_STORE_TYPE", "redis").lower()
    if kv_type == "etcd":
        import etcd3

        host, _, port = os.getenv("ETCD_URL", "localhost:2379").split("://")[-1].partition(":")
        client = etcd3.client(host=host, port=int(port or 2379),
                              user=os.getenv("ETCD_USERNAME") or None, password=os.getenv("ETCD_PASSWORD") or None)
        client.delete(path)
        return
    if kv_type != "redis":
        raise ValueError(f"Unsupported KV_STORE_TYPE: {kv_type!r}. Expected 'redis' or 'etcd'.")
    from app.services.redis.config import ClientOptions, RedisConnectionConfig
    from app.services.redis.connection_provider_factory import (
        get_prepared_redis_provider,
    )

    provider = await get_prepared_redis_provider(
        RedisConnectionConfig.from_host_port(
            host=os.getenv("REDIS_HOST", "localhost"),
            port=int(os.getenv("REDIS_PORT", "6379")),
            password=os.getenv("REDIS_PASSWORD") or None,
            db=int(os.getenv("REDIS_DB", "0")),
        )
    )
    client = provider.create_client(ClientOptions(decode_responses=False))
    ns = provider.key_namespace
    ns_prefix = f"{ns}:" if ns else ""
    try:
        # The backend's prefix (compose: REDIS_KV_PREFIX, default pipeshub:kv:), as _write_credentials_to_redis uses.
        await client.delete(f"{ns_prefix}{os.getenv('REDIS_KV_PREFIX', 'pipeshub:kv:')}{path}")
        await client.publish(f"{ns_prefix}{_CACHE_INVALIDATION_CHANNEL}", path)
    finally:
        await client.aclose()


async def _write_credentials_to_kv(
    connector_id: str,
    access_token: str,
    refresh_token: str,
    key_bytes: bytes,
) -> None:
    """Dispatch to the correct KV store based on KV_STORE_TYPE (default: redis)."""
    kv_type = os.getenv("KV_STORE_TYPE", "redis").lower()
    if kv_type == "redis":
        await _write_credentials_to_redis(connector_id, access_token, refresh_token, key_bytes)
    elif kv_type == "etcd":
        _write_credentials_to_etcd(connector_id, access_token, refresh_token, key_bytes)
    else:
        raise ValueError(
            f"Unsupported KV_STORE_TYPE: {kv_type!r}. Expected 'redis' or 'etcd'."
        )


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

def exchange_refresh_token(
    token_url: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    timeout: int = 30,
    basic_auth: bool = False,
) -> tuple[str, str]:
    """Exchange a refresh token for a fresh access token.

    Returns ``(access_token, new_refresh_token)``.  When the provider does not
    rotate refresh tokens the original *refresh_token* is returned unchanged.
    ``basic_auth`` sends the client credentials in a Basic header rather than the
    body, for providers such as Notion that refuse them in the body.

    Raises :class:`RuntimeError` if the exchange fails or the response does not
    contain an ``access_token``.
    """
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if not basic_auth:
        data.update(client_id=client_id, client_secret=client_secret)
    resp = requests.post(
        token_url,
        data=data,
        auth=(client_id, client_secret) if basic_auth else None,
        timeout=timeout,
    )
    if not resp.ok:
        raise RuntimeError(
            "Refresh token failed to fetch access token: "
            f"HTTP {resp.status_code} — {resp.text}"
        )

    token_data = resp.json()
    access_token: Optional[str] = token_data.get("access_token")
    if not access_token:
        raise RuntimeError(
            "Refresh token failed to fetch access token: "
            "token response did not include access_token"
        )

    # Atlassian and some other providers rotate refresh tokens.
    # Fall back to the original token for providers that don't.
    new_refresh_token: str = token_data.get("refresh_token") or refresh_token
    return access_token, new_refresh_token


async def inject_connector_credentials(
    connector_id: str,
    access_token: str,
    refresh_token: str,
) -> None:
    """Store an OAuth token pair for a connector exactly as the auth flow would.

    For tests that need credentials the provider will reject (a revoked or
    garbage refresh token) without touching the real token in
    ``.env.refresh_tokens``. Requires ``SECRET_KEY`` and the KV store env vars.
    """
    secret_key = os.getenv("SECRET_KEY")
    if not secret_key:
        raise ValueError("SECRET_KEY is not set.")
    await _write_credentials_to_kv(connector_id, access_token, refresh_token, _derive_key(secret_key))


async def authenticate_connector_with_refresh_token(
    connector_id: str,
    refresh_token_env_var: str,
    token_url: str,
    client_id_env_var: str,
    client_secret_env_var: str,
    *,
    env_file: Optional[Path] = None,
    basic_auth: bool = False,
) -> str:
    """Exchange a stored refresh token for fresh OAuth credentials and inject
    them directly into the backend KV store; return the access token.

    The function is intentionally generic — all provider-specific values
    (token_url, env var names) are supplied by the caller.  Only the
    ``.env.refresh_tokens`` file and the common ``SECRET_KEY`` / Redis env
    vars need to be present in the test environment.

    Args:
        connector_id: The connector instance ID returned by ``create_connector``.
        refresh_token_env_var: Name of the env var holding the refresh token,
            e.g. ``"JIRA_REFRESH_TOKEN"``.  Loaded from *env_file*.
        token_url: OAuth token endpoint, e.g.
            ``"https://auth.atlassian.com/oauth/token"``.
        client_id_env_var: Env var name for the OAuth client ID,
            e.g. ``"JIRA_CLIENT_ID"``.
        client_secret_env_var: Env var name for the OAuth client secret,
            e.g. ``"JIRA_CLIENT_SECRET"``.
        env_file: Path to the refresh-tokens file.
            Defaults to ``integration-tests/.env.refresh_tokens``.
        basic_auth: Send the client credentials in a Basic header (Notion).

    After this function returns the connector has valid credentials in the KV
    store.  The next ``toggle_sync`` call will call ``init()`` +
    ``test_connection_and_access()``, verify the credentials, and set
    ``isAuthenticated = True`` in the connector registry.
    """
    if env_file is None:
        env_file = _DEFAULT_REFRESH_TOKENS_FILE

    # Ensure the refresh-tokens file is loaded into the environment
    if env_file.exists():
        load_dotenv(dotenv_path=env_file, override=True)

    refresh_token = os.getenv(refresh_token_env_var)
    if not refresh_token:
        raise ValueError(
            f"Refresh token env var {refresh_token_env_var!r} is not set in {env_file}. "
            "Add it to .env.refresh_tokens."
        )

    client_id = os.getenv(client_id_env_var)
    client_secret = os.getenv(client_secret_env_var)
    if not client_id or not client_secret:
        raise ValueError(
            f"OAuth client credentials not set: {client_id_env_var!r} / "
            f"{client_secret_env_var!r}.  Add them to .env.local."
        )

    secret_key = os.getenv("SECRET_KEY")
    if not secret_key:
        raise ValueError(
            "SECRET_KEY is not set."
        )

    logger.info(
        "Exchanging refresh token for connector %s via %s", connector_id, token_url
    )
    access_token, new_refresh_token = exchange_refresh_token(
        token_url, client_id, client_secret, refresh_token, basic_auth=basic_auth
    )

    key_bytes = _derive_key(secret_key)
    await _write_credentials_to_kv(connector_id, access_token, new_refresh_token, key_bytes)

    # Persist the updated refresh token if the provider issued a new one
    if new_refresh_token != refresh_token:
        set_key(str(env_file), refresh_token_env_var, new_refresh_token)
        logger.info(
            "Updated %s in %s with rotated refresh token",
            refresh_token_env_var,
            env_file,
        )

    logger.info(
        "OAuth credentials written for connector %s — "
        "toggle_sync will complete authentication.",
        connector_id,
    )
    return access_token


def _run_blocking(coro: Coroutine[Any, Any, None]) -> None:
    """Drive an async KV write from a synchronous caller.

    ``asyncio.run`` alone is not enough: the connector-setup helpers that call
    ``inject_access_token`` are synchronous but run inside pytest-asyncio's session
    loop, where ``asyncio.run`` raises "cannot be called from a running event loop".
    A worker thread with its own loop works from either context.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coro)
        return
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, coro).result()


def inject_access_token(connector_id: str, access_token: str) -> None:
    """Inject a bare access token into the backend KV store, with no token exchange.

    ``authenticate_connector_with_refresh_token`` cannot be used for providers that
    issue no refresh token — GitHub OAuth Apps and classic PATs both fall in that
    group, and ``grant_type=refresh_token`` is simply not a supported grant there.

    ``refresh_token`` is deliberately written empty rather than omitted:
    ``TokenRefreshService._is_connector_authenticated`` gates on
    ``bool(credentials['refresh_token'])``, so an empty value keeps the connector out
    of the background refresh scan entirely. A placeholder non-empty value would be
    picked up, fail to refresh, and eventually flip ``isAuthenticated`` to False.
    """
    if not access_token or not access_token.strip():
        # Writing an empty token would replace a working credentials block with one
        # the connector cannot authenticate with, and the failure would surface later
        # as a confusing 401 during sync rather than here.
        raise ValueError("access_token is empty; refusing to overwrite stored credentials.")
    secret_key = os.getenv("SECRET_KEY")
    if not secret_key:
        raise ValueError(
            "SECRET_KEY is not set; it must match the backend's value to write "
            "connector credentials into the KV store."
        )
    _run_blocking(
        _write_credentials_to_kv(connector_id, access_token, "", _derive_key(secret_key))
    )
    logger.info("Injected access token for connector %s", connector_id)
