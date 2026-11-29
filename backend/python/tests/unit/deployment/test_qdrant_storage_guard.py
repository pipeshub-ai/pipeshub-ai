"""Qdrant's storage guard, the copies every start path runs, and the versions that must move with the server image.

Qdrant migrates storage one minor release at a time and has no downgrade, yet an older release opens newer storage
without complaint. The guard (deployment/helm/pipeshub-ai/files/qdrant-storage-guard.sh) runs before Qdrant on
every start and refuses a release the volume's record rules out.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from tests.cohesion.compose_files import load_compose

if TYPE_CHECKING:
    from collections.abc import Callable

REPO = Path(__file__).resolve().parents[5]
CHART = REPO / "deployment" / "helm" / "pipeshub-ai"
GUARD = CHART / "files" / "qdrant-storage-guard.sh"
COMPOSE_DIR = REPO / "deployment" / "docker-compose"
INSTALLER = COMPOSE_DIR / "install.sh"
MARKER = ".pipeshub-qdrant-version"
OPENED = ".pipeshub-qdrant-opened"

SHELLS = [s for s in ("sh", "bash", "dash") if shutil.which(s)]


def _qdrant_dir(tmp_path: Path, version: str) -> Path:
    """A working directory whose ./qdrant answers --version like the image's binary and otherwise reports its args."""
    work = tmp_path / "qdrant"
    work.mkdir()
    fake = work / "qdrant"
    fake.write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo "qdrant {version}"; exit 0; fi\necho "RAN $*"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return work


def _guard(tmp_path: Path, image: str, *, marker: str | None = None, opened: str | None = None,
           collections: bool = True, args: tuple[str, ...] = ("./qdrant", "--uri", "x"),
           env: dict[str, str] | None = None, shell: str = "sh") -> tuple[subprocess.CompletedProcess[str], Path]:
    work = _qdrant_dir(tmp_path, image)
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "collections").mkdir()
    if collections:
        (storage / "collections" / "records").mkdir()
    if marker is not None:
        (storage / MARKER).write_text(marker + "\n")
    if opened is not None:
        (storage / OPENED).write_text(opened + "\n")
    # Nothing answers /readyz on the port, so the watcher a start leaves behind records nothing.
    run_env = {"PATH": os.environ["PATH"], "QDRANT__STORAGE__STORAGE_PATH": str(storage),
               "QDRANT__SERVICE__HTTP_PORT": "1", **(env or {})}
    out = subprocess.run([shell, str(GUARD), *args], cwd=work, env=run_env, capture_output=True, text=True,
                         check=False, timeout=20)
    return out, storage


def _recorded(storage: Path, name: str = MARKER) -> str | None:
    path = storage / name
    return path.read_text().strip() if path.exists() else None


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(("marker", "image"), [("1.19.2", "1.20.2"), ("1.20.2", "1.20.2"), ("1.20.2", "1.20.5"),
                                               ("1.15.5", "1.16.3"), ("1.19", "1.20.2")])
def test_a_release_at_most_one_minor_newer_than_a_finished_open_starts_and_is_recorded(
        tmp_path: Path, shell: str, marker: str, image: str) -> None:
    out, storage = _guard(tmp_path, image, marker=marker, opened=marker, shell=shell)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "RAN --uri x"
    assert _recorded(storage) == image
    assert _recorded(storage, OPENED) == marker  # only Qdrant answering /readyz moves it


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("opened", [None, "1.18.3"])
def test_the_next_minor_is_refused_after_a_start_that_never_finished_opening(tmp_path: Path, shell: str,
                                                                             opened: str | None) -> None:
    """1.19.2 was written before it opened the volume and then died: its migration may be half done, so 1.20.2 must
    not open the volume until 1.19.2 has finished."""
    out, storage = _guard(tmp_path, "1.20.2", marker="1.19.2", opened=opened, shell=shell)
    assert out.returncode == 78 and "never finished opening it" in out.stderr and "RAN" not in out.stdout
    assert _recorded(storage) == "1.19.2"


@pytest.mark.parametrize("image", ["1.19.2", "1.19.3"])
def test_the_release_that_did_not_finish_may_start_again(tmp_path: Path, image: str) -> None:
    out, storage = _guard(tmp_path, image, marker="1.19.2", opened="1.18.3")
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == image


@pytest.mark.parametrize("shell", SHELLS)
def test_an_older_patch_than_the_record_is_refused(tmp_path: Path, shell: str) -> None:
    out, storage = _guard(tmp_path, "1.20.1", marker="1.20.2", opened="1.20.2", shell=shell)
    assert out.returncode == 78 and "cannot downgrade" in out.stderr
    assert _recorded(storage) == "1.20.2"


@pytest.mark.parametrize("shell", SHELLS)
def test_an_older_release_than_the_record_is_refused(tmp_path: Path, shell: str) -> None:
    out, storage = _guard(tmp_path, "1.15.5", marker="1.20.2", shell=shell)
    assert out.returncode == 78
    assert "cannot downgrade" in out.stderr and "RAN" not in out.stdout
    assert _recorded(storage) == "1.20.2"


@pytest.mark.parametrize("shell", SHELLS)
def test_a_release_two_minors_ahead_of_the_record_is_refused(tmp_path: Path, shell: str) -> None:
    out, storage = _guard(tmp_path, "1.20.2", marker="1.18.3", shell=shell)
    assert out.returncode == 78
    assert "one minor release at a time" in out.stderr and "install.sh --upgrade" in out.stderr
    assert _recorded(storage) == "1.18.3"


def test_a_different_major_is_refused(tmp_path: Path) -> None:
    out, _ = _guard(tmp_path, "2.0.0", marker="1.20.2")
    assert out.returncode == 78 and "different major" in out.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_an_unmarked_volume_with_collections_is_taken_for_1_15(tmp_path: Path, shell: str) -> None:
    out, storage = _guard(tmp_path, "1.20.2", shell=shell)
    assert out.returncode == 78
    assert "no " + str(storage / MARKER) in out.stderr and "install.sh --upgrade" in out.stderr
    assert _recorded(storage) is None


@pytest.mark.parametrize("image", ["1.15.5", "1.16.3"])
def test_an_unmarked_volume_opens_with_the_releases_that_read_1_15(tmp_path: Path, image: str) -> None:
    out, storage = _guard(tmp_path, image)
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == image


def test_the_override_names_the_release_of_an_unmarked_volume(tmp_path: Path) -> None:
    """The operator says 1.19.2 opened it: that is a finished open, so the next minor may start."""
    out, storage = _guard(tmp_path, "1.20.2", env={"PIPESHUB_QDRANT_STORAGE_VERSION": "1.19.2"})
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == "1.20.2"


@pytest.mark.parametrize(("override", "reason"), [("1.15.5", "one minor release at a time"),
                                                  ("latest", "not a Qdrant release")])
def test_the_override_is_still_checked(tmp_path: Path, override: str, reason: str) -> None:
    out, storage = _guard(tmp_path, "1.20.2", env={"PIPESHUB_QDRANT_STORAGE_VERSION": override})
    assert out.returncode == 78 and reason in out.stderr
    assert _recorded(storage) is None


def test_the_override_does_not_replace_a_record(tmp_path: Path) -> None:
    out, _ = _guard(tmp_path, "1.15.5", marker="1.20.2", env={"PIPESHUB_QDRANT_STORAGE_VERSION": "1.15.5"})
    assert out.returncode == 78


@pytest.mark.parametrize("marker", [None, "1.20.2"])
def test_storage_without_collections_opens_with_any_release_and_is_recorded(tmp_path: Path,
                                                                            marker: str | None) -> None:
    out, storage = _guard(tmp_path, "1.15.5", marker=marker, collections=False)
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == "1.15.5"


def test_a_fresh_volume_without_a_storage_directory_is_recorded(tmp_path: Path) -> None:
    work = _qdrant_dir(tmp_path, "1.20.2")
    storage = tmp_path / "new"
    out = subprocess.run(["sh", str(GUARD)], cwd=work, capture_output=True, text=True, check=False, timeout=20,
                         env={"PATH": os.environ["PATH"], "QDRANT__STORAGE__STORAGE_PATH": str(storage)})
    assert out.returncode == 0, out.stderr
    assert out.stdout == ""  # no arguments: the init container only checks
    assert _recorded(storage) == "1.20.2"


def test_a_record_that_is_not_a_release_is_refused(tmp_path: Path) -> None:
    out, _ = _guard(tmp_path, "1.20.2", marker="garbage")
    assert out.returncode == 78 and "not a Qdrant release" in out.stderr


def test_an_image_whose_version_cannot_be_read_is_refused(tmp_path: Path) -> None:
    out, _ = _guard(tmp_path, "unknown")
    assert out.returncode == 78 and "--version" in out.stderr


# --- the finished-open record: written once Qdrant answers /readyz --------------------------------------------------


class _Readyz:
    """A loopback server that answers /readyz with ``status``, standing in for Qdrant."""

    def __init__(self, status: int) -> None:
        import http.server
        import threading

        self.status = status
        # Set once /readyz has answered something other than 200, so a test knows a probe was refused.
        self.refused = threading.Event()
        readyz = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                status = readyz.status if self.path == "/readyz" else 404
                self.send_response(status)
                self.end_headers()
                if self.path == "/readyz" and status != 200:
                    readyz.refused.set()

            def log_message(self, *args: object) -> None:
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = str(self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()


def _record_opened(storage: Path, port: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", str(GUARD), "--record-opened"], capture_output=True, text=True, check=False,
                          timeout=20, env={"PATH": os.environ["PATH"], "QDRANT__STORAGE__STORAGE_PATH": str(storage),
                                           "QDRANT__SERVICE__HTTP_PORT": port, **env})


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
@pytest.mark.parametrize("env", [{"QDRANT__STORAGE__RECOVERY_MODE": "maintenance"},
                                 # entrypoint.sh restarts an OOM-killed open in recovery mode, set for Qdrant alone
                                 {"QDRANT_ALLOW_RECOVERY_MODE": "true"}])
def test_recovery_mode_is_ready_but_not_a_finished_open(tmp_path: Path, env: dict[str, str]) -> None:
    """Recovery mode loads dummy shards and still answers /readyz: the pod is ready, the migration did not happen."""
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.16.3\n")
    (storage / OPENED).write_text("1.15.5\n")
    ready = _Readyz(200)
    try:
        out = _record_opened(storage, ready.port, **env)
    finally:
        ready.close()
    assert out.returncode == 0, out.stderr
    assert _recorded(storage, OPENED) == "1.15.5"


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_a_ready_qdrant_records_the_release_that_started_as_finished(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.19.2\n")
    ready = _Readyz(200)
    try:
        out = _record_opened(storage, ready.port)
    finally:
        ready.close()
    assert out.returncode == 0, out.stderr
    assert _recorded(storage, OPENED) == "1.19.2"


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
@pytest.mark.parametrize("status", [503, None])
def test_a_qdrant_that_is_not_ready_records_nothing_and_is_not_ready(tmp_path: Path, status: int | None) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.19.2\n")
    (storage / OPENED).write_text("1.18.3\n")
    server = _Readyz(status) if status else None
    try:
        out = _record_opened(storage, server.port if server else "1")
    finally:
        if server:
            server.close()
    assert out.returncode != 0
    assert _recorded(storage, OPENED) == "1.18.3"


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_a_start_records_its_release_as_finished_once_qdrant_is_ready(tmp_path: Path) -> None:
    """The watcher the guard leaves beside Qdrant keeps probing while /readyz says not yet, and writes the finished
    record once it answers 200. The fake Qdrant runs until the test has seen that, so a slow runner cannot race it."""
    import time

    work = _qdrant_dir(tmp_path, "1.20.2")
    stop = tmp_path / "stop"
    (work / "qdrant").write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo "qdrant 1.20.2"; exit 0; fi\n'
                                 f'i=0; while [ ! -e "{stop}" ] && [ "$i" -lt 600 ]; do sleep 0.1; i=$((i + 1)); done\n')
    storage = tmp_path / "storage"
    (storage / "collections" / "records").mkdir(parents=True)
    (storage / MARKER).write_text("1.19.2\n")
    (storage / OPENED).write_text("1.19.2\n")

    def wait_for(predicate: Callable[[], bool], seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()

    readyz = _Readyz(503)
    guard = subprocess.Popen(["sh", str(GUARD), "./qdrant"], cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env={"PATH": os.environ["PATH"], "QDRANT__STORAGE__STORAGE_PATH": str(storage),
                                             "QDRANT__SERVICE__HTTP_PORT": readyz.port,
                                             "PIPESHUB_QDRANT_OPENED_POLL_SECS": "0.1"})
    try:
        assert wait_for(lambda: _recorded(storage) == "1.20.2", 10), "the guard did not record the start"
        assert readyz.refused.wait(10), "the watcher never probed /readyz"
        assert _recorded(storage, OPENED) == "1.19.2"  # a refused probe records nothing
        readyz.status = 200
        assert wait_for(lambda: _recorded(storage, OPENED) == "1.20.2", 10), "no finished record after /readyz said 200"
    finally:
        stop.touch()
        guard.communicate(timeout=30)
        readyz.close()
    assert guard.returncode == 0


# --- the copies every start path runs ---------------------------------------------------------------------------


def _compose_copy() -> str:
    lines = [line for line in GUARD.read_text().splitlines() if line.strip() and not line.strip().startswith("#")]
    return "\n".join(line.replace("$", "$$") for line in lines) + "\n"


def _compose_files() -> list[Path]:
    return sorted(p for p in (REPO / "deployment").rglob("docker-compose*.yml") if "qdrant/qdrant" in p.read_text())


def _qdrant_with_a_volume(path: Path) -> dict | None:
    services = load_compose(path).get("services") or {}
    for svc in services.values():
        if not str(svc.get("image", "")).startswith("qdrant/qdrant"):
            continue
        for mount in svc.get("volumes") or []:
            source, _, target = str(mount).partition(":")
            if target.split(":")[0] == "/qdrant/storage" and not source.startswith((".", "/", "$")):
                return svc
    return None


def test_every_compose_qdrant_on_a_named_volume_runs_the_guard() -> None:
    covered = []
    for path in _compose_files():
        svc = _qdrant_with_a_volume(path)
        if svc is None:
            continue
        rel = str(path.relative_to(REPO))
        command = svc.get("command")
        assert isinstance(command, list) and command[:2] == ["bash", "-c"], f"{rel}: qdrant does not run the guard"
        assert command[2] == _compose_copy(), f"{rel}: the guard differs from {GUARD.relative_to(REPO)}"
        assert command[3] == "qdrant-storage-guard" and command[4:] in (["./qdrant"], ["./entrypoint.sh"]), rel
        env = [e for e in svc["environment"] if str(e).startswith("PIPESHUB_QDRANT_STORAGE_VERSION=")]
        assert env == ["PIPESHUB_QDRANT_STORAGE_VERSION=${PIPESHUB_QDRANT_STORAGE_VERSION:-}"], rel
        covered.append(rel)
    assert "deployment/docker-compose/docker-compose.yml" in covered
    assert "deployment/docker-compose/docker-compose.prod-legacy.yml" in covered


def test_the_base_file_keeps_qdrant_under_the_init() -> None:
    svc = yaml.safe_load((COMPOSE_DIR / "docker-compose.yml").read_text())["services"]["qdrant"]
    assert svc["init"] is True and svc["command"][-1] == "./qdrant"
    assert svc["command"][2].rstrip().endswith('exec "$$@"')


def test_the_chart_runs_the_guard_file_before_qdrant_on_its_volume() -> None:
    text = (CHART / "templates" / "qdrant-statefulset.yaml").read_text()
    init = text[text.index("initContainers:"):text.index("      containers:")]
    assert "- name: qdrant-storage-guard" in init
    assert '.Files.Get "files/qdrant-storage-guard.sh"' in init
    assert "mountPath: /qdrant/storage" in init and "pipeshub-ai.qdrantSecurityContext" in init
    assert "PIPESHUB_QDRANT_STORAGE_VERSION" in init and "((.Values.qdrant).storageGuard).unmarkedVersion" in init
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["qdrant"]["storageGuard"]["unmarkedVersion"] == ""


# --- versions that move with the server image -------------------------------------------------------------------


def _minor(version: str) -> tuple[int, int]:
    major, minor = re.match(r"^\D*(\d+)\.(\d+)", version).groups()
    return int(major), int(minor)


def _server() -> str:
    image = yaml.safe_load((COMPOSE_DIR / "docker-compose.yml").read_text())["services"]["qdrant"]["image"]
    return re.search(r":v(\d+\.\d+\.\d+)", image).group(1)


def test_the_chart_pins_the_same_server_release_as_compose() -> None:
    tag = yaml.safe_load((CHART / "values.yaml").read_text())["qdrant"]["image"]["tag"]
    assert tag == f"v{_server()}-unprivileged"


def test_the_python_client_is_within_one_minor_of_the_server() -> None:
    """Qdrant supports a client one minor release away from its server, either way."""
    lock = (REPO / "backend" / "python" / "requirements" / "runtime.lock").read_text()
    client = re.search(r"^qdrant-client==(\S+)", lock, re.M).group(1)
    server = _server()
    assert _minor(client)[0] == _minor(server)[0] and abs(_minor(client)[1] - _minor(server)[1]) <= 1, (
        f"qdrant-client {client} in runtime.lock is more than one minor from the server image {server}")


def test_the_node_client_is_within_one_minor_of_the_server() -> None:
    apps = REPO / "backend" / "nodejs" / "apps"
    wanted = json.loads((apps / "package.json").read_text())["dependencies"]["@qdrant/js-client-rest"]
    locked = json.loads((apps / "package-lock.json").read_text())["packages"]["node_modules/@qdrant/js-client-rest"]
    server = _server()
    for name, version in (("package.json", wanted), ("package-lock.json", locked["version"])):
        assert _minor(version)[0] == _minor(server)[0] and abs(_minor(version)[1] - _minor(server)[1]) <= 1, (
            f"@qdrant/js-client-rest {version} in {name} is more than one minor from the server image {server}")


def test_the_installer_steps_through_every_minor_below_the_server() -> None:
    text = INSTALLER.read_text()
    steps = re.search(r"^QDRANT_UPGRADE_STEPS=\(([^)]*)\)", text, re.M).group(1).split()
    shipped = re.search(r'^QDRANT_UNRECORDED_VERSION="([^"]+)"', text, re.M).group(1)
    major, top = _minor(_server())
    assert [_minor(s) for s in steps] == [(major, m) for m in range(_minor(shipped)[1] + 1, top)]


def test_the_chart_readme_steps_through_the_same_releases() -> None:
    readme = (CHART / "README.md").read_text()
    section = readme[readme.index("## Upgrading Qdrant"):]
    section = section[:section.index("\n## ", 3)]
    steps = re.search(r"^QDRANT_UPGRADE_STEPS=\(([^)]*)\)", INSTALLER.read_text(), re.M).group(1).split()
    # The loop ends on the pinned release itself, so a release on any older minor lands on it.
    assert re.findall(r"v(\d+\.\d+\.\d+)-unprivileged@", section) == [*steps, _server()]
    image = yaml.safe_load((CHART / "values.yaml").read_text())["qdrant"]["image"]
    assert f"{image['tag']}@{image['digest']}" in section
