import ast
import asyncio
import json
import logging
import os
from collections.abc import Collection
from datetime import datetime
from typing import Any, Callable, Dict, Generic, List, Optional, TypeVar, Union

import dotenv  # type: ignore

from app.config.constants.service import config_node_constants
from app.config.constants.store_type import StoreType
from app.config.key_value_store import KeyValueStore
from app.config.key_value_store_factory import KeyValueStoreFactory, StoreConfig
from app.config.providers.etcd.etcd_env import etcd_store_config
from app.utils.encryption.component_key import process_cipher_key
from app.utils.encryption.encryption_service import EncryptionService

dotenv.load_dotenv(dotenv.find_dotenv(usecwd=True))

# Constants

UNENCRYPTED_KEYS = (
    config_node_constants.ENDPOINTS.value,
    config_node_constants.STORAGE.value,
    config_node_constants.MIGRATIONS.value,
    config_node_constants.DEPLOYMENT.value,
    # Read by the Node health route without decryption; holds no secret.
    config_node_constants.PRECISION_VERDICT.value,
)
# Directories whose keys are all plaintext: Node reads them without the Python encryption
# (the artifact-rollout membership entries and the janitor's task states, which hold no secret).
# The sign-out times Node records (see `SESSION_ENDED_PREFIX` in the Node API): a timestamp, no secret.
UNENCRYPTED_PREFIXES = (
    "/services/platform/artifactRollout/membership/",
    "/services/platform/sessionEnded/",
    "/services/janitor/",
)


def is_unencrypted_key(key: str) -> bool:
    return key in UNENCRYPTED_KEYS or key.startswith(UNENCRYPTED_PREFIXES)

T = TypeVar("T")


class _Ciphertext(str):
    """An encrypted value: kept in the store as its own text (``iv:ciphertext:tag``), not JSON-encoded, which is how Node keeps
    the values it encrypts. Every reader takes that text: this store's reader falls back to the text when it is not JSON, and
    Node's decrypts it as it reads it."""


class _DatetimeSafeEncoder(json.JSONEncoder):
    """JSON encoder that safely handles datetime objects by converting them to ISO format strings."""
    def default(self, obj: Any) -> Any:  # noqa: ANN401
        if isinstance(obj, datetime):
            return obj.isoformat()
        return super().default(obj)


class EncryptedKeyValueStore(KeyValueStore[T], Generic[T]):
    """
    Configurable encrypted key-value store that supports multiple backends (Redis, etcd).

    The backend is determined by the KV_STORE_TYPE environment variable:
    - 'redis': Uses Redis as the backend (default)
    - 'etcd': Uses etcd as the backend
    """

    def __init__(
        self,
        logger,
    ) -> None:
        self.logger = logger

        self.logger.debug("Initializing EncryptedKeyValueStore")

        # The platform cipher's key (ADR-KEY-02): HKDF of SECRET_KEY, or of this component's own key on the
        # sandbox plane, which never holds SECRET_KEY.
        hex_key = process_cipher_key()

        self.encryption_service = EncryptionService.get_instance(
            "aes-256-gcm", hex_key, logger
        )
        self.logger.debug("Initialized EncryptionService")

        # Determine store type from environment
        store_type_str = os.getenv("KV_STORE_TYPE", "redis").lower()
        self.logger.debug("KV_STORE_TYPE: %s", store_type_str)

        self.logger.debug("Creating key-value store...")
        self.store = self._create_store(store_type_str)

        self.logger.debug("KeyValueStore initialized successfully")

    @property
    def cipher(self) -> object:
        """The edition's cipher of the values (app.edition_services.kv_cipher), made on first use from the platform cipher."""
        if (cipher := self.__dict__.get("_cipher")) is None:
            from app import edition_services

            cipher = self._cipher = edition_services.kv_cipher(lambda: self.encryption_service)
        return cipher

    @property
    def client(self) -> object:
        """Expose the underlying client for watchers and diagnostics."""
        return self.store.client

    def _create_store(self, store_type_str: str) -> KeyValueStore:
        """Create the appropriate key-value store based on configuration."""

        def serialize(value: Union[str, int, float, bool, Dict, list, None]) -> bytes:
            if isinstance(value, _Ciphertext):
                return value.encode("utf-8")
            if value is None:
                return b""
            if isinstance(value, (str, int, float, bool)):
                return json.dumps(value).encode("utf-8")
            return json.dumps(value, default=str).encode("utf-8")

        def deserialize(value: bytes) -> Union[str, int, float, bool, dict, list, None]:
            if not value:
                return None
            try:
                decoded = value.decode("utf-8")
                try:
                    return json.loads(decoded)
                except json.JSONDecodeError:
                    return decoded
            except UnicodeDecodeError as e:
                self.logger.error("Failed to decode bytes: %s", str(e))
                return None

        if store_type_str == "redis":
            return self._create_redis_store(serialize, deserialize)
        elif store_type_str == "postgres":
            return KeyValueStoreFactory.create_store(
                store_type=StoreType.POSTGRES, serializer=serialize, deserializer=deserialize, config=StoreConfig(host="", port=0),
            )
        else:
            return self._create_etcd_store(serialize, deserialize)

    def _create_redis_store(self, serialize, deserialize) -> KeyValueStore:
        """Create a Redis-backed key-value store."""
        self.logger.debug("Creating Redis store configuration...")

        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", "6379"))
        redis_password = os.getenv("REDIS_PASSWORD", None)
        redis_db = int(os.getenv("REDIS_DB", "0"))
        redis_key_prefix = os.getenv("REDIS_KV_PREFIX", "pipeshub:kv:")

        self.logger.debug("Redis Host: %s", redis_host)
        self.logger.debug("Redis Port: %s", redis_port)
        self.logger.debug("Redis DB: %s", redis_db)
        self.logger.debug("Redis Key Prefix: %s", redis_key_prefix)

        config = StoreConfig(
            host=redis_host,
            port=redis_port,
            password=redis_password,
            db=redis_db,
            key_prefix=redis_key_prefix,
            # REDIS_TIMEOUT is in milliseconds (consistent with Node.js), convert to seconds
            timeout=float(os.getenv("REDIS_TIMEOUT", "10000")) / 1000,
        )

        store = KeyValueStoreFactory.create_store(
            store_type=StoreType.REDIS,
            serializer=serialize,
            deserializer=deserialize,
            config=config,
        )
        self.logger.info("Redis store created successfully")
        return store

    def _create_etcd_store(self, serialize, deserialize) -> KeyValueStore:
        """Create an etcd-backed key-value store."""
        self.logger.debug("Creating ETCD store configuration...")

        config = etcd_store_config()
        if config is None:
            raise ValueError("ETCD_URL environment variable is required")

        store = KeyValueStoreFactory.create_store(
            store_type=StoreType.ETCD3,
            serializer=serialize,
            deserializer=deserialize,
            config=config,
        )
        self.logger.debug("ETCD store created successfully")
        return store

    async def create_key(
        self, key: str, value: T, overwrite: bool = True, ttl: Optional[int] = None
    ) -> bool:
        """Create a new key with optional encryption.

        Returns False when ``overwrite`` is False and the key already exists, or
        when the store did not keep the value. Raises when the store fails, so
        "already exists" is never how an outage is reported.
        """
        # Check if key exists
        existing_value = await self.store.get_key(key)
        if existing_value is not None and not overwrite:
            self.logger.debug("Skipping existing key: %s", key)
            return False  # Key was not created (already exists)

        encrypt_value = not is_unencrypted_key(key)
        store_value = self._encode_value(key, value)

        self.logger.debug("Encrypted value for key %s", key)

        # Store the value
        success = await self.store.create_key(key, store_value, overwrite, ttl)
        if success:
            self.logger.debug("Successfully stored encrypted key: %s", key)

            # Verify the stored value
            encrypted_stored_value = await self.store.get_key(key)
            if encrypted_stored_value:
                if encrypt_value:
                    decrypted_value = self.cipher.decrypt(key, encrypted_stored_value)
                    stored_value = json.loads(decrypted_value)
                else:
                    stored_value = encrypted_stored_value
                    stored_value = json.loads(stored_value) if isinstance(stored_value, str) else stored_value

                if stored_value != value:
                    self.logger.warning("Verification failed for key: %s", key)
                    return False

            return True
        if not overwrite:
            # Another writer created it between the read above and this write; a
            # create-if-absent caller expects that and handles the False.
            self.logger.debug("Key already exists, not overwritten: %s", key)
            return False
        self.logger.error("Failed to store key: %s", key)
        return False

    def _encode_value(self, key: str, value: T) -> object:
        # Datetime-safe: a datetime that slipped into a config value must not fail the write.
        value_json = json.dumps(value, cls=_DatetimeSafeEncoder)
        if not is_unencrypted_key(key):
            # kept as its own text, as Node keeps what it encrypts (_Ciphertext)
            return _Ciphertext(self.cipher.encrypt(key, value_json))
        # The underlying store serializes what it is given (Redis and PostgreSQL json.dumps it, etcd writes a str as-is
        # and json.dumps anything else), so a plaintext key gets the decoded structure, never value_json: a pre-dumped
        # string would be encoded twice and Node, which reads these keys with one JSON.parse, would get a string where
        # it expects an object. A str stays a JSON string so "123" or "true" reads back as the str that was written;
        # None has no one-layer form either.
        return value_json if isinstance(value, str) or value is None else json.loads(value_json)

    async def update_value(
        self, key: str, value: T, ttl: Optional[int] = None
    ) -> None:
        return await self.create_key(key, value, True, ttl)

    async def compare_and_set(self, key: str, expected: Optional[T], new: T) -> bool:
        # Compared decrypted: the same value encrypts to different bytes every time (a random IV),
        # so the inner store is asked to swap the exact ciphertext read here.
        stored = await self.store.get_key(key, raise_on_error=True)
        current = None if stored is None else self._decode_value(key, stored)
        if current != expected:
            return False
        return await self.store.compare_and_set(key, stored, self._encode_value(key, new))

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Optional[T]:
        try:
            # Forwarded, or the backend's own swallow of an unreadable value
            # answers None here and reads as a missing key.
            if raise_on_error:
                encrypted_value = await self.store.get_key(key, raise_on_error=True)
            else:
                encrypted_value = await self.store.get_key(key)

            if encrypted_value is not None:
                try:
                    return self._decode_value(key, encrypted_value)
                except Exception as e:
                    # A value came back and could not be read: not the same as
                    # no value, so a caller that asked must not see None.
                    if raise_on_error:
                        raise
                    self.logger.error(
                        "Failed to process value for key %s: %s", key, type(e).__name__
                    )
                    return None
            else:
                self.logger.debug(f"No value found for key: {key}")
                return None

        except Exception as e:
            # Raised for the caller that asked to handle it; logged only when answered as None.
            if raise_on_error:
                raise
            # Imported here, as in ConfigurationService: at top level error_class cycles back to the config modules.
            from app.utils.error_class import log_failure, retry_later

            # A store that cannot answer is a WARNING (the caller gets None); anything else is ERROR.
            log_failure(
                self.logger, "config.read_failed", e, include_error_text=False, config_path=key,
                level=logging.WARNING if retry_later(e) else logging.ERROR,
            )
            return None

    def _decode_value(self, key: str, stored: object) -> T | None:
        """Turn what the inner store returned for ``key`` into the caller's value."""
        if isinstance(stored, (dict, list, int, float)):
            return stored

        needs_decryption = not is_unencrypted_key(key)
        value = (
            self.cipher.decrypt(key, stored)
            if needs_decryption
            else stored
        )

        # Parse value — already-deserialized types pass through
        if isinstance(value, (dict, list, int, float)):
            return value
        if needs_decryption:
            return json.loads(value)
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            try:
                # Legacy fallback: unencrypted values may have been
                # stored via Python's str() (single quotes,
                # True/False/None) instead of json.dumps().
                # Read-only: the next create_key() call will
                # overwrite with proper JSON, upgrading in place.
                return ast.literal_eval(value)
            except (ValueError, SyntaxError):
                return value

    async def delete_key(self, key: str) -> bool:
        return await self.store.delete_key(key)

    async def get_all_keys(self) -> List[str]:
        return await self.store.get_all_keys()

    async def watch_key(
        self,
        key: str,
        callback: Callable[[Optional[T]], None],
        error_callback: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        def on_change(stored: object) -> None:
            if stored is None:
                callback(None)
                return
            try:
                value = self._decode_value(key, stored)
            except Exception as e:
                # Delivered here rather than raised: the Redis store ignores
                # error_callback and only logs a callback's exception.
                self.logger.error(
                    "Failed to process watched value for key %s (%s)", key, type(e).__name__
                )
                if error_callback is None:
                    raise
                error_callback(e)
                return
            callback(value)

        return await self.store.watch_key(key, on_change, error_callback)

    async def list_keys_in_directory(self, directory: str) -> List[str]:
        """Keys under `directory`. Only values are encrypted, never key names, so a directory
        (ending in "/") is listed by the backend's own prefix scan instead of reading every key.
        The root ("" or "/") lists every key; a prefix without the trailing slash is matched
        as given, so "/a/b" still finds "/a/b-2/..." as it always has."""
        if directory not in ("", "/") and directory.endswith("/"):
            return await self.store.list_keys_in_directory(directory)
        keys = await self.store.get_all_keys() or []
        return keys if directory in ("", "/") else [key for key in keys if key.startswith(directory)]

    async def cancel_watch(self, key: str, watch_id: str) -> None:
        return await self.store.cancel_watch(key, watch_id)

    async def close(self) -> None:
        """Clean up resources and close connection."""
        await self.store.close()

    # -------------------------------------------------------------------------
    # Pub/Sub methods for cache invalidation (delegated to underlying store)
    # -------------------------------------------------------------------------

    async def publish_cache_invalidation(self, key: str) -> None:
        """Deprecated alias; use ``publish_change`` (KeyValueStore interface, R15)."""
        await self.publish_change(key)

    async def subscribe_cache_invalidation(
        self, callback: Callable[[str], None]
    ) -> Optional[Any]:
        """Deprecated alias; use ``subscribe_changes`` (KeyValueStore interface, R15)."""
        return await self.subscribe_changes(callback)

    # -- KeyValueStore cross-process notification interface (R15) -----------
    # Delegates to whatever the underlying store implements (Redis Pub/Sub,
    # etcd's native watch, or the in-memory no-op) so this wrapper never
    # branches on backend type.

    async def subscribe_changes(
        self, callback: Callable[[str], None], *, keys: Collection[str] | None = None
    ) -> Optional[Any]:
        if keys is None:
            return await self.store.subscribe_changes(callback)
        return await self.store.subscribe_changes(callback, keys=keys)

    async def publish_change(self, key: str) -> None:
        await self.store.publish_change(key)

    async def publish_heartbeat(self, key: str) -> None:
        await self.store.publish_heartbeat(key)

    async def unsubscribe_changes(self, handle: Any) -> None:  # noqa: ANN401
        await self.store.unsubscribe_changes(handle)
