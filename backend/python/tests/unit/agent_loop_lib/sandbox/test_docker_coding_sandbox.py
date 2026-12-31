"""Tests for app.agent_loop_lib.sandbox.coding.docker.DockerCodingSandbox."""

from __future__ import annotations

import io
import os
import sys
import tarfile
import types
from unittest.mock import MagicMock, patch

import pytest

from app.agent_loop_lib.sandbox.coding.base import (
    CodeRequest,
    CodingSandboxError,
    ErrorCategory,
)
from app.agent_loop_lib.sandbox.coding.docker import (
    DockerCodingSandbox,
    _collect_working_dir_inputs,
    _extract_container_dir,
    _tar_files,
)
from app.agent_loop_lib.sandbox.coding.docker_client import reset_default_provider


@pytest.fixture(autouse=True)
def _fake_docker_module():
    """Stub `docker` in `sys.modules` — the real SDK is not a unit-test
    dependency; `DockerCodingSandbox` imports it lazily inside its blocking
    (`asyncio.to_thread`-wrapped) helper methods."""
    created = False
    if "docker" not in sys.modules:
        fake = types.ModuleType("docker")

        class _ImageNotFound(Exception):
            pass

        errors_mod = types.ModuleType("docker.errors")
        errors_mod.ImageNotFound = _ImageNotFound
        fake.errors = errors_mod
        fake.from_env = MagicMock()
        sys.modules["docker"] = fake
        sys.modules["docker.errors"] = errors_mod
        created = True
    try:
        yield
    finally:
        if created:
            sys.modules.pop("docker", None)
            sys.modules.pop("docker.errors", None)


@pytest.fixture(autouse=True)
def _fresh_docker_provider():
    """`DockerCodingSandbox` draws its client from the process-wide
    `DockerClientProvider`, which caches it on first use. Without a reset
    the first test to touch the daemon would pin its fake client for every
    test after it, and the `patch("docker.from_env")` blocks below would
    silently have no effect."""
    reset_default_provider()
    yield
    reset_default_provider()


def _make_tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf.read()


_TOKEN = "0123456789abcdef0123456789abcdef"
_NO_FIREWALL = f"[sandbox-egress] firewall unavailable ({_TOKEN}): no working iptables in the sandbox image\n".encode()


def _fake_container(
    *,
    exit_code: int = 0,
    stdout: bytes = b"",
    stderr: bytes = b"",
    output_files: dict[str, bytes] | None = None,
    src_files: dict[str, bytes] | None = None,
):
    """`output_files`/`src_files` keys must carry their tar prefix
    ("output/..." / "src/...") — matching what `get_archive` on a real
    container returns for `/output` and `/src` respectively."""
    container = MagicMock()
    container.wait.return_value = {"StatusCode": exit_code}

    def _logs(*, stdout: bool = True, stderr: bool = True):
        return stdout_bytes if stdout else stderr_bytes

    stdout_bytes, stderr_bytes = stdout, stderr
    container.logs.side_effect = lambda **kwargs: _logs(**kwargs)

    archives = {
        "/output": output_files or {},
        "/src": src_files or {},
    }

    def _get_archive(path):
        return (iter([_make_tar(archives.get(path, {}))]), {})

    container.get_archive.side_effect = _get_archive
    return container


class TestContract:
    async def test_sandbox_id_readable_before_provision(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        assert isinstance(sandbox.sandbox_id, str)
        assert sandbox.sandbox_id


    async def test_provision_creates_working_dir_and_returns_ready(self, tmp_path) -> None:
        working_dir = str(tmp_path / "wd")
        sandbox = DockerCodingSandbox(working_dir=working_dir)
        info = await sandbox.provision()
        assert info.status == "ready"
        assert info.sandbox_id == sandbox.sandbox_id
        assert os.path.isdir(working_dir)

    async def test_destroy_removes_dir_and_is_idempotent(self, tmp_path) -> None:
        working_dir = str(tmp_path / "wd")
        sandbox = DockerCodingSandbox(working_dir=working_dir)
        await sandbox.provision()
        assert os.path.isdir(working_dir)

        await sandbox.destroy()
        assert not os.path.isdir(working_dir)

        await sandbox.destroy()  # idempotent — no raise

    async def test_async_context_manager_provisions_and_destroys(self, tmp_path) -> None:
        working_dir = str(tmp_path / "wd")
        async with DockerCodingSandbox(working_dir=working_dir) as sandbox:
            assert os.path.isdir(working_dir)
            assert sandbox.sandbox_id
        assert not os.path.isdir(working_dir)


class TestArchiveBoundary:
    def test_writable_workspace_files_are_owned_by_non_root_sandbox_user(self) -> None:
        archive = _tar_files({"workspace/nested.txt": b"content"})
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            members = {member.name: member for member in tar.getmembers()}
        assert members["workspace"].uid == 1000
        assert members["workspace/nested.txt"].uid == 1000
        assert members["workspace/nested.txt"].mode == 0o640

    @pytest.mark.parametrize("prefix", ["input", "skills", "artifacts", "system"])
    def test_protected_mount_files_are_root_owned_and_read_only(self, prefix: str) -> None:
        archive = _tar_files({f"{prefix}/nested/file.bin": b"content"})
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            members = {member.name: member for member in tar.getmembers()}
        assert members[prefix].uid == 0
        assert members[prefix].mode == 0o555
        assert members[f"{prefix}/nested/file.bin"].uid == 0
        assert members[f"{prefix}/nested/file.bin"].mode == 0o444

    def test_staged_file_archive_rejects_traversal(self) -> None:
        with pytest.raises(ValueError, match="Unsafe sandbox archive path"):
            _tar_files({"../secret.txt": b"nope"})

    def test_extraction_ignores_links_and_keeps_regular_files(self, tmp_path) -> None:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            regular = tarfile.TarInfo("output/result.txt")
            regular.size = 2
            tar.addfile(regular, io.BytesIO(b"ok"))
            link = tarfile.TarInfo("output/escape")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)
        container = MagicMock()
        container.get_archive.return_value = (iter([archive.getvalue()]), {})

        from app.agent_loop_lib.sandbox.coding.docker import _extract_container_dir

        _extract_container_dir(container, "/output", str(tmp_path))
        assert (tmp_path / "result.txt").read_bytes() == b"ok"
        assert not (tmp_path / "escape").exists()


class TestExecuteHappyPath:
    async def test_successful_run_extracts_artifacts(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(
            exit_code=0, stdout=b"hello\n", output_files={"output/result.txt": b"artifact-data"},
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        assert result.success is True
        assert result.exit_code == 0
        assert result.stdout == "hello\n"
        assert result.duration_ms >= 0
        assert result.artifacts == ["output/result.txt"]

        content = await sandbox.download_file(result.artifacts[0])
        assert content == b"artifact-data"

    async def test_file_written_to_container_cwd_is_reported_as_artifact(self, tmp_path) -> None:
        """Models overwhelmingly write output files to their cwd (/src in
        the container), not to $OUTPUT_DIR — those files must be captured
        as artifacts too, or every 'create a PDF' style request silently
        loses its output when the container is removed."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(
            exit_code=0,
            src_files={"src/five_jokes.pdf": b"%PDF-fake", "src/main.py": b"print(1)"},
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        assert result.success is True
        # The entry script itself must NOT be promoted — only real output.
        assert result.artifacts == ["five_jokes.pdf"]
        assert await sandbox.download_file("five_jokes.pdf") == b"%PDF-fake"

    async def test_cwd_and_output_dir_artifacts_are_combined(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(
            exit_code=0,
            output_files={"output/report.csv": b"a,b"},
            src_files={"src/chart.png": b"\x89PNG"},
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        assert result.artifacts == ["chart.png", "output/report.csv"]

    async def test_second_call_does_not_re_report_first_calls_output(self, tmp_path) -> None:
        """`output/` is a HOST directory that persists and merges across
        calls on the same sandbox instance (`_extract_container_dir` never
        clears it) — without the mtime-snapshot diff, a second call whose
        own container writes nothing new to `/output` would still re-list
        (and the bridge layer would re-download/re-register) the FIRST
        call's file."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()

        first_container = _fake_container(
            exit_code=0, output_files={"output/result1.txt": b"data1"},
        )
        fake_client.containers.create.return_value = first_container
        with patch("docker.from_env", return_value=fake_client):
            first = await sandbox.execute(CodeRequest(code="print(1)", language="python"))
        assert first.artifacts == ["output/result1.txt"]

        # Second call's own container writes nothing new to /output — the
        # host-side output/ dir still has result1.txt from the FIRST call,
        # merged in by the first call's own extraction.
        second_container = _fake_container(exit_code=0, output_files={})
        fake_client.containers.create.return_value = second_container
        with patch("docker.from_env", return_value=fake_client):
            second = await sandbox.execute(CodeRequest(code="print(2)", language="python"))

        assert second.artifacts == []
        # The file is still there on disk (so `read_sandbox_file` on it
        # still works) — it is just not RE-REPORTED as a fresh artifact.
        assert os.path.isfile(os.path.join(sandbox.working_dir, "output", "result1.txt"))

    async def test_second_call_reports_only_its_own_new_output_file(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()

        first_container = _fake_container(
            exit_code=0, output_files={"output/result1.txt": b"data1"},
        )
        fake_client.containers.create.return_value = first_container
        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        second_container = _fake_container(
            exit_code=0, output_files={"output/result1.txt": b"data1", "output/result2.txt": b"data2"},
        )
        fake_client.containers.create.return_value = second_container
        with patch("docker.from_env", return_value=fake_client):
            second = await sandbox.execute(CodeRequest(code="print(2)", language="python"))

        assert second.artifacts == ["output/result2.txt"]

    async def test_run_command_uses_python_entry(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=0)
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        _, kwargs = fake_client.containers.create.call_args
        # Wrapped in the in-container deadline, which carries ceil(timeout).
        assert kwargs["command"][:2] == ["sh", "-c"]
        assert kwargs["command"][3:5] == ["sandbox-deadline", "30"]
        assert kwargs["command"][5:] == ["sh", "-c", "python3 main.py"]
        assert kwargs["network_mode"] == "none"
        assert kwargs["oom_score_adj"] == 1000
        assert kwargs["network_disabled"] is True


class TestStagedInputArtifacts:
    """Regression coverage for the fix-artifact-staging bug: anything
    `upload_file()` put on the HOST working dir (staged `input_artifacts`,
    skill resources, ...) must actually reach the run container, and an
    unchanged staged file mirrored back afterward must NOT be re-reported
    as a freshly produced artifact (only a genuine modification should
    be)."""

    async def test_staged_input_is_archived_into_src_before_run(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        await sandbox.upload_file("input/artifacts/photo.png", b"\x89PNG-fake")

        container = _fake_container(exit_code=0)
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        src_put_calls = [c for c in container.put_archive.call_args_list if c.args[0] == "/src"]
        matches = []
        for call in src_put_calls:
            with tarfile.open(fileobj=io.BytesIO(call.args[1])) as tar:
                if "input/artifacts/photo.png" in tar.getnames():
                    matches.append(tar.extractfile("input/artifacts/photo.png").read())
        assert matches == [b"\x89PNG-fake"]

    async def test_unchanged_staged_input_not_reported_as_artifact(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        await sandbox.upload_file("input/artifacts/photo.png", b"same-bytes")

        # Container mirror-back includes the staged file byte-identical
        # (program never touched it) alongside a genuinely new output.
        container = _fake_container(
            exit_code=0,
            src_files={
                "src/input/artifacts/photo.png": b"same-bytes",
                "src/deck.pptx": b"new-output",
            },
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        assert result.artifacts == ["deck.pptx"]

    async def test_modified_staged_input_is_reported_as_artifact(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        await sandbox.upload_file("input/artifacts/photo.png", b"original-bytes")

        container = _fake_container(
            exit_code=0,
            src_files={"src/input/artifacts/photo.png": b"modified-bytes"},
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        assert result.artifacts == ["input/artifacts/photo.png"]
        assert await sandbox.download_file("input/artifacts/photo.png") == b"modified-bytes"


def _with_egress_network(fake_client: MagicMock, name: str) -> None:
    network = MagicMock()
    network.name = name
    network.id = "b" * 64
    network.attrs = {
        "Id": "b" * 64,
        "Options": {"com.docker.network.bridge.enable_icc": "false"},
        "IPAM": {"Config": [{"Subnet": "172.31.0.0/16"}]},
        "Containers": {},
    }
    fake_client.networks.list.return_value = [network]
    fake_client.networks.get.return_value = network


class TestNetworkAccess:
    async def test_default_run_container_has_no_network(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=0)
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        _, kwargs = fake_client.containers.create.call_args
        assert kwargs["network_mode"] == "none"
        assert kwargs["network_disabled"] is True
        assert "network" not in kwargs

    async def test_backend_and_request_both_allowing_network_joins_egress_network(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(
            working_dir=str(tmp_path / "wd"), allow_network=True, egress_network="my-egress",
            egress_allow_cidrs=("10.20.0.0/16",),
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=0)
        _with_egress_network(fake_client, "my-egress")

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        fake_client.containers.create.assert_called_once()
        kwargs = fake_client.containers.create.call_args.kwargs
        assert kwargs["network"] == "my-egress"
        assert kwargs["network_disabled"] is False
        assert "network_mode" not in kwargs
        # Firewall first, then the program as `sandbox` with nothing left.
        assert kwargs["command"][4:8] == ["sh", "-c", kwargs["command"][6], "sandbox-deadline"]
        assert kwargs["command"][9:] == ["sh", "-c", "python3 main.py"]
        assert kwargs["user"] == "0"
        assert kwargs["cap_drop"] == ["ALL"]
        script = kwargs["command"][2]
        assert "-d 172.31.0.0/16 -j REJECT" in script
        assert "-d 169.254.0.0/16 -j REJECT" in script
        assert "-d 10.20.0.0/16 -j ACCEPT" in script
        assert "--reuid=sandbox" in script
        assert "Network access is unavailable" not in result.stderr

    async def test_image_without_firewall_reruns_offline(self, tmp_path) -> None:
        """An unfiltered bridge reaches the host, private ranges and cloud
        metadata, so a run whose firewall can't be installed gets no network.
        The firewall step exits before the program starts, so the retry
        can't repeat the program's side effects."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), allow_network=True, egress_network="my-egress")
        no_firewall = _fake_container(exit_code=222, stderr=_NO_FIREWALL)
        offline = _fake_container(exit_code=0, stdout=b"1\n")
        fake_client = MagicMock()
        fake_client.containers.create.side_effect = [no_firewall, offline]
        _with_egress_network(fake_client, "my-egress")

        with patch("docker.from_env", return_value=fake_client), patch(
            "app.agent_loop_lib.sandbox.coding.docker.new_firewall_token", return_value=_TOKEN,
        ):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        assert f"({_TOKEN})" in fake_client.containers.create.call_args_list[0].kwargs["command"][2]

        kwargs = fake_client.containers.create.call_args.kwargs
        assert kwargs["network_mode"] == "none"
        assert "network" not in kwargs
        assert result.exit_code == 0
        assert result.stdout == "1\n"
        assert "Network access is unavailable" in result.stderr

    async def test_unsafe_egress_network_runs_offline(self, tmp_path) -> None:
        """An egress bridge that allows inter-container traffic and cannot be
        replaced keeps the run off it, but the run itself still goes ahead
        with no network, as when the bridge's subnets can't be read."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), allow_network=True, egress_network="my-egress")
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=0, stdout=b"1\n")
        _with_egress_network(fake_client, "my-egress")
        network = fake_client.networks.get.return_value
        network.attrs["Options"] = {}
        network.attrs["Containers"] = {"c" * 64: {}}

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        network.remove.assert_not_called()
        kwargs = fake_client.containers.create.call_args.kwargs
        assert kwargs["network_mode"] == "none"
        assert "network" not in kwargs
        assert result.exit_code == 0
        assert result.stdout == "1\n"
        assert "Network access is unavailable" in result.stderr

    async def test_program_faking_the_firewall_signal_is_not_rerun(self, tmp_path) -> None:
        """The program can print the marker and exit 222 but can't know the
        container's token, so it can't get itself run a second time."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), allow_network=True, egress_network="my-egress")
        forged = _fake_container(
            exit_code=222, stdout=b"ran\n",
            stderr=b"[sandbox-egress] firewall unavailable: no working iptables in the sandbox image\n",
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = forged
        _with_egress_network(fake_client, "my-egress")

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        fake_client.containers.create.assert_called_once()
        assert result.exit_code == 222
        assert result.stdout == "ran\n"
        assert "Network access is unavailable" not in result.stderr

    async def test_invalid_allowed_cidr_never_reaches_the_firewall_script(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(
            working_dir=str(tmp_path / "wd"), allow_network=True, egress_network="my-egress",
            egress_allow_cidrs=("1.1.1.1/32 -j ACCEPT; id >&2; true", "10.20.3.4/16"),
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=0)
        _with_egress_network(fake_client, "my-egress")

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        script = fake_client.containers.create.call_args.kwargs["command"][2]
        assert "-d 10.20.0.0/16 -j ACCEPT" in script
        assert "id >&2" not in script
        assert "1.1.1.1/32" not in script

    async def test_unreadable_bridge_subnet_runs_offline(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), allow_network=True, egress_network="my-egress")
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=0)
        _with_egress_network(fake_client, "my-egress")
        fake_client.networks.get.return_value.attrs["IPAM"]["Config"] = []

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        fake_client.containers.create.assert_called_once()
        assert fake_client.containers.create.call_args.kwargs["network_mode"] == "none"
        assert "Network access is unavailable" in result.stderr

    async def test_run_container_drops_capabilities(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=0)

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        kwargs = fake_client.containers.create.call_args.kwargs
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["security_opt"] == ["no-new-privileges:true"]
        assert kwargs["pids_limit"] > 0

    async def test_backend_flag_off_vetoes_request_allow_network(self, tmp_path) -> None:
        """The backend-level ceiling (set once by the operator/adapter) must
        win even if an individual `CodeRequest` asks for network — either
        side can veto it."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), allow_network=False)
        container = _fake_container(exit_code=0)
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=True))

        _, kwargs = fake_client.containers.create.call_args
        assert kwargs["network_mode"] == "none"
        assert kwargs["network_disabled"] is True

    async def test_request_flag_off_vetoes_backend_allow_network(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), allow_network=True)
        container = _fake_container(exit_code=0)
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.execute(CodeRequest(code="print(1)", language="python", allow_network=False))

        _, kwargs = fake_client.containers.create.call_args
        assert kwargs["network_mode"] == "none"
        assert kwargs["network_disabled"] is True


class TestExecuteFailureAsData:
    async def test_nonzero_exit_populates_error_analysis(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(
            exit_code=1,
            stderr=b'Traceback (most recent call last):\n  File "main.py", line 1, in <module>\nValueError: boom\n',
        )
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="raise ValueError('boom')", language="python"))

        assert result.success is False
        assert result.exit_code == 1
        assert result.error_analysis is not None
        assert result.error_analysis.category == ErrorCategory.RUNTIME

    async def test_infra_exception_never_raises(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.side_effect = RuntimeError("daemon unreachable")

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(CodeRequest(code="print(1)", language="python"))

        assert result.success is False
        assert result.exit_code == -1
        assert "daemon unreachable" in result.stderr


class TestExecuteTimeout:
    async def test_wait_exception_yields_timeout_and_kills_container(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=0)
        container.wait.side_effect = TimeoutError("read timed out")
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.execute(
                CodeRequest(code="import time; time.sleep(100)", language="python", timeout=1)
            )

        assert result.exit_code == -1
        assert "timed out" in result.stderr.lower()
        assert result.error_analysis is not None
        assert result.error_analysis.category == ErrorCategory.TIMEOUT
        container.kill.assert_called_once()


class TestInstallPackagesIdempotency:
    async def test_second_call_skips_container_creation(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=0, output_files={"deps/pandas/__init__.py": b""})
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        _with_egress_network(fake_client, "sandbox_egress")

        with patch("docker.from_env", return_value=fake_client):
            first = await sandbox.install_packages(["pandas"], "python")
            assert first.success is True
            assert fake_client.containers.create.call_count == 1
            kwargs = fake_client.containers.create.call_args.kwargs
            assert kwargs["network"] == "sandbox_egress"
            assert kwargs["command"][7:9] == ["sandbox-deadline", "300"]
            assert "pip install" in kwargs["command"][11]
            assert "--only-binary=:all:" in kwargs["command"][11]
            assert "-d 169.254.0.0/16 -j REJECT" in kwargs["command"][2]

            second = await sandbox.install_packages(["pandas"], "python")
            assert second.success is True
            assert second.installed == []
            assert fake_client.containers.create.call_count == 1


    async def test_npm_install_ignores_lifecycle_scripts(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=0, output_files={"node_modules/lodash/index.js": b""})
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        _with_egress_network(fake_client, "sandbox_egress")

        with patch("docker.from_env", return_value=fake_client):
            await sandbox.install_packages(["lodash@4.17.21"], "typescript")
        command = fake_client.containers.create.call_args.kwargs["command"]
        assert any("npm install --ignore-scripts " in word for word in command)
        assert command[-1] == "lodash@4.17.21"


class TestInstallFailsClosed:
    """pip builds sdists and npm runs lifecycle scripts, so an install is
    never retried on the bridge without the firewall."""

    async def test_image_without_firewall_refuses_the_install(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=222, stderr=_NO_FIREWALL)
        _with_egress_network(fake_client, "sandbox_egress")

        with patch("docker.from_env", return_value=fake_client), patch(
            "app.agent_loop_lib.sandbox.coding.docker.new_firewall_token", return_value=_TOKEN,
        ):
            result = await sandbox.install_packages(["pandas"], "python")

        assert result.success is False
        assert "Package install refused" in result.stderr
        fake_client.containers.create.assert_called_once()
        assert fake_client.containers.create.call_args.kwargs["user"] == "0"
        assert fake_client.containers.create.call_args.kwargs["oom_score_adj"] == 1000

    async def test_unreadable_bridge_subnet_refuses_the_install(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        _with_egress_network(fake_client, "sandbox_egress")
        fake_client.networks.get.return_value.attrs["IPAM"]["Config"] = []

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.install_packages(["pandas"], "python")

        assert result.success is False
        assert "subnet unreadable" in result.stderr
        fake_client.containers.create.assert_not_called()

    async def test_install_output_faking_the_signal_is_a_plain_failure(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(
            exit_code=222, stderr=b"[sandbox-egress] firewall unavailable: printed by a build script\n",
        )
        _with_egress_network(fake_client, "sandbox_egress")

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.install_packages(["pandas"], "python")

        assert result.success is False
        assert "Package install refused" not in result.stderr
        fake_client.containers.create.assert_called_once()

    async def test_real_install_failure_is_not_retried(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.return_value = _fake_container(exit_code=1, stderr=b"No matching distribution")
        _with_egress_network(fake_client, "sandbox_egress")

        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.install_packages(["pandas"], "python")

        assert result.success is False
        fake_client.containers.create.assert_called_once()


class TestPackageInjectionGuard:
    async def test_install_packages_rejects_shell_metacharacters(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        with patch("docker.from_env") as mock_from_env:
            result = await sandbox.install_packages(["lodash; rm -rf /"], "typescript")

        assert result.success is False
        assert "invalid or unsafe package spec" in result.stderr
        mock_from_env.assert_not_called()

    async def test_execute_rejects_shell_metacharacters_in_packages(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        with patch("docker.from_env") as mock_from_env:
            result = await sandbox.execute(
                CodeRequest(code="1", language="python", packages=["evil$(x)"])
            )

        assert result.success is False
        assert result.error_analysis is not None
        assert result.error_analysis.category == ErrorCategory.IMPORT
        mock_from_env.assert_not_called()


class TestAllowlistDenylist:
    async def test_denylisted_package_rejected(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), package_denylist=["left-pad"])
        with patch("docker.from_env") as mock_from_env:
            result = await sandbox.install_packages(["left-pad"], "typescript")

        assert result.success is False
        assert "denylisted" in result.stderr
        mock_from_env.assert_not_called()

    async def test_non_allowlisted_package_rejected(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), package_allowlist=["lodash"])
        with patch("docker.from_env") as mock_from_env:
            result = await sandbox.install_packages(["not-allowed-pkg"], "typescript")

        assert result.success is False
        assert "allowlist" in result.stderr
        mock_from_env.assert_not_called()


class TestPathTraversal:
    async def test_upload_file_rejects_traversal(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        with pytest.raises(ValueError):
            await sandbox.upload_file("../../etc/passwd", b"x")

    async def test_download_file_rejects_traversal(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        with pytest.raises(ValueError):
            await sandbox.download_file("../secret")

    async def test_upload_then_download_round_trips_within_sandbox(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        await sandbox.upload_file("notes/todo.txt", b"buy milk")
        assert await sandbox.download_file("notes/todo.txt") == b"buy milk"


class TestCollectWorkingDirInputs:
    def test_collects_nested_files_excluding_reserved_dirs(self, tmp_path) -> None:
        working_dir = tmp_path / "wd"
        (working_dir / "input" / "artifacts").mkdir(parents=True)
        (working_dir / "input" / "artifacts" / "photo.png").write_bytes(b"photo-bytes")
        (working_dir / "notes.txt").write_bytes(b"note-bytes")
        for reserved in ("_src", "output", "deps_python", "node_modules"):
            reserved_dir = working_dir / reserved
            reserved_dir.mkdir()
            (reserved_dir / "ignored.txt").write_bytes(b"should not appear")

        files = _collect_working_dir_inputs(str(working_dir))

        assert files == {
            "input/artifacts/photo.png": b"photo-bytes",
            "notes.txt": b"note-bytes",
        }

    def test_empty_working_dir_yields_empty_map(self, tmp_path) -> None:
        working_dir = tmp_path / "wd"
        working_dir.mkdir()
        assert _collect_working_dir_inputs(str(working_dir)) == {}


class TestTarFiles:
    def test_round_trips_nested_paths_and_content(self) -> None:
        files = {"input/artifacts/photo.png": b"photo-bytes", "notes.txt": b"note-bytes"}
        tar_bytes = _tar_files(files)

        with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
            assert set(files).issubset(tar.getnames())
            for name, content in files.items():
                assert tar.extractfile(name).read() == content

    def test_empty_map_yields_empty_tar(self) -> None:
        tar_bytes = _tar_files({})
        with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
            assert tar.getnames() == []


class TestTarExtractionGuard:
    def test_extract_container_dir_blocks_path_traversal(self, tmp_path) -> None:
        tar_bytes = _make_tar({"output/../../etc/evil.txt": b"evil-content"})
        container = MagicMock()
        container.get_archive.return_value = (iter([tar_bytes]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        assert not os.path.exists(os.path.join(str(tmp_path), "etc", "evil.txt"))
        assert list(os.scandir(output_dir)) == []

    def test_extract_container_dir_extracts_safe_member(self, tmp_path) -> None:
        tar_bytes = _make_tar({"output/safe.txt": b"safe-content"})
        container = MagicMock()
        container.get_archive.return_value = (iter([tar_bytes]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        with open(os.path.join(output_dir, "safe.txt"), "rb") as f:
            assert f.read() == b"safe-content"

    def test_extract_container_dir_drops_symlink_members(self, tmp_path) -> None:
        """A symlink in the output tar must not land on the host: otherwise the
        next run's readers follow it off-box and copy host files back in (SB-5).
        """
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            data = b"real-artifact"
            fi = tarfile.TarInfo("output/chart.png")
            fi.size = len(data)
            tar.addfile(fi, io.BytesIO(data))
            link = tarfile.TarInfo("output/leak.txt")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/hostname"
            tar.addfile(link)
        buf.seek(0)
        container = MagicMock()
        container.get_archive.return_value = (iter([buf.read()]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        assert os.path.isfile(os.path.join(output_dir, "chart.png"))
        leak = os.path.join(output_dir, "leak.txt")
        assert not os.path.lexists(leak), "symlink member must be skipped entirely"

    def test_dependency_archive_keeps_in_tree_symlink_rejects_escaping(self, tmp_path) -> None:
        """Deps archives (allow_symlinks=True, e.g. node_modules/.bin) keep
        in-tree links so installed CLIs survive the round trip, but a link whose
        target escapes the directory is still refused (SB-5)."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            data = b"module.exports = 1"
            fi = tarfile.TarInfo("deps/pkg/index.js")
            fi.size = len(data)
            tar.addfile(fi, io.BytesIO(data))
            good = tarfile.TarInfo("deps/.bin/cli")        # in-tree link
            good.type = tarfile.SYMTYPE
            good.linkname = "../pkg/index.js"
            tar.addfile(good)
            evil = tarfile.TarInfo("deps/escape")          # absolute -> escapes
            evil.type = tarfile.SYMTYPE
            evil.linkname = "/etc/hostname"
            tar.addfile(evil)
        buf.seek(0)
        container = MagicMock()
        container.get_archive.return_value = (iter([buf.read()]), {})

        deps_dir = str(tmp_path / "deps")
        os.makedirs(deps_dir, exist_ok=True)
        _extract_container_dir(container, "/deps", deps_dir, allow_symlinks=True)

        assert os.path.isfile(os.path.join(deps_dir, "pkg/index.js"))
        link = os.path.join(deps_dir, ".bin/cli")
        assert os.path.islink(link), "in-tree dependency symlink must be preserved"
        assert not os.path.lexists(os.path.join(deps_dir, "escape")), "escaping link must be refused"


class TestDockerMissing:
    async def test_execute_raises_infra_error_when_docker_package_missing(self, tmp_path) -> None:
        """Missing `docker` SDK is an infrastructure failure — per the
        `CodingSandboxBackend.execute()` contract, this is one of the few
        cases allowed to raise rather than come back as failure-as-data."""
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        with patch.dict("sys.modules", {"docker": None}):
            with patch("builtins.__import__", side_effect=ImportError("no docker")):
                with pytest.raises(CodingSandboxError, match="docker"):
                    await sandbox.execute(CodeRequest(code="print(1)", language="python"))


class TestConfigWiring:
    async def test_control_plane_registers_docker_backend_factory(self) -> None:
        from app.agent_loop_lib.control_plane.config import (
            CodingSandboxConfig,
            ControlPlaneConfig,
        )
        from app.agent_loop_lib.control_plane.control_plane import ControlPlane
        from app.agent_loop_lib.sandbox.manager import SandboxType

        cfg = ControlPlaneConfig(
            coding_sandbox=CodingSandboxConfig(enabled=True, backend="docker"),
            hooks=[], tools=[],
        )
        control_plane = ControlPlane(cfg)
        await control_plane.start()

        assert control_plane.sandbox_manager.is_registered(SandboxType.CODING)
        _, backend = await control_plane.sandbox_manager.get_or_create(SandboxType.CODING)
        assert isinstance(backend, DockerCodingSandbox)
        await control_plane.sandbox_manager.destroy_all()


def _exit_state(*, oom: bool = False, started: str = "2026-01-01T00:00:00.123456789Z",
                finished: str = "2026-01-01T00:00:02.5Z") -> dict:
    return {"State": {"OOMKilled": oom, "StartedAt": started, "FinishedAt": finished}}


class TestOutOfMemory:
    async def _run(self, tmp_path, container) -> object:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        with patch("docker.from_env", return_value=fake_client):
            return await sandbox.execute(CodeRequest(code="x = 'a' * (1024**3)", language="python"))

    async def test_oom_killed_run_is_out_of_memory_with_a_note(self, tmp_path) -> None:
        container = _fake_container(exit_code=137)
        container.attrs = _exit_state(oom=True)
        result = await self._run(tmp_path, container)

        container.reload.assert_called_once()
        assert result.exit_code == 137
        assert result.error_analysis is not None
        assert result.error_analysis.category == ErrorCategory.OUT_OF_MEMORY
        assert result.stderr.startswith("[sandbox] The program was killed because it ran out of memory")
        assert "512 MB per run" in result.stderr
        assert "the server itself was short of memory" in result.stderr
        assert "512 MB limit" in result.error_analysis.message

    async def test_oom_flag_with_exit_zero_stays_a_success_with_the_note(self, tmp_path) -> None:
        container = _fake_container(exit_code=0, stdout=b"done\n")
        container.attrs = _exit_state(oom=True)
        result = await self._run(tmp_path, container)

        assert result.success is True
        assert result.error_analysis is None
        assert result.stderr.startswith("[sandbox] The program was killed because it ran out of memory")

    async def test_unreadable_attrs_are_not_oom(self, tmp_path) -> None:
        # MagicMock attrs are truthy everywhere; they must not read as OOMKilled.
        result = await self._run(tmp_path, _fake_container(exit_code=1, stderr=b"ValueError: boom\n"))
        assert result.error_analysis is not None
        assert result.error_analysis.category == ErrorCategory.RUNTIME
        assert "[sandbox]" not in result.stderr

    async def test_failed_inspect_falls_back_to_reflection(self, tmp_path) -> None:
        container = _fake_container(exit_code=137)
        container.reload.side_effect = RuntimeError("daemon gone")
        result = await self._run(tmp_path, container)

        assert result.error_analysis is not None
        assert result.error_analysis.category == ErrorCategory.OUT_OF_MEMORY
        assert result.error_analysis.message.startswith("The run was killed (SIGKILL)")
        assert "[sandbox]" not in result.stderr

    async def test_install_oom_fails_with_a_note(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=137, stderr=b"Killed\n")
        container.attrs = _exit_state(oom=True)
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        _with_egress_network(fake_client, "sandbox_egress")
        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.install_packages(["torch"], "python")

        assert result.success is False
        assert result.stderr.startswith(
            "[sandbox] Package installation ran out of memory (limit 512 MB)."
        )


class TestDockerTime:
    def test_nanosecond_timestamps_parse(self) -> None:
        from app.agent_loop_lib.sandbox.coding.docker import _parse_docker_time

        start = _parse_docker_time("2026-01-01T00:00:00.123456789Z")
        end = _parse_docker_time("2026-01-01T00:00:02.5Z")
        assert start is not None and end is not None
        assert abs((end - start) - 2.376544) < 1e-5

    def test_zero_time_and_garbage_are_none(self) -> None:
        from app.agent_loop_lib.sandbox.coding.docker import _parse_docker_time

        assert _parse_docker_time("0001-01-01T00:00:00Z") is None
        assert _parse_docker_time("not a time") is None
        assert _parse_docker_time(None) is None


class _BlockingRun:
    """A fake client whose container's `wait` (or another chosen call)
    blocks until the container is force-removed, like a real long run."""

    def __init__(self, *, block_in: str = "wait", exit_code: int = 137) -> None:
        import threading

        self.removed = threading.Event()
        self.entered = threading.Event()
        self.thread_done = threading.Event()
        self.container = _fake_container(exit_code=exit_code)
        self.container.id = "c0ffee000000aaaa"
        self.client = MagicMock()
        self.client.containers.create.return_value = self.container
        self.client.api.remove_container.side_effect = lambda *a, **k: self.removed.set()
        self.container.remove.side_effect = lambda *a, **k: self.removed.set()

        def _block(*_a: object, **_k: object) -> dict:
            self.entered.set()
            self.removed.wait(10)
            return {"StatusCode": exit_code}

        getattr(self.container, block_in).side_effect = _block

    async def wait_entered(self) -> None:
        import asyncio

        for _ in range(200):
            if self.entered.is_set():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the run never reached the blocking call")


class TestCancelRemovesTheContainerFirst:
    async def _start(self, tmp_path, run: _BlockingRun, *, install: bool = False) -> object:
        import asyncio

        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        _with_egress_network(run.client, "sandbox_egress")
        if install:
            coro = sandbox.install_packages(["pandas"], "python")
        else:
            coro = sandbox.execute(CodeRequest(code="while True: pass", language="python", timeout=120))
        task = asyncio.ensure_future(coro)
        await run.wait_entered()
        return task

    async def test_cancel_raises_after_the_container_is_removed(self, tmp_path) -> None:
        import asyncio

        run = _BlockingRun()
        with patch("docker.from_env", return_value=run.client):
            task = await self._start(tmp_path, run)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        run.client.api.remove_container.assert_called_once_with(run.container.id, force=True, v=True)
        assert run.removed.is_set()
        # The thread went straight to its own cleanup: no logs, no extraction.
        run.container.logs.assert_not_called()
        run.container.get_archive.assert_not_called()

    async def test_cancel_before_start_never_starts_the_container(self, tmp_path) -> None:
        import asyncio

        run = _BlockingRun(block_in="put_archive")
        with patch("docker.from_env", return_value=run.client):
            task = await self._start(tmp_path, run)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        run.container.start.assert_not_called()
        assert run.removed.is_set()

    async def test_cancel_while_the_container_is_created(self, tmp_path) -> None:
        import asyncio
        import threading

        run = _BlockingRun()
        gate = threading.Event()

        def _slow_create(**_kwargs: object) -> MagicMock:
            run.entered.set()
            gate.wait(5)
            return run.container

        run.client.containers.create.side_effect = _slow_create
        with patch("docker.from_env", return_value=run.client):
            task = await self._start(tmp_path, run)
            task.cancel()
            await asyncio.sleep(0.05)
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        run.container.start.assert_not_called()
        run.container.remove.assert_called_with(force=True, v=True)

    async def test_host_timeout_still_returns_the_timeout_result(self, tmp_path) -> None:
        run = _BlockingRun()
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        with patch("docker.from_env", return_value=run.client), patch(
            "app.agent_loop_lib.sandbox.coding.docker.asyncio.wait_for",
            side_effect=_immediate_timeout,
        ):
            result = await sandbox.execute(CodeRequest(code="while True: pass", language="python", timeout=1))

        assert result.exit_code == -1
        assert "timed out" in result.stderr.lower()
        assert result.error_analysis.category == ErrorCategory.TIMEOUT
        assert run.removed.is_set()

    async def test_second_cancel_during_cleanup_still_waits_for_the_thread(self, tmp_path) -> None:
        import asyncio

        run = _BlockingRun()
        # The remove does not unblock the run on its own; it is let go later.
        run.client.api.remove_container.side_effect = None
        with patch("docker.from_env", return_value=run.client):
            task = await self._start(tmp_path, run)
            task.cancel()
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
            run.removed.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    async def test_cleanup_bound_logs_and_raises(self, tmp_path, caplog, monkeypatch) -> None:
        import asyncio
        import logging

        from app.agent_loop_lib.sandbox.coding import docker as docker_mod

        monkeypatch.setattr(docker_mod, "_CANCEL_CLEANUP_S", 0.1)
        run = _BlockingRun()
        run.client.api.remove_container.side_effect = None  # a hung daemon
        try:
            with patch("docker.from_env", return_value=run.client), caplog.at_level(logging.WARNING):
                task = await self._start(tmp_path, run)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert "did not stop within 0.1s of cancel" in caplog.text
        finally:
            run.removed.set()

    async def test_install_cancel_removes_the_container(self, tmp_path) -> None:
        import asyncio

        run = _BlockingRun()
        with patch("docker.from_env", return_value=run.client):
            task = await self._start(tmp_path, run, install=True)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        run.client.api.remove_container.assert_called_once_with(run.container.id, force=True, v=True)


async def _immediate_timeout(awaitable: object, timeout: float) -> None:
    """`asyncio.wait_for` stand-in that times out at once, without waiting
    `timeout + 30` seconds; the shielded run keeps going."""
    import asyncio

    inner = asyncio.ensure_future(awaitable)
    await asyncio.sleep(0.05)
    inner.cancel()
    raise asyncio.TimeoutError


class TestInContainerDeadline:
    async def _run(self, tmp_path, container, timeout: float = 30) -> object:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        with patch("docker.from_env", return_value=fake_client):
            return await sandbox.execute(CodeRequest(code="while True: pass", language="python", timeout=timeout))

    async def test_host_waits_past_the_in_container_deadline(self, tmp_path) -> None:
        container = _fake_container(exit_code=0)
        await self._run(tmp_path, container, timeout=30)
        container.wait.assert_called_once_with(timeout=40)

    async def test_a_kill_after_the_whole_timeout_is_a_timeout(self, tmp_path) -> None:
        container = _fake_container(exit_code=137)
        container.attrs = _exit_state(started="2026-01-01T00:00:00Z", finished="2026-01-01T00:00:30.2Z")
        result = await self._run(tmp_path, container, timeout=30)

        assert result.exit_code == -1
        assert result.stderr.startswith("Execution timed out after 30")
        assert result.error_analysis.category == ErrorCategory.TIMEOUT

    async def test_an_early_kill_without_the_oom_flag_is_a_hedged_out_of_memory(self, tmp_path) -> None:
        container = _fake_container(exit_code=137)
        container.attrs = _exit_state(started="2026-01-01T00:00:00Z", finished="2026-01-01T00:00:02Z")
        result = await self._run(tmp_path, container, timeout=30)

        assert result.exit_code == 137
        assert result.error_analysis.category == ErrorCategory.OUT_OF_MEMORY
        assert result.error_analysis.message.startswith("The run was killed (SIGKILL)")

    async def test_install_past_its_deadline_says_so(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=137)
        container.attrs = _exit_state(started="2026-01-01T00:00:00Z", finished="2026-01-01T00:05:00.5Z")
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        _with_egress_network(fake_client, "sandbox_egress")
        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.install_packages(["pandas"], "python")

        container.wait.assert_called_once_with(timeout=310)
        assert result.success is False
        assert result.stderr.startswith("[sandbox] Package installation timed out after 300s.")

    async def test_install_host_wait_timeout_is_not_a_raw_read_timeout(self, tmp_path) -> None:
        sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"))
        container = _fake_container(exit_code=0)
        container.wait.side_effect = TimeoutError("UnixHTTPConnectionPool: Read timed out.")
        fake_client = MagicMock()
        fake_client.containers.create.return_value = container
        _with_egress_network(fake_client, "sandbox_egress")
        with patch("docker.from_env", return_value=fake_client):
            result = await sandbox.install_packages(["pandas"], "python")

        assert result.success is False
        assert result.stderr.startswith("[sandbox] Package installation timed out after 300s.")
        assert "UnixHTTPConnectionPool" not in result.stderr
        container.kill.assert_called_once()


def test_typescript_runs_with_the_images_tsx_so_a_child_python3_is_the_images_python() -> None:
    """`npx` puts the directory of `node` first on PATH: in an image whose `node` sits next to another Python, a
    TypeScript program's `python3` would not be the one a Python run uses (and has none of its packages)."""
    from app.agent_loop_lib.sandbox.coding.docker import _RUN_COMMANDS

    assert _RUN_COMMANDS["typescript"] == "tsx {file}"
    assert "npx" not in _RUN_COMMANDS["typescript"]


@pytest.mark.parametrize(("cpus", "threads"), [(0.5, "1"), (1.0, "1"), (2.5, "3")])
def test_math_libraries_get_one_thread_per_cpu_the_container_may_use(tmp_path, cpus: float, threads: str) -> None:
    """A numpy import starts one thread per host CPU; on a big host two such processes pass the process limit."""
    sandbox = DockerCodingSandbox(working_dir=str(tmp_path / "wd"), cpu_limit=cpus)
    env = sandbox._run_env(has_py_deps=False, has_node_deps=False)  # pyright: ignore[reportPrivateUsage]
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        assert env[name] == threads
