"""A skill's files reach a sandbox once (`coding_sandbox._upload_staged_files`): the run's own writes to them win for
the rest of the run, a file the sandbox lost is put back, and new bytes for a path are always sent."""

from __future__ import annotations

import asyncio
import contextvars
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent_loop_lib.sandbox.coding.local import LocalCodingSandbox
from app.agent_loop_lib.tools.builtin.sandbox import input_staging
from app.agent_loop_lib.tools.builtin.sandbox.coding_sandbox import (
    _upload_staged_files,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

TEMPLATE = "skills/deck/assets/template.pptx"
_PPTX = b"PK\x03\x04" + bytes(range(256)) * 8


def _in_own_run[T](work: Callable[[], Awaitable[T]]) -> Awaitable[T]:
    """A run's staged skill files live in its context: each call here is one run."""
    return asyncio.create_task(work(), context=contextvars.copy_context())  # type: ignore[arg-type]


def _staged(files: dict[str, bytes]) -> Callable[[Any], Awaitable[list[str]]]:
    async def call(backend: Any) -> list[str]:  # noqa: ANN401
        input_staging.add_staged_skill_resources(files)
        return await _upload_staged_files(backend)

    return call


class TestARunsOwnWritesWin:
    async def test_a_template_the_runs_code_overwrote_is_not_put_back_at_any_size(self, tmp_path: Path) -> None:
        sandbox = LocalCodingSandbox(working_dir=str(tmp_path / "sb"))
        on_disk = tmp_path / "sb" / TEMPLATE

        async def run() -> list[list[str]]:
            calls = [await _staged({TEMPLATE: _PPTX})(sandbox)]
            on_disk.write_bytes(b"smaller")  # the run's code overwrote it
            calls.append(await _upload_staged_files(sandbox))
            on_disk.write_bytes(b"x" * len(_PPTX))  # and again, at the same size
            calls.append(await _upload_staged_files(sandbox))
            return calls

        calls = await _in_own_run(run)

        assert calls == [[TEMPLATE], [], []]
        assert on_disk.read_bytes() == b"x" * len(_PPTX)
        await sandbox.destroy()

    async def test_a_template_the_runs_code_deleted_is_put_back(self, tmp_path: Path) -> None:
        sandbox = LocalCodingSandbox(working_dir=str(tmp_path / "sb"))
        on_disk = tmp_path / "sb" / TEMPLATE

        async def run() -> list[list[str]]:
            calls = [await _staged({TEMPLATE: _PPTX})(sandbox)]
            on_disk.unlink()
            calls.append(await _upload_staged_files(sandbox))
            return calls

        assert await _in_own_run(run) == [[TEMPLATE], [TEMPLATE]]
        assert on_disk.read_bytes() == _PPTX
        await sandbox.destroy()

    async def test_a_recycled_sandbox_gets_every_file_again(self, tmp_path: Path) -> None:
        sandbox = LocalCodingSandbox(working_dir=str(tmp_path / "sb"))

        async def run() -> list[list[str]]:
            calls = [await _staged({TEMPLATE: _PPTX})(sandbox)]
            await sandbox.destroy()
            await sandbox.provision()  # the same backend object, an empty sandbox
            calls.append(await _upload_staged_files(sandbox))
            return calls

        assert await _in_own_run(run) == [[TEMPLATE], [TEMPLATE]]
        assert (tmp_path / "sb" / TEMPLATE).read_bytes() == _PPTX
        await sandbox.destroy()


class TestManySkillsAndRuns:
    async def test_two_skills_with_the_same_relative_path_are_each_uploaded_once(self) -> None:
        a, b = "skills/a/assets/template.pptx", "skills/b/assets/template.pptx"
        backend = MagicMock(upload_file=AsyncMock(), file_size=AsyncMock(return_value=len(_PPTX)))

        async def run() -> list[list[str]]:
            first = await _staged({a: _PPTX, b: _PPTX + b"b"})(backend)
            return [sorted(first), await _upload_staged_files(backend)]

        assert await _in_own_run(run) == [[a, b], []]
        sent = {call.args[0]: call.args[1] for call in backend.upload_file.await_args_list}
        assert sent == {a: _PPTX, b: _PPTX + b"b"}

    async def test_the_next_run_on_the_same_sandbox_gets_only_what_changed(self) -> None:
        backend = MagicMock(upload_file=AsyncMock(), file_size=AsyncMock(return_value=len(_PPTX)))

        first = await _in_own_run(lambda: _staged({TEMPLATE: _PPTX})(backend))
        same_pin = await _in_own_run(lambda: _staged({TEMPLATE: _PPTX})(backend))
        replaced = await _in_own_run(lambda: _staged({TEMPLATE: _PPTX + b"new"})(backend))

        assert (first, same_pin, replaced) == ([TEMPLATE], [], [TEMPLATE])
        assert backend.upload_file.await_args_list[-1].args == (TEMPLATE, _PPTX + b"new")

    async def test_a_backend_that_takes_no_weak_reference_gets_the_files_on_every_call(self) -> None:
        class _Slotted:
            __slots__ = ("sent",)

            def __init__(self) -> None:
                self.sent: list[str] = []

            async def upload_file(self, path: str, content: bytes) -> None:
                self.sent.append(path)

        backend = _Slotted()

        async def run() -> list[list[str]]:
            return [await _staged({TEMPLATE: _PPTX})(backend), await _upload_staged_files(backend)]

        assert await _in_own_run(run) == [[TEMPLATE], [TEMPLATE]]


class TestTheLocalBackendTellsAFilesSize:
    async def test_the_exact_size_and_a_missing_file_and_a_path_outside(self, tmp_path: Path) -> None:
        sandbox = LocalCodingSandbox(working_dir=str(tmp_path / "sb"))
        await sandbox.upload_file(TEMPLATE, _PPTX)

        assert await sandbox.file_size(TEMPLATE) == len(_PPTX)
        with pytest.raises(FileNotFoundError):
            await sandbox.file_size("skills/deck/missing.pptx")
        with pytest.raises(ValueError):
            await sandbox.file_size("../outside.txt")
        await sandbox.destroy()
