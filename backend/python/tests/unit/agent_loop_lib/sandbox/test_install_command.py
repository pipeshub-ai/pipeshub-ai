"""The install commands (P5.11 RC-11): what the image has is not reinstalled, pip stages off ``/tmp``.

``pip install --target /deps pandas`` in a sandbox whose ``/tmp`` is a 100 MB tmpfs failed with ENOSPC
although the image ships pandas. The command is run here with the test interpreter as the image's
``python3`` (it has ``pytest``, as the image has pandas) and a ``pip`` that records its arguments, with
``/deps`` mapped to a temporary directory.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from app.agent_loop_lib.sandbox.coding.docker import DockerCodingSandbox

if TYPE_CHECKING:
    from pathlib import Path

INDEX = "https://index.example/simple"


def _command(to_install: list[str], tmp_path: Path) -> list[str]:
    sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), image="img", pip_index_url=INDEX)
    cmd, extract, _host = sandbox._install_command(to_install, "python")  # pyright: ignore[reportPrivateUsage]
    assert extract == "/deps"
    return cmd


def _shim(tmp_path: Path) -> Path:
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    # A wrapper, not a symlink: a venv interpreter finds its site-packages from its own path.
    (shim / "python3").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    (shim / "python3").chmod(0o755)
    return shim


def _run(cmd: list[str], tmp_path: Path) -> tuple[int, list[str], bool]:
    deps = tmp_path / "deps"
    deps.mkdir(exist_ok=True)
    shim = _shim(tmp_path)
    log = tmp_path / "pip.log"
    pip = shim / "pip"
    pip.write_text(f'#!/bin/sh\necho "$@" > {log}\necho "$TMPDIR" >> {log}\nls -d "$TMPDIR" >> {log}\n')
    pip.chmod(pip.stat().st_mode | stat.S_IEXEC)
    script = cmd[2].replace("/deps", str(deps))
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}"}
    done = subprocess.run([cmd[0], cmd[1], script, *cmd[3:]], env=env, capture_output=True, text=True, check=False)
    lines = log.read_text().splitlines() if log.exists() else []
    return done.returncode, lines, (deps / ".pip-tmp").exists()


def test_rc11_a_requirement_the_image_has_is_not_installed(tmp_path: Path) -> None:
    code, pip_calls, leftover = _run(_command(["pytest"], tmp_path), tmp_path)
    assert (code, pip_calls, leftover) == (0, [], False)


def test_rc11_only_the_missing_requirements_reach_pip_staged_on_the_install_mount(tmp_path: Path) -> None:
    code, lines, leftover = _run(_command(["pytest", "no-such-dist-p511", "pytest==1.0"], tmp_path), tmp_path)
    assert code == 0
    args, tmpdir, listed = lines
    assert args == f"install --quiet --no-cache-dir --only-binary=:all: --target {tmp_path}/deps --index-url {INDEX} no-such-dist-p511 pytest==1.0"
    # pip's staging is under the install mount (not the /tmp tmpfs) and gone afterwards.
    assert tmpdir == listed == f"{tmp_path}/deps/.pip-tmp"
    assert not leftover


def test_rc11_a_failed_install_fails_the_command(tmp_path: Path) -> None:
    cmd = _command(["no-such-dist-p511"], tmp_path)
    shim = _shim(tmp_path)
    (shim / "pip").write_text("#!/bin/sh\nexit 7\n")
    (shim / "pip").chmod(0o755)
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}"}
    script = cmd[2].replace("/deps", str(tmp_path / "deps"))
    (tmp_path / "deps").mkdir()
    done = subprocess.run([cmd[0], cmd[1], script, *cmd[3:]], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 7
    assert not (tmp_path / "deps" / ".pip-tmp").exists()


IMAGE_MODULES = "/home/sandbox/node_modules"


class _Proxied:
    def npm_auth_flag(self) -> str:
        return "--//npm.example/:_auth=dTpw+/="

    def command(self, command: list[str]) -> list[str]:
        return command


def _npm(
    to_install: list[str], tmp_path: Path, *, image_modules: str | None = IMAGE_MODULES, proxied: object = None,
) -> tuple[int, list[str]]:
    """Runs the npm install command with a fake ``npm`` that records its arguments, ``/install`` and the image's
    tree mapped to temporary directories; the image ships ``exceljs`` and ``@acme/kit``."""
    sandbox = DockerCodingSandbox(
        working_dir=str(tmp_path / "wd"), image="img", npm_registry="https://npm.example", image_node_modules=image_modules,
    )
    cmd, extract, _host = sandbox._install_command(to_install, "typescript", proxied)  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage]
    assert extract == "/install/node_modules"
    image = tmp_path / "image"
    for name in ("exceljs", "@acme/kit"):
        (image / name).mkdir(parents=True)
        (image / name / "package.json").write_text("{}")
    shim = tmp_path / "bin"
    shim.mkdir()
    log = tmp_path / "npm.log"
    (shim / "npm").write_text(f'#!/bin/sh\necho "$@" > {log}\n')
    (shim / "npm").chmod(0o755)
    script = cmd[2].replace("/install", str(tmp_path / "install"))
    args = [str(image) if a == IMAGE_MODULES else a for a in cmd[3:]]
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}"}
    done = subprocess.run([cmd[0], cmd[1], script, *args], env=env, capture_output=True, text=True, check=False)
    return done.returncode, log.read_text().splitlines() if log.exists() else []


NPM_ARGS = "install --ignore-scripts --prefix {}/install --no-save --loglevel=error --registry=https://npm.example"


def test_npm_packages_the_image_ships_are_not_installed(tmp_path: Path) -> None:
    assert _npm(["exceljs", "@acme/kit"], tmp_path) == (0, [])


def test_npm_only_the_missing_packages_are_installed(tmp_path: Path) -> None:
    code, calls = _npm(["exceljs", "left-pad", "@acme/kit", "@acme/other"], tmp_path)
    assert (code, calls) == (0, [NPM_ARGS.format(tmp_path) + " left-pad @acme/other"])


def test_npm_a_version_request_installs_even_when_the_image_ships_the_package(tmp_path: Path) -> None:
    code, calls = _npm(["exceljs@4.4.0", "@acme/kit@^2", "lodash@4.*"], tmp_path)
    assert (code, calls) == (0, [NPM_ARGS.format(tmp_path) + " exceljs@4.4.0 @acme/kit@^2 lodash@4.*"])


def test_npm_without_an_image_tree_everything_is_installed(tmp_path: Path) -> None:
    code, calls = _npm(["exceljs"], tmp_path, image_modules=None)
    assert (code, calls) == (0, [NPM_ARGS.format(tmp_path) + " exceljs"])


def test_npm_the_registry_credential_flag_is_one_word(tmp_path: Path) -> None:
    code, calls = _npm(["exceljs", "left-pad"], tmp_path, proxied=_Proxied())
    assert (code, calls) == (0, [NPM_ARGS.format(tmp_path) + " --//npm.example/:_auth=dTpw+/= left-pad"])


async def test_npm_a_version_request_after_the_bare_name_still_reaches_npm(tmp_path: Path) -> None:
    # The bare request may have been met by the image's copy without npm running, so it says nothing of the pin.
    sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), image="img")
    sandbox._provisioned = True  # pyright: ignore[reportPrivateUsage]
    sent: list[list[str]] = []

    async def install(specs: list[str], _language: str, _network: str) -> tuple[bool, str, str]:
        sent.append(specs)
        return True, "", ""

    sandbox._prepare_container = AsyncMock(return_value="egress")  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    sandbox._install_in_sandbox = install  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    for specs in (["exceljs"], ["exceljs@4.4.0"], ["exceljs@4.4.0"], ["exceljs"], ["exceljs@3.10.0"], ["exceljs@4.4.0"]):
        assert (await sandbox.install_packages(specs, "typescript")).success
    # A later pin replaces the earlier one in the tree, so going back to the earlier pin installs again.
    assert sent == [["exceljs"], ["exceljs@4.4.0"], ["exceljs@3.10.0"], ["exceljs@4.4.0"]]
    sent.clear()
    for specs in (["left-pad@1.3.0", "left-pad"], ["left-pad@1.3.0"]):
        assert (await sandbox.install_packages(specs, "typescript")).success
    assert sent == [["left-pad@1.3.0", "left-pad"]]
