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
import sys
import time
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
DRAINED = ".pipeshub-qdrant-drained"
DRAIN_LOCK = ".pipeshub-qdrant-drain.flock"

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


@pytest.mark.parametrize("shell", SHELLS)
def test_an_unmarked_volume_refuses_a_release_older_than_1_15(tmp_path: Path, shell: str) -> None:
    """It is taken for 1.15, so an older release is a downgrade like any other."""
    out, storage = _guard(tmp_path, "1.14.0", shell=shell)
    assert out.returncode == 78 and "Qdrant 1.15 last opened this volume" in out.stderr
    assert _recorded(storage) is None


def _failing(tmp_path: Path, tool: str, when: str) -> dict[str, str]:
    """A PATH whose ``tool`` fails (no output, status 2) when its arguments contain ``when``, and otherwise runs it."""
    bin_dir = tmp_path / f"fail-{tool}"
    bin_dir.mkdir(exist_ok=True)
    real = shutil.which(tool)
    wrapper = bin_dir / tool
    wrapper.write_text(f'#!/bin/sh\ncase "$*" in *{when}*) exit 2 ;; esac\nexec {real} "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}


@pytest.mark.parametrize("marker", [None, "1.19.2"])
def test_a_collections_directory_that_cannot_be_read_refuses_before_any_record(tmp_path: Path,
                                                                                marker: str | None) -> None:
    """Taken as empty, any release would start and be recorded on a volume that may hold 1.15 collections."""
    out, storage = _guard(tmp_path, "1.20.2", marker=marker, env=_failing(tmp_path, "ls", "collections"))
    assert out.returncode == 78 and "Could not read" in out.stderr
    assert _recorded(storage) == marker


LOCK = ".pipeshub-qdrant-guard.flock"


def _locked_volume(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    work = _qdrant_dir(tmp_path, "1.20.2")
    storage = tmp_path / "storage"
    (storage / "collections" / "records").mkdir(parents=True)
    (storage / MARKER).write_text("1.19.2\n")
    (storage / OPENED).write_text("1.19.2\n")
    env = {"PATH": os.environ["PATH"], "QDRANT__STORAGE__STORAGE_PATH": str(storage)}
    return work, storage, env


def _held_elsewhere(lock: Path) -> bool:
    """Whether another process holds the guard's flock on ``lock`` (a non-blocking try fails)."""
    import fcntl

    with lock.open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


def _holder(lock: Path, seconds: float) -> subprocess.Popen[str]:
    """Another start: a process holding the flock on ``lock`` for ``seconds``, ready once it prints a line."""
    code = (
        "import fcntl, sys, time\n"
        "f = open(sys.argv[1], 'a')\n"
        "fcntl.flock(f, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(float(sys.argv[2]))\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, str(lock), str(seconds)], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None and proc.stdout.readline().strip() == "held"
    return proc


def test_a_start_while_another_holds_the_lock_waits_then_refuses(tmp_path: Path) -> None:
    work, storage, env = _locked_volume(tmp_path)
    holder = _holder(storage / LOCK, 30)
    try:
        env["PIPESHUB_QDRANT_GUARD_LOCK_WAIT_SECS"] = "1"
        out = subprocess.run(["sh", str(GUARD)], cwd=work, env=env, capture_output=True, text=True, check=False, timeout=20)
        assert out.returncode == 78 and "Another Qdrant start is still checking this volume" in out.stderr
        assert _recorded(storage) == "1.19.2"
        assert _held_elsewhere(storage / LOCK)  # the other start's lock is left to it
    finally:
        holder.kill()
        holder.wait()


def test_a_start_waits_for_a_holder_that_finishes(tmp_path: Path) -> None:
    work, storage, env = _locked_volume(tmp_path)
    holder = _holder(storage / LOCK, 0.5)
    try:
        out = subprocess.run(["sh", str(GUARD)], cwd=work, env=env, capture_output=True, text=True, check=False, timeout=20)
        assert out.returncode == 0, out.stderr
        assert _recorded(storage) == "1.20.2"
    finally:
        holder.wait()


def test_a_start_that_was_killed_leaves_nothing_to_take_over(tmp_path: Path) -> None:
    """The kernel released a killed holder's flock: the file it leaves blocks no one, and no age decides that."""
    work, storage, env = _locked_volume(tmp_path)
    holder = _holder(storage / LOCK, 30)
    holder.kill()
    holder.wait()
    env["PIPESHUB_QDRANT_GUARD_LOCK_WAIT_SECS"] = "1"
    out = subprocess.run(["sh", str(GUARD)], cwd=work, env=env, capture_output=True, text=True, check=False, timeout=20)
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == "1.20.2"


@pytest.mark.parametrize("image", ["1.20.2", "1.14.0"])
def test_the_lock_is_released_whether_the_start_passes_or_is_refused(tmp_path: Path, image: str) -> None:
    _, storage = _guard(tmp_path, image, marker="1.19.2", opened="1.19.2")
    assert not _held_elsewhere(storage / LOCK)


def test_qdrant_runs_without_the_lock(tmp_path: Path) -> None:
    """The lock covers the check and the record: the release it starts, and its watcher, do not hold it."""
    work, storage, env = _locked_volume(tmp_path)
    probe = "flock -n 9 && echo free || echo held"
    out = subprocess.run(["sh", str(GUARD), "sh", "-c", f'exec 9>>"{storage / LOCK}"; {probe}'], cwd=work, env=env,
                         capture_output=True, text=True, check=False, timeout=20)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "free"


def test_the_override_names_the_release_of_an_unmarked_volume(tmp_path: Path) -> None:
    """The operator says 1.19.2 opened it: that is a finished open, so the next minor may start."""
    out, storage = _guard(tmp_path, "1.20.2", env={"PIPESHUB_QDRANT_STORAGE_VERSION": "1.19.2"})
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == "1.20.2"


@pytest.mark.parametrize(("override", "reason"), [("1.15.5", "one minor release at a time"),
                                                  ("latest", "not a Qdrant release"),
                                                  # Too large for shell arithmetic: a failed comparison is no "not older".
                                                  ("1.20.99999999999999999999", "not a Qdrant release"),
                                                  ("1.20.1234567890", "not a Qdrant release")])
def test_the_override_is_still_checked(tmp_path: Path, override: str, reason: str) -> None:
    out, storage = _guard(tmp_path, "1.20.2", env={"PIPESHUB_QDRANT_STORAGE_VERSION": override})
    assert out.returncode == 78 and reason in out.stderr
    assert _recorded(storage) is None


def test_a_nine_digit_component_is_still_a_release(tmp_path: Path) -> None:
    out, storage = _guard(tmp_path, "1.20.2", env={"PIPESHUB_QDRANT_STORAGE_VERSION": "1.19.123456789"})
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == "1.20.2"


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

    def __init__(self, status: int, *, tls_dir: Path | None = None) -> None:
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
        if tls_dir is not None:  # as Qdrant with QDRANT__SERVICE__ENABLE_TLS: the port speaks TLS only
            import ssl

            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*_self_signed(tls_dir))
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = str(self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _self_signed(directory: Path) -> tuple[str, str]:
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "qdrant")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    cert_path, key_path = directory / "tls.crt", directory / "tls.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return str(cert_path), str(key_path)


def test_the_stand_in_server_releases_its_port_when_closed() -> None:
    import socket

    ready = _Readyz(200)
    ready.close()
    assert ready.server.socket.fileno() == -1
    with socket.socket() as client:
        assert client.connect_ex(("127.0.0.1", int(ready.port))) != 0


def _record_opened(storage: Path, port: str, release: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
    """The chart's readiness probe, in a container whose ./qdrant is ``release`` (by default the marker's release)."""
    if release is None:
        release = (storage / MARKER).read_text().strip() if (storage / MARKER).exists() else "1.20.2"
    home = storage.parent / f"probe-{release}"
    work = home / "qdrant" if home.exists() else _qdrant_dir(home.mkdir() or home, release)
    path = f"{_noted_flock(storage)}:{env.pop('PATH', os.environ['PATH'])}"
    return subprocess.run(["sh", str(GUARD), "--record-opened"], cwd=work, capture_output=True, text=True, check=False,
                          timeout=20, env={"PATH": path, "QDRANT__STORAGE__STORAGE_PATH": str(storage),
                                           "QDRANT__SERVICE__HTTP_PORT": port, **env})


def _noted_flock(storage: Path) -> Path:
    """A directory whose flock runs the real one and, for a background scan's try for the drain lock (``flock -n 7``),
    appends its status to drain-scan-tries beside the storage (``_scan_tries``): 0 when the scan took the lock, 1 when it
    found it held and started none."""
    bin_dir = storage.parent / "noted-flock"
    if not bin_dir.exists():
        bin_dir.mkdir()
        tries = storage.parent / "drain-scan-tries"
        wrapper = bin_dir / "flock"
        wrapper.write_text(f'#!/bin/sh\n{shutil.which("flock")} "$@"; rc=$?\n'
                           f'if [ "$*" = "-n 7" ]; then echo "$rc" >>"{tries}"; fi\nexit "$rc"\n')
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _scan_tries(storage: Path) -> list[str]:
    tries = storage.parent / "drain-scan-tries"
    return tries.read_text().split() if tries.exists() else []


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


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("openssl")),
                    reason="the recorder reaches /readyz through bash's /dev/tcp, or openssl under TLS")
@pytest.mark.parametrize(("server_tls", "qdrant_tls", "ready"), [(True, "true", True), (False, "true", False),
                                                                 (True, "false", False)])
def test_under_tls_the_probe_asks_readyz_over_tls(tmp_path: Path, server_tls: bool, qdrant_tls: str,
                                                  ready: bool) -> None:
    """With QDRANT__SERVICE__ENABLE_TLS the REST port speaks TLS only: a plaintext probe would never see the pod ready.
    The volume records another release, so the probe answers from /readyz alone."""
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.19.2\n")
    server = _Readyz(200, tls_dir=tmp_path if server_tls else None)
    try:
        out = _record_opened(storage, server.port, "1.20.2", QDRANT__SERVICE__ENABLE_TLS=qdrant_tls)
    finally:
        server.close()
    assert (out.returncode == 0) is ready, out.stderr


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


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_the_recorder_records_its_own_release_not_a_later_start(tmp_path: Path) -> None:
    """Another start wrote 1.20.2 after this Qdrant (1.19.2) started: 1.20.2 has finished nothing, so nothing is
    recorded for it, and this Qdrant's release is no longer the volume's latest start."""
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.20.2\n")
    (storage / OPENED).write_text("1.18.3\n")
    ready = _Readyz(200)
    try:
        out = _record_opened(storage, ready.port, release="1.19.2")
    finally:
        ready.close()
    assert out.returncode == 0, out.stderr
    assert _recorded(storage, OPENED) == "1.18.3"


def _segment(storage: Path, collection: str, files: dict[str, str]) -> None:
    seg = storage / "collections" / collection / "0" / "segments" / "s1"
    seg.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (seg / name).write_text(content)


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
@pytest.mark.parametrize(("files", "drained"), [
    ({"000001.sst": "x"}, False),
    ({"MANIFEST-000001": "x", "000003.log": "entry"}, False),
    ({"MANIFEST-000001": "x", "000003.log": ""}, True),
    ({}, True),
])
def test_1_16_is_finished_and_ready_only_once_rocksdb_holds_no_data(tmp_path: Path, files: dict[str, str],
                                                                    drained: bool) -> None:
    """1.16 answers /readyz before it has moved the storage off RocksDB, which 1.17 needs finished: until then it is
    neither recorded as finished nor ready, so the chart's rollout waits too. A collection whose name has a space."""
    storage = tmp_path / "storage"
    _segment(storage, "docs one", files)
    (storage / MARKER).write_text("1.16.3\n")
    (storage / OPENED).write_text("1.15.5\n")
    ready = _Readyz(200)
    try:
        first = _record_opened(storage, ready.port)
        assert first.returncode != 0  # the scan runs beside the probe, which does not wait for it
        assert _drain_recorded(storage, seconds=15 if drained else 1) is drained
        assert _settled(storage)
        out = _record_opened(storage, ready.port)
    finally:
        ready.close()
    assert (out.returncode == 0) is drained, out.stderr
    assert _recorded(storage, DRAINED) == ("1.16.3" if drained else None)
    assert _recorded(storage, OPENED) == ("1.16.3" if drained else "1.15.5")


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_a_rocksdb_scan_that_fails_is_not_taken_as_drained(tmp_path: Path) -> None:
    """The scan of one segment's RocksDB logs fails: that is not "no data", so 1.16 is not finished."""
    storage = tmp_path / "storage"
    _segment(storage, "docs", {"MANIFEST-000001": "x", "000003.log": ""})
    (storage / MARKER).write_text("1.16.3\n")
    (storage / OPENED).write_text("1.15.5\n")
    ready = _Readyz(200)
    try:
        failing = _failing(tmp_path, "find", "-maxdepth")
        _record_opened(storage, ready.port, **failing)
        assert _settled(storage)
        out = _record_opened(storage, ready.port, **failing)
    finally:
        ready.close()
    assert out.returncode != 0
    assert _recorded(storage, DRAINED) is None and _recorded(storage, OPENED) == "1.15.5"


# --- the copies every start path runs ---------------------------------------------------------------------------


def _compose_copy() -> str:
    lines = [line for line in GUARD.read_text().splitlines() if line.strip() and not line.strip().startswith("#")]
    return "\n".join(line.replace("$", "$$") for line in lines) + "\n"


def _compose_files() -> list[Path]:
    # The one-click platform templates (deployment/platforms/generate.py) are Compose files under other names.
    platforms = [REPO / "deployment/platforms/compose.yaml", *(REPO / "deployment/platforms").rglob("*/*.yaml")]
    files = {*(REPO / "deployment").rglob("docker-compose*.yml"), *platforms}
    return sorted(p for p in files if "qdrant/qdrant" in p.read_text())


def _qdrant_with_a_volume(path: Path) -> dict | None:
    services = load_compose(path).get("services") or {}
    for svc in services.values():
        if not str(svc.get("image", "")).startswith("qdrant/qdrant"):
            continue
        if any(_named_volume_at(mount, "/qdrant/storage") for mount in svc.get("volumes") or []):
            return svc
    return None


def _named_volume_at(mount: str | dict, path: str) -> bool:
    """Whether a Compose ``volumes:`` entry, short (``src:dst[:mode]``) or long (a mapping), mounts a named volume at
    ``path``. A bind mount (a path or a variable as the source) is the operator's directory, not a volume."""
    if isinstance(mount, dict):
        source, target = str(mount.get("source") or ""), str(mount.get("target") or "")
        return target == path and mount.get("type", "volume") == "volume" and bool(source)
    source, _, target = str(mount).partition(":")
    return target.split(":")[0] == path and bool(source) and not source.startswith((".", "/", "$", "~"))


@pytest.mark.parametrize(("mount", "named"), [
    ("qdrant_storage:/qdrant/storage", True),
    ("qdrant_storage:/qdrant/storage:rw", True),
    ({"type": "volume", "source": "qdrant_storage", "target": "/qdrant/storage"}, True),
    ({"source": "qdrant_storage", "target": "/qdrant/storage"}, True),
    ("./data:/qdrant/storage", False),
    ("${DATA}:/qdrant/storage", False),
    ({"type": "bind", "source": "./data", "target": "/qdrant/storage"}, False),
    ({"type": "volume", "source": "qdrant_storage", "target": "/qdrant/snapshots"}, False),
    ({"type": "tmpfs", "target": "/qdrant/storage"}, False),
])
def test_a_named_storage_volume_is_found_in_either_compose_syntax(mount: str | dict, named: bool) -> None:
    assert _named_volume_at(mount, "/qdrant/storage") is named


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
        environment = svc["environment"]
        if isinstance(environment, dict):  # Compose takes the mapping and the list syntax alike
            environment = [f"{k}={v}" for k, v in environment.items()]
        env = [e for e in environment if str(e).startswith("PIPESHUB_QDRANT_STORAGE_VERSION=")]
        assert env == ["PIPESHUB_QDRANT_STORAGE_VERSION=${PIPESHUB_QDRANT_STORAGE_VERSION:-}"], rel
        covered.append(rel)
    assert "deployment/docker-compose/docker-compose.yml" in covered
    assert "deployment/docker-compose/docker-compose.prod-legacy.yml" in covered
    assert "deployment/platforms/dokploy/docker-compose.yml" in covered
    assert "deployment/platforms/coolify/pipeshub.yaml" in covered
    assert "deployment/platforms/compose.yaml" in covered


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


def _readme_loop() -> str:
    readme = (CHART / "README.md").read_text()
    loop = readme[readme.index("## Upgrading Qdrant"):]
    return loop[loop.index("```bash"):loop.index("```", loop.index("```bash") + 3)]


def test_the_chart_readme_loop_applies_the_running_minor_again_first() -> None:
    """The release already running is applied again with this chart, so every pod has this chart's guard and probe
    (an older chart's probe never scanned for the drain) before a newer release is submitted."""
    loop = _readme_loop()
    assert '[ "$minor" -ge "$from" ] || continue' in loop and '[ "$minor" -gt "$from" ]' not in loop


def test_the_chart_readme_loop_checks_every_pod_is_drained_before_1_17() -> None:
    """One replica must not reach 1.17 while another is refused: after the 1.16 rollout the loop reads the drain record
    on every pod and stops before submitting 1.17 if any lacks it."""
    loop = _readme_loop()
    check = loop[loop.index('if [ "$minor" -eq 16 ]; then'):loop.index("done", loop.index('if [ "$minor" -eq 16 ]; then'))]
    assert loop.index('rollout status "statefulset/$REL-qdrant" --timeout=2h || break') < loop.index('if [ "$minor" -eq 16 ]')
    assert "{.spec.replicas}" in check and 'while [ "$i" -lt "$replicas" ]' in check and 'in $(seq' not in check
    assert 'exec "$REL-qdrant-$i" -c qdrant' in check and "/qdrant/storage/.pipeshub-qdrant-drained" in check
    tail = loop[loop.index('if [ "$minor" -eq 16 ]'):]
    assert "break; }" in tail[:tail.index("fi\ndone") + 7]


def test_the_chart_readme_recovery_goes_back_to_the_loops_1_16_release_with_the_check_off() -> None:
    readme = (CHART / "README.md").read_text()
    section = readme[readme.index("## Upgrading Qdrant"):]
    step = re.search(r"(v1\.16\.\d+-unprivileged)@(sha256:[0-9a-f]{64})", _readme_loop())
    recover = section[section.index("go back to"):]
    recover = recover[recover.index("```bash"):recover.index("```", recover.index("```bash") + 3)]
    assert f"qdrant.image.tag={step.group(1)}" in recover and f"qdrant.image.digest={step.group(2)}" in recover
    assert "qdrant.storageGuard.checkRunningImage=false" in recover


def test_the_drain_record_is_one_file_for_the_guard_the_installer_and_the_readme() -> None:
    name = ".pipeshub-qdrant-drained"
    assert f'drained="$storage/{name}"' in GUARD.read_text()
    assert f'QDRANT_DRAINED="/qdrant/storage/{name}"' in INSTALLER.read_text()
    assert f"/qdrant/storage/{name}" in (CHART / "README.md").read_text()


def test_the_chart_readme_loop_waits_for_a_pending_rollout_before_it_reads_the_release() -> None:
    """A run stopped after helm upgrade applied the next template, before its rollout finished, would otherwise read
    that template's release on a rerun, skip the step its pods have not reached, and submit the one after."""
    readme = (CHART / "README.md").read_text()
    loop = readme[readme.index("## Upgrading Qdrant"):]
    loop = loop[loop.index("```bash"):loop.index("```", loop.index("```bash") + 3)]
    wait = loop.index('rollout status "statefulset/$REL-qdrant"')
    read = loop.index("get statefulset")
    assert wait < read and "&&" in loop[wait:read]


def test_the_store_lane_accepts_the_image_the_integration_compose_pins() -> None:
    """Compose pulls tag@digest, which leaves no plain tag on the host, so the lane must look for that reference."""
    lane = (REPO / "backend" / "python" / "tests" / "integration" / "store_lane.py").read_text()
    candidates = re.search(r'"qdrant": \(([^)]*)\)', lane).group(1)
    pinned = yaml.safe_load((COMPOSE_DIR / "integration" / "docker-compose.integration.vector-db.yml").read_text())
    image = next(svc["image"] for svc in pinned["services"].values() if str(svc.get("image", "")).startswith("qdrant/"))
    assert f'"{image}"' in candidates
    assert f'"qdrant/qdrant:v{_server()}"' in candidates


# --- 1.16's move off RocksDB: checked on the volume when 1.17 is admitted, and the probe kept cheap -----------------


def _segment(storage: Path, collection: str, files: dict[str, str]) -> None:
    seg = storage / "collections" / collection / "0" / "segments" / "s1"
    seg.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (seg / name).write_text(body)


def _admit(tmp_path: Path, storage: Path, image: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """The guard's check for a start of ``image`` on ``storage`` (the chart's init container: no arguments)."""
    work = _qdrant_dir(tmp_path, image)
    return subprocess.run(["sh", str(GUARD)], cwd=work, capture_output=True, text=True, check=False, timeout=20,
                          env={"PATH": os.environ["PATH"], "QDRANT__STORAGE__STORAGE_PATH": str(storage), **(env or {})})


def _at_1_16(tmp_path: Path) -> Path:
    """A volume whose records say Qdrant 1.16.3 started and finished opening it, as an older chart's probe wrote them."""
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.16.3\n")
    (storage / OPENED).write_text("1.16.3\n")
    return storage


@pytest.mark.parametrize("files", [{"000001.sst": "x"}, {"MANIFEST-000001": "m", "000003.log": "entry"}])
def test_1_17_is_refused_on_a_volume_1_16_has_not_moved_off_rocksdb_whatever_the_record_says(
        tmp_path: Path, files: dict[str, str]) -> None:
    """The opened record may come from a probe of an older chart, or a loop that resumed past 1.16: the volume decides."""
    storage = _at_1_16(tmp_path)
    _segment(storage, "records", files)
    out = _admit(tmp_path, storage, "1.17.1")
    assert out.returncode == 78 and "has not finished moving this volume off RocksDB" in out.stderr
    assert _recorded(storage) == "1.16.3"


def test_1_17_is_admitted_once_1_16_has_drained(tmp_path: Path) -> None:
    storage = _at_1_16(tmp_path)
    _segment(storage, "records", {"MANIFEST-000001": "m", "000003.log": ""})  # 1.16 leaves an empty RocksDB directory
    out = _admit(tmp_path, storage, "1.17.1")
    assert out.returncode == 0, out.stderr
    assert _recorded(storage) == "1.17.1"


def test_1_17_is_refused_when_the_volume_cannot_be_inspected(tmp_path: Path) -> None:
    storage = _at_1_16(tmp_path)
    _segment(storage, "records", {"MANIFEST-000001": "m", "000003.log": ""})
    out = _admit(tmp_path, storage, "1.17.1", env=_failing(tmp_path, "find", "maxdepth"))
    assert out.returncode == 78 and "Could not inspect" in out.stderr
    assert _recorded(storage) == "1.16.3"


@pytest.mark.parametrize("log", ["", "entry"])
def test_a_newline_in_a_collection_name_does_not_split_the_scan(tmp_path: Path, log: str) -> None:
    """Qdrant 1.15 allows a newline in a collection name; split on it, the scan would look in a path that is not there."""
    storage = _at_1_16(tmp_path)
    _segment(storage, "docs\none", {"MANIFEST-000001": "m", "000003.log": log})
    out = _admit(tmp_path, storage, "1.17.1")
    assert (out.returncode == 0) is (log == ""), out.stderr


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_a_probe_whose_drain_is_recorded_is_ready_without_scanning(tmp_path: Path) -> None:
    """Once a scan has recorded 1.16's drain, the readiness probe reads the records only: a slow or failing scan
    cannot turn a Ready pod NotReady."""
    storage = _at_1_16(tmp_path)
    (storage / DRAINED).write_text("1.16.3\n")
    _segment(storage, "records", {"MANIFEST-000001": "m", "000003.log": ""})
    ready = _Readyz(200)
    try:
        out = _record_opened(storage, ready.port, **_failing(tmp_path, "find", "collections"))
    finally:
        ready.close()
    assert out.returncode == 0, out.stderr


def _lock_free(storage: Path) -> bool:
    """Whether nothing holds the drain lock. Taking it to find out would make a scan that tries for it at that moment find it
    held and start none, so look only once ``_scan_took_lock`` has seen the scan take it."""
    import fcntl

    with open(storage / DRAIN_LOCK, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def _scan_tries_seen(storage: Path, count: int, seconds: float = 15) -> list[str]:
    """The background scans' tries for the drain lock, once there are ``count`` of them (a scan starts after the probe has
    answered, so a single look could come before it). The wait only guards a hang."""
    deadline = time.monotonic() + seconds
    while len(_scan_tries(storage)) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return _scan_tries(storage)


def _scan_took_lock(storage: Path, scans: int = 1, seconds: float = 15) -> bool:
    """Whether the first ``scans`` background scans all took the drain lock."""
    return _scan_tries_seen(storage, scans, seconds)[:scans] == ["0"] * scans


def _settled(storage: Path, scans: int = 1, seconds: float = 15) -> bool:
    """Whether the ``scans``-th background drain scan has run and finished (it holds the drain lock while it runs)."""
    if not _scan_took_lock(storage, scans, seconds):
        return False
    deadline = time.monotonic() + seconds
    while not _lock_free(storage):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _scan_running(storage: Path, seconds: float = 15) -> bool:
    """Whether a background drain scan took the drain lock and still holds it."""
    return _scan_took_lock(storage, seconds=seconds) and not _lock_free(storage)


def _drain_recorded(storage: Path, release: str = "1.16.3", seconds: float = 15) -> bool:
    """Whether the background scan has recorded ``release``'s drain within ``seconds``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _recorded(storage, DRAINED) == release:
            return True
        time.sleep(0.05)
    return False


def _gated(tmp_path: Path, tool: str, gate: Path) -> dict[str, str]:
    """A PATH whose ``tool`` waits until ``gate`` exists before each run: a scan that cannot finish until the test
    lets it, so whether the probe waited for it is shown by order, not by timing the probe."""
    bin_dir = tmp_path / f"gated-{tool}"
    bin_dir.mkdir(exist_ok=True)
    wrapper = bin_dir / tool
    wrapper.write_text(f'#!/bin/sh\nwhile [ ! -e "{gate}" ]; do sleep 0.05; done\nexec {shutil.which(tool)} "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_an_opened_record_an_older_probe_wrote_is_no_proof_of_the_drain(tmp_path: Path) -> None:
    """An older chart's probe recorded 1.16 as opened without scanning: with RocksDB data left, the pod is not ready
    and nothing records a drain, however often it is probed."""
    storage = _at_1_16(tmp_path)
    _segment(storage, "records", {"000001.sst": "x"})
    ready = _Readyz(200)
    try:
        for scans in (1, 2):
            out = _record_opened(storage, ready.port)
            assert out.returncode != 0
            assert _settled(storage, scans)
    finally:
        ready.close()
    assert _recorded(storage, DRAINED) is None


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_a_scan_slower_than_the_probe_finishes_in_the_background_and_the_pod_becomes_ready(tmp_path: Path) -> None:
    """The probe answers at once while a slow scan runs beside it (it would time out on every try if it waited), and is
    ready once that scan has recorded the drain."""
    storage = tmp_path / "storage"
    _segment(storage, "records", {"MANIFEST-000001": "m", "000003.log": ""})
    (storage / MARKER).write_text("1.16.3\n")
    (storage / OPENED).write_text("1.15.5\n")
    ready = _Readyz(200)
    gate = tmp_path / "scan-may-finish"
    try:
        first = _record_opened(storage, ready.port, **_gated(tmp_path, "find", gate))
        # The scan cannot finish before the gate exists, so a probe that answered did not wait for it.
        assert not gate.exists() and first.returncode != 0
        assert _recorded(storage, DRAINED) is None
        assert _scan_running(storage) and not gate.exists()  # the scan runs on, waiting for the gate
        assert _recorded(storage, DRAINED) is None
        gate.touch()
        assert _drain_recorded(storage)
        out = _record_opened(storage, ready.port)
    finally:
        gate.touch()  # never leave a scan waiting on it
        ready.close()
    assert _recorded(storage, DRAINED) == "1.16.3"
    assert out.returncode == 0, out.stderr
    assert _recorded(storage, OPENED) == "1.16.3"


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_a_probe_starts_no_second_scan_while_one_runs(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    _segment(storage, "records", {"MANIFEST-000001": "m", "000003.log": ""})
    (storage / MARKER).write_text("1.16.3\n")
    ready = _Readyz(200)
    holder = _holder(storage / DRAIN_LOCK, 60)  # a scan already running, until the test ends it
    try:
        assert _record_opened(storage, ready.port).returncode != 0
        assert _scan_tries_seen(storage, 1) == ["1"]  # this probe's scan found the other's lock and did not run
        assert _recorded(storage, DRAINED) is None
        holder.kill()
        holder.wait(timeout=20)
        _record_opened(storage, ready.port)
        assert _drain_recorded(storage)
    finally:
        holder.kill()
        ready.close()


@pytest.mark.skipif(not shutil.which("bash"), reason="the recorder reaches /readyz through bash's /dev/tcp")
def test_the_recorder_writes_the_finished_open_only_under_the_start_lock(tmp_path: Path) -> None:
    """A start reads the marker and the finished record together, under the lock: the recorder waits for it, and
    records nothing while a start holds it."""
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / MARKER).write_text("1.19.2\n")
    (storage / OPENED).write_text("1.18.3\n")
    ready = _Readyz(200)
    holder = _holder(storage / LOCK, 4)
    try:
        held = _record_opened(storage, ready.port, PIPESHUB_QDRANT_RECORD_LOCK_WAIT_SECS="1")
        assert held.returncode != 0 and _recorded(storage, OPENED) == "1.18.3"
        holder.wait(timeout=20)
        free = _record_opened(storage, ready.port)
    finally:
        holder.kill()
        ready.close()
    assert free.returncode == 0, free.stderr
    assert _recorded(storage, OPENED) == "1.19.2"


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("timeout"), reason="the probe's scan is bounded by timeout")
def test_a_hung_drain_scan_is_ended_records_nothing_and_a_later_probe_scans_again(tmp_path: Path) -> None:
    """A scan whose find hangs would hold the drain lock for ever, leaving the pod not ready: the background scan is
    bounded, so it is ended, records no drain and gives the lock back, and the next probe's scan records it."""
    storage = tmp_path / "storage"
    _segment(storage, "records", {"MANIFEST-000001": "m", "000003.log": ""})
    (storage / MARKER).write_text("1.16.3\n")
    hung = tmp_path / "hung-find"
    hung.mkdir()
    (hung / "find").write_text("#!/bin/sh\nexec sleep 120\n")
    (hung / "find").chmod(0o755)
    ready = _Readyz(200)
    try:
        first = _record_opened(storage, ready.port, PATH=f"{hung}:{os.environ['PATH']}",
                               PIPESHUB_QDRANT_DRAIN_SCAN_SECS="1")
        assert first.returncode != 0
        assert _scan_running(storage)  # the hung scan holds the drain lock
        assert _settled(storage)  # until it is ended, and gives the lock back
        assert _recorded(storage, DRAINED) is None  # an ended scan is no proof of the drain
        assert _record_opened(storage, ready.port).returncode != 0  # this probe starts a fresh scan
        assert _drain_recorded(storage)
        out = _record_opened(storage, ready.port)
    finally:
        ready.close()
    assert out.returncode == 0, out.stderr

_POD = "pipeshub-ai-qdrant-{}"


def _run_readme_loop(
    tmp_path: Path,
    replicas: str,
    *,
    records: dict[int, str | None] | None = None,
    exec_fails: frozenset[int] = frozenset(),
    seq: str | None = None,
    rollout_ok: bool = True,
) -> list[str]:
    """The chart README's upgrade loop, run from Qdrant 1.16 with stub kubectl and helm: the image tags helm was asked
    to apply, in order.

    ``replicas`` is the shell the stub runs for the replica-count lookup. A pod's ``exec`` runs the loop's own drain
    check against ``tmp_path/pods/<pod>`` holding ``records[i]`` as its drain record (no record for ``None`` or a pod
    not listed); an ``exec`` on a pod in ``exec_fails`` fails before it runs. Each pod checked is appended to
    ``tmp_path/checked``. ``seq``, when given, is the body of a ``seq`` put first on the PATH. With ``rollout_ok``
    false, every rollout wait after the first ``helm upgrade`` fails."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    pods = tmp_path / "pods"
    for i, record in (records or {}).items():
        (pods / _POD.format(i)).mkdir(parents=True)
        if record is not None:
            (pods / _POD.format(i) / ".pipeshub-qdrant-drained").write_text(f"{record}\n")
    failing = " ".join(_POD.format(i) for i in sorted(exec_fails))
    stubs = {
        "helm": '#!/bin/sh\nfor a do case "$a" in qdrant.image.tag=*) echo "${a#*=}" >>"$APPLIED" ;; esac; done\n',
        "kubectl": (
            '#!/bin/sh\ncase "$*" in\n'
            f"  *.spec.replicas*) {replicas} ;;\n"
            "  *'.image}'*) echo qdrant/qdrant:v1.16.3-unprivileged ;;\n"
            # The wait before the release is read passes; with rollout_ok false, the one after a helm upgrade fails.
            f"  *'rollout status'*) {'exit 0' if rollout_ok else '[ -s \"$APPLIED\" ] && exit 1; exit 0'} ;;\n"
            "  *' exec '*)\n"
            '    pod="$4"; echo "$pod" >>"$CHECKED"\n'
            f'    case " {failing} " in *" $pod "*) exit 1 ;; esac\n'
            '    while [ "$1" != "--" ]; do shift; done\n'
            '    shift 3; script="$1"; shift\n'  # past "--", "sh" and "-c"
            '    exec sh -c "$(printf %s "$script" | sed "s#/qdrant/storage#$PODS/$pod#")" "$@" ;;\n'
            "esac\n"),
    }
    if seq is not None:
        stubs["seq"] = f"#!/bin/sh\n{seq}\n"
    for name, body in stubs.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    applied = tmp_path / "applied"
    loop = _readme_loop().removeprefix("```bash")
    subprocess.run(["bash", "-c", loop], capture_output=True, text=True, timeout=60, check=False,
                   env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "APPLIED": str(applied),
                        "CHECKED": str(tmp_path / "checked"), "PODS": str(pods)})
    return applied.read_text().split() if applied.exists() else []


def _checked(tmp_path: Path) -> list[str]:
    path = tmp_path / "checked"
    return path.read_text().split() if path.exists() else []


def _submits_1_17(applied: list[str]) -> bool:
    return any(tag.startswith("v1.17.") for tag in applied)


ALL_DRAINED = {0: "1.16.3", 1: "1.16.3", 2: "1.16.3"}


@pytest.mark.skipif(not shutil.which("bash"), reason="the loop is bash")
@pytest.mark.parametrize("replicas", ["exit 1", "exit 0", "echo 0", "echo two"])
def test_the_readme_loop_never_submits_1_17_when_the_replica_count_cannot_be_read(tmp_path: Path, replicas: str) -> None:
    """A failed or empty lookup would check no pod and let 1.17 through while a replica may still hold RocksDB data."""
    applied = _run_readme_loop(tmp_path, replicas, records=ALL_DRAINED)
    assert applied and applied[0].startswith("v1.16.")  # the running release is applied again first
    assert not _submits_1_17(applied), applied


@pytest.mark.skipif(not shutil.which("bash"), reason="the loop is bash")
def test_the_readme_loop_goes_on_to_1_17_only_after_every_pod_reports_the_drain(tmp_path: Path) -> None:
    applied = _run_readme_loop(tmp_path, "echo 3", records=ALL_DRAINED)
    assert applied[0].startswith("v1.16.") and _submits_1_17(applied), applied
    assert _checked(tmp_path) == [_POD.format(i) for i in range(3)]


@pytest.mark.skipif(not shutil.which("bash"), reason="the loop is bash")
@pytest.mark.parametrize("seq", ["exit 1", "echo 0; exit 1"], ids=["no-output", "partial-output"])
def test_a_failing_seq_never_lets_an_undrained_pod_through(tmp_path: Path, seq: str) -> None:
    """Pod enumeration must not depend on an external counter: with ``seq`` failing, with or without part of its output,
    every pod is still checked and the undrained last one still stops 1.17."""
    applied = _run_readme_loop(tmp_path, "echo 3", records={0: "1.16.3", 1: "1.16.3", 2: None}, seq=seq)
    assert not _submits_1_17(applied), applied
    assert _checked(tmp_path) == [_POD.format(i) for i in range(3)]


@pytest.mark.skipif(not shutil.which("bash"), reason="the loop is bash")
def test_a_failed_exec_on_one_pod_never_submits_1_17(tmp_path: Path) -> None:
    applied = _run_readme_loop(tmp_path, "echo 3", records=ALL_DRAINED, exec_fails=frozenset({1}))
    assert not _submits_1_17(applied), applied
    assert _checked(tmp_path) == [_POD.format(i) for i in range(3)]


@pytest.mark.skipif(not shutil.which("bash"), reason="the loop is bash")
@pytest.mark.parametrize("record", [None, "1.16.2", "", "1.17.1"], ids=["missing", "older", "empty", "newer"])
def test_a_missing_or_mismatched_drain_record_never_submits_1_17(tmp_path: Path, record: str | None) -> None:
    applied = _run_readme_loop(tmp_path, "echo 3", records={**ALL_DRAINED, 1: record})
    assert not _submits_1_17(applied), applied


@pytest.mark.skipif(not shutil.which("bash"), reason="the loop is bash")
def test_resuming_at_1_16_reapplies_the_chart_and_waits_for_its_rollout_before_any_drain_check(tmp_path: Path) -> None:
    """A Ready from the previous chart's probe, or an old opened record, is no proof of the drain: 1.16 is applied
    again first, and a rollout that does not finish stops the loop before any pod is checked or 1.17 submitted."""
    applied = _run_readme_loop(tmp_path, "echo 3", records=ALL_DRAINED, rollout_ok=False)
    assert [tag.split("-")[0] for tag in applied] == ["v1.16.3"]
    assert _checked(tmp_path) == []
