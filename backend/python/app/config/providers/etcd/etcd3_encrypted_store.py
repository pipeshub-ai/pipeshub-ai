import ast
import json
import logging
from collections.abc import Collection
from typing import Callable, Dict, Generic, List, Optional, TypeVar, Union

import dotenv  # type: ignore
import etcd3  # type: ignore

from app.config.constants.store_type import StoreType
from app.config.key_fence import KeyFence, KeyFenced
from app.config.key_value_store import KeyValueStore, StoredValueUnreadable
from app.config.key_value_store_factory import KeyValueStoreFactory
from app.config.providers.etcd.etcd3_store import Etcd3DistributedKeyValueStore
from app.config.providers.etcd.etcd_env import etcd_store_config
from app.config.secret_keys import (
    LEGACY_PLAINTEXT_KEYS,  # noqa: F401
    UNENCRYPTED_KEYS,
    UNENCRYPTED_PREFIXES,  # noqa: F401
    is_secret_bearing,
    is_unencrypted_key,
    legacy_plaintext_allowed,
    read_legacy_encrypted_plain,
    writes_encrypted,
)
from app.utils.encryption.component_key import process_cipher_key
from app.utils.encryption.encryption_service import (
    EncryptionService,
    SecretUnavailable,
)
from app.utils.error_class import error_text
from app.utils.logger import create_logger

dotenv.load_dotenv(dotenv.find_dotenv(usecwd=True))

logger = create_logger("etcd")

# Constants
ENCRYPTED_KEY_PARTS_COUNT = 2  # Number of colons in encrypted format: "iv:ciphertext:authTag"


T = TypeVar("T")

class Etcd3EncryptedKeyValueStore(KeyValueStore[T], Generic[T]):
    """
    ETCD3-based implementation of the encrypted key-value store.
    """

    def __init__(
        self,
        logger,
    ) -> None:
        self.logger = logger

        self.logger.debug("Initializing Etcd3EncryptedKeyValueStore")

        # The platform cipher's key (ADR-KEY-02): HKDF of SECRET_KEY, or of this component's own key on the
        # sandbox plane, which never holds SECRET_KEY.
        hex_key = process_cipher_key()

        self.encryption_service = EncryptionService.get_instance(
            "aes-256-gcm", hex_key, logger
        )
        self.logger.debug("Initialized EncryptionService")
        # This store encrypts with the platform cipher only: refuse to start where the edition picks another cipher per key,
        # rather than write values the other processes would read with that one.
        from app import edition_services
        from app.config.providers.kv_cipher import InstallKeyCipher

        if type(edition_services.kv_cipher(lambda: self.encryption_service)) is not InstallKeyCipher:   # a subclass may change encrypt
            raise RuntimeError("Etcd3EncryptedKeyValueStore supports only the platform cipher; use EncryptedKeyValueStore (KV_STORE_TYPE=etcd)")

        self.logger.debug("Creating ETCD store...")
        self.store = self._create_store()


        self.logger.debug("KeyValueStore initialized successfully")

    @property
    def client(self) -> Optional[etcd3.client]:
        """Expose the underlying ETCD client for watchers and diagnostics."""
        return self.store.client


    def _create_store(self) -> Etcd3DistributedKeyValueStore:
        self.logger.debug("Creating ETCD store configuration...")
        config = etcd_store_config()
        if config is None:
            raise ValueError("ETCD_URL environment variable is required")

        def serialize(value: Union[str, int, float, bool, Dict, list, None]) -> bytes:
            if value is None:
                self.logger.debug("Serializing None value to empty bytes")
                return b""
            if isinstance(value, (str, int, float, bool)):
                serialized = json.dumps(value).encode("utf-8")
            else:
                serialized = json.dumps(value, default=str).encode("utf-8")
            self.logger.debug(
                "Serialized %s value (%d bytes)", type(value).__name__, len(serialized)
            )
            return serialized

        def deserialize(value: bytes) -> Union[str, int, float, bool, dict, list, None]:
            if not value:
                self.logger.debug("Empty bytes, returning None")
                return None
            try:
                # First try to decode as a JSON string
                decoded = value.decode("utf-8")
                # self.logger.debug("📋 Decoded UTF-8 string: %s", decoded)

                try:
                    # Try parsing as JSON
                    result = json.loads(decoded)
                    return result
                except json.JSONDecodeError:
                    # If JSON parsing fails, return the string directly
                    # self.logger.debug(
                    #     "📋 Not JSON, returning string directly")
                    return decoded

            except UnicodeDecodeError as e:
                self.logger.error("Failed to decode bytes: %s", error_text(e))
                return None

        store = KeyValueStoreFactory.create_store(
            store_type=StoreType.ETCD3,
            serializer=serialize,
            deserializer=deserialize,
            config=config,
        )
        self.logger.debug("ETCD store created successfully")
        return store

    def _fence(self, key: str) -> KeyFence | None:
        """The fence a write or delete of ``key`` goes through (``app.config.key_fence``): ``None`` for a plain key (leases,
        markers, endpoints hold nothing a wrong key can damage) or a cipher with no derived key to fingerprint."""
        if not is_secret_bearing(key):
            return None
        fence = getattr(self, "_key_fence", None)
        if fence is None:
            hex_key = getattr(self.encryption_service, "secret_key", None)
            if not isinstance(hex_key, str):
                return None  # not the AES cipher the fence describes
            fence = self._key_fence = KeyFence(self.store, hex_key)
        return fence

    async def _fence_check(self, key: str) -> None:
        """Refuse a write or delete of a stored secret when this process's key is not the install's."""
        fence = self._fence(key)
        if fence is not None:
            await fence.check()

    async def create_key(self, key: str, value: T, overwrite: bool = True, ttl: Optional[int] = None) -> bool:
        """Create a new key in etcd."""
        try:
            await self._fence_check(key)
            # Check if key exists
            existing_value = await self.store.get_key(key)
            if existing_value is not None and not overwrite:
                self.logger.debug("Skipping existing key: %s", key)
                return False  # Key was not created (already exists)

            # Convert value to JSON string
            value_json = json.dumps(value)

            encrypt_value = writes_encrypted(key, value)

            if encrypt_value:
                # Encrypt the value
                encrypted_value = self.encryption_service.encrypt(value_json)
            else:
                encrypted_value = value_json

            self.logger.debug("Encrypted value for key %s", key)

            # Store the encrypted value
            # A secret's write compares the fence in the same store operation (a TTL write, which holds no lasting secret,
            # keeps the check above).
            fence = self._fence(key)
            if fence is not None and ttl is None:
                success = await fence.put(self.store, key, encrypted_value, overwrite=overwrite)
            else:
                success = await self.store.create_key(key, encrypted_value, overwrite, ttl)
            if success:
                self.logger.debug("Successfully stored encrypted key: %s", key)

                # Verify the stored value
                encrypted_stored_value = await self.store.get_key(key)
                if encrypted_stored_value:
                    if encrypt_value:
                        processed_value = self.encryption_service.decrypt(
                            encrypted_stored_value
                        )
                    else:
                        processed_value = encrypted_stored_value
                    # Parse value if it's not already a dict (for unencrypted keys, it's already deserialized)
                    stored_value = json.loads(processed_value) if isinstance(processed_value, str) else processed_value

                    if stored_value != value:
                        self.logger.warning("Verification failed for key: %s", key)
                        return False

                return True
            else:
                self.logger.error("Failed to store key: %s", key)
                return False

        except KeyFenced:
            raise
        except Exception as e:
            self.logger.error(
                "Failed to store config value for key %s: %s", key, error_text(e)
            )
            self.logger.exception("Detailed error:")
            return False


    async def update_value(self, key: str, value: T, ttl: Optional[int] = None) -> None:
        return await self.create_key(key, value, True, ttl)

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Optional[T]:
        try:
            # Always asked to raise on an unreadable value: the backend's own swallow of one
            # answers None here, which would read as a missing key.
            try:
                encrypted_value = await self.store.get_key(key, raise_on_error=True)
            except StoredValueUnreadable:
                raise SecretUnavailable(key, "unknown_format") from None

            if encrypted_value is not None:
                try:
                    return self._decode_value(key, encrypted_value)
                except SecretUnavailable:
                    # Present but unreadable is never "absent", whatever the caller asked for.
                    raise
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
                self.logger.debug(f"No value found in ETCD for key: {key}")
                return None

        except SecretUnavailable:
            raise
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
        needs_decryption = not is_unencrypted_key(key)
        if isinstance(stored, (dict, list, int, float)):
            if needs_decryption and not legacy_plaintext_allowed(key):
                raise SecretUnavailable(key, "plaintext")
            return stored

        if needs_decryption:
            try:
                value = self.encryption_service.decrypt(stored)
            except SecretUnavailable as e:
                raise e.for_key(key) from None
        else:
            try:
                legacy, legacy_value = read_legacy_encrypted_plain(key, stored, self.encryption_service.decrypt)
            except SecretUnavailable as e:
                raise e.for_key(key) from None
            except ValueError as e:
                raise SecretUnavailable(key, "unknown_format") from e
            if legacy:
                return legacy_value
            value = stored

        # Parse value — already-deserialized types pass through
        if isinstance(value, (dict, list, int, float)):
            return value
        if needs_decryption:
            try:
                return json.loads(value)
            except ValueError as e:
                # Decrypted fine but is not what this store writes.
                raise SecretUnavailable(key, "unknown_format") from e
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

    async def get_raw(self, key: str) -> Optional[bytes]:
        """What the backend holds under ``key``, undecoded and uncached; ``None`` only when nothing is stored."""
        return await self.store.get_raw(key)

    async def get_for_update(self, key: str) -> tuple[Optional[T], Optional[bytes]]:
        """``(value, raw)`` for a read-modify-write. Raises ``SecretUnavailable`` for a value that is stored but unreadable."""
        raw = await self.store.get_raw(key)
        if raw is None:
            return None, None
        if not raw:
            return None, raw
        return self._decode_value(key, self._parse_raw(raw)), raw

    @staticmethod
    def _parse_raw(raw: bytes) -> object:
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw  # not text: decryption rejects it as unreadable
        try:
            return json.loads(decoded)
        except json.JSONDecodeError:
            return decoded

    async def compare_and_set(self, key: str, expected_raw: Optional[bytes], value: T) -> bool:
        """Write ``value`` (encrypted as :meth:`create_key` does) only if the stored bytes are still ``expected_raw``."""
        value_json = json.dumps(value)
        store_value = self.encryption_service.encrypt(value_json) if writes_encrypted(key, value) else value_json
        fence = self._fence(key)
        if fence is not None:
            return await fence.cas(self.store, key, expected_raw, store_value)
        return await self.store.compare_and_set(key, expected_raw, store_value)

    def decode_raw(self, key: str, raw: bytes) -> Optional[T]:
        return self._decode_value(key, self._parse_raw(raw)) if raw else None

    async def compare_and_delete(self, key: str, expected_raw: bytes) -> bool:
        fence = self._fence(key)
        if fence is not None:
            return await fence.compare_and_delete(self.store, key, expected_raw)
        return await self.store.compare_and_delete(key, expected_raw)

    async def delete_key(self, key: str) -> bool:
        fence = self._fence(key)
        if fence is not None:
            return await fence.delete(self.store, key)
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
            # A decryption failure raised here reaches error_callback through
            # the inner store, rather than handing the watcher ciphertext.
            callback(None if stored is None else self._decode_value(key, stored))

        return await self.store.watch_key(key, on_change, error_callback)

    async def list_keys_in_directory(self, directory: str) -> List[str]:
        """
        List all keys in a directory, decrypting encrypted keys.

        Args:
            directory: Directory path to filter keys. If empty or "/", returns all keys.
                      Otherwise, returns keys starting with this path.

        Returns:
            List of decrypted keys matching the directory prefix.
        """
        # Get all keys from etcd (they are stored encrypted)
        encrypted_keys = await self.store.get_all_keys()

        if not encrypted_keys:
            return []

        # Kept as given: stripping the trailing slash let "/a/b/" also match "/a/b" and "/a/b-2/...".
        directory_prefix = directory if directory != "/" else ""

        decrypted_keys = []
        for encrypted_key in encrypted_keys:
            try:
                # Check if key is unencrypted (excluded from encryption)
                is_unencrypted = any(encrypted_key.startswith(prefix) for prefix in UNENCRYPTED_KEYS)

                if is_unencrypted:
                    decrypted_key = encrypted_key
                else:
                    # Try to decrypt the key
                    # Encrypted format: "iv:ciphertext:authTag" (3 parts)
                    if encrypted_key.count(":") == ENCRYPTED_KEY_PARTS_COUNT:
                        try:
                            decrypted_key = self.encryption_service.decrypt(encrypted_key)
                        except Exception:
                            # Decryption failed, use as-is (might be unencrypted)
                            decrypted_key = encrypted_key
                    else:
                        # Not in encrypted format, use as-is
                        decrypted_key = encrypted_key

                # Filter by directory prefix if provided
                if not directory_prefix or decrypted_key.startswith(directory_prefix):
                    decrypted_keys.append(decrypted_key)

            except Exception as e:
                self.logger.debug(f"Skipping key due to error: {error_text(e)}")
                continue

        return decrypted_keys

    async def cancel_watch(self, key: str, watch_id: str) -> None:
        return await self.store.cancel_watch(key, watch_id)

    async def close(self) -> None:
        """Clean up resources and close connection."""
        await self.store.close()

    # Without these the base-class no-ops answer, and a ConfigurationService on
    # this store never hears that another process changed a key it has cached.
    async def subscribe_changes(
        self, callback: Callable[[str], None], *, keys: Collection[str] | None = None
    ) -> object | None:
        if keys is None:
            return await self.store.subscribe_changes(callback)
        return await self.store.subscribe_changes(callback, keys=keys)

    async def publish_change(self, key: str) -> None:
        await self.store.publish_change(key)

    async def publish_heartbeat(self, key: str) -> None:
        await self.store.publish_heartbeat(key)

    async def unsubscribe_changes(self, handle: object) -> None:
        await self.store.unsubscribe_changes(handle)
