"""A legacy .ppt attached to a chat message: converted by LibreOffice, then read in the deck pool.

The .ppt files are made here, by LibreOffice, from decks python-pptx builds, so nothing binary is committed. The
tests marked ``needs_libreoffice`` run in the modules shard, where unit-test.yml installs LibreOffice and checks that
none of them skipped; the others put a stand-in ``libreoffice`` on PATH.
"""
from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.models.blocks import BlockType
from app.modules.parsers import parse_pool
from app.services.chat_attachments import presentations
from app.services.chat_attachments.presentations import (
    PresentationAttachmentError,
    read_presentation,
)
from app.utils import libreoffice_convert
from tests.support import presentation_decks as decks

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.timeout(300)
needs_libreoffice = pytest.mark.skipif(
    shutil.which("libreoffice") is None, reason="LibreOffice Impress is not installed on this host"
)


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    monkeypatch.delenv("PARSE_LANES", raising=False)
    monkeypatch.delenv("PARSE_ADMISSION", raising=False)
    parse_pool.set_resource_governor(MagicMock(ceilings=SimpleNamespace(heavy=2)))
    try:
        yield
    finally:
        parse_pool.shutdown_parse_pool()
        parse_pool.set_resource_governor(None)
        presentations._Profile.drop()


def _deadline(seconds: float = 240.0) -> float:
    return asyncio.get_running_loop().time() + seconds


def _texts(container: object) -> list[str]:
    return [
        b.data if b.type == BlockType.TEXT else b.data["row_natural_language_text"]
        for b in container.blocks  # type: ignore[attr-defined]
        if b.type in (BlockType.TEXT, BlockType.TABLE_ROW)
    ]


@needs_libreoffice
async def test_a_ppt_reaches_the_blocks_with_its_slides_notes_and_table(pool: None) -> None:
    ppt = await libreoffice_convert.convert_with_libreoffice(decks.fidelity_deck(), "pptx", "ppt")
    assert ppt.startswith(decks.OLE2_MAGIC)

    presentations.preflight(ppt, "old.ppt", record_id="r-1")
    container = await read_presentation(ppt, "old.ppt", deadline=_deadline(), record_id="r-1")

    texts = _texts(container)
    assert texts[0] == "Slide 1: Quarterly review TITLE-ONE"
    assert any(decks.NOTE_SENTINEL in text and text.startswith("Speaker notes: ") for text in texts)
    assert any(decks.CELL_SENTINEL in text for text in texts)
    assert [b.citation_metadata.page_number for b in container.blocks if b.type == BlockType.TEXT
            and b.data.startswith("Slide ")] == [1, 2, 3, 4, 5, 6, 7]


@needs_libreoffice
async def test_a_second_ppt_reuses_the_kept_profile(pool: None) -> None:
    ppt = await libreoffice_convert.convert_with_libreoffice(decks.text_deck(1), "pptx", "ppt")

    await read_presentation(ppt, "a.ppt", deadline=_deadline(), record_id="r-1")
    profile = presentations._Profile.current()
    await read_presentation(ppt, "b.ppt", deadline=_deadline(), record_id="r-2")

    assert profile is not None and presentations._Profile.current() == profile
    assert any(profile.iterdir())


@needs_libreoffice
async def test_a_damaged_ppt_is_refused_with_what_to_do_once_a_known_good_ppt_converts(
    pool: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    damaged = decks.ole2("PowerPoint Document", "Current User")
    monkeypatch.setattr(libreoffice_convert, "_format_probe_results", {})
    monkeypatch.setattr(libreoffice_convert, "_probes_in_flight", {})

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(damaged, "old.ppt", deadline=_deadline(), record_id="r-1")

    assert refused.value.status == 400
    assert "It may be damaged or password-protected" in refused.value.message
    assert libreoffice_convert._format_probe_results[("ppt", "pptx")][0] is True


async def test_a_ppt_load_failure_is_blamed_on_the_file_once_a_known_good_ppt_converts_probing_once(
    pool: None, fake_libreoffice: Callable[..., None], tmp_path: Path,
) -> None:
    fake_libreoffice()

    for record_id in ("r-1", "r-2"):
        with pytest.raises(PresentationAttachmentError) as refused:
            await read_presentation(
                decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(), record_id=record_id,
            )
        assert refused.value.status == 400
        assert refused.value.message == presentations.legacy_unreadable("old.ppt")

    # Two decks, one install probe of two runs, and one run of its sample through the kept profile per deck: the
    # second deck reuses the install probe's answer and sample.
    assert (tmp_path / "libreoffice-args.log").read_text().count("---") == 6


async def test_a_ppt_load_failure_where_a_known_good_ppt_fails_too_is_a_server_failure(
    pool: None, fake_libreoffice: Callable[..., None],
) -> None:
    fake_libreoffice(probe_ok=False)

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(), record_id="r")

    assert refused.value.status == 503
    assert refused.value.message == presentations.unavailable("old.ppt")


async def test_a_ppt_the_kept_profile_could_not_load_drops_that_profile_and_is_a_server_failure(
    pool: None, fake_libreoffice: Callable[..., None], tmp_path: Path,
) -> None:
    # Any run through a kept chat profile cannot load its input, as with an I/O error there; a fresh one can.
    fake_libreoffice(before_probe=(
        'case "$*" in *pipeshub-chat-lo-*) echo "Error: source file could not be loaded" >&2; exit 1;; esac\n'
    ))

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(), record_id="r")

    assert refused.value.status == 503
    assert refused.value.message == presentations.unavailable("old.ppt")
    kept = {
        line for line in (tmp_path / "libreoffice-args.log").read_text().splitlines() if "pipeshub-chat-lo-" in line
    }
    assert len(kept) == 1  # the deck and the probe of its profile ran through the one kept profile
    failed = Path(kept.pop().removeprefix("-env:UserInstallation=file://"))
    assert presentations._Profile.current() != failed
    assert not failed.exists()
    assert libreoffice_convert._format_probe_results[("ppt", "pptx")][0] is True


async def test_a_ppt_load_failure_whose_probe_outlasts_the_deadline_is_a_server_failure_keeping_the_profile(
    pool: None, fake_libreoffice: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(presentations, "_CONVERT_MIN_S", 1.0)
    fake_libreoffice()
    released = asyncio.Event()

    async def never_answers(*_args: object) -> bool:
        await released.wait()
        return True

    monkeypatch.setattr(libreoffice_convert, "_probe_format", never_answers)
    try:
        with pytest.raises(PresentationAttachmentError) as refused:
            await read_presentation(
                decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(8.0), record_id="r",
            )
    finally:
        released.set()

    assert refused.value.status == 503
    assert refused.value.message == presentations.unavailable("old.ppt")
    assert presentations._Profile.current() is not None


async def test_a_ppt_libreoffice_could_not_load_keeps_the_profile(
    pool: None, fake_libreoffice: Callable[..., None],
) -> None:
    fake_libreoffice()

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(), record_id="r")

    assert refused.value.status == 400
    # LibreOffice exited by itself, so nothing can hold the profile's lock.
    assert presentations._Profile.current() is not None


async def test_a_libreoffice_killed_mid_conversion_is_a_server_failure_not_a_damaged_file(
    pool: None, fake_libreoffice: Callable[..., None],
) -> None:
    fake_libreoffice(body="kill -9 $$\n")

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(), record_id="r")

    assert refused.value.status == 503
    assert refused.value.message == presentations.unavailable("old.ppt")
    assert presentations._Profile.current() is None  # a killed run may leave its profile locked


async def test_a_hung_conversion_is_killed_at_the_deadline_with_no_process_left(
    pool: None, fake_libreoffice: Callable[..., None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Admits a conversion with the 3 s this deadline leaves, so the test waits 3 s, not the 5 s floor.
    monkeypatch.setattr(presentations, "_CONVERT_MIN_S", 1.0)
    pid_file = tmp_path / "converter.pid"
    fake_libreoffice(body=f"echo $$ > '{pid_file}'\ntrap '' TERM\nexec sleep 120\n")

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(
            decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(8.0), record_id="r",
        )

    assert refused.value.status == 422
    assert "took too long to read" in refused.value.message
    pid = int(pid_file.read_text())
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert presentations._Profile.current() is None  # a killed run may leave its profile locked


async def test_where_libreoffice_is_not_installed_a_ppt_is_told_to_be_saved_as_pptx(
    pool: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    only_which = tmp_path / "bin"
    only_which.mkdir()
    (only_which / "which").symlink_to(shutil.which("which") or "/usr/bin/which")
    monkeypatch.setenv("PATH", str(only_which))

    with pytest.raises(PresentationAttachmentError) as refused:
        await read_presentation(decks.ole2("PowerPoint Document"), "old.ppt", deadline=_deadline(), record_id="r")

    assert refused.value.status == 400
    assert refused.value.message == (
        "old.ppt is an older PowerPoint (.ppt) file, which this server can't read. "
        "Save it as .pptx in PowerPoint and attach that."
    )


def _run(script: str, tmp_path: Path) -> list[str]:
    import subprocess
    import sys

    env = {**os.environ, "TMPDIR": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True, env=env)
    return out.stdout.split()


def test_every_kept_profile_is_removed_when_the_process_exits(tmp_path: Path) -> None:
    """One per event loop, including a loop already gone, whose entry the profiles' weak map has lost."""
    script = (
        "import asyncio, gc\n"
        "from app.services.chat_attachments.presentations import _Profile\n"
        "async def kept():\n"
        "    return _Profile.get()\n"
        "first = asyncio.run(kept())\n"
        "gc.collect()\n"
        "second = asyncio.run(kept())\n"
        "print(first, second, first.exists(), second.exists())\n"
    )
    first, second, *existed = _run(script, tmp_path)

    assert existed == ["True", "True"] and first != second
    assert not os.path.exists(first) and not os.path.exists(second)


def test_a_profile_left_by_a_process_that_died_is_removed_on_first_use(tmp_path: Path) -> None:
    """A killed process runs no exit handler: the next one sweeps what it left, never a live process's profile."""
    import subprocess
    import sys

    gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True,
                          check=True).stdout.strip()
    stale = tmp_path / f"pipeshub-chat-lo-{gone}-abc123"
    live = tmp_path / f"pipeshub-chat-lo-{os.getpid()}-def456"
    for each in (stale, live):
        (each / "user").mkdir(parents=True)

    _run(
        "import asyncio\n"
        "from app.services.chat_attachments.presentations import _Profile\n"
        "async def kept():\n"
        "    return _Profile.get()\n"
        "print(asyncio.run(kept()))\n",
        tmp_path,
    )

    assert not stale.exists()
    assert live.exists()
