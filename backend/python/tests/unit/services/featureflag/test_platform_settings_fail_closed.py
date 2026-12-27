"""`read_platform_feature_flag` when the store cannot be reached.

`ConfigurationService.get_config` answers `default` for a store outage unless it is asked to raise, so "could not
read" would look like "never saved". Whenever that default is not the flag's registry safe value (or the caller passes
`fail_closed=True`), the read raises and the outage answers the safe value; a flag whose safe value is "refuse"
re-raises. A flag whose default is its safe value reads as before (no `raise_on_error`, so every store double works).
The default is the flag's release default (`PLATFORM_FLAG_DEFAULTS`, UX2).
"""

from __future__ import annotations

import logging

import pytest

from app.services.featureflag.platform_settings import (
    PLATFORM_FLAG_DEFAULTS,
    PLATFORM_SETTINGS_KEY,
    feature_flag_safe_values,
    flag_safe_value,
    is_actions_enabled,
    is_skills_enabled,
    is_soft_delete_enabled,
    is_user_context_enabled,
    read_platform_feature_flag,
)
from app.services.featureflag.provider.etcd import EtcdProvider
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
        store = _Store({"featureFlags": {"ENABLE_ACTIONS": True}})
        await read_platform_feature_flag("ENABLE_ACTIONS", store)
        assert store.calls == [{"key": PLATFORM_SETTINGS_KEY, "use_cache": False, "raise_on_error": True}]

    async def test_an_unreadable_store_answers_the_safe_value_even_when_the_default_is_on(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_ACTIONS": True}}, fail=True)
        assert await read_platform_feature_flag("ENABLE_ACTIONS", store) is False

    async def test_an_unreadable_store_refuses_a_flag_whose_safe_value_is_refuse(self) -> None:
        with pytest.raises(RuntimeError):
            await read_platform_feature_flag("ENABLE_SOFT_DELETE", _Store(fail=True), fail_closed=True)

    async def test_never_saved_settings_still_answer_the_default(self) -> None:
        assert await read_platform_feature_flag("ENABLE_ACTIONS", _Store()) is True

    async def test_an_absent_flag_key_still_answers_the_default(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_OTHER": False}})
        assert await read_platform_feature_flag("ENABLE_ACTIONS", store) is True

    async def test_a_saved_value_is_respected(self) -> None:
        store = _Store({"featureFlags": {"enable_actions": False}})
        assert await read_platform_feature_flag("ENABLE_ACTIONS", store) is False


class TestAFlagWhoseDefaultIsItsSafeValue:
    async def test_does_not_pass_raise_on_error_so_every_store_double_still_works(self) -> None:
        store = _Store({"featureFlags": {"ENABLE_API_TOOLSETS": True}})
        await read_platform_feature_flag("ENABLE_API_TOOLSETS", store)
        assert store.calls[0]["raise_on_error"] is False

    async def test_an_unreadable_store_answers_the_default_which_is_the_safe_value(self) -> None:
        assert await read_platform_feature_flag("ENABLE_API_TOOLSETS", _Store(fail=True)) is False


class _Outage:
    """A store that cannot be reached, with `ConfigurationService.get_config`'s contract: the default unless asked to
    raise, then `ConnectionError` (the type a store outage surfaces as)."""

    async def get_config(
        self, key: str, default: object = None, use_cache: bool = False, *, raise_on_error: bool = False,
    ) -> object:
        if raise_on_error:
            raise ConnectionError("store unreachable")
        return default


GATES = [(is_actions_enabled, "ENABLE_ACTIONS"), (is_skills_enabled, "ENABLE_SKILLS"),
         (is_user_context_enabled, "ENABLE_USER_CONTEXT")]
GATE_IDS = ["actions", "skills", "user-context"]


class TestOnByDefaultFlagsUseTheirSafeValueInAnOutage:
    """Actions, Skills and user context are on by default and an admin may switch them off; a store outage must not
    switch them back on. They answer their registry safe value (off)."""

    @pytest.mark.parametrize(("gate", "flag"), GATES, ids=GATE_IDS)
    async def test_a_store_outage_answers_the_safe_value(self, gate: object, flag: str) -> None:
        assert flag_safe_value(flag) is False
        assert await gate(_Outage()) is False  # type: ignore[operator]

    @pytest.mark.parametrize(("gate", "flag"), GATES, ids=GATE_IDS)
    async def test_never_saved_settings_still_answer_on(self, gate: object, flag: str) -> None:
        assert await gate(_Store()) is True  # type: ignore[operator]


async def test_soft_delete_is_refused_while_the_store_cannot_be_reached() -> None:
    """Its safe value is "refuse": an outage must not turn an admin's opt-in (trash) into hard deletes."""
    assert flag_safe_value("ENABLE_SOFT_DELETE") == "refuse"
    with pytest.raises(ConnectionError):
        await is_soft_delete_enabled(_Outage())
    assert await is_soft_delete_enabled(_Store()) is True  # never saved: on, the release default


@pytest.mark.parametrize("flag", sorted(set(feature_flag_safe_values()) & set(PLATFORM_FLAG_DEFAULTS)))
@pytest.mark.parametrize("default", [True, False])
async def test_every_flag_answers_its_safe_value_in_an_outage_whatever_its_release_default(
    flag: str, default: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every flag read here, with either release default: an outage answers the safe value, or refuses."""
    monkeypatch.setitem(PLATFORM_FLAG_DEFAULTS, flag, default)
    safe = flag_safe_value(flag)
    if safe == "refuse":
        with pytest.raises(ConnectionError):
            await read_platform_feature_flag(flag, _Outage())
    else:
        assert await read_platform_feature_flag(flag, _Outage()) is safe


class _Provider:
    def __init__(self, known: bool, value: bool | None = None) -> None:
        self.known, self.value = known, value

    def flags_known(self) -> bool:
        return self.known

    def is_feature_enabled(self, flag: str, default: bool = False) -> bool:
        return default if self.value is None else self.value


class TestTheFlagServicePath:
    """Processes that read the flags through FeatureFlagService (no config service on the call)."""

    async def test_an_outage_keeps_the_flags_of_the_last_read_that_worked(self) -> None:
        provider = EtcdProvider.__new__(EtcdProvider)
        provider._flags, provider._loaded = {}, False
        provider._config_service = _Store({"featureFlags": {"ENABLE_ACTIONS": False, "ENABLE_SKILLS": True}})
        await provider.refresh()
        provider._config_service = _Outage()
        await provider.refresh()
        assert provider.get_flag_value("ENABLE_ACTIONS") is False
        assert provider.get_flag_value("ENABLE_SKILLS") is True

    async def test_before_any_read_worked_a_flag_answers_its_safe_value(self) -> None:
        provider = EtcdProvider.__new__(EtcdProvider)
        provider._flags, provider._loaded, provider._config_service = {}, False, _Outage()
        await provider.refresh()
        assert provider.flags_known() is False
        assert provider.get_flag_value("ENABLE_ACTIONS") is False
        assert provider.get_flag_value("ENABLE_SOFT_DELETE") is None  # "refuse": the caller decides (below)

    async def test_a_refuse_flag_is_refused_while_the_flags_were_never_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.config.configuration_service import ConfigStoreUnavailable
        from app.services.featureflag.featureflag import FeatureFlagService

        monkeypatch.setattr(FeatureFlagService, "get_service", classmethod(lambda cls: _Provider(known=False)))
        with pytest.raises(ConfigStoreUnavailable):
            await is_soft_delete_enabled(None)
        monkeypatch.setattr(FeatureFlagService, "get_service", classmethod(lambda cls: _Provider(known=True, value=True)))
        assert await is_soft_delete_enabled(None) is True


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
    assert await read_platform_feature_flag("ENABLE_ACTIONS", _LoggingStore(fail=True), fail_closed=True) is False

    (line,) = [r for r in caplog.records if r.getMessage() == "feature_flags.read_failed"]
    fields = log_record_fields(line)
    assert line.levelno == logging.WARNING and fields["fallback"] == "ENABLE_ACTIONS=False"
    assert "error_message" not in fields and line.exc_info is None  # the store's line has the text
