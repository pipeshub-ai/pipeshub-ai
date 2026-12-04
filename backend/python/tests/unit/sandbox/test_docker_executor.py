"""Tests for app.sandbox.docker_executor."""

import asyncio
import io
import os
import sys
import tarfile
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.sandbox.docker_executor import DockerExecutor
from app.sandbox.models import ExecutionResult, SandboxLanguage


@pytest.fixture(autouse=True)
def _fake_docker_module():
    """Provide a fake ``docker`` top-level module for tests.

    The real docker SDK is not a dependency of this unit-test runner; the
    executor imports it lazily inside methods, so we stuff a minimal stand-in
    into ``sys.modules`` before each test and tear it down after. Tests that
    want to verify behaviour patch ``docker.from_env`` on this fake module.
    """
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


class TestDockerExecutorInit:
    def test_creates_sandbox_root(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: str(tmp_path / "docker_sandbox"))
        executor = DockerExecutor()
        assert os.path.isdir(str(tmp_path / "docker_sandbox"))

    def test_default_resource_limits(self):
        executor = DockerExecutor()
        assert executor.memory_limit_mb == 512
        assert executor.cpu_limit == 0.5
        assert executor.network_disabled is True

    def test_custom_resource_limits(self):
        executor = DockerExecutor(memory_limit_mb=1024, cpu_limit=1.0, network_disabled=False)
        assert executor.memory_limit_mb == 1024
        assert executor.cpu_limit == 1.0
        assert executor.network_disabled is False


class TestDockerExecutorExecute:
    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_unsupported_language(self, executor):
        result = await executor.execute("code", "ruby")
        assert result.success is False
        assert result.error is not None

    @pytest.mark.asyncio
    async def test_timeout_returns_error(self, executor):
        with patch.object(executor, "_run_container", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = asyncio.TimeoutError()
            result = await executor.execute(
                "import time; time.sleep(100)",
                SandboxLanguage.PYTHON,
                timeout_seconds=1,
            )
            assert result.success is False
            assert "timed out" in (result.error or "").lower()

    @pytest.mark.asyncio
    async def test_generic_exception(self, executor):
        with patch.object(executor, "_run_container", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = RuntimeError("container error")
            result = await executor.execute("code", SandboxLanguage.PYTHON)
            assert result.success is False
            assert "container error" in (result.error or "")

    @pytest.mark.asyncio
    async def test_successful_execution(self, executor):
        mock_result = ExecutionResult(success=True, stdout="hello\n", exit_code=0)
        with patch.object(executor, "_run_container", new_callable=AsyncMock, return_value=mock_result):
            result = await executor.execute("print('hello')", SandboxLanguage.PYTHON)
            assert result.success is True
            assert result.stdout == "hello\n"


class TestBuildCommand:
    """_build_command NO LONGER takes packages -- install runs in a separate container."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    def test_python_command_is_clean(self, executor, tmp_path):
        """Python run command must NOT include any pip install anymore."""
        src_dir = str(tmp_path / "src")
        os.makedirs(src_dir, exist_ok=True)
        cmd = executor._build_command("print(1)", SandboxLanguage.PYTHON, src_dir)
        assert cmd[0] == "sh"
        assert "python3 /src/main.py" in cmd[2]
        assert "pip install" not in cmd[2]
        assert os.path.isfile(os.path.join(src_dir, "main.py"))

    def test_typescript_command_is_clean(self, executor, tmp_path):
        """TypeScript run command must NOT include any npm install anymore."""
        src_dir = str(tmp_path / "src")
        os.makedirs(src_dir, exist_ok=True)
        cmd = executor._build_command("console.log(1)", SandboxLanguage.TYPESCRIPT, src_dir)
        assert "npx tsx /src/main.ts" in cmd[2]
        assert "npm install" not in cmd[2]
        assert os.path.isfile(os.path.join(src_dir, "main.ts"))

    def test_sqlite(self, executor, tmp_path):
        src_dir = str(tmp_path / "src")
        os.makedirs(src_dir, exist_ok=True)
        cmd = executor._build_command("SELECT 1;", SandboxLanguage.SQLITE, src_dir)
        assert "sqlite3" in cmd[2]
        assert os.path.isfile(os.path.join(src_dir, "query.sql"))

    def test_postgresql(self, executor, tmp_path):
        src_dir = str(tmp_path / "src")
        os.makedirs(src_dir, exist_ok=True)
        cmd = executor._build_command("SELECT 1;", SandboxLanguage.POSTGRESQL, src_dir)
        assert "psql" in cmd[2]


class TestRunContainerDockerMissing:
    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_docker_not_installed(self, executor, tmp_path):
        with patch.dict("sys.modules", {"docker": None}):
            with patch("builtins.__import__", side_effect=ImportError("no docker")):
                result = await executor._run_container(
                    image="test",
                    command=["echo", "hi"],
                    work_dir=str(tmp_path),
                    src_dir=str(tmp_path),
                    output_dir=str(tmp_path),
                    env={},
                    timeout=10,
                )
                assert result.success is False
                assert "docker" in (result.error or "").lower()


class TestExecutePackageValidation:
    """Package validation at execute() time: shell-injection AND allowlist."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_rejects_semicolon_in_package(self, executor):
        """Shell-injection metacharacter rejected before any container spins up."""
        with patch.object(executor, "_install_dependencies") as install:
            with patch.object(executor, "_run_container", new_callable=AsyncMock) as run:
                result = await executor.execute(
                    "print(1)", SandboxLanguage.PYTHON,
                    packages=["pandas; rm -rf /"],
                )
                assert result.success is False
                assert "Invalid package name" in (result.error or "")
                install.assert_not_called()
                run.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_non_allowlisted_package(self, executor):
        """A package that is syntactically valid but not allowlisted is rejected."""
        with patch.object(executor, "_install_dependencies") as install:
            with patch.object(executor, "_run_container", new_callable=AsyncMock) as run:
                result = await executor.execute(
                    "import x", SandboxLanguage.PYTHON,
                    packages=["not-a-real-allowlisted-pkg"],
                )
                assert result.success is False
                assert "allowlist" in (result.error or "").lower()
                install.assert_not_called()
                run.assert_not_called()

    @pytest.mark.asyncio
    async def test_accepts_allowlisted_python(self, executor):
        with patch.object(
            executor, "_install_dependencies",
            return_value=(b"fake-tar", "/deps"),
        ) as install:
            with patch.object(
                executor, "_run_container", new_callable=AsyncMock,
                return_value=ExecutionResult(success=True, exit_code=0),
            ) as run:
                result = await executor.execute(
                    "import pandas", SandboxLanguage.PYTHON,
                    packages=["pandas"],
                )
                assert result.success is True
                install.assert_called_once()
                run.assert_called_once()

    @pytest.mark.asyncio
    async def test_accepts_scoped_npm_package(self, executor):
        with patch.object(
            executor, "_install_dependencies",
            return_value=(b"fake-tar", "/node_modules"),
        ):
            with patch.object(
                executor, "_run_container", new_callable=AsyncMock,
                return_value=ExecutionResult(success=True, exit_code=0),
            ):
                result = await executor.execute(
                    "console.log(1)", SandboxLanguage.TYPESCRIPT,
                    packages=["@types/node"],
                )
                assert result.success is True


class TestExtractContainerDir:
    """Tests for tar extraction path traversal protection."""

    def test_safe_extraction(self, tmp_path):
        import io
        import tarfile

        from app.sandbox.docker_executor import _extract_container_dir

        # Build a mock container that returns a tar with a safe file
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tar:
            data = b"hello world"
            info = tarfile.TarInfo(name="output/safe.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        tar_buf.seek(0)
        tar_bytes = tar_buf.read()

        mock_container = MagicMock()
        mock_container.get_archive.return_value = (iter([tar_bytes]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(mock_container, "/output", output_dir)

        assert os.path.isfile(os.path.join(output_dir, "safe.txt"))
        with open(os.path.join(output_dir, "safe.txt")) as f:
            assert f.read() == "hello world"

    def test_blocks_path_traversal(self, tmp_path):
        import io
        import tarfile

        from app.sandbox.docker_executor import _extract_container_dir

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tar:
            data = b"evil content"
            info = tarfile.TarInfo(name="output/../../etc/evil.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        tar_buf.seek(0)
        tar_bytes = tar_buf.read()

        mock_container = MagicMock()
        mock_container.get_archive.return_value = (iter([tar_bytes]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(mock_container, "/output", output_dir)

        # The evil file should NOT have been written anywhere outside output_dir
        assert not os.path.exists(os.path.join(str(tmp_path), "etc", "evil.txt"))
        # The evil file should also not be in the output dir
        evil_in_output = os.path.join(output_dir, "etc", "evil.txt")
        assert not os.path.exists(evil_in_output)

    def test_drops_symlink_members(self, tmp_path) -> None:
        """A symlink output member must be skipped, not extracted (SB-5):
        otherwise the next run follows it to a host file and leaks it back."""
        from app.sandbox.docker_executor import _extract_container_dir

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            data = b"real artifact"
            fi = tarfile.TarInfo("output/report.csv")
            fi.size = len(data)
            tar.addfile(fi, io.BytesIO(data))
            link = tarfile.TarInfo("output/leak.txt")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/hostname"
            tar.addfile(link)
        buf.seek(0)

        mock_container = MagicMock()
        mock_container.get_archive.return_value = (iter([buf.read()]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(mock_container, "/output", output_dir)

        assert os.path.isfile(os.path.join(output_dir, "report.csv"))
        assert not os.path.lexists(os.path.join(output_dir, "leak.txt"))


class TestDockerEnvAllowlist:
    """Security: host env must NOT leak into a Docker sandbox container."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_container_env_filters_host_secrets(self, executor, monkeypatch):
        """The environment dict passed to `_run_container` must exclude non-allowlisted host vars."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-leak")
        monkeypatch.setenv("NEO4J_PASSWORD", "super-secret")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")

        captured_env: dict = {}

        async def fake_run_container(*, env, **kwargs):
            captured_env.update(env)
            return ExecutionResult(success=True, stdout="", exit_code=0)

        with patch.object(executor, "_run_container", side_effect=fake_run_container):
            await executor.execute(
                "print('hi')",
                SandboxLanguage.PYTHON,
                env={"OUTPUT_DIR_OVERRIDE": "/custom"},
            )

        # Allowlist should be present, host secrets must not be
        assert "PATH" in captured_env
        assert "OPENAI_API_KEY" not in captured_env
        assert "NEO4J_PASSWORD" not in captured_env
        # Tool-provided env + the OUTPUT_DIR override remain
        assert captured_env.get("OUTPUT_DIR") == "/output"
        assert captured_env.get("OUTPUT_DIR_OVERRIDE") == "/custom"


class TestDockerCleanup:
    def test_cleanup_execution(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: str(tmp_path))
        exec_dir = tmp_path / "exec-id"
        exec_dir.mkdir()
        (exec_dir / "file.txt").write_text("data")
        DockerExecutor.cleanup_execution("exec-id")
        assert not exec_dir.exists()


# ---------------------------------------------------------------------------
# Two-phase (install + run) flow: mocked docker SDK
# ---------------------------------------------------------------------------


def _make_mock_docker_client(*, install_exit_code: int = 0):
    """Return a (mock_client, tracker) tuple that records container kwargs."""
    tracker = {
        "created_containers": [],   # list of kwargs dicts passed to create()
        "networks_created": [],     # list of kwargs for networks.create()
        "networks_listed": 0,
    }

    install_container = MagicMock()
    install_container.wait.return_value = {"StatusCode": install_exit_code}
    install_container.logs.return_value = b""
    # Tar bytes returned when extracting /deps or /install/node_modules
    fake_tar = _make_fake_tar(["deps/greenlet.py"])
    install_container.get_archive.return_value = (iter([fake_tar]), {})

    run_container = MagicMock()
    run_container.wait.return_value = {"StatusCode": 0}
    run_container.logs.return_value = b"hello\n"
    run_container.get_archive.side_effect = Exception("no output")  # keeps collect_artifacts a no-op

    def _create(**kwargs):
        tracker["created_containers"].append(kwargs)
        # First create() = install, second = run (based on our flow in execute()).
        if len(tracker["created_containers"]) == 1:
            return install_container
        return run_container

    client = MagicMock()
    client.containers.create.side_effect = _create
    client.images.get.return_value = MagicMock()

    egress = MagicMock()
    egress.attrs = {
        "Options": {"com.docker.network.bridge.enable_icc": "false"},
        "IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}]},
    }
    client.networks.get.return_value = egress

    def _list_networks(names=None):
        tracker["networks_listed"] += 1
        return [egress] if tracker["networks_created"] else []

    client.networks.list.side_effect = _list_networks

    def _create_network(**kwargs):
        tracker["networks_created"].append(kwargs)
        egress.name = kwargs["name"]
        return egress

    client.networks.create.side_effect = _create_network

    return client, tracker, install_container, run_container


def _make_fake_tar(paths: list[str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p in paths:
            data = b"fake"
            info = tarfile.TarInfo(name=p)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf.read()


class TestInstallPhase:
    """The install phase must run in its own container on the egress network."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    def test_install_python_uses_target_and_egress_network(self, executor):
        client, tracker, install_container, _ = _make_mock_docker_client()
        with patch("docker.from_env", return_value=client):
            deps_tar, mount = executor._install_dependencies(
                ["pandas"], SandboxLanguage.PYTHON, timeout=60,
            )
            assert mount == "/deps"
            assert deps_tar  # non-empty
        # Exactly one container was created (the install container).
        assert len(tracker["created_containers"]) == 1
        install_kwargs = tracker["created_containers"][0]
        # Uses the dedicated egress network, not the compose default.
        assert install_kwargs["network"] == "pipeshub_sandbox_egress"
        assert install_kwargs["network_disabled"] is False
        # Command uses pip --target /deps with an allowlisted package.
        cmd_str = " ".join(install_kwargs["command"])
        assert "pip install" in cmd_str
        assert "--target /deps" in cmd_str
        assert "--only-binary=:all:" in cmd_str
        assert "pandas" in cmd_str
        # The bridge filters nothing by address, so the install runs behind
        # the per-container firewall and drops privileges before pip starts.
        script = install_kwargs["command"][2]
        assert "-d 169.254.0.0/16 -j REJECT" in script
        assert "-d 172.30.0.0/16 -j REJECT" in script
        assert "exec setpriv --reuid=sandbox" in script
        assert install_kwargs["cap_drop"] == ["ALL"]
        assert tracker["networks_created"][0]["options"] == {
            "com.docker.network.bridge.enable_icc": "false",
        }

    def test_image_without_firewall_refuses_the_install(self, executor) -> None:
        """pip builds sdists and npm runs lifecycle scripts, so there is no
        unfiltered retry."""
        token = "0123456789abcdef0123456789abcdef"
        client, _, _, _ = _make_mock_docker_client()
        no_firewall = MagicMock()
        no_firewall.wait.return_value = {"StatusCode": 222}
        no_firewall.logs.return_value = f"[sandbox-egress] firewall unavailable ({token}): setpriv not found".encode()
        client.containers.create.side_effect = [no_firewall]
        with patch("docker.from_env", return_value=client), patch(
            "app.sandbox.docker_executor.new_firewall_token", return_value=token,
        ), pytest.raises(RuntimeError, match="Package install refused"):
            executor._install_dependencies(["pandas"], SandboxLanguage.PYTHON, timeout=60)
        client.containers.create.assert_called_once()
        no_firewall.remove.assert_called_once_with(force=True, v=True)

    def test_install_output_faking_the_signal_is_a_plain_failure(self, executor) -> None:
        client, _, _, _ = _make_mock_docker_client()
        forged = MagicMock()
        forged.wait.return_value = {"StatusCode": 222}
        forged.logs.return_value = b"[sandbox-egress] firewall unavailable: printed by a build script"
        client.containers.create.side_effect = [forged]
        with patch("docker.from_env", return_value=client), pytest.raises(
            RuntimeError, match="Package install failed",
        ):
            executor._install_dependencies(["pandas"], SandboxLanguage.PYTHON, timeout=60)
        client.containers.create.assert_called_once()

    def test_unreadable_bridge_subnet_refuses_the_install(self, executor) -> None:
        client, _, _, _ = _make_mock_docker_client()
        with patch("docker.from_env", return_value=client), patch(
            "app.sandbox.docker_executor.ensure_egress_network_sync", return_value=[],
        ), pytest.raises(RuntimeError, match="Package install refused"):
            executor._install_dependencies(["pandas"], SandboxLanguage.PYTHON, timeout=60)
        client.containers.create.assert_not_called()

    def test_install_npm_uses_prefix_and_egress_network(self, executor):
        client, tracker, install_container, _ = _make_mock_docker_client()
        with patch("docker.from_env", return_value=client):
            _, mount = executor._install_dependencies(
                ["chart.js"], SandboxLanguage.TYPESCRIPT, timeout=60,
            )
            assert mount == "/node_modules"
        install_kwargs = tracker["created_containers"][0]
        assert install_kwargs["network"] == "pipeshub_sandbox_egress"
        cmd_str = " ".join(install_kwargs["command"])
        assert "npm install" in cmd_str
        assert "--prefix /install" in cmd_str
        assert "npm install --ignore-scripts " in cmd_str
        assert "chart.js" in cmd_str

    def test_install_failure_raises(self, executor):
        client, _, _, _ = _make_mock_docker_client(install_exit_code=1)
        with patch("docker.from_env", return_value=client):
            with pytest.raises(RuntimeError, match="Package install failed"):
                executor._install_dependencies(
                    ["pandas"], SandboxLanguage.PYTHON, timeout=60,
                )

    def test_custom_egress_network_env(self, tmp_path, monkeypatch):
        """SANDBOX_EGRESS_NETWORK should override the default network name."""
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        monkeypatch.setenv("SANDBOX_EGRESS_NETWORK", "my-private-net")
        executor = DockerExecutor()
        client, tracker, _, _ = _make_mock_docker_client()
        with patch("docker.from_env", return_value=client):
            executor._install_dependencies(
                ["pandas"], SandboxLanguage.PYTHON, timeout=60,
            )
        assert tracker["created_containers"][0]["network"] == "my-private-net"
        # Network was created with that name, driver=bridge, not internal.
        assert tracker["networks_created"][0]["name"] == "my-private-net"
        assert tracker["networks_created"][0]["driver"] == "bridge"
        assert tracker["networks_created"][0]["internal"] is False

    def test_ensure_egress_network_reuses_existing(self, executor):
        client = MagicMock()
        existing = MagicMock()
        existing.name = "pipeshub_sandbox_egress"
        existing.attrs = {"Options": {"com.docker.network.bridge.enable_icc": "false"}}
        client.networks.list.return_value = [existing]
        client.networks.get.return_value = existing
        name = executor._ensure_egress_network(client)
        assert name == "pipeshub_sandbox_egress"
        client.networks.create.assert_not_called()

    def test_ensure_egress_network_creates_once(self, executor):
        client = MagicMock()
        client.networks.list.return_value = []
        executor._ensure_egress_network(client)
        client.networks.create.assert_called_once()
        kwargs = client.networks.create.call_args.kwargs
        assert kwargs["name"] == "pipeshub_sandbox_egress"
        assert kwargs["driver"] == "bridge"
        assert kwargs["internal"] is False
        assert kwargs["labels"] == {"pipeshub.sandbox": "egress"}
        assert kwargs["options"]["com.docker.network.bridge.enable_icc"] == "false"


def _make_mock_run_client():
    """Simpler mock client for direct _run_container tests (single container)."""
    tracker = {"created_containers": []}
    container = MagicMock()
    container.wait.return_value = {"StatusCode": 0}
    container.logs.return_value = b"ok\n"
    container.get_archive.side_effect = Exception("no output")

    def _create(**kwargs):
        tracker["created_containers"].append(kwargs)
        return container

    client = MagicMock()
    client.containers.create.side_effect = _create
    client.images.get.return_value = MagicMock()
    return client, tracker, container


class TestRunContainerIsolation:
    """The run container must have NO networking stack and never use egress network."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_run_container_uses_network_mode_none(self, executor, tmp_path):
        """network_mode='none' AND network_disabled=True on the run container."""
        client, tracker, _ = _make_mock_run_client()
        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "echo hi"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={"OUTPUT_DIR": "/output"},
                timeout=10,
            )

        assert len(tracker["created_containers"]) == 1
        kwargs = tracker["created_containers"][0]
        assert kwargs["network_mode"] == "none"
        assert kwargs["network_disabled"] is True
        assert "network" not in kwargs  # MUST NOT be attached to any named network
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["security_opt"] == ["no-new-privileges:true"]

    @pytest.mark.asyncio
    async def test_run_container_receives_deps_tar_and_pythonpath(self, executor, tmp_path):
        """Python deps tar is injected at /deps and PYTHONPATH env is set."""
        client, tracker, run_container = _make_mock_run_client()
        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        fake_tar = _make_fake_tar(["deps/pandas/__init__.py"])

        with patch("docker.from_env", return_value=client):
            await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "python3 /src/main.py"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={"OUTPUT_DIR": "/output", "PYTHONPATH": "/deps"},
                timeout=10,
                deps_tar=fake_tar,
                deps_target="/deps",
            )

        # put_archive called for /src, /output, and /deps (twice: mkdir + tar).
        paths = [call.args[0] for call in run_container.put_archive.call_args_list]
        assert "/src" in paths
        assert "/deps" in paths
        # PYTHONPATH must be present in the container env.
        assert tracker["created_containers"][0]["environment"]["PYTHONPATH"] == "/deps"

    @pytest.mark.asyncio
    async def test_run_container_node_path_for_typescript(self, executor, tmp_path):
        client, tracker, _ = _make_mock_run_client()
        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        fake_tar = _make_fake_tar(["node_modules/chart.js/package.json"])

        with patch("docker.from_env", return_value=client):
            await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "npx tsx /src/main.ts"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={"OUTPUT_DIR": "/output", "NODE_PATH": "/node_modules"},
                timeout=10,
                deps_tar=fake_tar,
                deps_target="/node_modules",
            )
        env = tracker["created_containers"][0]["environment"]
        assert env.get("NODE_PATH") == "/node_modules"


class TestEndToEndExecuteSetsPythonPath:
    """Integration-ish: execute() wires install deps_tar -> run env correctly."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_pythonpath_set_when_packages_installed(self, executor):
        captured_env: dict = {}

        async def fake_run_container(*, env, **kwargs):
            captured_env.update(env)
            return ExecutionResult(success=True, exit_code=0)

        with patch.object(
            executor, "_install_dependencies",
            return_value=(b"fake-tar", "/deps"),
        ):
            with patch.object(executor, "_run_container", side_effect=fake_run_container):
                result = await executor.execute(
                    "import pandas", SandboxLanguage.PYTHON,
                    packages=["pandas"],
                )
                assert result.success is True
        assert captured_env.get("PYTHONPATH") == "/deps"
        assert captured_env.get("OUTPUT_DIR") == "/output"

    @pytest.mark.asyncio
    async def test_nodepath_set_when_packages_installed(self, executor):
        captured_env: dict = {}

        async def fake_run_container(*, env, **kwargs):
            captured_env.update(env)
            return ExecutionResult(success=True, exit_code=0)

        with patch.object(
            executor, "_install_dependencies",
            return_value=(b"fake-tar", "/node_modules"),
        ):
            with patch.object(executor, "_run_container", side_effect=fake_run_container):
                result = await executor.execute(
                    "console.log(1)", SandboxLanguage.TYPESCRIPT,
                    packages=["chart.js"],
                )
                assert result.success is True
        assert captured_env.get("NODE_PATH") == "/node_modules"

    @pytest.mark.asyncio
    async def test_no_pythonpath_when_no_packages(self, executor):
        captured_env: dict = {}

        async def fake_run_container(*, env, **kwargs):
            captured_env.update(env)
            return ExecutionResult(success=True, exit_code=0)

        with patch.object(executor, "_install_dependencies") as install:
            with patch.object(executor, "_run_container", side_effect=fake_run_container):
                await executor.execute("print(1)", SandboxLanguage.PYTHON)
        # No install phase should have happened.
        install.assert_not_called()
        # PYTHONPATH should not be injected when no packages were requested.
        assert "PYTHONPATH" not in captured_env or captured_env["PYTHONPATH"] != "/deps"


# ---------------------------------------------------------------------------
# Additional coverage for error paths
# ---------------------------------------------------------------------------


class TestInstallDependenciesErrors:
    """Cover error paths inside _install_dependencies that aren't happy-path."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    def test_unsupported_language_raises(self, executor):
        """Install is only supported for PYTHON and TYPESCRIPT."""
        client, _, _, _ = _make_mock_docker_client()
        with patch("docker.from_env", return_value=client):
            with pytest.raises(ValueError, match="Cannot install packages"):
                executor._install_dependencies(
                    ["sqlite"], SandboxLanguage.SQLITE, timeout=60,
                )

    def test_docker_import_error_raises_runtime_error(self, executor):
        """If the docker SDK is missing, _install_dependencies raises RuntimeError."""
        with patch.dict("sys.modules", {"docker": None}):
            with patch("builtins.__import__", side_effect=ImportError("no docker")):
                with pytest.raises(RuntimeError, match="docker Python package"):
                    executor._install_dependencies(
                        ["pandas"], SandboxLanguage.PYTHON, timeout=60,
                    )

    def test_container_remove_exception_swallowed(self, executor):
        """Install completes successfully even if container.remove() raises."""
        client, tracker, install_container, _ = _make_mock_docker_client()
        install_container.remove.side_effect = RuntimeError("remove failed")
        with patch("docker.from_env", return_value=client):
            deps_tar, mount = executor._install_dependencies(
                ["pandas"], SandboxLanguage.PYTHON, timeout=60,
            )
        assert mount == "/deps"
        assert deps_tar

    def test_client_close_exception_swallowed(self, executor):
        """Install completes successfully even if client.close() raises."""
        client, tracker, install_container, _ = _make_mock_docker_client()
        client.close.side_effect = RuntimeError("close failed")
        with patch("docker.from_env", return_value=client):
            deps_tar, mount = executor._install_dependencies(
                ["pandas"], SandboxLanguage.PYTHON, timeout=60,
            )
        assert mount == "/deps"


class TestEnsureEgressNetworkErrors:
    """Egress network creation race condition and failure paths."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    def test_create_race_recovers_via_list(self, executor):
        """Another process created the network between our list and create."""
        client = MagicMock()
        # First list returns empty; create raises; second list finds it.
        raced = MagicMock()
        raced.name = "pipeshub_sandbox_egress"
        raced.attrs = {"Options": {"com.docker.network.bridge.enable_icc": "false"}}
        client.networks.get.return_value = raced
        # Create's own re-check, then the subnet lookup.
        client.networks.list.side_effect = [[], [raced], [raced]]
        client.networks.create.side_effect = RuntimeError("already exists")
        name = executor._ensure_egress_network(client)
        assert name == "pipeshub_sandbox_egress"

    def test_create_failure_reraises_when_still_absent(self, executor):
        """Create fails AND network is still not present on re-check → reraise."""
        client = MagicMock()
        client.networks.list.return_value = []
        client.networks.create.side_effect = RuntimeError("permission denied")
        with pytest.raises(RuntimeError, match="permission denied"):
            executor._ensure_egress_network(client)

    def test_create_failure_recheck_list_also_raises(self, executor):
        """Even the recovery list() call raises — the original error propagates."""
        client = MagicMock()

        call = {"n": 0}

        def _list(**kwargs):
            call["n"] += 1
            if call["n"] == 1:
                return []
            raise RuntimeError("daemon gone")

        client.networks.list.side_effect = _list
        client.networks.create.side_effect = RuntimeError("create failed")
        with pytest.raises(RuntimeError, match="create failed"):
            executor._ensure_egress_network(client)


class TestRunContainerImagePull:
    """_run_container image-pull fallback path."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_image_pull_fails_returns_error(self, executor, tmp_path):
        """Image not local + pull raises → ExecutionResult(success=False, error=...)."""
        import docker
        from docker.errors import ImageNotFound

        client = MagicMock()
        client.images.get.side_effect = ImageNotFound("not here")
        client.images.pull.side_effect = RuntimeError("registry down")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            result = await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "echo hi"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={},
                timeout=5,
            )

        assert result.success is False
        assert "registry down" in (result.error or "")
        assert "docker build" in (result.error or "")
        _ = docker  # keep import live so fixture module is used

    @pytest.mark.asyncio
    async def test_image_pull_succeeds_and_runs(self, executor, tmp_path):
        """Image not local but pull succeeds → container runs normally."""
        from docker.errors import ImageNotFound

        client, tracker, _ = _make_mock_run_client()

        # First images.get raises ImageNotFound, subsequent pull returns a mock.
        client.images.get.side_effect = ImageNotFound("not here")
        client.images.pull.return_value = MagicMock()

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            result = await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "echo hi"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={},
                timeout=5,
            )

        assert result.success is True
        client.images.pull.assert_called_once_with("pipeshub/sandbox:latest")


class TestRunContainerTimeout:
    """_run_container wait-timeout handling."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_wait_timeout_kills_container(self, executor, tmp_path):
        client, tracker, container = _make_mock_run_client()
        # Make logs retrievable for the timeout branch.
        container.logs.return_value = b"partial\n"

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        async def _raise_timeout(*args, **kwargs):
            raise asyncio.TimeoutError()

        with patch("docker.from_env", return_value=client):
            with patch("asyncio.wait_for", side_effect=_raise_timeout):
                result = await executor._run_container(
                    image="pipeshub/sandbox:latest",
                    command=["sh", "-c", "sleep 1000"],
                    work_dir=work_dir,
                    src_dir=src_dir,
                    output_dir=output_dir,
                    env={},
                    timeout=1,
                )

        assert result.success is False
        assert result.exit_code == -1
        assert "timed out" in (result.error or "").lower()
        container.kill.assert_called()

    @pytest.mark.asyncio
    async def test_x1_cancellation_kills_the_container_and_propagates(self, executor, tmp_path) -> None:
        """A cancelled run (Stop, drain) is not a timeout: the container is killed and the task stays cancelled."""
        client, tracker, container = _make_mock_run_client()
        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        async def _cancelled(*args, **kwargs) -> None:
            raise asyncio.CancelledError()

        with patch("docker.from_env", return_value=client):
            with patch("asyncio.wait_for", side_effect=_cancelled):
                with pytest.raises(asyncio.CancelledError):
                    await executor._run_container(
                        image="pipeshub/sandbox:latest",
                        command=["sh", "-c", "sleep 1000"],
                        work_dir=work_dir,
                        src_dir=src_dir,
                        output_dir=output_dir,
                        env={},
                        timeout=1,
                    )
        container.kill.assert_called()

    @pytest.mark.asyncio
    async def test_wait_timeout_logs_unreadable(self, executor, tmp_path):
        """If logs() also raises after timeout, stdout/stderr fall back to empty."""
        client, tracker, container = _make_mock_run_client()
        container.logs.side_effect = RuntimeError("logs gone")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        async def _raise_timeout(*args, **kwargs):
            raise asyncio.TimeoutError()

        with patch("docker.from_env", return_value=client):
            with patch("asyncio.wait_for", side_effect=_raise_timeout):
                result = await executor._run_container(
                    image="pipeshub/sandbox:latest",
                    command=["sh", "-c", "sleep 1000"],
                    work_dir=work_dir,
                    src_dir=src_dir,
                    output_dir=output_dir,
                    env={},
                    timeout=1,
                )

        assert result.success is False
        assert result.stdout == ""
        assert result.stderr == ""

    @pytest.mark.asyncio
    async def test_kill_exception_swallowed_on_timeout(self, executor, tmp_path):
        """If container.kill() raises after timeout, we still return a timeout error."""
        client, tracker, container = _make_mock_run_client()
        container.kill.side_effect = RuntimeError("kill failed")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        async def _raise_timeout(*args, **kwargs):
            raise asyncio.TimeoutError()

        with patch("docker.from_env", return_value=client):
            with patch("asyncio.wait_for", side_effect=_raise_timeout):
                result = await executor._run_container(
                    image="pipeshub/sandbox:latest",
                    command=["sh", "-c", "sleep 1000"],
                    work_dir=work_dir,
                    src_dir=src_dir,
                    output_dir=output_dir,
                    env={},
                    timeout=1,
                )

        assert result.success is False


class TestRunContainerExceptionCleanup:
    """Exception raised mid-run → container.kill + remove + client.close, all with errors swallowed."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_exception_during_put_archive_reraises(self, executor, tmp_path):
        """If container.put_archive raises, _run_container kills+removes and reraises."""
        client, tracker, container = _make_mock_run_client()
        container.put_archive.side_effect = RuntimeError("put failed")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            with pytest.raises(RuntimeError, match="put failed"):
                await executor._run_container(
                    image="pipeshub/sandbox:latest",
                    command=["sh", "-c", "echo hi"],
                    work_dir=work_dir,
                    src_dir=src_dir,
                    output_dir=output_dir,
                    env={},
                    timeout=5,
                )
        container.kill.assert_called()
        container.remove.assert_called()

    @pytest.mark.asyncio
    async def test_exception_container_remove_swallowed(self, executor, tmp_path):
        """remove() raising after a successful run does not fail the call."""
        client, tracker, container = _make_mock_run_client()
        container.remove.side_effect = RuntimeError("remove failed")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            result = await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "echo hi"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={},
                timeout=5,
            )
        assert result.success is True

    @pytest.mark.asyncio
    async def test_client_close_exception_swallowed(self, executor, tmp_path):
        """client.close() raising in the outer finally is swallowed."""
        client, tracker, container = _make_mock_run_client()
        client.close.side_effect = RuntimeError("close failed")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            result = await executor._run_container(
                image="pipeshub/sandbox:latest",
                command=["sh", "-c", "echo hi"],
                work_dir=work_dir,
                src_dir=src_dir,
                output_dir=output_dir,
                env={},
                timeout=5,
            )
        assert result.success is True


class TestSandboxHelpers:
    """Miscellaneous helpers: cleanup_execution on missing dirs, get_sandbox_root."""

    def test_cleanup_execution_noop_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: str(tmp_path))
        # Must not raise
        DockerExecutor.cleanup_execution("does-not-exist")

    def test_get_sandbox_root(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: str(tmp_path))
        assert DockerExecutor.get_sandbox_root() == str(tmp_path)


class TestExtractContainerDirEdgeCases:
    """Remaining branches in _extract_container_dir."""

    def test_empty_stream_chunks_skipped(self, tmp_path):
        """Empty chunks (b'') from get_archive are skipped."""
        from app.sandbox.docker_executor import _extract_container_dir

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tar:
            data = b"hello"
            info = tarfile.TarInfo(name="output/file.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        tar_buf.seek(0)
        tar_bytes = tar_buf.read()

        # Inject an empty chunk (simulates server heartbeat/flush).
        container = MagicMock()
        container.get_archive.return_value = (iter([b"", tar_bytes, b""]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        assert os.path.isfile(os.path.join(output_dir, "file.txt"))

    def test_dir_entries_in_tar_are_skipped(self, tmp_path):
        """Directory entries in the tar must be skipped (not extracted as files)."""
        from app.sandbox.docker_executor import _extract_container_dir

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tar:
            # Pure directory entry.
            dir_info = tarfile.TarInfo(name="output/")
            dir_info.type = tarfile.DIRTYPE
            dir_info.mode = 0o755
            tar.addfile(dir_info)
            # One file inside.
            data = b"x"
            f_info = tarfile.TarInfo(name="output/a.txt")
            f_info.size = len(data)
            tar.addfile(f_info, io.BytesIO(data))
        tar_buf.seek(0)
        tar_bytes = tar_buf.read()

        container = MagicMock()
        container.get_archive.return_value = (iter([tar_bytes]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        assert os.path.isfile(os.path.join(output_dir, "a.txt"))

    def test_empty_member_name_skipped(self, tmp_path):
        """After stripping the 'output/' prefix, a member named exactly 'output/' becomes empty and is skipped."""
        from app.sandbox.docker_executor import _extract_container_dir

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tar:
            data = b"body"
            info = tarfile.TarInfo(name="output/")  # exact prefix match (file-typed to force non-dir path)
            info.size = len(data)
            info.type = tarfile.REGTYPE
            tar.addfile(info, io.BytesIO(data))
        tar_buf.seek(0)
        tar_bytes = tar_buf.read()

        container = MagicMock()
        container.get_archive.return_value = (iter([tar_bytes]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        # No files should be extracted — only an empty-named entry was present.
        assert os.listdir(output_dir) == []

    def test_extraction_exception_swallowed(self, tmp_path):
        """If the archive can't be read, extraction is logged as debug and doesn't raise."""
        from app.sandbox.docker_executor import _extract_container_dir

        container = MagicMock()
        container.get_archive.side_effect = RuntimeError("archive gone")

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        # Must not raise.
        _extract_container_dir(container, "/output", output_dir)


class TestTarDirectoryEmptySrc:
    """_tar_directory over an empty source dir must still produce a valid tar."""

    def test_empty_dir_produces_valid_empty_tar(self, tmp_path):
        from app.sandbox.docker_executor import _tar_directory

        src = tmp_path / "empty_src"
        src.mkdir()
        blob = _tar_directory(str(src))
        # Should be a parsable tar containing zero members.
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r") as tar:
            assert tar.getmembers() == []

    def test_non_empty_dir_includes_file(self, tmp_path):
        """Hits the loop body (line 498) with a real file in the source dir."""
        from app.sandbox.docker_executor import _tar_directory

        src = tmp_path / "src"
        src.mkdir()
        (src / "main.py").write_text("print('hi')")
        blob = _tar_directory(str(src))
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r") as tar:
            names = [m.name for m in tar.getmembers()]
        assert "main.py" in names


class TestExtractContainerDirNameWithoutPrefix:
    """Cover the branch where a tar member's name does NOT start with the prefix (547->549)."""

    def test_member_without_prefix_is_still_extracted(self, tmp_path):
        from app.sandbox.docker_executor import _extract_container_dir

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tar:
            data = b"no-prefix"
            info = tarfile.TarInfo(name="rogue.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        tar_buf.seek(0)

        container = MagicMock()
        container.get_archive.return_value = (iter([tar_buf.read()]), {})

        output_dir = str(tmp_path / "output")
        os.makedirs(output_dir, exist_ok=True)
        _extract_container_dir(container, "/output", output_dir)

        assert os.path.isfile(os.path.join(output_dir, "rogue.txt"))


class TestRunContainerCreateFailure:
    """Cover the exception-path branch where container creation itself fails (457->462, 464->469)."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_create_failure_skips_cleanup(self, executor, tmp_path):
        """If containers.create() raises, container is None so kill/remove are skipped."""
        client = MagicMock()
        client.images.get.return_value = MagicMock()
        client.containers.create.side_effect = RuntimeError("daemon refused")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            with pytest.raises(RuntimeError, match="daemon refused"):
                await executor._run_container(
                    image="pipeshub/sandbox:latest",
                    command=["sh", "-c", "echo hi"],
                    work_dir=work_dir,
                    src_dir=src_dir,
                    output_dir=output_dir,
                    env={},
                    timeout=5,
                )
        # client.close() should still have been called in the outer finally.
        client.close.assert_called_once()


class TestRunContainerKillFailureInExcept:
    """Cover the inner ``except Exception: pass`` around container.kill() in the except branch (line 460)."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root = str(tmp_path / "docker_sandbox")
        monkeypatch.setattr("app.sandbox.docker_executor._sandbox_root", lambda: root)
        return DockerExecutor()

    @pytest.mark.asyncio
    async def test_kill_raises_during_put_archive_failure(self, executor, tmp_path):
        client, tracker, container = _make_mock_run_client()
        container.put_archive.side_effect = RuntimeError("put failed")
        container.kill.side_effect = RuntimeError("kill also failed")

        work_dir = str(tmp_path / "work")
        src_dir = os.path.join(work_dir, "src")
        output_dir = os.path.join(work_dir, "output")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        with patch("docker.from_env", return_value=client):
            with pytest.raises(RuntimeError, match="put failed"):
                await executor._run_container(
                    image="pipeshub/sandbox:latest",
                    command=["sh", "-c", "echo hi"],
                    work_dir=work_dir,
                    src_dir=src_dir,
                    output_dir=output_dir,
                    env={},
                    timeout=5,
                )
        container.kill.assert_called()
