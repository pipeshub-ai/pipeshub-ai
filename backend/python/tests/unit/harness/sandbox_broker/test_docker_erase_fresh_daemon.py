"""Erasing on a daemon that lost its data (a replaced broker pod's fresh daemon) never fails on a missing image.

The eraser's image comes from the registry like an engine image's does, and a daemon with no data volume holds
nothing to erase (``volume_absent``: exit 3, "nothing there"). Only the daemon's own "no such volume" says so; any
other answer is raised so the erasure is retried.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import docker.errors
import pytest
import requests

from tests.unit.harness.sandbox_broker.test_docker_broker import (
    _broker_on,  # pyright: ignore[reportPrivateUsage]
    _FakeApi,  # pyright: ignore[reportPrivateUsage]
    _FakeProvider,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from app.harness.sandbox.docker_broker import DockerSandboxBroker

IMAGE = "registry.example/pipeshub-sandbox:0.8.0"
VOLUME = "pxh-data"


class _Api(_FakeApi):
    """A daemon: the data volume is there or not, the image is there only once pulled; creating from a missing
    image fails as a real daemon does."""

    def __init__(self, *, volume: bool, volume_error: Exception | None = None, exit_code: int = 0) -> None:
        super().__init__()
        self.volume = volume
        self.volume_error = volume_error
        self.exit_code = exit_code
        self.pulled = False
        self.created: list[str] = []
        self.removed: list[str] = []

    def inspect_volume(self, name: str) -> dict[str, Any]:
        if self.volume_error is not None:
            raise self.volume_error
        if not self.volume:
            raise docker.errors.NotFound(f"get {name}: no such volume")
        return {"Name": name}

    def create_container(self, image: str, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        if not self.pulled:
            raise docker.errors.ImageNotFound(f"No such image: {image}")
        self.created.append(image)
        return {"Id": "helper-1"}

    def start(self, _: str) -> None: ...

    def wait(self, _: str, timeout: int | None = None) -> dict[str, Any]:
        return {"StatusCode": self.exit_code}

    def remove_container(self, container: str, **_: Any) -> None:  # noqa: ANN401
        self.removed.append(container)


class _Provider(_FakeProvider):
    def __init__(self, api: _Api) -> None:
        super().__init__()
        self.client.api = api
        self.api = api
        self.pull_calls = 0
        self.pull_error: Exception | None = None

    async def ensure_image(self, _: str) -> bool:
        return self.api.pulled

    async def pull_image(self, _: str) -> None:
        self.pull_calls += 1
        if self.pull_error is not None:
            raise self.pull_error
        self.api.pulled = True


def _broker(provider: _Provider) -> DockerSandboxBroker:
    return _broker_on(provider, data_volume=VOLUME, allowed_images=frozenset({IMAGE}), install_id="inst")


async def test_erase_fresh_daemon_1_erase_session_on_a_daemon_without_the_image_pulls_it_and_erases() -> None:
    provider = _Provider(_Api(volume=True, exit_code=0))
    assert await _broker(provider).erase_session(org_id="o1", session_id="s1") == 1
    assert provider.pull_calls == 1
    assert provider.api.created == [IMAGE]
    assert provider.api.removed == ["helper-1"]


async def test_erase_fresh_daemon_1b_an_image_already_there_is_not_pulled() -> None:
    api = _Api(volume=True, exit_code=3)
    api.pulled = True
    provider = _Provider(api)
    assert await _broker(provider).erase_session(org_id="o1", session_id="s1") == 0
    assert provider.pull_calls == 0


async def test_erase_fresh_daemon_2_a_session_whose_data_volume_is_absent_is_done_volume_absent_and_runs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _Provider(_Api(volume=False))
    caplog.set_level(logging.INFO)
    assert await _broker(provider).erase_session(org_id="o1", session_id="s1") == 0
    assert provider.api.created == [], "no helper: its mount would create the volume"
    assert provider.pull_calls == 0
    assert any("volume_absent" in r.getMessage() for r in caplog.records)


async def test_erase_fresh_daemon_2b_an_org_erasure_on_an_absent_volume_is_done_too() -> None:
    provider = _Provider(_Api(volume=False))
    erased = await _broker(provider).erase_org(org_id="o1")
    assert (erased.sandboxes, erased.folders) == (0, 0)
    assert provider.api.created == []


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ReadTimeout("timed out"),
        requests.exceptions.ConnectionError("daemon gone"),
        RuntimeError("boom"),
    ],
)
async def test_erase_fresh_daemon_3_a_transient_volume_lookup_error_is_raised_never_taken_for_absent(error: Exception) -> None:
    provider = _Provider(_Api(volume=False, volume_error=error))
    with pytest.raises(type(error)):
        await _broker(provider).erase_session(org_id="o1", session_id="s1")
    assert provider.api.created == []


async def test_erase_fresh_daemon_3b_a_daemon_error_status_500_on_the_lookup_is_raised() -> None:
    response = requests.Response()
    response.status_code = 500
    provider = _Provider(_Api(volume=False, volume_error=docker.errors.APIError("500", response=response)))
    with pytest.raises(docker.errors.APIError):
        await _broker(provider).erase_session(org_id="o1", session_id="s1")


async def test_erase_fresh_daemon_3c_a_failed_pull_is_raised_so_the_erasure_retries() -> None:
    provider = _Provider(_Api(volume=True))
    provider.pull_error = requests.exceptions.ConnectionError("registry unreachable")
    with pytest.raises(requests.exceptions.ConnectionError):
        await _broker(provider).erase_session(org_id="o1", session_id="s1")
    assert provider.api.created == []


async def test_erase_fresh_daemon_4_the_start_up_pre_pull_brings_the_eraser_image_down() -> None:
    provider = _Provider(_Api(volume=True))
    broker = _broker(provider)
    assert await broker.prepull_engine_images() == (IMAGE,)
    assert provider.api.pulled
    assert await broker.prepull_engine_images() == ()


async def test_erase_fresh_daemon_4b_a_failed_eraser_pre_pull_is_logged_not_raised() -> None:
    provider = _Provider(_Api(volume=True))
    provider.pull_error = RuntimeError("no route")
    assert await _broker(provider).prepull_engine_images() == ()


async def test_erase_fresh_daemon_the_over_quota_eraser_pulls_the_image_too() -> None:
    provider = _Provider(_Api(volume=True, exit_code=0))
    assert await _broker(provider)._erase_cache("o1/s1/workspace") is True  # pyright: ignore[reportPrivateUsage]
    assert provider.pull_calls == 1
    assert provider.api.created == [IMAGE]


async def test_erase_fresh_daemon_the_over_quota_eraser_on_an_absent_volume_is_done() -> None:
    provider = _Provider(_Api(volume=False))
    assert await _broker(provider)._erase_cache("o1/s1/workspace") is True  # pyright: ignore[reportPrivateUsage]
    assert provider.api.created == []


class _StaleCacheProvider(_Provider):
    """The provider's cache still says present after the daemon lost the image (pruned while the broker runs)."""

    async def ensure_image(self, _: str) -> bool:
        return True


async def test_erase_fresh_daemon_5_an_image_the_cache_trusts_but_the_daemon_lost_is_pulled_and_the_erase_runs() -> None:
    provider = _StaleCacheProvider(_Api(volume=True, exit_code=0))
    assert await _broker(provider).erase_session(org_id="o1", session_id="s1") == 1
    assert provider.pull_calls == 1
    assert provider.api.created == [IMAGE]


async def test_erase_fresh_daemon_5b_a_create_that_still_finds_no_image_after_the_pull_is_raised() -> None:
    provider = _StaleCacheProvider(_Api(volume=True, exit_code=0))
    provider.pull_error = None

    async def pull_that_does_not_land(_: str) -> None:
        provider.pull_calls += 1

    provider.pull_image = pull_that_does_not_land  # type: ignore[method-assign]
    with pytest.raises(docker.errors.ImageNotFound):
        await _broker(provider).erase_session(org_id="o1", session_id="s1")
    assert provider.pull_calls == 1, "one pull and one retry, never a loop"
