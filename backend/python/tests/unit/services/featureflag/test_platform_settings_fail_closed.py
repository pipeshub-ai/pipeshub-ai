"""`read_platform_feature_flag(..., fail_closed=True)` (main #4430).

The default is the flag's release default (`PLATFORM_FLAG_DEFAULTS`, UX2): `ENABLE_MCP` is on,
`ENABLE_SOFT_DELETE` off.

`ConfigurationService.get_config` answers `default` for a store outage unless it is
asked to raise, so for a flag whose default is on, "could not read" looks like "never
saved" and silently undoes an admin's opt-out. `fail_closed` asks it to raise and
answers False instead; without it the helper behaves exactly as before.
"""

from __future__ import annotations

import logging

from app.services.featureflag.platform_settings import (
    PLATFORM_SETTINGS_KEY,
    read_platform_feature_flag,
)
from app.utils import error_class
from app.utils.logger import log_record_fields


class _Store:
    """Same failure contract as `ConfigurationService.get_config`."""

    def __init__(self, settings: dict[str, object] | None = None, *, fail: bool = False) -> None:
        self._settings = settings
        self._fail = fail
        self.calls: list[dict[str, object]] = []

    async def get_config(
        self, key: str, default: object = None, use_cache: bool = False, *, raise_on_error: bool = False,
    ) -> object:
        self.calls.append({"key": key, "use_cache": use_cache, "raise_on_error": raise_on_error})
        if self._fail:
            if raise_on_error:
                raise RuntimeError("store unreachable")
            return default
        return self._settings if self._settings is not None else default


class TestFailClosed:
    async def test_asks_the_store_to_raise_instead_of_answering_the_default(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_MCP": True}})
        await read_platform_feature_flag("ENABLE_MCP", store, fail_closed=True)
        assert store.calls == [{"key": PLATFORM_SETTINGS_KEY, "use_cache": False, "raise_on_error": True}]

    async def test_an_unreadable_store_answers_false_even_when_the_default_is_on(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_MCP": False}}, fail=True)
        assert await read_platform_feature_flag("ENABLE_MCP", store, fail_closed=True) is False

    async def test_never_saved_settings_still_answer_the_default(self) -> None:
        assert await read_platform_feature_flag("ENABLE_MCP", _Store(), fail_closed=True) is True

    async def test_an_absent_flag_key_still_answers_the_default(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_SKILLS": False}})
        assert await read_platform_feature_flag("ENABLE_MCP", store, fail_closed=True) is True

    async def test_a_saved_value_is_respected(self) -> None:
        store = _Store({"featureFlags": {"enable_mcp": False}})
        assert await read_platform_feature_flag("ENABLE_MCP", store, fail_closed=True) is False


class TestDefaultBehaviourIsUnchanged:
    async def test_does_not_pass_raise_on_error_so_every_store_double_still_works(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_MCP": True}})
        await read_platform_feature_flag("ENABLE_SOFT_DELETE", store)
        assert store.calls[0]["raise_on_error"] is False

    async def test_an_unreadable_store_still_answers_the_default(self) -> None:
        store = _Store(fail=True)
        assert await read_platform_feature_flag("ENABLE_MCP", store) is True
        assert await read_platform_feature_flag("ENABLE_SOFT_DELETE", store) is True


class _LoggingStore(_Store):
    """The real store logs the failure it raises (config.read_failed)."""

    async def get_config(self, key: str, default: object = None, use_cache: bool = False, *,
                         raise_on_error: bool = False) -> object:
        try:
            return await super().get_config(key, default, use_cache, raise_on_error=raise_on_error)
        except RuntimeError as e:
            error_class.log_failure(logging.getLogger("test.config"), "config.read_failed", e, level=logging.WARNING)
            raise


async def test_a_failure_the_store_already_logged_still_says_what_stood_in(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    assert await read_platform_feature_flag("ENABLE_MCP", _LoggingStore(fail=True), fail_closed=True) is False

    (line,) = [r for r in caplog.records if r.getMessage() == "feature_flags.read_failed"]
    fields = log_record_fields(line)
    assert line.levelno == logging.WARNING and fields["fallback"] == "ENABLE_MCP=False"
    assert "error_message" not in fields and line.exc_info is None  # the store's line has the text
