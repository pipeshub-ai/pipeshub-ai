"""A pinned agent run's AI mode is the pinned mode met with its org's current one, on every attempt.

Admission folds the org's stored mode into the pin (``aiMode.*`` rows of the org layer); the org's live layer
carries its current mode. Locality is local_only if either is Private; built agents only if both allow them. An org
that stores no mode gets no row at all, so its pins keep the bytes and digest they had before modes existed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.ai_mode.contract import load_contract
from app.ai_mode.pinning import RunAiMode, run_ai_mode
from app.control_plane.contracts.generated.resolved_run_config import ResolvedRunConfig
from app.control_plane.runtime.deployment import DeploymentLayer
from app.control_plane.runtime.live_layer import folded_live_layer
from app.control_plane.testing.memory import InMemoryLiveLayerSource
from app.harness.run_policy.pinned import PinnedRunPolicy
from harness_core.contracts import canonical_digest, validate_contract
from harness_core.logs import HarnessLog
from harness_core.policy import DimensionPolicyResolver, ScopedLayer

if TYPE_CHECKING:
    from pydantic import JsonValue

    from app.harness.assembly.context import RunContext

ORG = "o1"


def _section(mode: str) -> dict[str, Any]:
    policy = load_contract().policy(mode)  # type: ignore[arg-type]
    return {"locality": policy.locality, "builtAgents": policy.built_agents}


def _layers(mode: str | None) -> list[ScopedLayer]:
    from app.control_plane.runtime.pinning import release_layer

    org: dict[str, Any] = {"schemaVersion": 1, "scope": {"kind": "org", "id": ORG}, "budgets": {"maxTurns": 10}}
    if mode is not None:
        org["aiMode"] = _section(mode)
    return [release_layer(), ScopedLayer("org", cast("dict[str, JsonValue]", org))]


def _config(mode: str | None) -> dict[str, JsonValue]:
    resolved = DimensionPolicyResolver().resolve(_layers(mode))
    assert resolved.config is not None, resolved.refusal
    return resolved.config


def _pin(mode: str | None) -> ResolvedRunConfig:
    stored: dict[str, JsonValue] = {
        "schemaVersion": 1,
        "headRevision": 1,
        "routing": {"path": "durable", "reason": None},
        "scope": {"agentKey": None, "projectId": None},
        "effectiveSet": {"items": [], "digest": "sha256:" + "0" * 64},
        "effectiveConfig": _config(mode),
        "llm": None,
        "deploymentDigest": "sha256:" + "0" * 64,
        "digest": "sha256:" + "0" * 64,
    }
    return validate_contract(ResolvedRunConfig, stored)


class _Live:
    def __init__(self, mode: str | None) -> None:
        source = InMemoryLiveLayerSource()
        layers = [] if mode is None else [{"layer": {"schemaVersion": 1, "scope": {"kind": "live"}, "aiMode": _section(mode)}}]
        source.put(ORG, 2, *layers)
        self.layer = folded_live_layer(source.documents[ORG])

    async def current(self, org_id: str) -> Any:  # noqa: ANN401 - LiveLayer
        assert org_id == ORG
        return self.layer


async def _attempt(pinned: str | None, live: str | None) -> RunAiMode | None:
    run = cast("RunContext", SimpleNamespace(org_id=ORG, agent=None))
    policy = PinnedRunPolicy(
        run, _pin(pinned), deployment=DeploymentLayer(), live=_Live(live), log=HarnessLog.named("t")  # type: ignore[arg-type]
    )
    return await policy.ai_mode()


def test_an_org_without_a_stored_mode_pins_the_same_bytes_as_before_modes() -> None:
    """No ``aiMode`` row, and the same config and digest as a dimension table without the two rows (the table
    before modes existed) resolves the same layers to."""
    from harness_core.policy.registry import DimensionRegistry, policy_registry

    config = _config(None)
    dimensions = cast("dict[str, Any]", config["dimensions"])
    assert not [path for path in dimensions if path.startswith("aiMode.")]
    before = DimensionRegistry([d for d in policy_registry().all() if not d.path.startswith("aiMode.")])
    resolved_before = DimensionPolicyResolver(before).resolve(_layers(None))
    assert resolved_before.config == config
    assert resolved_before.digest == canonical_digest(config)


def test_an_org_with_a_stored_mode_gets_its_rows() -> None:
    dimensions = cast("dict[str, Any]", _config("cpu")["dimensions"])
    assert dimensions["aiMode.locality"]["value"] == "local_only"
    assert dimensions["aiMode.builtAgents"]["value"] is False


@pytest.mark.asyncio
async def test_no_mode_on_either_side_reads_as_no_mode() -> None:
    assert await _attempt(None, None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pinned", "live", "local_only", "built_agents"),
    [
        ("cloud", "cloud", False, True),
        ("cloud", "cpu", True, False),
        ("cloud", "gpu_small", True, False),
        ("cpu", "cloud", True, False),
        ("gpu_large", "cloud", True, True),
        ("gpu_small", "cpu", True, False),
        ("cpu", "gpu_large", True, False),
        (None, "cpu", True, False),
        (None, "cloud", False, True),
        ("cpu", None, True, False),
        ("cloud", None, False, True),
    ],
)
async def test_each_attempt_meets_the_pinned_mode_with_the_orgs_current_one(
    pinned: str | None, live: str | None, local_only: bool, built_agents: bool
) -> None:
    assert await _attempt(pinned, live) == RunAiMode(local_only=local_only, built_agents=built_agents)


@pytest.mark.asyncio
async def test_a_run_admitted_private_never_widens_when_its_org_turns_cloud() -> None:
    for private in ("cpu", "gpu_small", "gpu_large"):
        mode = await _attempt(private, "cloud")
        assert mode is not None and mode.local_only, private


def test_a_row_this_release_cannot_read_is_read_strictly() -> None:
    assert run_ai_mode({"aiMode.locality": {"value": "elsewhere"}}) == RunAiMode(local_only=True, built_agents=False)
    assert run_ai_mode({"aiMode.builtAgents": {"value": True}}) == RunAiMode(local_only=True, built_agents=True)
    assert run_ai_mode({}) is None


def test_the_rows_are_only_ever_set_by_deployment_org_and_live() -> None:
    """A team, agent or request layer cannot loosen or set the mode: the rows are not exposed to them."""
    from harness_core.policy.registry import policy_registry

    rows = {dimension.path: dimension for dimension in policy_registry().all() if dimension.path.startswith("aiMode.")}
    assert set(rows) == {"aiMode.locality", "aiMode.builtAgents"}
    for dimension in rows.values():
        assert set(dimension.exposure) == {"deployment", "org", "live"}


LOCAL_ENTRY = {"provider": "openAICompatible", "modelKey": "local", "locality": "local",
               "configuration": {"model": "gemma", "endpoint": "http://llm.internal:8080/v1"}}


async def _build_run_model(config: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    from app.ai_mode import runtime
    from app.harness.credentials import sources

    async def entries(*_: object, **__: object) -> list[dict[str, Any]]:
        return [LOCAL_ENTRY]

    monkeypatch.setattr(sources, "configured_llm_entries", entries)
    runtime.reset_for_tests()
    run = cast("RunContext", SimpleNamespace(org_id=ORG, agent=None, model=SimpleNamespace(reasoning_effort=None)))
    policy = PinnedRunPolicy(
        run, _pin(None), deployment=DeploymentLayer(), live=_Live(None), log=HarnessLog.named("t")  # type: ignore[arg-type]
    )
    services = SimpleNamespace(config_service=lambda: config)
    return await policy._build(run, services, "local", "openaicompatible", "gemma")  # type: ignore[arg-type]


async def test_a_mode_read_outage_leaves_the_run_to_be_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that cannot be read just now releases the attempt (not ``RunRefused``), and nothing is built."""
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError
    from app.utils.llm import LLMUnavailableError
    from harness_core.driver import RunRefused
    from tests.support.ai_mode_world import ModeConfig

    config = ModeConfig("cpu")
    config.fail_reads = True
    with pytest.raises((LLMUnavailableError, AISettingsUnavailableError)) as raised:
        await _build_run_model(config, monkeypatch)
    assert not isinstance(raised.value, RunRefused)


async def test_a_mode_read_outage_on_a_model_no_hook_can_see_leaves_the_run_to_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai_mode import guard
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError
    from app.utils.llm import LLMUnavailableError
    from tests.support.ai_mode_world import ModeConfig

    calls = 0

    async def local_now(*_: object, **__: object) -> None:
        nonlocal calls
        calls += 1  # the funnel's check passes; the store fails by the time the built model is checked

    monkeypatch.setattr("app.ai_mode.funnel.require_local_in_private_mode", local_now)
    monkeypatch.setattr(guard, "is_unguarded", lambda _model: True)
    config = ModeConfig("cpu")
    config.fail_reads = True
    with pytest.raises((LLMUnavailableError, AISettingsUnavailableError)):
        await _build_run_model(config, monkeypatch)
    assert calls == 1


async def test_a_mode_this_release_does_not_know_refuses_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.driver import RunRefused
    from tests.support.ai_mode_world import ModeConfig

    with pytest.raises(RunRefused):
        await _build_run_model(ModeConfig("tpu_huge"), monkeypatch)
