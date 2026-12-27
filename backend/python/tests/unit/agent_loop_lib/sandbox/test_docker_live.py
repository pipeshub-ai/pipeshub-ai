"""Live Docker tests — a real daemon, real containers, real npm/pip.

Skipped automatically when no daemon or sandbox image is present. These
cover what a fake client structurally cannot: that the container isolation
flags actually take effect, that concurrency limits hold when provisioning
has real latency, and that nothing is left running afterwards.

Run explicitly with:
    pytest tests/unit/agent_loop_lib/sandbox/test_docker_live.py \\
        -m docker --timeout=600 --timeout-method=thread
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

import pytest

from app.agent_loop_lib.sandbox.coding.base import CodeRequest, SandboxContext
from app.agent_loop_lib.sandbox.coding.docker import (
    SANDBOX_OWNER_PID_LABEL,
    DockerCodingSandbox,
)
from app.agent_loop_lib.sandbox.coding.docker_client import DockerClientProvider
from app.agent_loop_lib.sandbox.governor import (
    GovernorLimits,
    SandboxResourceGovernor,
)
from app.agent_loop_lib.sandbox.manager import (
    SandboxLimitExceeded,
    SandboxLimits,
    SandboxManager,
    SandboxType,
)
from app.agent_loop_lib.tools.builtin.sandbox.coding_sandbox import CodingSandboxTool
from app.harness.adapters.memory_workspace import (
    InMemoryBinaryObjectStore,
    InMemoryWorkspaceManifestStore,
)
from app.harness.adapters.sandbox_workspace import (
    SandboxWorkspaceExporter,
    SandboxWorkspaceMaterializer,
)
from app.harness.contracts.workspace import (
    ObjectScope,
    WorkspaceFile,
    WorkspaceManifest,
)
from app.harness.workspace.virtual_fs import VirtualFileSystem, WorkspaceMount

from .contract.conftest import DOCKER_TEST_IMAGE, skip_without_docker

pytestmark = [
    pytest.mark.docker,
    pytest.mark.timeout(600, method="thread"),
]


def _require_docker() -> None:
    skip_without_docker()


def _running_sandbox_containers() -> set[str]:
    """Ids of sandbox containers this process created, running or not.

    Compared before/after a test: the sandbox always removes its containers
    (`remove(force=True)` in a finally), so anything left behind is a leak.
    Filtering by owner pid keeps parallel xdist workers from counting each
    other's live containers.
    """
    import docker

    client = docker.from_env()
    try:
        return {
            c.id
            for c in client.containers.list(
                all=True, filters={"label": f"{SANDBOX_OWNER_PID_LABEL}={os.getpid()}"}
            )
        }
    finally:
        client.close()


@pytest.fixture
def no_leaked_containers():
    _require_docker()
    before = _running_sandbox_containers()
    yield
    leaked = _running_sandbox_containers() - before
    assert not leaked, f"{len(leaked)} sandbox container(s) leaked: {leaked}"


def _make_sandbox(tmp_path, name: str, provider=None, **kwargs) -> DockerCodingSandbox:
    return DockerCodingSandbox(
        working_dir=str(tmp_path / name),
        image=DOCKER_TEST_IMAGE,
        image_node_modules="/home/sandbox/node_modules",
        provider=provider or DockerClientProvider(max_workers=4),
        **kwargs,
    )


class TestLiveExecution:
    async def test_typescript_and_python_both_run(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        sb = _make_sandbox(tmp_path, "run")
        await sb.provision()
        try:
            ts = await sb.execute(CodeRequest(
                code='console.log("ts:" + (6 * 7));', language="typescript",
            ))
            assert ts.exit_code == 0, ts.stderr
            assert "ts:42" in ts.stdout

            py = await sb.execute(CodeRequest(
                code='print("py:" + str(6 * 7))', language="python",
            ))
            assert py.exit_code == 0, py.stderr
            assert "py:42" in py.stdout
        finally:
            await sb.destroy()
            sb._provider.close()

    async def test_deliverable_written_to_output_dir_is_extracted(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """The container is removed after every run, so a deliverable that
        isn't copied back out is simply gone."""
        sb = _make_sandbox(tmp_path, "artifacts")
        await sb.provision()
        try:
            result = await sb.execute(CodeRequest(
                code=(
                    'import os\n'
                    'p = os.path.join(os.environ["OUTPUT_DIR"], "report.csv")\n'
                    'open(p, "w").write("a,b\\n1,2\\n")\n'
                ),
                language="python",
            ))
            assert result.exit_code == 0, result.stderr
            assert any("report.csv" in a for a in result.artifacts)
            assert await sb.download_file("output/report.csv") == b"a,b\n1,2\n"
        finally:
            await sb.destroy()
            sb._provider.close()

    async def test_durable_vfs_round_trip_through_real_container(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """A durable checkout reaches Docker and only /workspace returns.

        This exercises the production materialize -> staged tool upload ->
        container execution -> workspace export path with binary object refs
        and CAS manifests.  The read-only skill mount is available to code but
        remains outside the committed writable workspace.
        """
        scope = ObjectScope("org-live")
        objects = InMemoryBinaryObjectStore()
        manifests = InMemoryWorkspaceManifestStore(clock_ms=lambda: 1_000)

        async def _manifest(
            workspace_id: str,
            files: dict[str, bytes],
        ) -> WorkspaceManifest:
            entries = {
                path: WorkspaceFile(path=path, content=await objects.put(scope, content))
                for path, content in files.items()
            }
            return await manifests.commit(workspace_id, 0, entries)

        workspace = await _manifest("workspace-live", {"state.txt": b"before"})
        skills = await _manifest(
            "skills-live",
            {"report/SKILL.md": b"Use the durable workspace."},
        )
        vfs = VirtualFileSystem(
            mounts=[
                WorkspaceMount("/workspace", workspace, writable=True),
                WorkspaceMount("/skills", skills, writable=False),
            ],
            object_store=objects,
            object_scope=scope,
            manifest_store=manifests,
        )

        provider = DockerClientProvider(max_workers=2)
        manager = SandboxManager()
        manager.register_backend_factory(
            SandboxType.CODING,
            lambda: _make_sandbox(tmp_path, "vfs", provider=provider),
            limits=SandboxLimits(provision_timeout_s=120),
        )
        tool = CodingSandboxTool(manager)
        try:
            async with SandboxWorkspaceMaterializer().stage(vfs):
                result = await tool.execute(
                    code=(
                        "from pathlib import Path\n"
                        "state = Path('workspace/state.txt').read_text()\n"
                        "skill = Path('skills/report/SKILL.md').read_text()\n"
                        "Path('workspace/state.txt').write_text(state + ':after')\n"
                        "Path('workspace/generated.bin').write_bytes(b'\\x00\\xff')\n"
                        "print(state + '|' + skill)\n"
                    ),
                    language="python",
                )

            assert result.success, result.error
            assert result.data is not None
            assert result.data["exit_code"] == 0, result.data["stderr"]
            assert "before|Use the durable workspace." in result.data["stdout"]
            assert result.data["input_files"] == [
                "skills/report/SKILL.md",
                "workspace/state.txt",
            ]

            backend = manager.get(SandboxType.CODING, result.data["sandbox_id"])
            committed = await SandboxWorkspaceExporter().export(vfs, backend)
            assert committed.revision == 2
            assert await vfs.read_bytes("/workspace/state.txt") == b"before:after"
            assert await vfs.read_bytes("/workspace/generated.bin") == b"\x00\xff"
            assert await vfs.read_bytes("/skills/report/SKILL.md") == (
                b"Use the durable workspace."
            )
            assert "report/SKILL.md" not in committed.files
        finally:
            await manager.destroy_all()
            provider.close()

    async def test_run_container_has_no_network_and_no_host_mounts(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """Isolation posture asserted on the kwargs the daemon actually
        received: no network, and no bind mount that would expose the host
        filesystem to generated code."""
        from docker.models.containers import ContainerCollection

        provider = DockerClientProvider(max_workers=2)
        created: list[dict] = []
        real_create = ContainerCollection.create

        # Patched on the class, not the instance: `client.containers` builds
        # a fresh ContainerCollection on every access, so an instance-level
        # spy would be attached to a throwaway object and never fire.
        def _spy(self, *args, **kwargs):
            created.append(kwargs)
            return real_create(self, *args, **kwargs)

        sb = _make_sandbox(tmp_path, "isolation", provider=provider)
        await sb.provision()
        try:
            with patch.object(ContainerCollection, "create", _spy):
                result = await sb.execute(CodeRequest(
                    code='print("isolated")', language="python", allow_network=True,
                ))
            assert result.exit_code == 0, result.stderr
        finally:
            await sb.destroy()
            provider.close()

        assert created, "no container was created"
        kwargs = created[0]
        # allow_network defaults False on the backend, so a request asking
        # for network must still get none.
        assert kwargs.get("network_mode") == "none"
        assert not kwargs.get("volumes"), f"host mounts present: {kwargs.get('volumes')}"
        assert not kwargs.get("binds"), f"host binds present: {kwargs.get('binds')}"

    async def test_real_pip_install_over_the_egress_network(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """The install phase is the only container that gets network, on a
        dedicated bridge rather than the caller's default network."""
        sb = _make_sandbox(tmp_path, "install", allow_network=True)
        await sb.provision()
        try:
            install = await sb.install_packages(["six"], "python")
            assert install.success, install.stderr

            result = await sb.execute(CodeRequest(
                code="import six; print('six:' + six.__version__)",
                language="python",
            ))
            assert result.exit_code == 0, result.stderr
            assert "six:" in result.stdout
        finally:
            await sb.destroy()
            sb._provider.close()


class TestLiveInstallRunsNoPackageCode:
    """An install must not run code from the package: pip refuses sdists
    (building one runs its setup.py) and npm skips lifecycle scripts."""

    async def test_sdist_only_release_is_refused(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        # docopt 0.6.2 is published only as docopt-0.6.2.tar.gz.
        sb = _make_sandbox(tmp_path, "sdist", allow_network=True)
        await sb.provision()
        try:
            install = await sb.install_packages(["docopt==0.6.2"], "python")
            print(f"success={install.success}\nstderr={install.stderr}")
            assert not install.success
            assert "no matching distribution found for docopt==0.6.2" in install.stderr.lower()
        finally:
            await sb.destroy()
            sb._provider.close()

    async def test_npm_install_script_does_not_run(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        # sharp 0.32.6's install script fetches libvips into vendor/ and a
        # prebuilt binding into build/Release/; neither exists without it.
        sb = _make_sandbox(tmp_path, "npmscripts", allow_network=True)
        await sb.provision()
        try:
            install = await sb.install_packages(["sharp@0.32.6"], "typescript")
            assert install.success, install.stderr
            installed = [
                os.path.relpath(os.path.join(root, d), sb._deps_node_dir)
                for root, dirs, _ in os.walk(sb._deps_node_dir) for d in dirs
            ]
            print("sharp dirs:", sorted(p for p in installed if p.count(os.sep) <= 2 and "sharp" in p))
            assert any(p.endswith(os.path.join("sharp", "lib")) for p in installed)
            assert not any(p.endswith(os.path.join("sharp", "vendor")) for p in installed)
            assert not any(p.endswith(os.path.join("sharp", "build")) for p in installed)
        finally:
            await sb.destroy()
            sb._provider.close()


class TestLiveConcurrency:
    """Concurrency limits against a real daemon.

    Note on what does and does not race: `DockerCodingSandbox.provision()`
    only makes directories and never suspends — the container is created
    later, in `execute()` — so the check-then-create window stays closed
    here even with the old instance-only counting. The window opens for any
    backend whose provision does I/O: E2B's `AsyncSandbox.create`, Daytona,
    Bedrock, or Docker itself once it has to pull a cold image. That case is
    `test_max_concurrent_holds_when_provision_suspends` below, and the same
    property at unit speed in `test_phase1b_regressions.py`.
    """

    async def test_max_concurrent_holds_against_a_real_daemon(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        _require_docker()
        provider = DockerClientProvider(max_workers=4)
        created: list[DockerCodingSandbox] = []

        def _factory() -> DockerCodingSandbox:
            sb = _make_sandbox(
                tmp_path, f"conc-{len(created)}", provider=provider,
            )
            created.append(sb)
            return sb

        manager = SandboxManager()
        manager.register_backend_factory(
            SandboxType.CODING, _factory,
            limits=SandboxLimits(max_concurrent=3, provision_timeout_s=120),
        )
        try:
            results = await asyncio.gather(
                *[manager.get_or_create(SandboxType.CODING) for _ in range(10)],
                return_exceptions=True,
            )
            succeeded = [r for r in results if not isinstance(r, BaseException)]
            denied = [r for r in results if isinstance(r, SandboxLimitExceeded)]

            assert len(succeeded) == 3, f"cap of 3 admitted {len(succeeded)}"
            assert len(denied) == 7
            assert manager.active_count(SandboxType.CODING) == 3
        finally:
            await manager.destroy_all()
            provider.close()

    async def test_max_concurrent_holds_when_provision_suspends(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """The case that actually races: a provision that awaits.

        Every remote backend provisions over the network, and Docker does
        too the moment it has to pull a cold image. Counting only sandboxes
        already recorded lets all 10 callers through the check while the
        first is still awaiting — so the reservation has to happen before
        the await, not after it.
        """
        _require_docker()
        provider = DockerClientProvider(max_workers=4)
        counter = {"n": 0}

        class _SlowProvision(DockerCodingSandbox):
            async def provision(self):
                # Stands in for an image pull / remote create round-trip.
                await asyncio.sleep(0.2)
                return await super().provision()

        def _factory() -> _SlowProvision:
            counter["n"] += 1
            return _SlowProvision(
                working_dir=str(tmp_path / f"slow-{counter['n']}"),
                image=DOCKER_TEST_IMAGE,
                image_node_modules="/home/sandbox/node_modules",
                provider=provider,
            )

        manager = SandboxManager()
        manager.register_backend_factory(
            SandboxType.CODING, _factory,
            limits=SandboxLimits(max_concurrent=3, provision_timeout_s=120),
        )
        try:
            results = await asyncio.gather(
                *[manager.get_or_create(SandboxType.CODING) for _ in range(10)],
                return_exceptions=True,
            )
            succeeded = [r for r in results if not isinstance(r, BaseException)]
            denied = [r for r in results if isinstance(r, SandboxLimitExceeded)]

            assert len(succeeded) == 3, (
                f"cap of 3 admitted {len(succeeded)} concurrent provisions"
            )
            assert len(denied) == 7
            assert manager.active_count(SandboxType.CODING) == 3

            # And the admitted sandboxes are genuinely usable.
            _, sb = await manager.get_or_create(
                SandboxType.CODING, sandbox_id=succeeded[0][0],
            )
            result = await sb.execute(
                CodeRequest(code='print("admitted")', language="python")
            )
            assert result.exit_code == 0, result.stderr
        finally:
            await manager.destroy_all()
            provider.close()

    async def test_governor_bounds_sandboxes_across_separate_managers(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """Separate per-request managers, one process ceiling — the multi-chat
        case that per-manager limits cannot bound. Docker is not metered, so
        a sandbox takes a slot only while a call runs on it."""
        _require_docker()
        provider = DockerClientProvider(max_workers=4)
        governor = SandboxResourceGovernor.in_process(GovernorLimits(max_total_sandboxes=2))
        managers = []

        for i in range(3):
            mgr = SandboxManager(governor=governor)
            mgr.register_backend_factory(
                SandboxType.CODING,
                lambda i=i: _make_sandbox(tmp_path, f"gov-{i}", provider=provider),
                limits=SandboxLimits(provision_timeout_s=120),
            )
            managers.append(mgr)

        try:
            ids = [(await mgr.get_or_create(SandboxType.CODING))[0] for mgr in managers]
            assert governor.snapshot()["total"] == 0  # idle sandboxes hold no slot
            async with managers[0].slot(SandboxType.CODING, ids[0]), \
                    managers[1].slot(SandboxType.CODING, ids[1]):
                assert governor.snapshot()["total"] == 2
                with pytest.raises(SandboxLimitExceeded):
                    async with managers[2].slot(SandboxType.CODING, ids[2]):
                        pass
            assert governor.snapshot()["total"] == 0
        finally:
            for mgr in managers:
                await mgr.destroy_all()
            provider.close()

    async def test_concurrent_runs_share_one_client_and_bounded_executor(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """One client per process, and container work on the provider's own
        executor — running it on asyncio's default pool lets a few
        concurrent sandboxes starve every other subsystem sharing it."""
        _require_docker()
        provider = DockerClientProvider(max_workers=2)
        sandboxes = [
            _make_sandbox(tmp_path, f"shared-{i}", provider=provider)
            for i in range(4)
        ]
        for sb in sandboxes:
            await sb.provision()

        executor_threads: set[str] = set()
        real_run_blocking = provider.run_blocking

        async def _tracking(fn, *args, **kwargs):
            import threading

            def _wrapped(*a, **kw):
                executor_threads.add(threading.current_thread().name)
                return fn(*a, **kw)

            return await real_run_blocking(_wrapped, *args, **kwargs)

        provider.run_blocking = _tracking
        try:
            results = await asyncio.gather(*[
                sb.execute(CodeRequest(code='print("parallel")', language="python"))
                for sb in sandboxes
            ])
            assert all(r.exit_code == 0 for r in results), [r.stderr for r in results]
            assert all(sb._provider is provider for sb in sandboxes)
            assert executor_threads, "no blocking work was recorded"
            assert all(
                name.startswith("docker-sandbox") for name in executor_threads
            ), f"container work ran off the dedicated executor: {executor_threads}"
            # max_workers=2 is the concurrency ceiling for blocking calls.
            assert len(executor_threads) <= 2
        finally:
            for sb in sandboxes:
                await sb.destroy()
            provider.close()


class TestLiveTeardown:
    async def test_provision_timeout_leaves_no_container_behind(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        """A timed-out provision has often already made the container; the
        manager has to destroy it or it runs until something else reaps it."""
        _require_docker()
        provider = DockerClientProvider(max_workers=2)
        destroyed: list[bool] = []

        class _SlowProvision(DockerCodingSandbox):
            async def provision(self):
                await asyncio.sleep(30)

            async def destroy(self) -> None:
                destroyed.append(True)
                await super().destroy()

        manager = SandboxManager()
        manager.register_backend_factory(
            SandboxType.CODING,
            lambda: _SlowProvision(
                working_dir=str(tmp_path / "timeout"),
                image=DOCKER_TEST_IMAGE,
                provider=provider,
            ),
            limits=SandboxLimits(provision_timeout_s=0.5),
        )
        try:
            with pytest.raises(Exception, match="provision"):
                await manager.get_or_create(SandboxType.CODING)
            assert destroyed, "timed-out sandbox was never destroyed"
        finally:
            await manager.destroy_all()
            provider.close()

    async def test_destroy_all_removes_every_container(
        self, tmp_path, no_leaked_containers,
    ) -> None:
        _require_docker()
        provider = DockerClientProvider(max_workers=4)
        manager = SandboxManager()
        counter = {"n": 0}

        def _factory() -> DockerCodingSandbox:
            counter["n"] += 1
            return _make_sandbox(tmp_path, f"teardown-{counter['n']}", provider=provider)

        manager.register_backend_factory(
            SandboxType.CODING, _factory,
            limits=SandboxLimits(provision_timeout_s=120),
        )
        try:
            for _ in range(3):
                _, sb = await manager.get_or_create(SandboxType.CODING)
                await sb.execute(CodeRequest(code='print("x")', language="python"))
            assert manager.active_count(SandboxType.CODING) == 3
        finally:
            await manager.destroy_all()
            provider.close()
        assert manager.active_count(SandboxType.CODING) == 0


class TestLiveContextTagging:
    async def test_context_reaches_the_backend(self, tmp_path) -> None:
        _require_docker()
        sb = _make_sandbox(
            tmp_path, "ctx",
            context=SandboxContext(org_id="org-live", conversation_id="conv-live"),
        )
        try:
            assert sb._context.org_id == "org-live"
            assert sb._context.conversation_id == "conv-live"
        finally:
            sb._provider.close()


class TestLiveRunSafety:
    """Out-of-memory detection, the in-container deadline, the run-time cap,
    and cancel / Stop removing the container before the slot is released."""

    async def test_the_stock_image_has_timeout(self, no_leaked_containers) -> None:
        import docker

        client = docker.from_env()
        try:
            out = client.containers.run(
                DOCKER_TEST_IMAGE, ["sh", "-c", "command -v timeout"], network_mode="none", remove=True,
            )
            assert out.strip()
        finally:
            client.close()

    async def test_the_deadline_kills_the_run_without_the_host(self, no_leaked_containers) -> None:
        import time

        import docker

        from app.agent_loop_lib.sandbox.coding.egress_firewall import deadline_command

        client = docker.from_env()
        container = client.containers.create(
            DOCKER_TEST_IMAGE,
            deadline_command(["sh", "-c", "sleep 1000 & while true; do :; done"], 3),
            network_mode="none", mem_limit=256 * 1024 * 1024,
        )
        try:
            container.start()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                container.reload()
                if container.attrs["State"]["Status"] == "exited":
                    break
                time.sleep(0.25)
            state = container.attrs["State"]
            assert state["Status"] == "exited"
            # Logged to settle which status `timeout -s KILL` leaves (137 or 124).
            print(f"exit code after the deadline: {state['ExitCode']}")
            assert state["ExitCode"] in (124, 137)
        finally:
            container.remove(force=True)
            client.close()

    async def test_out_of_memory_is_reported_and_300mb_is_not(self, tmp_path, no_leaked_containers) -> None:
        from app.agent_loop_lib.sandbox.coding.base import ErrorCategory

        sb = _make_sandbox(tmp_path, "oom")
        await sb.provision()
        try:
            oom = await sb.execute(CodeRequest(code="x = 'a' * (1024**3)\nprint(len(x))", language="python"))
            assert oom.error_analysis is not None
            assert oom.error_analysis.category == ErrorCategory.OUT_OF_MEMORY
            ok = await sb.execute(CodeRequest(
                code="x = bytearray(300 * 1024 * 1024)\nx[::4096] = b'1' * len(x[::4096])\nprint('ok')",
                language="python",
            ))
            assert ok.exit_code == 0, ok.stderr
            assert "[sandbox]" not in ok.stderr
        finally:
            await sb.destroy()

    async def test_the_run_time_cap_bounds_a_long_run(self, tmp_path, no_leaked_containers) -> None:
        import time

        from app.agent_loop_lib.tools.builtin.sandbox.coding_sandbox import (
            CodingSandboxTool,
        )

        manager = SandboxManager()
        manager.register_backend_factory(
            SandboxType.CODING, lambda: _make_sandbox(tmp_path, "cap"),
            limits=SandboxLimits(max_run_timeout_s=10),
        )
        tool = CodingSandboxTool(manager)
        started = time.monotonic()
        try:
            result = await tool.execute(code="import time; time.sleep(30)", language="python", timeout=60)
        finally:
            await manager.destroy_all()
        # wall-clock-ok: the cap is 10 s and the code sleeps 30 s; the timeout category below is the exact check
        assert time.monotonic() - started < 25
        assert "timeout_note" in result.data
        assert result.data["error_analysis"]["category"] == "timeout"
        assert "maximum run time of 10s" in result.data["error_analysis"]["suggestion"]

    async def test_cancel_removes_the_container_before_the_next_slot(self, tmp_path, no_leaked_containers) -> None:
        import time

        gov = SandboxResourceGovernor.in_process(GovernorLimits(max_total_sandboxes=1))
        manager = SandboxManager(governor=gov, slot_wait_s=30)
        manager.register_backend_factory(SandboxType.CODING, lambda: _make_sandbox(tmp_path, f"c{time.time_ns()}"))
        sid1, sb1 = await manager.get_or_create(SandboxType.CODING)
        sid2, sb2 = await manager.get_or_create(SandboxType.CODING)

        async def busy() -> None:
            async with manager.slot(SandboxType.CODING, sid1):
                await sb1.execute(CodeRequest(code="while True: pass", language="python", timeout=120))

        task = asyncio.ensure_future(busy())
        await asyncio.sleep(3)
        cancelled_at = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # wall-clock-ok: the code is a busy loop with a 120 s timeout; 10 s is a twelfth of that
        assert time.monotonic() - cancelled_at < 10
        async with manager.slot(SandboxType.CODING, sid2):
            assert gov.snapshot()["total"] == 1
        await manager.destroy_all()

    async def test_stop_ends_a_running_call(self, tmp_path, no_leaked_containers) -> None:
        from app.agent_loop_lib.core.context import CancellationToken
        from app.agent_loop_lib.sandbox.manager import SandboxCallStopped

        token = CancellationToken()
        gov = SandboxResourceGovernor.in_process(GovernorLimits(max_total_sandboxes=1))
        manager = SandboxManager(governor=gov, stop_token=token)
        manager.register_backend_factory(SandboxType.CODING, lambda: _make_sandbox(tmp_path, "stop"))
        sid, sb = await manager.get_or_create(SandboxType.CODING)

        async def run() -> object:
            async with manager.slot(SandboxType.CODING, sid):
                return await sb.execute(CodeRequest(code="while True: pass", language="python", timeout=120))

        asyncio.get_running_loop().call_later(2, token.cancel)
        with pytest.raises(SandboxCallStopped):
            await asyncio.wait_for(manager.unless_stopped(run, tool="run_code"), 15)
        assert gov.snapshot()["total"] == 0
        await manager.destroy_all()


class TestLiveCapacity:
    async def test_the_machine_is_read_from_the_daemon(self) -> None:
        from app.agent_loop_lib.sandbox.capacity import (
            CapacitySettings,
            read_machine_size,
        )

        _require_docker()
        machine, info = await read_machine_size("compose", CapacitySettings())
        assert machine.source in ("docker_info", "proc_fallback")
        assert machine.memory_bytes and machine.memory_bytes > 0
        if machine.source == "docker_info":
            assert info is not None and info.ncpus
