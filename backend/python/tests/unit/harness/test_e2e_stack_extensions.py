"""The lane stack's two extension points (``deployment/e2e/run.sh``): E2E_EXTRA_COMPOSE and E2E_STACK_HOOK.

A deployment that needs more than this tree's stack names more Compose files (E2E_EXTRA_COMPOSE) and a script that
prepares what they need (E2E_STACK_HOOK). Both are kept in the stack's env file, so a later command on a stack left
up uses them too. The functions are cut out of run.sh and run by bash with Docker stubbed, so the test reads the code
the lane runs.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]
RUN_SH = REPO / "deployment" / "e2e" / "run.sh"


def _function(script: str, name: str) -> str:
    start = script.index(f"\n{name}() {{") + 1
    end = script.index("\n}\n", start) + 3
    return script[start:end]


def _one_line(script: str, name: str) -> str:
    start = script.index(f"\n{name}() ") + 1
    return script[start:script.index("\n", start) + 1]


def _run(tmp_path: Path, env_lines: list[str], call: str) -> subprocess.CompletedProcess[str]:
    script = RUN_SH.read_text(encoding="utf-8")
    env_file = tmp_path / "stack.env"
    env_file.write_text("".join(f"{line}\n" for line in env_lines))
    parts = [
        _one_line(script, "say"),
        _one_line(script, "die"),
        _one_line(script, "envv"),
        _one_line(script, "from_root"),
        _function(script, "compose"),
        _function(script, "stack_hook"),
    ]
    # Compose is stubbed: it prints the files it was given, one per line (run.sh calls it through `env`).
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = -f ] && echo "$2"; shift; done\n')
    stub.chmod(0o755)
    q = shlex.quote
    prelude = (
        f"PATH={q(str(stub.parent))}:$PATH\nROOT={q(str(tmp_path / 'repo'))}\nWORK={q(str(tmp_path))}\n"
        f"ENV_FILE={q(str(env_file))}\nPROJECT=p\nBASE_COMPOSE=base.yml\nOVERLAY=overlay.yml\n"
    )
    return subprocess.run(
        ["bash", "-c", prelude + "".join(parts) + call],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_stack_with_no_extra_compose_files_runs_on_the_lane_files_alone(tmp_path: Path) -> None:
    result = _run(tmp_path, ["E2E_EXTRA_COMPOSE=", "E2E_STACK_HOOK="], "compose ps")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["base.yml", "overlay.yml"]


def test_extra_compose_files_follow_the_lane_files_relative_ones_from_the_repository_root(tmp_path: Path) -> None:
    result = _run(tmp_path, ["E2E_EXTRA_COMPOSE=deploy/more.yml:/abs/other.yml"], "compose ps")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["base.yml", "overlay.yml", f"{tmp_path}/repo/deploy/more.yml", "/abs/other.yml"]


def test_an_extra_compose_path_keeps_its_spaces_and_pattern_characters(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "one.yml").write_text("")  # what an unquoted `*.yml` would expand to
    result = _run(tmp_path, ["E2E_EXTRA_COMPOSE=deploy/extra stack.yml:*.yml"], "cd \"$ROOT\" && compose ps")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[2:] == [f"{tmp_path}/repo/deploy/extra stack.yml", f"{tmp_path}/repo/*.yml"]


def test_no_stack_hook_does_nothing(tmp_path: Path) -> None:
    result = _run(tmp_path, ["E2E_STACK_HOOK="], "stack_hook && echo done")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "done\n"


def test_the_stack_hook_runs_with_the_run_folder_and_may_add_settings(tmp_path: Path) -> None:
    hook = tmp_path / "repo" / "hooks" / "add.sh"
    hook.parent.mkdir(parents=True)
    hook.write_text('echo "ADDED=$(basename "$E2E_WORK")" >>"$E2E_ENV_FILE"\n')
    result = _run(tmp_path, ["E2E_STACK_HOOK=hooks/add.sh"], "stack_hook && envv ADDED && stat -c %a \"$ENV_FILE\"")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [tmp_path.name, "600"]


def test_a_failing_stack_hook_stops_the_run(tmp_path: Path) -> None:
    hook = tmp_path / "fails.sh"
    hook.write_text("exit 3\n")
    result = _run(tmp_path, [f"E2E_STACK_HOOK={hook}"], "stack_hook; echo not-reached")
    assert result.returncode == 1
    assert "not-reached" not in result.stdout
    assert f"E2E_STACK_HOOK: {hook} failed" in result.stderr


def test_a_stack_hook_that_is_not_there_stops_the_run(tmp_path: Path) -> None:
    result = _run(tmp_path, ["E2E_STACK_HOOK=missing.sh"], "stack_hook; echo not-reached")
    assert result.returncode == 1
    assert f"E2E_STACK_HOOK: no script at {tmp_path}/repo/missing.sh" in result.stderr


def test_both_settings_are_kept_in_the_env_file_and_the_hook_runs_when_the_stack_is_made() -> None:
    script = RUN_SH.read_text(encoding="utf-8")
    assert "\nE2E_EXTRA_COMPOSE=${E2E_EXTRA_COMPOSE:-}\n" in script
    assert "\nE2E_STACK_HOOK=${E2E_STACK_HOOK:-}\n" in script
    made = script.index('cat >"$ENV_FILE" <<EOF')
    assert script.index("\n  stack_hook\n", made) < script.index("\n}\n", made)
