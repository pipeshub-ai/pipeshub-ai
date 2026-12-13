"""tests/cohesion/compose_files.py reads a compose file the way Compose runs it: a file that only swaps the image or
build of the base file's service is merged over it; a standalone stack is read as it stands."""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

import pytest

from tests.cohesion import compose_files as cf

if TYPE_CHECKING:
    from pathlib import Path

APP = "pipeshub-ai"


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "docker-compose.test.yml"
    path.write_text(textwrap.dedent(body))
    return path


def test_a_file_that_only_swaps_the_image_inherits_the_base_apps_settings(tmp_path: Path) -> None:
    path = _write(tmp_path, f"""
        services:
          {APP}:
            image: local/app:run
            pull_policy: never
            build:
              args:
                X: "1"
    """)
    assert cf.effective_service(path, APP).get("stop_grace_period") == cf.effective_service(cf.BASE, APP).get("stop_grace_period")
    assert cf.effective_service(path, APP).get("stop_grace_period") is not None


def test_a_standalone_file_with_a_pull_only_helper_does_not_inherit_the_base_app(tmp_path: Path) -> None:
    path = _write(tmp_path, f"""
        services:
          {APP}:
            image: org/app:latest
            restart: always
          helper:
            image: org/helper:latest
    """)
    assert cf.effective_service(path, APP).get("stop_grace_period") is None


@pytest.mark.parametrize(
    "build",
    ["./app", "{context: ./app}", "{dockerfile: Dockerfile.dev}", "{context: ./app, args: {X: '1'}}", "{target: python-deps}"],
)
def test_a_build_that_changes_more_than_its_arguments_is_a_standalone_service(tmp_path: Path, build: str) -> None:
    # Only the app service, so the file is an overlay exactly when this build is read as an image swap.
    path = _write(tmp_path, f"""
        services:
          {APP}:
            image: org/app:latest
            build: {build}
    """)
    assert cf.effective_service(path, APP).get("stop_grace_period") is None


def test_a_string_build_beside_an_image_only_app_keeps_the_file_standalone(tmp_path: Path) -> None:
    path = _write(tmp_path, f"""
        services:
          helper:
            build: ./helper
          {APP}:
            image: org/app:latest
    """)
    assert cf.effective_service(path, APP).get("stop_grace_period") is None
