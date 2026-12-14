"""GV-9..GV-14: the gVisor floor is a release, not only a runtime kind.

December 2026: a four-bug chain (three in systrap, one in DirectFS) escaped gVisor to host root under the default
configuration in releases 20261019.0 to 20261109.0; the systrap fixes ship in 20261130.0. A runsc below
``engineIsolation.gvisor.minRelease``, inside a ``knownBad`` range or of a release nobody recorded is not gVisor for
coding engines: a production install refuses the run with ``gvisor_unavailable`` before any sandbox, the dev/test
override runs it on hardened runc, and ``run_code`` keeps the broker's own modes.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import pytest

from app.harness.sandbox.docker_broker import (
    DockerCapabilities,
    DockerSandboxBroker,
    probe,
)
from harness_core.clock import SystemClock
from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
from harness_core.engines.isolation import (
    GVISOR_MIN_RELEASE,
    GVISOR_RELEASE_ENV,
    GVISOR_REQUIRED_MESSAGE,
    GVISOR_UNAVAILABLE,
    OVERRIDE_ENV,
    engine_modes,
    gvisor_release_verdict,
    normal_gvisor_release,
    parse_gvisor_release,
)
from harness_core.ids import RandomIds
from harness_core.sandbox.errors import IsolationUnavailable, SandboxReleaseIncomplete
from harness_core.sandbox.failover import FailoverSandboxBroker, SandboxProvider
from harness_core.sandbox.ports import broker_gvisor_release
from harness_core.sandbox.provider import BrokerSandboxProvider, SandboxProviderKind
from harness_core.sandbox.types import (
    FAREWELL_LABEL,
    GVISOR_RELEASE,
    BrokerHealth,
    RuntimeMode,
)
from harness_core.testing.ids import SeededIds
from harness_engines.release import release_default_wire
from tests.support.log_capture import logged_line
from tests.unit.harness_core.engines.test_controller import RecordingBroker, World, task

HARDENED = frozenset({RuntimeMode.DOCKER_HARDENED})
BOTH = frozenset({RuntimeMode.DOCKER_HARDENED, RuntimeMode.GVISOR})
AFFECTED = ("20261019.0", "20261026.0", "20261102.0", "20261109.0")
# After the DirectFS fix, still before the systrap fixes: kept out by the known-bad range, whatever the minimum.
SYSTRAP_UNFIXED = ("20261116.0", "20261123.0", "20261123.2")
FIXED = "20261130.0"


def test_gv9_the_policy_data_holds_the_fixed_release_and_the_escape_range() -> None:
    gvisor = RELEASE_DEFAULTS.engine_isolation.gvisor
    assert gvisor.min_release == GVISOR_MIN_RELEASE == FIXED
    assert [(r.first, r.last) for r in gvisor.known_bad] == [("20261019.0", "20261123.2")]
    assert gvisor.release_env == GVISOR_RELEASE_ENV == "SANDBOX_RUNSC_RELEASE"
    assert GVISOR_MIN_RELEASE in GVISOR_REQUIRED_MESSAGE


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("release-20261130.0", (20261130, 0)),
        ("20261130.0", (20261130, 0)),
        ("20261130", (20261130, 0)),
        (" 20261207.4 ", (20261207, 4)),
        ("", None),
        (None, None),
        ("latest", None),
        ("2026113", None),
        ("20261130.", None),
        ("20261130.12345", None),
        ("release-20261130.0; rm -rf /", None),
    ],
)
def test_gv10_a_release_is_read_as_runsc_reports_it(raw: str | None, parsed: tuple[int, int] | None) -> None:
    assert parse_gvisor_release(raw) == parsed
    assert normal_gvisor_release(raw) == (None if parsed is None else f"{parsed[0]}.{parsed[1]}")


def test_gv10_point_releases_sort_after_their_date() -> None:
    assert parse_gvisor_release("20261123.2") < parse_gvisor_release("20261130.0") < parse_gvisor_release("20261130.1")  # type: ignore[operator]


@pytest.mark.parametrize(
    ("raw", "verdict"),
    [
        *((r, "known_bad") for r in AFFECTED),
        *((r, "known_bad") for r in SYSTRAP_UNFIXED),
        ("release-20261109.0", "known_bad"),
        ("20261012.0", "below_minimum"),
        ("20261005", "below_minimum"),
        (None, "unknown"),
        ("", "unknown"),
        ("not-a-release", "unknown"),
        (FIXED, "ok"),
        ("release-20261130.0", "ok"),
        ("20261207.4", "ok"),
    ],
)
def test_gv11_the_verdict_refuses_the_escape_chain_older_releases_and_an_unknown_one(raw: str | None, verdict: str) -> None:
    assert gvisor_release_verdict(raw) == verdict


def test_gv11_engine_modes_drops_only_a_refused_gvisor() -> None:
    assert engine_modes(BOTH, "20261109.0") == HARDENED
    assert engine_modes(BOTH, None) == HARDENED
    assert engine_modes(BOTH, FIXED) == BOTH
    assert engine_modes(HARDENED, None) == HARDENED


def _gvisor_run(world: World, monkeypatch: pytest.MonkeyPatch, *, override: bool):  # noqa: ANN202
    if override:
        monkeypatch.setenv(OVERRIDE_ENV, "true")
    else:
        monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    floor = RuntimeMode(str(release_default_wire()["isolationMin"]))
    run = world.run()
    return dataclasses.replace(run, profile=dataclasses.replace(run.profile, isolation_min=floor))


@pytest.mark.parametrize("release", ["20261109.0", "20261123.2", "20261005.0", None], ids=["chain", "systrap", "old", "unknown"])
async def test_gv12_production_on_a_refused_gvisor_release_refuses_the_engine_before_any_sandbox(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, release: str | None
) -> None:
    world = World(modes=BOTH)
    world.broker.runsc_release = release
    run = _gvisor_run(world, monkeypatch, override=False)
    with caplog.at_level(logging.WARNING), pytest.raises(IsolationUnavailable) as refused:
        await world.controller.run_turn(run, task(0, "say ok"))
    assert refused.value.reason == GVISOR_UNAVAILABLE
    assert str(refused.value) == GVISOR_REQUIRED_MESSAGE
    assert world.broker.acquired == [] and world.host.mounted == 0
    _ = logged_line(
        caplog.records,
        logging.WARNING,
        "engine.gvisor_release_refused",
        f"runscRelease={release or 'unknown'}",
        f"minRelease={GVISOR_MIN_RELEASE}",
    )


async def test_gv12_production_on_the_fixed_release_runs_the_engine_on_gvisor(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(modes=BOTH)
    world.broker.runsc_release = FIXED
    run = _gvisor_run(world, monkeypatch, override=False)
    outcome = await world.controller.run_turn(run, task(0, "say ok"))
    assert outcome.reason == "completed"
    [(spec, _)] = world.broker.acquired
    assert spec.mode is RuntimeMode.GVISOR


async def test_gv13_the_dev_override_passes_an_affected_gvisor_over_for_hardened_runc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(modes=BOTH)
    world.broker.runsc_release = "20261109.0"
    run = _gvisor_run(world, monkeypatch, override=True)
    outcome = await world.controller.run_turn(run, task(0, "say ok"))
    assert outcome.reason == "completed"
    [(spec, _)] = world.broker.acquired
    assert spec.mode is RuntimeMode.DOCKER_HARDENED


def _recording(world: World, modes: frozenset[RuntimeMode], release: str | None) -> RecordingBroker:
    return RecordingBroker(clock=world.clock, ids=SeededIds(), modes=modes, runsc_release=release)


def test_gv13_failover_judges_every_provider_that_can_serve_an_engine_on_gvisor() -> None:
    """Acquire moves to the next provider when one fails, so a fallback on an affected release could serve the engine
    run: any refused or unknown release among the gVisor providers is the one judged. A provider that missed this
    turn's health is judged by the release it reported."""
    world = World()
    primary = _recording(world, HARDENED, None)
    second = _recording(world, BOTH, FIXED)
    third = _recording(world, BOTH, "20261109.0")
    later = _recording(world, BOTH, "20261207.4")
    failover = FailoverSandboxBroker([SandboxProvider("a", primary), SandboxProvider("b", second), SandboxProvider("c", third)])
    assert failover.gvisor_release() == "20261109.0"
    assert broker_gvisor_release(failover, BrokerHealth(ok=True, modes=HARDENED)) == "20261109.0"
    assert engine_modes(failover.modes(), failover.gvisor_release()) == HARDENED
    unknown = _recording(world, BOTH, None)
    assert FailoverSandboxBroker([SandboxProvider("b", second), SandboxProvider("u", unknown)]).gvisor_release() is None
    admitted = FailoverSandboxBroker([SandboxProvider("a", primary), SandboxProvider("b", second), SandboxProvider("l", later)])
    assert admitted.gvisor_release() == FIXED
    assert FailoverSandboxBroker([SandboxProvider("a", primary)]).gvisor_release() is None


class _HealthOnlyBroker:
    """A broker that says its release only in health, not through ``ReportsGvisorRelease``."""

    def __init__(self, release: str | None) -> None:
        self._release = release

    def modes(self) -> frozenset[RuntimeMode]:
        return BOTH

    async def health(self) -> BrokerHealth:
        detail = {GVISOR_RELEASE: self._release} if self._release is not None else {}
        return BrokerHealth(ok=True, modes=BOTH, detail=detail)


async def test_gv13_wrapping_a_health_only_broker_keeps_the_release_its_health_said() -> None:
    provider = BrokerSandboxProvider(_HealthOnlyBroker(FIXED), SandboxProviderKind.DOCKER)  # type: ignore[type-var]
    assert provider.gvisor_release() is None
    health = await provider.health()
    assert provider.gvisor_release() == FIXED
    assert broker_gvisor_release(provider, health) == FIXED
    unknown = BrokerSandboxProvider(_HealthOnlyBroker(None), SandboxProviderKind.DOCKER)  # type: ignore[type-var]
    assert broker_gvisor_release(unknown, await unknown.health()) is None


def test_gv13_a_broker_that_keeps_no_release_is_read_from_its_health() -> None:
    health = BrokerHealth(ok=True, modes=BOTH, detail={GVISOR_RELEASE: FIXED})
    assert broker_gvisor_release(object(), health) == FIXED
    assert broker_gvisor_release(object(), BrokerHealth(ok=True, modes=BOTH)) is None


class _Provider:
    def __init__(self, runtimes: dict[str, Any]) -> None:
        runtimes_ = runtimes

        class _Client:
            api = type("Api", (), {"api_version": "1.48"})()

            def version(self) -> dict[str, str]:
                return {"Version": "29.8.1"}

            def info(self) -> dict[str, Any]:
                return {"Runtimes": runtimes_}

        self.client = _Client()

    async def run_blocking(self, fn: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return fn(*args, **kwargs)


def _docker_broker(provider: _Provider, caps: DockerCapabilities, release: str | None) -> DockerSandboxBroker:
    return DockerSandboxBroker(
        provider=provider,  # type: ignore[arg-type]
        clock=SystemClock(),
        ids=RandomIds(),
        capabilities=caps,
        runsc_release=release,
    )


@pytest.mark.parametrize(
    ("recorded", "reported"),
    [("20261130.0", "20261130.0"), ("release-20261130", "20261130.0"), ("", None), ("garbage", None), (None, None)],
)
async def test_gv14_the_docker_broker_reports_the_recorded_release_only_while_gvisor_is_offered(
    recorded: str | None, reported: str | None
) -> None:
    """Docker does not report a runtime's version: the broker repeats what the installer recorded, normalized; a value
    it cannot read is not said, so the floor reads it as unknown. The broker's own modes keep gVisor (run_code)."""
    provider = _Provider({"runc": {"path": "runc"}, "runsc": {"path": "/usr/local/bin/runsc", "runtimeArgs": ["--oci-seccomp"]}})
    caps = await probe(provider)  # type: ignore[arg-type]
    broker = _docker_broker(provider, caps, recorded)
    health = await broker.health()
    assert health.detail.get(GVISOR_RELEASE) == reported
    assert broker.gvisor_release() == reported
    assert RuntimeMode.GVISOR in broker.modes() and RuntimeMode.GVISOR in health.modes


async def test_gv14_without_gvisor_the_broker_says_no_release() -> None:
    provider = _Provider({"runc": {"path": "runc"}})
    broker = _docker_broker(provider, await probe(provider), FIXED)  # type: ignore[arg-type]
    assert GVISOR_RELEASE not in (await broker.health()).detail
    assert broker.gvisor_release() is None


class _Containers:
    """The daemon's containers for ``api.containers``; removals go through the broker's ``_remove``, recorded."""

    def __init__(self, listed: list[dict[str, Any]]) -> None:
        self.listed = listed
        self.removed: list[str] = []

    def containers(self, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return self.listed


async def _gvisor_broker(listed: list[dict[str, Any]], release: str | None) -> tuple[DockerSandboxBroker, _Containers]:
    provider = _Provider({"runc": {"path": "runc"}, "runsc": {"path": "/usr/local/bin/runsc", "runtimeArgs": ["--oci-seccomp"]}})
    caps = await probe(provider)  # type: ignore[arg-type]
    api = _Containers(listed)
    provider.client.api = api  # type: ignore[attr-defined]
    broker = _docker_broker(provider, caps, release)

    async def _remove(_sandbox_id: str, container_id: str | None) -> None:
        api.removed.append(container_id or "")

    broker._remove = _remove  # type: ignore[method-assign]
    return broker, api


def _running(broker: DockerSandboxBroker, mode: RuntimeMode, release: str | None, **labels: str) -> dict[str, Any]:
    own = {broker._labels.managed: "1", broker._labels.sandbox_id: "sbx-old", broker._labels.mode: mode.value, **labels}
    if release is not None:
        own[broker._labels.runsc_release] = release
    return {"Id": "c-old", "State": "running", "Labels": own}


@pytest.mark.parametrize(
    ("mode", "label", "current", "reusable"),
    [
        (RuntimeMode.GVISOR, FIXED, FIXED, True),
        (RuntimeMode.GVISOR, "20261109.0", FIXED, False),
        (RuntimeMode.GVISOR, None, FIXED, False),
        (RuntimeMode.GVISOR, FIXED, None, False),
        (RuntimeMode.GVISOR, None, None, True),
        (RuntimeMode.DOCKER_HARDENED, None, FIXED, True),
    ],
)
async def test_gv15_a_gvisor_sandbox_is_reused_only_under_the_release_it_started_on(
    mode: RuntimeMode, label: str | None, current: str | None, reusable: bool
) -> None:
    """Replacing runsc on disk leaves a running Sentry on its old release: a gVisor sandbox started under another
    release than the one recorded now (or before releases were recorded) is never adopted again."""
    broker, _ = await _gvisor_broker([], current)
    assert broker._on_current_runsc(_running(broker, mode, label)["Labels"]) is reusable
    assert broker._release_label(mode) == (
        {broker._labels.runsc_release: current} if mode is RuntimeMode.GVISOR and current is not None else {}
    )


async def test_gv15_adoption_removes_a_gvisor_sandbox_started_on_an_affected_release() -> None:
    """A kept sign-in in it is signed out first (its farewell), as for every removal the broker makes on its own."""
    broker, api = await _gvisor_broker([], FIXED)
    farewells: list[tuple[str, str, str, str]] = []

    async def _farewell(sandbox_id: str, container_id: str, labels: dict[str, str], *, reason: str) -> None:
        farewells.append((sandbox_id, container_id, labels.get(FAREWELL_LABEL, ""), reason))
        assert api.removed == []

    broker._farewell = _farewell  # type: ignore[method-assign]
    api.listed = [_running(broker, RuntimeMode.GVISOR, "20261109.0", **{broker._labels.key: "k", FAREWELL_LABEL: "claude"})]
    assert await broker._adopt("k", None) is None  # type: ignore[arg-type]
    assert farewells == [("sbx-old", "c-old", "claude", "runsc_release_changed")]
    assert api.removed == ["c-old"]
    assert not broker.holds("sbx-old")


async def test_gv15_a_stale_sandbox_s_copied_in_changes_are_copied_out_before_it_is_removed() -> None:
    """Without volume subpaths a writable mount lives in the sandbox until it is copied back: removing it for its
    release copies it out first, and when that copy fails the sandbox is kept and the acquire fails."""
    broker, api = await _gvisor_broker([], FIXED)
    broker._copy_override = True
    steps: list[str] = []

    async def _copy_out(_container: str, _image: str, source: str, target: str) -> None:
        steps.append(f"copy {source}->{target}")

    async def _farewell(*_: Any, **__: Any) -> None:  # noqa: ANN401
        steps.append("farewell")

    broker._copy_out = _copy_out  # type: ignore[method-assign]
    broker._farewell = _farewell  # type: ignore[method-assign]
    mount = dataclasses.make_dataclass("Mount", ["source", "target", "read_only"])("vol-ws", "/workspace", False)
    spec = type("Spec", (), {"mounts": (mount,), "image_digest": "engine@sha256:aa"})()
    api.listed = [_running(broker, RuntimeMode.GVISOR, "20261109.0", **{broker._labels.key: "k"})]
    assert await broker._adopt("k", spec) is None  # type: ignore[arg-type]
    assert steps == ["copy vol-ws->/workspace", "farewell"]
    assert api.removed == ["c-old"]

    async def _copy_fails(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise OSError("daemon gone")

    broker._copy_out = _copy_fails  # type: ignore[method-assign]
    steps.clear()
    api.removed.clear()
    with pytest.raises(SandboxReleaseIncomplete):
        await broker._adopt("k", spec)  # type: ignore[arg-type]
    assert api.removed == [] and steps == []
    assert not broker.holds("sbx-old")



async def test_gv16_a_run_s_reap_copies_a_stale_sandbox_out_before_removing_it_and_keeps_it_when_it_cannot() -> None:
    """A run's sandbox of another runsc release is never adopted again: its next attempt (a new key) starts another
    over the same folders. The run's reap, before that acquire, copies the old one's changes out first, from the
    mounts its label recorded (a recreated broker has no other record); when it cannot, the sandbox stays and the reap
    raises, so the kernel waits. A reap not scoped to a run (an org erase) and a current-release sandbox copy nothing."""
    broker, api = await _gvisor_broker([], FIXED)
    broker._copy_override = True
    copies: list[str] = []
    copy_ok = False

    async def _copy_out(container: str, image: str, source: str, target: str) -> None:
        if not copy_ok:
            raise OSError("daemon gone")
        copies.append(f"{container}:{image}:{source}->{target}")

    async def _none(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        return 0

    async def _no_markers(*_: Any, **__: Any) -> list[Any]:  # noqa: ANN401
        return []

    async def _no_ids() -> set[str]:
        return set()

    for name in ("_farewell", "_reap_warm", "_reap_orphan_seeders", "_reap_orphan_volumes"):
        setattr(broker, name, _none)
    broker._markers = _no_markers  # type: ignore[method-assign]
    broker._live_sandbox_ids = _no_ids  # type: ignore[method-assign]
    broker._copy_out = _copy_out  # type: ignore[method-assign]
    mounts = dataclasses.make_dataclass("Mount", ["source", "target", "read_only"])
    spec = type("Spec", (), {"mounts": (mounts("o/s/ws", "/workspace", False), mounts("o/s/ro", "/ro", True))})()
    recorded = broker._copied_label(spec)  # type: ignore[arg-type]
    assert recorded == {broker._labels.copied: '[["o/s/ws", "/workspace"]]'}
    run = {"orgId": "org-1", "runId": "run-1"}
    stale = _running(broker, RuntimeMode.GVISOR, "20261109.0", **run, **recorded)
    stale["Image"] = "engine@sha256:aa"
    api.listed = [stale]

    with pytest.raises(SandboxReleaseIncomplete):
        await broker.reap(labels=run, older_than_s=0)
    assert api.removed == [] and copies == []

    copy_ok = True
    assert await broker.reap(labels=run, older_than_s=0) == 1
    assert copies == ["c-old:engine@sha256:aa:o/s/ws->/workspace"] and api.removed == ["c-old"]

    copies.clear()
    api.removed.clear()
    copy_ok = False
    current = _running(broker, RuntimeMode.GVISOR, FIXED, **run, **recorded)
    for listed, labels in (([current], run), ([stale], {"orgId": "org-1"})):
        api.listed = listed
        assert await broker.reap(labels=labels, older_than_s=0) == 1
    assert copies == [] and api.removed == ["c-old", "c-old"]

    # Copied out, but the daemon is slow to remove it: it still holds that tree, so the reap still holds the run.
    copies.clear()
    api.removed.clear()
    copy_ok = True
    api.listed = [stale]
    removing = broker._remove

    async def _slow(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise TimeoutError("removal still running")

    broker._remove = _slow  # type: ignore[method-assign]
    with pytest.raises(SandboxReleaseIncomplete):
        await broker.reap(labels=run, older_than_s=0)
    broker._remove = removing  # type: ignore[method-assign]
    assert await broker.reap(labels=run, older_than_s=0) == 1
    assert len(copies) == 2 and api.removed == ["c-old"]
