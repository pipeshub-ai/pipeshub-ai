from abc import ABC, abstractmethod
from collections.abc import Collection
from typing import Any, Callable, Generic, List, Optional, TypeVar

T = TypeVar("T")


class RawBytes(bytes):
    """A value a backend's ``compare_and_set`` stores exactly as these bytes, without its serializer: recovery puts
    quarantined bytes back byte for byte (still ciphertext under the key that wrote them)."""


# A write guard: ``(key, raw)``. A guarded write lands only if ``key`` still holds exactly ``raw``, checked in the same
# store operation as the write (the key fence: a SECRET_KEY change can't slip in between the check and the write).
WriteGuard = tuple[str, bytes]


class StoredValueUnreadable(ConnectionError):
    """A value is stored but the backend's deserializer cannot turn its bytes into a value.

    Raised by a backend's ``get_key(..., raise_on_error=True)``; the encrypted stores always ask, so bytes that are
    present and unreadable never read as an absent key.
    """


class KeyValueStore(ABC, Generic[T]):
    """
    Abstract base class defining the interface for distributed key-value stores.

    This interface provides a common contract for different key-value store implementations,
    ensuring consistent behavior across different backends.

    Type Parameters:
        T: The type of values stored in the key-value store
    """

    @property
    @abstractmethod
    def client(self) -> Optional[object]:
        """
        Expose the underlying client for watchers and diagnostics.

        Returns:
            The underlying client instance (e.g., Redis client, etcd3 client),
            or None if not connected.
        """
        pass

    @abstractmethod
    async def create_key(self, key: str, value: T, overwrite: bool = True, ttl: Optional[int] = None) -> bool:
        """
        Create a new key-value pair in the store.

        Args:
            key: The key to create
            value: The value to associate with the key
            overwrite: If True, overwrite existing key. If False, skip if key exists.
            ttl: Optional time-to-live in seconds

        Returns:
            True if the key was created or updated, False if the key already existed
            and overwrite was False.

        Raises:
            ValueError: If the key or value is invalid
            ConnectionError: If the store is unavailable
        """
        pass

    @abstractmethod
    async def update_value(self, key: str, value: T, ttl: Optional[int] = None) -> None:
        """
        Update the value for an existing key.

        Args:
            key: The key to update
            value: The new value
            ttl: Optional time-to-live in seconds

        Raises:
            KeyError: If the key doesn't exist
            ValueError: If the value is invalid
            ConnectionError: If the store is unavailable
        """
        pass

    @abstractmethod
    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Optional[T]:
        """
        Retrieve the value associated with a key.

        Args:
            key: The key to retrieve

        Returns:
            The value associated with the key, or None if the key doesn't exist

        Raises:
            ConnectionError: If the store is unavailable

        ``raise_on_error=True`` re-raises a failure to read instead of answering
        ``None``, so a caller can tell an unreadable store from a missing key.
        A key that is not set is still ``None``.
        """
        pass

    async def get_keys(self, keys: list[str]) -> "dict[str, Optional[T]]":
        """``get_key`` for each of ``keys``: ``{key: value, or None when it is not set}``.

        A store that reads many keys in one round trip overrides it. A failed read raises ``ConnectionError``
        for all of them; a stored value that cannot be decoded reads as ``None``, as in ``get_key``.
        """
        return {key: await self.get_key(key) for key in dict.fromkeys(keys)}

    async def get_raw(self, key: str) -> Optional[bytes]:
        """The bytes stored under ``key`` exactly as the backend holds them, or ``None`` when nothing is stored.

        Never cached and never decoded: the value a read-modify-write hands back to
        :meth:`compare_and_set` as ``expected_raw``.
        """
        raise NotImplementedError

    async def compare_and_set(
        self, key: str, expected_raw: Optional[bytes], new_value: T, *, guard: Optional[WriteGuard] = None
    ) -> bool:
        """Store ``new_value`` only if the stored bytes still equal ``expected_raw`` (``None``: only if nothing is stored),
        and, with ``guard``, only if the guard key still holds the guard's bytes, in one store operation. A swap keeps the
        key's expiry, as Redis ``KEEPTTL`` does: a key written with a TTL still expires when it would have, and one without
        a TTL stays without.

        Returns ``False`` when another writer changed the key or the guard key. A backend
        failure raises, so an outage is never reported as a conflict.
        """
        raise NotImplementedError

    def decode_raw(self, key: str, raw: bytes) -> Optional[T]:
        """Decode bytes :meth:`get_raw` returned for ``key`` as a read would; raises when they cannot be read.

        Lets a caller judge the exact bytes it will compare-and-set against, not a second read of the key.
        """
        raise NotImplementedError

    async def compare_and_delete(self, key: str, expected_raw: bytes, *, guard: Optional[WriteGuard] = None) -> bool:
        """Delete ``key`` only if the stored bytes still equal ``expected_raw`` (and, with ``guard``, the guard key still
        holds the guard's bytes, in the same operation).

        Returns ``False`` when another writer changed or removed the key, or changed the guard key. A backend failure raises.
        """
        raise NotImplementedError

    async def get_for_update(self, key: str) -> "tuple[Optional[T], Optional[bytes]]":
        """``(value, raw)`` read for a read-modify-write: the decoded value and the exact bytes to hand to :meth:`compare_and_set`.

        Both are ``None`` when nothing is stored. A stored value that cannot be read raises.
        """
        raw = await self.get_raw(key)
        return (None if raw is None else await self.get_key(key, raise_on_error=True)), raw

    @abstractmethod
    async def delete_key(self, key: str) -> bool:
        """
        Delete a key-value pair from the store.

        Args:
            key: The key to delete

        Returns:
            True if the key was deleted, False if it didn't exist

        Raises:
            ConnectionError: If the store is unavailable
        """
        pass

    @abstractmethod
    async def get_all_keys(self) -> List[str]:
        """
        Retrieve all keys in the store.

        Returns:
            List of all keys in the store

        Raises:
            ConnectionError: If the store is unavailable
        """
        pass

    @abstractmethod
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

        Raises:
            ConnectionError: If the store is unavailable
            NotImplementedError: If watching is not supported
        """
        pass

    @abstractmethod
    async def cancel_watch(self, key: str, watch_id: str) -> None:
        """
        Cancel a watch for a key.
        """
        pass

    @abstractmethod
    async def list_keys_in_directory(self, directory: str) -> List[str]:
        """
        List all keys under a specific directory prefix.

        Args:
            directory: The directory prefix to search under

        Returns:
            List of keys under the specified directory

        Raises:
            ConnectionError: If the store is unavailable
        """
        pass

    @abstractmethod
    async def close(self) -> None:
        """
        Clean up resources and close connections.

        This method should be called when the store is no longer needed.
        """
        pass

    # -------------------------------------------------------------------
    # Cross-process change notification (R15). Concrete with a no-op
    # default rather than abstract: single-process stores (in-memory) have
    # nothing to notify, and every existing implementation predates this
    # method. Backends that DO support cross-process notification (Redis
    # via Pub/Sub, etcd via its native watch) override all three so
    # ``ConfigurationService`` never branches on store type or reaches for
    # a ``client`` property to get there.
    # -------------------------------------------------------------------

    async def subscribe_changes(
        self, callback: Callable[[str], None], *, keys: Collection[str] | None = None
    ) -> Optional[Any]:
        """Subscribe to notifications that some key changed in another process.

        ``callback`` receives the changed key, or the sentinel
        ``"__CLEAR_ALL__"`` meaning every cached value should be dropped.

        ``keys`` limits the subscription to these keys where the store can (etcd watches each one instead of every
        key, which a sandbox-plane component's role may not read: R38IDENT-FU-9). A store whose notifications are one
        channel ignores it.

        Returns an opaque subscription handle to pass to
        :meth:`unsubscribe_changes`, or ``None`` if this store has no
        cross-process notification mechanism (the default).
        """
        return None

    async def publish_change(self, key: str) -> None:
        """Notify other processes that ``key`` changed. No-op by default."""
        return None

    async def publish_heartbeat(self, key: str) -> None:
        """Make a notification for ``key``, which no value stands behind, reach every subscriber, this process's
        included. :meth:`publish_change` unless the store's notifications come only from writes."""
        await self.publish_change(key)

    async def unsubscribe_changes(self, handle: Any) -> None:  # noqa: ANN401
        """Cancel a subscription returned by :meth:`subscribe_changes`. No-op by default."""
        return None
