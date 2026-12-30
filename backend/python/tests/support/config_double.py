"""``config_service`` doubles that also have the read-modify-write methods, built on their own ``get_config`` /
``set_config`` doubles, so a test can keep asserting on what was read and what was saved. The real compare-and-set,
and what happens when a value cannot be read, are covered against the real service (tests/unit/config,
tests/unit/connectors/test_oauth_config_rmw_unreadable.py, tests/integration/kv).
"""

import copy
import inspect
from typing import Any
from unittest.mock import Mock

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    ConfigSnapshot,
    ConfigStoreUnavailable,
)


async def _read(service: Any, key: str, default: Any) -> Any:  # noqa: ANN401
    """As the real service: a store that can't be reached is ``ConfigStoreUnavailable`` (503)."""
    try:
        try:
            # As the real update_config: a read that fails raises, never reads as "absent".
            value = service.get_config(key, default=default, use_cache=False, raise_on_error=True)
            return await value if inspect.isawaitable(value) else value
        except TypeError:
            value = service.get_config(key)
            return await value if inspect.isawaitable(value) else value
    except ConfigStoreUnavailable:
        raise
    except ConnectionError as e:
        raise ConfigStoreUnavailable(key) from e


async def _save(service: Any, key: str, value: Any) -> Any:  # noqa: ANN401
    try:
        return await service.set_config(key, value)
    except ConfigStoreUnavailable:
        raise
    except ConnectionError as e:
        raise ConfigStoreUnavailable(key) from e


async def _delete_if_unchanged(service: Any, key: str, snapshot: ConfigSnapshot) -> None:  # noqa: ANN401
    """As the real ``delete_config_if_unchanged``, comparing the decoded value read (a double's snapshot holds no stored
    bytes): a snapshot of an absent key deletes nothing; a key gone or changed since raises ``ConfigConflict``."""
    if snapshot.value is None:
        return
    current = await _read(service, key, None)
    if current is None or current != snapshot.value:
        raise ConfigConflict(key)
    await service.delete_config(key)


def _copy(value: Any) -> Any:  # noqa: ANN401
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def bridge_cas(service: Any, *, raise_on_failure: bool = False) -> Any:  # noqa: ANN401
    """``raise_on_failure``: a ``set_config`` that answers ``False`` makes ``update_config`` raise, as a failed store write does.
    Off by default so a test written for ``set_config``'s answer keeps asserting what the caller does with it."""

    async def read_config_for_update(key: str, default: Any = None) -> ConfigSnapshot:  # noqa: ANN401
        value = await _read(service, key, default)
        return ConfigSnapshot(_copy(default if value is None else value), b"stored")

    async def write_config_if_unchanged(key: str, snapshot: ConfigSnapshot, value: Any) -> None:  # noqa: ANN401
        if await _save(service, key, value) is False:
            raise ConfigStoreUnavailable(key)

    async def update_config(key: str, mutate: Any, *, default: Any = None, **_: Any) -> bool:  # noqa: ANN401
        value = await _read(service, key, default)
        updated = mutate(_copy(default if value is None else value))
        if inspect.isawaitable(updated):
            updated = await updated
        if updated is NO_CHANGE:
            return True
        if await _save(service, key, updated) is False:
            if raise_on_failure:
                raise ConfigStoreUnavailable(key)
            return False
        return True

    async def create_config_if_absent(key: str, value: Any, *, ttl_seconds: int | None = None, **_: Any) -> bool:  # noqa: ANN401
        if ttl_seconds is not None:
            return True  # a lease or a lock: free, as a bare mock answered before
        # The create itself (not the existence check) is what these doubles watch; the real check is tested on the stores.
        return await _save(service, key, value) is not False

    async def compare_and_set_config(key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        if await _read(service, key, None) != expected:
            return False
        if await _save(service, key, new) is False:
            raise ConfigStoreUnavailable(key)
        return True

    async def delete_config_if_unchanged(key: str, snapshot: ConfigSnapshot) -> None:
        await _delete_if_unchanged(service, key, snapshot)

    service.read_config_for_update = read_config_for_update
    service.delete_config_if_unchanged = delete_config_if_unchanged
    if _unconfigured(getattr(service, "compare_and_set_config", None)):
        service.compare_and_set_config = compare_and_set_config
    service.write_config_if_unchanged = write_config_if_unchanged
    service.update_config = update_config
    if _unconfigured(getattr(service, "create_config_if_absent", None)):
        # A create the test did not set up goes through its set_config, as a write it can watch or fail.
        service.create_config_if_absent = create_config_if_absent
    return service


def _unconfigured(method: Any) -> bool:  # noqa: ANN401
    """Missing, or a mock's auto-created attribute with no answer or side effect of its own."""
    if method is None:
        return True
    return isinstance(method, Mock) and method.side_effect is None and isinstance(method.return_value, Mock)


def bridge_cas_class(cls: type) -> type:
    """The same for a hand-written fake class that defines ``get_config`` and ``set_config``."""

    async def update_config(self: Any, key: str, mutate: Any, *, default: Any = None, **_: Any) -> bool:  # noqa: ANN401
        value = await _read(self, key, default)
        updated = mutate(_copy(default if value is None else value))
        if inspect.isawaitable(updated):
            updated = await updated
        if updated is NO_CHANGE:
            return True
        if await _save(self, key, updated) is False:
            raise ConfigStoreUnavailable(key)
        return True

    async def read_config_for_update(self: Any, key: str, default: Any = None) -> ConfigSnapshot:  # noqa: ANN401
        value = await _read(self, key, default)
        return ConfigSnapshot(_copy(default if value is None else value), b"stored")

    async def write_config_if_unchanged(self: Any, key: str, snapshot: ConfigSnapshot, value: Any) -> None:  # noqa: ANN401
        if await _save(self, key, value) is False:
            raise ConfigStoreUnavailable(key)

    async def create_config_if_absent(self: Any, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        # Through the fake's own set_config, so a test that makes it fail sees the create fail too.
        if await _read(self, key, None) is not None:
            return False
        return await _save(self, key, value) is not False

    async def compare_and_set_config(self: Any, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        if await _read(self, key, None) != expected:
            return False
        if await _save(self, key, new) is False:
            raise ConfigStoreUnavailable(key)
        return True

    async def delete_config_if_unchanged(self: Any, key: str, snapshot: ConfigSnapshot) -> None:  # noqa: ANN401
        await _delete_if_unchanged(self, key, snapshot)

    for fn in (update_config, read_config_for_update, write_config_if_unchanged, create_config_if_absent, compare_and_set_config,
               delete_config_if_unchanged):
        if not hasattr(cls, fn.__name__):
            setattr(cls, fn.__name__, fn)
    return cls
