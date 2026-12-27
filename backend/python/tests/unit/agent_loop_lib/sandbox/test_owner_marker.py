"""A coding sandbox's working folder carries an owner marker while it lives, so the temp sweep can tell a killed process's folder."""

from __future__ import annotations

import fnmatch
import json
import os

from app.agent_loop_lib.sandbox.coding import cleanup
from app.agent_loop_lib.sandbox.coding.local import LocalCodingSandbox
from app.sandbox.redact import redact_sandbox_paths
from app.utils.temp_sweep import MARKER_SUFFIX, SWEEP_PATTERNS


async def test_provision_writes_the_marker_and_destroy_removes_both(tmp_path) -> None:
    sandbox = LocalCodingSandbox(working_dir=str(tmp_path / "alcs-0123456789"))

    await sandbox.provision()
    marker = sandbox.working_dir + MARKER_SUFFIX
    assert json.loads(open(marker, encoding="utf-8").read())["pid"] == os.getpid()

    await sandbox.destroy()
    assert not os.path.exists(sandbox.working_dir)
    assert not os.path.exists(marker)


async def test_the_exit_safety_net_removes_the_marker_too(tmp_path) -> None:
    sandbox = LocalCodingSandbox(working_dir=str(tmp_path / "alcs-abcdefabcd"))
    await sandbox.provision()

    cleanup._cleanup_all()

    assert not os.path.exists(sandbox.working_dir)
    assert not os.path.exists(sandbox.working_dir + MARKER_SUFFIX)


def test_default_folder_names_are_swept_and_still_redacted() -> None:
    name = os.path.basename(LocalCodingSandbox().working_dir)

    assert any(fnmatch.fnmatchcase(name, p) for p in SWEEP_PATTERNS)
    assert name.startswith("alcs-")
    assert "alcs-" not in redact_sandbox_paths(f"/tmp/{name}/output/report.csv")
    assert "alcs-" not in redact_sandbox_paths("/tmp/alcs-docker-0123456789/x")
