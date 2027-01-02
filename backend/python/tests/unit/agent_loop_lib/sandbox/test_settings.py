"""Tests for SandboxSettings and EnvSandboxSettingsLoader."""

from __future__ import annotations

import logging

import pytest

from app.agent_loop_lib.sandbox.coding.base import SandboxContext
from app.agent_loop_lib.sandbox.coding.settings import (
    ConfigServiceSandboxSettingsLoader,
    EnvSandboxSettingsLoader,
    GovernorSettings,
    SandboxSettings,
    SandboxUnavailableError,
)

_SANDBOX_ENV_KEYS = (
    "SANDBOX_MODE",
    "SANDBOX_ALLOW_LOCAL",
    "SANDBOX_DOCKER_IMAGE",
    "SANDBOX_EGRESS_NETWORK",
    "SANDBOX_PIP_INDEX_URL",
    "SANDBOX_NPM_REGISTRY",
    "SANDBOX_ALLOW_NETWORK",
    "E2B_API_KEY",
    "SANDBOX_MAX_TOTAL",
    "SANDBOX_MAX_PER_ORG",
    "SANDBOX_MAX_RUN_TIMEOUT_S",
)


@pytest.fixture(autouse=True)
def _clean_sandbox_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove all sandbox-related env vars before each test."""
    for key in _SANDBOX_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class TestSandboxSettingsDefaults:
    def test_default_settings(self) -> None:
        s = SandboxSettings()
        assert s.backend == "local"
        assert s.allow_network is False
        assert s.max_concurrent_per_request == 5

    def test_governor_settings_default_to_unset(self) -> None:
        g = GovernorSettings()
        assert g.max_total_sandboxes is None
        assert g.max_per_org is None


class TestEnvSandboxSettingsLoader:
    async def test_env_loader_has_no_default_backend(self) -> None:
        with pytest.raises(SandboxUnavailableError):
            await EnvSandboxSettingsLoader().load(SandboxContext())

    async def test_env_loader_local_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())
        assert settings.backend == "local"
        assert settings.backend_options == {}

    async def test_env_loader_docker_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "DOCKER")
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.backend == "docker"
        assert "docker" in settings.backend_options
        opts = settings.backend_options["docker"]
        assert "image" in opts
        assert "egress_network" in opts

    async def test_fm_f1_a_blank_image_or_network_reads_as_unset_as_the_broker_reads_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.sandbox_broker_main import allowed_images

        monkeypatch.setenv("SANDBOX_MODE", "broker")
        monkeypatch.setenv("SANDBOX_DOCKER_IMAGE", "")
        monkeypatch.setenv("SANDBOX_EGRESS_NETWORK", "")
        opts = (await EnvSandboxSettingsLoader().load(SandboxContext())).backend_options["broker"]
        assert opts["image"] in allowed_images()
        assert opts["egress_network"] == "pipeshub_sandbox_egress"

    async def test_env_loader_network_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        monkeypatch.setenv("SANDBOX_ALLOW_NETWORK", "false")
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())
        assert settings.allow_network is False

    @pytest.mark.parametrize(("flag", "expected"), [(None, False), ("false", False), ("true", True)])
    async def test_e2b_internet_follows_the_network_flag(
        self, monkeypatch: pytest.MonkeyPatch, flag: str | None, expected: bool,
    ) -> None:
        """E2B gives a VM the internet unless told otherwise: the loader states it, and the factory's own
        default is off, so no path that builds the backend from these settings hands generated code egress."""
        from app.agent_loop_lib.sandbox.coding.factories.e2b import (
            E2BCodingSandboxFactory,
            E2BFactoryConfig,
        )
        from app.agent_loop_lib.sandbox.coding.registry import build_default_registry
        from app.agent_loop_lib.sandbox.coding.settings import SharedSandboxConfig

        monkeypatch.setenv("SANDBOX_MODE", "e2b")
        if flag is not None:
            monkeypatch.setenv("SANDBOX_ALLOW_NETWORK", flag)
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.backend_options["e2b"] == {"allow_internet_access": expected}
        assert "api_key" not in settings.backend_options["e2b"]
        monkeypatch.setattr(E2BCodingSandboxFactory, "is_installed", lambda _self: True)
        factory = build_default_registry(
            shared_config=SharedSandboxConfig(), backend_options=settings.backend_options,
        ).get("e2b")
        assert factory.config.allow_internet_access is expected
        assert E2BFactoryConfig().allow_internet_access is False

    async def test_env_loader_custom_limits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        monkeypatch.setenv("SANDBOX_MAX_TOTAL", "20")
        monkeypatch.setenv("SANDBOX_MAX_PER_ORG", "5")
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.governor.max_total_sandboxes == 20
        assert settings.governor.max_per_org == 5

    @pytest.mark.parametrize("raw", ["", "abc"])
    async def test_an_empty_or_malformed_cap_is_unset(
        self, monkeypatch: pytest.MonkeyPatch, raw: str,
    ) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        monkeypatch.setenv("SANDBOX_MAX_TOTAL", raw)
        monkeypatch.setenv("SANDBOX_MAX_PER_ORG", raw)
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.governor.max_total_sandboxes is None
        assert settings.governor.max_per_org is None


class TestConfigServiceSandboxSettingsLoader:
    async def test_config_service_loader_raises(self) -> None:
        with pytest.raises(NotImplementedError):
            await ConfigServiceSandboxSettingsLoader().load(SandboxContext())


class TestUnsetModeFailsClosed:
    """`SANDBOX_MODE` unset used to resolve to `local` (`IsolationLevel.HOST`:
    a subprocess on the service host with the host's network). Every shipped
    compose file and the Helm chart set the variable, so nothing legitimate
    relies on the fallback; an install that lands here now gets no code
    execution instead of the least isolated kind.
    """

    def _reset_warning_state(self) -> None:
        from app.agent_loop_lib.sandbox.coding import settings as settings_module

        settings_module._warned_about_host_isolation = False

    async def test_absent_mode_raises_with_guidance(self, monkeypatch) -> None:
        monkeypatch.delenv("SANDBOX_MODE", raising=False)
        self._reset_warning_state()

        with pytest.raises(SandboxUnavailableError) as excinfo:
            await EnvSandboxSettingsLoader().load(SandboxContext())

        message = str(excinfo.value)
        assert "SANDBOX_MODE is not set" in message
        for supported in ("local", "docker", "e2b", "boxd"):
            assert supported in message

    async def test_unavailable_is_a_value_error(self, monkeypatch) -> None:
        """Callers that already treated a bad mode as a config error keep working."""
        monkeypatch.delenv("SANDBOX_MODE", raising=False)
        with pytest.raises(ValueError):
            await EnvSandboxSettingsLoader().load(SandboxContext())

    async def test_explicit_local_warns_once_about_host_isolation(
        self, monkeypatch, caplog,
    ) -> None:
        """`load()` runs on every agent build; the in-process warning is
        emitted once per process so it stays visible instead of becoming
        noise that gets filtered out."""
        import logging

        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        self._reset_warning_state()

        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.backend == "local"
        warnings = [r for r in caplog.records if "SANDBOX_MODE=local" in r.getMessage()]
        assert len(warnings) == 1, f"warned {len(warnings)} times across 5 loads"
        assert "subprocess" in warnings[0].getMessage()

    async def test_isolated_backend_does_not_warn(self, monkeypatch, caplog) -> None:
        import logging

        monkeypatch.setenv("SANDBOX_MODE", "docker")
        self._reset_warning_state()

        with caplog.at_level(logging.WARNING):
            await EnvSandboxSettingsLoader().load(SandboxContext())

        assert "SANDBOX_MODE" not in caplog.text


class TestInvalidSandboxModeIsRejected:
    """A typo'd `SANDBOX_MODE` selected `local` silently — the weakest
    isolation, chosen by the most permissive reading of a value the operator
    clearly meant to be something else. Worse than the unset case: there the
    operator knows they configured nothing, here they believe they configured
    container isolation and got a subprocess on the pod.

    The legacy `app/sandbox/manager.py::get_sandbox_mode` at least logged
    "Unknown SANDBOX_MODE=%s, falling back to local"; the settings loader that
    replaced it dropped even that.
    """

    def _reset_warning_state(self) -> None:
        from app.agent_loop_lib.sandbox.coding import settings as settings_module

        settings_module._warned_about_host_isolation = False

    @pytest.mark.parametrize("value", ["docekr", "daytona", "kubernetes", "e2b2", "loc al"])
    async def test_unrecognised_value_raises(self, monkeypatch, value: str) -> None:
        monkeypatch.setenv("SANDBOX_MODE", value)
        self._reset_warning_state()

        with pytest.raises(ValueError) as excinfo:
            await EnvSandboxSettingsLoader().load(SandboxContext())

        message = str(excinfo.value)
        assert value in message, "the rejected value should be echoed back"
        # And the operator needs to know what IS accepted.
        for supported in ("local", "docker", "e2b", "boxd"):
            assert supported in message.lower()

    @pytest.mark.parametrize(
        "value,expected",
        [("docker", "docker"), ("DOCKER", "docker"), ("Docker", "docker"),
         ("e2b", "e2b"), ("E2B", "e2b"),
         ("boxd", "boxd"), ("BOXD", "boxd"),
         ("local", "local"), ("LOCAL", "local"),
         ("  docker  ", "docker")],
    )
    async def test_supported_values_are_accepted(
        self, monkeypatch, value: str, expected: str,
    ) -> None:
        monkeypatch.setenv("SANDBOX_MODE", value)
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        self._reset_warning_state()
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())
        assert settings.backend == expected

    @pytest.mark.parametrize("value", ["", "   "])
    async def test_blank_reads_as_unset(self, monkeypatch, value: str) -> None:
        """Shell and Compose `${VAR:-default}` both treat an empty value as
        unset, so a blank `SANDBOX_MODE=` gets the "not set" message rather
        than the "unsupported value" one."""
        monkeypatch.setenv("SANDBOX_MODE", value)
        self._reset_warning_state()

        with pytest.raises(SandboxUnavailableError, match="is not set"):
            await EnvSandboxSettingsLoader().load(SandboxContext())

    async def test_unrecognised_value_logs_error_naming_accepted_values(
        self, monkeypatch, caplog,
    ) -> None:
        import logging

        monkeypatch.setenv("SANDBOX_MODE", "docekr")
        self._reset_warning_state()

        with caplog.at_level(logging.ERROR), pytest.raises(SandboxUnavailableError):
            await EnvSandboxSettingsLoader().load(SandboxContext())

        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "docekr" in errors[0].getMessage()
        for supported in ("local", "docker", "e2b", "boxd"):
            assert supported in errors[0].getMessage()

    async def test_explicit_local_is_accepted(self, monkeypatch) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        self._reset_warning_state()

        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.backend == "local"


class TestLocalModeNeedsDevFlag:
    """`SANDBOX_MODE=local` runs generated code with the query service's UID,
    network and filesystem, and no image ships bwrap, so the mode alone must
    not enable it: a copied `.env` line would otherwise put every tenant's
    code execution on the host. `SANDBOX_ALLOW_LOCAL=true` is the opt-in.
    """

    def _reset_warning_state(self) -> None:
        from app.agent_loop_lib.sandbox.coding import settings as settings_module

        settings_module._warned_about_host_isolation = False

    @pytest.mark.parametrize("flag", [None, "", "false", "0", "no", "off", "ture", "enabled"])
    async def test_local_without_explicit_flag_is_refused(
        self, monkeypatch, caplog, flag,
    ) -> None:
        import logging

        monkeypatch.setenv("SANDBOX_MODE", "local")
        if flag is not None:
            monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", flag)
        self._reset_warning_state()

        with caplog.at_level(logging.WARNING), pytest.raises(SandboxUnavailableError) as excinfo:
            await EnvSandboxSettingsLoader().load(SandboxContext())

        assert "SANDBOX_ALLOW_LOCAL=true" in str(excinfo.value)
        assert "isolation=host" not in caplog.text, "refused mode must not log as if it ran"

    @pytest.mark.parametrize("flag", ["true", "TRUE", " 1 ", "yes", "on"])
    async def test_local_with_flag_is_accepted(self, monkeypatch, flag) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "LOCAL")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", flag)
        self._reset_warning_state()

        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.backend == "local"

    async def test_flag_does_not_change_isolated_backends(self, monkeypatch) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "docker")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")

        settings = await EnvSandboxSettingsLoader().load(SandboxContext())

        assert settings.backend == "docker"

    async def test_flag_alone_does_not_select_local(self, monkeypatch) -> None:
        monkeypatch.delenv("SANDBOX_MODE", raising=False)
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")

        with pytest.raises(SandboxUnavailableError, match="SANDBOX_MODE is not set"):
            await EnvSandboxSettingsLoader().load(SandboxContext())

    async def test_warning_reports_missing_kernel_confinement(self, monkeypatch, caplog) -> None:
        import logging

        from app.agent_loop_lib.sandbox import confinement

        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        monkeypatch.setattr(confinement, "confinement_available", lambda: False)
        self._reset_warning_state()

        with caplog.at_level(logging.WARNING):
            await EnvSandboxSettingsLoader().load(SandboxContext())

        assert "kernel confinement UNAVAILABLE" in caplog.text


class TestMaxRunTimeout:
    @pytest.fixture(autouse=True)
    def _fresh_warnings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agent_loop_lib.sandbox.coding import settings as settings_mod

        monkeypatch.setattr(settings_mod, "_warned_run_timeout_values", set())

    def _parse(self, raw: str | None) -> float:
        from app.agent_loop_lib.sandbox.coding.settings import max_run_timeout_from_env

        return max_run_timeout_from_env({} if raw is None else {"SANDBOX_MAX_RUN_TIMEOUT_S": raw})

    def test_default_is_300(self) -> None:
        assert self._parse(None) == 300
        assert SandboxSettings().max_run_timeout_s == 300

    def test_valid_value_is_used(self, caplog) -> None:
        with caplog.at_level(logging.WARNING):
            assert self._parse("600") == 600
        assert "SANDBOX_MAX_RUN_TIMEOUT_S" not in caplog.text

    @pytest.mark.parametrize(("raw", "used"), [("5", 10), ("99999", 3600), ("0", 300), ("-1", 300), ("abc", 300)])
    def test_out_of_range_or_invalid_warns_once(self, raw: str, used: float, caplog) -> None:
        with caplog.at_level(logging.WARNING):
            assert self._parse(raw) == used
            assert self._parse(raw) == used
        warnings = [r for r in caplog.records if "SANDBOX_MAX_RUN_TIMEOUT_S" in r.getMessage()]
        assert len(warnings) == 1
        assert f"is outside 10..3600; using {used:g}" in warnings[0].getMessage()

    async def test_loader_reads_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "docker")
        monkeypatch.setenv("SANDBOX_MAX_RUN_TIMEOUT_S", "120")
        settings = await EnvSandboxSettingsLoader().load(SandboxContext())
        assert settings.max_run_timeout_s == 120
