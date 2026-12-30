import json
import time
from threading import Lock
from typing import Any, Callable, Dict, Generic, List, Optional, TypeVar

from app.config.key_value_store import KeyValueStore, RawBytes, WriteGuard
from app.utils.error_class import error_text
from app.utils.logger import create_logger

logger = create_logger("etcd")

T = TypeVar("T")


class KeyData(Generic[T]):
    """
    Helper class to store value and TTL information.

    Attributes:
        value: The stored value
        expiry: Optional expiration timestamp
    """

    # No logging here: every store operation checks every key for expiry, so a
    # line per key made one read cost as many log records as the store has keys.
    def __init__(self, value: T, ttl: Optional[int] = None) -> None:
        self.value = value
        self.expiry = time.time() + ttl if ttl else None

    def is_expired(self) -> bool:
        """Check if the value has expired."""
        return self.expiry is not None and time.time() > self.expiry


class InMemoryKeyValueStore(KeyValueStore[T], Generic[T]):
    """
    In-memory implementation of the distributed key-value store.

    This implementation is primarily used for testing and development.
    While it implements the full interface, it's not actually distributed
    and some features (like watching) are simulated.

    Attributes:
        store: Dictionary storing the key-value pairs
        watchers: Dictionary storing active watchers for keys
        lock: Thread-safe lock for concurrent access
    """

    def __init__(self, logger, default_json_file_path: Optional[str] = None) -> None:
        """Initialize an empty in-memory store."""
        logger.debug("Initializing InMemoryKeyValueStore")
        self.store: Dict[str, KeyData[T]] = {}
        # Keys written with a TTL, the only ones that can expire: sweeping every key made each operation cost as many checks as the store has keys.
        self._expiring: set[str] = set()
        self.watchers: Dict[str, List[tuple[Callable[[Optional[T]], None], Any]]] = {}
        self.lock = Lock()

        if default_json_file_path:
            self.json_file_path = default_json_file_path
            self.store = self._load_from_json(self.json_file_path)

        logger.debug("InMemoryKeyValueStore initialized")

    @property
    def client(self) -> None:
        """In-memory store has no underlying network client."""
        return None

    def _load_from_json(self, json_file_path: str) -> Dict[str, KeyData[T]]:
        """Load data from a JSON file."""
        with open(json_file_path, 'r') as file:
            data = json.load(file)
        return {key: KeyData(value, None) for key, value in data.items()}

    def _cleanup_expired_keys(self) -> None:
        """Clean up expired keys synchronously."""
        expired_keys = []
        for key in list(self._expiring):
            data = self.store.get(key)
            if data is None or data.expiry is None:
                self._expiring.discard(key)  # deleted, or written again without a TTL
            elif data.is_expired():
                del self.store[key]
                self._expiring.discard(key)
                expired_keys.append(key)
        if expired_keys:
            logger.debug("Removed %d expired keys", len(expired_keys))

    def _notify_watchers(self, key: str, value: Optional[T]) -> None:
        """Notify all watchers of a key about value changes."""
        logger.debug("Notifying watchers for key: %s", key)
        if key in self.watchers:
            logger.debug("Found %d watchers", len(self.watchers[key]))
            for callback, watch_id in self.watchers[key]:
                try:
                    logger.debug("Executing callback for watch_id: %s", watch_id)
                    callback(value)
                    logger.debug("Callback executed successfully")
                except Exception as e:
                    logger.error("Error in watcher callback: %s", error_text(e))
                    logger.exception("Detailed error:")

    async def create_key(self, key: str, value: T, overwrite: bool = True, ttl: Optional[int] = None) -> bool:
        """
        Create a new key-value pair in the store.

        Args:
            key: The key to create
            value: The value to associate with the key
            overwrite: If True, overwrite existing key. If False, skip if key exists.
            ttl: Optional time-to-live in seconds

        Returns:
            True if the key was created or updated, False if the key already
            existed and overwrite was False.
        """
        logger.debug("Creating key: %s", key)
        logger.debug("TTL: %s seconds", ttl if ttl else "None")

        with self.lock:
            self._cleanup_expired_keys()
            if key in self.store and not self.store[key].is_expired() and not overwrite:
                logger.debug("Skipping existing key: %s", key)
                return False  # Key was not created (already exists)

            logger.debug("Storing new key-value pair")
            self.store[key] = KeyData(value, ttl)
            if ttl:
                self._expiring.add(key)
            logger.debug("Notifying watchers")
            self._notify_watchers(key, value)
            logger.debug("Key created successfully")
            return True

    async def update_value(self, key: str, value: T, ttl: Optional[int] = None) -> None:
        """
        Update the value for an existing key.

        Args:
            key: The key to update
            value: The new value
            ttl: Optional time-to-live in seconds

        Raises:
            KeyError: If the key doesn't exist or has expired
        """
        logger.debug("Updating key: %s", key)
        logger.debug("TTL: %s seconds", ttl if ttl else "None")

        with self.lock:
            self._cleanup_expired_keys()
            if key not in self.store or self.store[key].is_expired():
                raise KeyError(f'Key "{key}" does not exist.')

            logger.debug("Updating value")
            self.store[key] = KeyData(value, ttl)
            if ttl:
                self._expiring.add(key)
            logger.debug("Notifying watchers")
            self._notify_watchers(key, value)
            logger.debug("Value updated successfully")

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Optional[T]:
        """
        Retrieve the value associated with a key.

        Args:
            key: The key to retrieve

        Returns:
            The value associated with the key, or None if the key doesn't exist or has expired
        """
        logger.debug("Getting value for key: %s", key)

        with self.lock:
            self._cleanup_expired_keys()
            if key in self.store:
                data = self.store[key]
                if not data.is_expired():
                    if not isinstance(data.value, RawBytes):
                        return data.value
                    try:
                        return json.loads(data.value)
                    except json.JSONDecodeError:
                        return data.value.decode()  # as the real stores read text that is not JSON (a ciphertext)
                else:
                    logger.debug("Key exists but has expired")
            else:
                logger.debug("Key not found")
            return None

    @staticmethod
    def _raw_of(value: object) -> bytes:
        if isinstance(value, RawBytes):
            return bytes(value)
        return json.dumps(value, sort_keys=True, default=str).encode("utf-8")

    async def get_raw(self, key: str) -> Optional[bytes]:
        with self.lock:
            self._cleanup_expired_keys()
            data = self.store.get(key)
            if data is None or data.is_expired():
                return None
            return self._raw_of(data.value)

    def _guard_holds(self, guard: "Optional[WriteGuard]") -> bool:
        if guard is None:
            return True
        data = self.store.get(guard[0])
        return data is not None and not data.is_expired() and self._raw_of(data.value) == guard[1]

    async def compare_and_set(
        self, key: str, expected_raw: Optional[bytes], new_value: T, *, guard: "Optional[WriteGuard]" = None
    ) -> bool:
        with self.lock:
            self._cleanup_expired_keys()
            if not self._guard_holds(guard):
                return False
            data = self.store.get(key)
            current = None if data is None or data.is_expired() else self._raw_of(data.value)
            if current != expected_raw:
                return False
            swapped = KeyData(new_value, None)
            if current is not None:
                swapped.expiry = data.expiry  # kept, as Redis KEEPTTL does
            self.store[key] = swapped
            self._notify_watchers(key, new_value)
            return True

    async def compare_and_delete(self, key: str, expected_raw: bytes, *, guard: "Optional[WriteGuard]" = None) -> bool:
        with self.lock:
            self._cleanup_expired_keys()
            if not self._guard_holds(guard):
                return False
            data = self.store.get(key)
            if data is None or data.is_expired() or self._raw_of(data.value) != expected_raw:
                return False
            del self.store[key]
            self._notify_watchers(key, None)
            return True

    async def delete_key(self, key: str) -> bool:
        """
        Delete a key-value pair from the store.

        Args:
            key: The key to delete

        Returns:
            True if the key was deleted, False if it didn't exist
        """
        logger.debug("Deleting key: %s", key)

        with self.lock:
            self._cleanup_expired_keys()
            if key in self.store:
                logger.debug("Key found, removing")
                del self.store[key]
                logger.debug("Notifying watchers")
                self._notify_watchers(key, None)
                logger.debug("Key deleted successfully")
                return True

            logger.debug("Key not found, nothing to delete")
            return False

    async def get_all_keys(self) -> List[str]:
        """
        Retrieve all non-expired keys in the store.

        Returns:
            List of all valid keys in the store
        """
        logger.debug("Getting all non-expired keys")

        with self.lock:
            self._cleanup_expired_keys()
            valid_keys = [
                key for key, data in self.store.items() if not data.is_expired()
            ]
            logger.debug("Found %d valid keys", len(valid_keys))
            return valid_keys

    async def watch_key(
        self,
        key: str,
        callback: Callable[[Optional[T]], None],
        error_callback: Optional[Callable[[Exception], None]] = None,
    ) -> int:
        """
        Watch a key for changes and execute callbacks when changes occur.

        Args:
            key: The key to watch
            callback: Function to call when the value changes
            error_callback: Optional function to call when errors occur

        Returns:
            Watch identifier that can be used to cancel the watch
        """
        logger.debug("Setting up watch for key: %s", key)
        watch_id = id(callback)
        logger.debug("Generated watch_id: %s", watch_id)

        with self.lock:
            if key not in self.watchers:
                logger.debug("Creating new watcher list for key")
                self.watchers[key] = []
            self.watchers[key].append((callback, watch_id))
            logger.debug(
                "Watch setup complete. Total watchers for key: %d",
                len(self.watchers[key]),
            )
        return watch_id

    async def cancel_watch(self, key: str, watch_id: str) -> None:
        """
        Cancel a watch operation.

        Args:
            key: The key being watched
            watch_id: The watch identifier returned from watch_key
        """
        logger.debug("Canceling watch for key: %s, watch_id: %s", key, watch_id)

        with self.lock:
            if key in self.watchers:
                original_count = len(self.watchers[key])
                self.watchers[key] = [
                    (cb, wid) for cb, wid in self.watchers[key] if wid != watch_id
                ]
                new_count = len(self.watchers[key])
                logger.debug("Removed %d watchers", original_count - new_count)

                if not self.watchers[key]:
                    logger.debug("No more watchers for key, removing watcher list")
                    del self.watchers[key]
                logger.debug("Watch canceled successfully")
            else:
                logger.debug("No watchers found for key")

    async def list_keys_in_directory(self, directory: str) -> List[str]:
        """
        List all non-expired keys under a specific directory prefix.

        Args:
            directory: The directory prefix to search under

        Returns:
            List of keys under the specified directory
        """
        logger.debug("Listing keys in directory")

        with self.lock:
            self._cleanup_expired_keys()
            matching_keys = [
                key
                for key, data in self.store.items()
                if key.startswith(directory) and not data.is_expired()
            ]
            logger.debug("Found %d matching keys", len(matching_keys))
            return matching_keys

    async def close(self) -> None:
        """Clean up resources."""
        logger.debug("Closing InMemoryKeyValueStore")

        with self.lock:
            logger.debug("Clearing store and watchers")
            store_count = len(self.store)
            watcher_count = len(self.watchers)
            self.store.clear()
            self.watchers.clear()
            logger.debug(
                "Cleared %d stored items and %d watchers", store_count, watcher_count
            )
