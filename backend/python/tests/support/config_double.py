"""``config_service`` doubles that also have the read-modify-write methods, built on their own ``get_config`` /
``set_config`` doubles, so a test can keep asserting on what was read and what was saved. The real compare-and-set,
and what happens when a value cannot be read, are covered against the real service (tests/unit/config,
tests/unit/connectors/test_oauth_config_rmw_unreadable.py, tests/integration/kv).
"""

import copy
import inspect
from typing import Any

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigSnapshot,
    ConfigStoreUnavailable,
)


async def _read(service: Any, key: str, default: Any) -> Any:  # noqa: ANN401
    """As the real service: a store that can't be reached is ``ConfigStoreUnavailable`` (503)."""
    try:
        try:
            value = service.get_config(key, default=default, use_cache=False)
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

    service.read_config_for_update = read_config_for_update
    service.write_config_if_unchanged = write_config_if_unchanged
    service.update_config = update_config
    return service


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

    for fn in (update_config, read_config_for_update, write_config_if_unchanged):
        if not hasattr(cls, fn.__name__):
            setattr(cls, fn.__name__, fn)
    return cls
