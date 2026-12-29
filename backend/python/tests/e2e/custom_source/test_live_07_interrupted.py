"""Scenario 7: the same push twice, a client stopped halfway, a service restarted during a load."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from source_app.crm import Entry
    from world import World

LOAD, STEP = 120, 10
HERE = Path(__file__).parent


def some_entries(world: World) -> list[Entry]:
    folders = [world.crm.folder("Acme", only=("dana",)), world.crm.folder("Beta", only=("dana", "omar"))]
    world.push.folders(*folders)
    return [world.crm.entry("note", "Plan", folders[i % 2]) for i in range(LOAD)]


def everything_is_there_once(world: World, entries: list[Entry]) -> None:
    states = world.source.client.status([e.id for e in entries])
    assert [s["state"] for s in states] == ["live"] * len(entries)
    sample = [entries[0], entries[1], entries[STEP], entries[len(entries) // 2], entries[-1]]
    world.answers.compare(*sample)
    for entry in sample:
        found = json.loads(world.org.people["dana"].search(entry.title).text)["searchResponse"]["searchResults"]
        same = {h["metadata"]["recordId"] for h in found if entry.word in json.dumps(h).lower()}
        assert same == {world.answers.records[entry.id]}, f"{entry.title} is there more than once"


def start_load(world: World, entries: list[Entry], folder: Path, *, delete: bool = False) -> subprocess.Popen[str]:
    client = world.source.client
    load = {"address": client.address, "source": client.source_id, "client": client.client_id, "step": STEP,
            "items": [world.push.item(e, world.push.content(e)) for e in entries]}
    if delete:
        load |= {"call": ["/delete", "deletes"], "items": [{"entity": "item", "id": e.id, "version": e.deleted} for e in entries]}
    (folder / "load.json").write_text(json.dumps(load))
    return subprocess.Popen([sys.executable, str(HERE / "push_load.py"), str(folder / "load.json")], stdout=subprocess.PIPE,
                            text=True, env={**os.environ, "PUSH_SECRET": client._secret, "PYTHONPATH": str(HERE)})


def finish(load: subprocess.Popen[str], restart: Future[None] | None = None) -> None:
    """The load ends well within its time, and the restart made during it did not fail."""
    try:
        out, _ = load.communicate(timeout=1800)
    finally:
        load.kill()  # nothing happens to one that has ended
        load.wait()
    if restart:
        restart.result()
    assert load.returncode == 0, out


def test_the_same_push_twice_changes_nothing(world: World) -> None:
    acme = world.crm.folder("Acme", only=("dana",))
    world.crm.entry("note", "Plan", acme)
    file = world.crm.entry("file", "Contract", acme)
    ref = world.push.content(file)
    world.push.everything()
    body = [world.push.item(file, ref)]  # the very same call, as after a lost answer
    for _ in range(2):
        result = world.source.client.push("/items", "items", body)[0]
        assert (result["content"], result["access"]) == ("unchanged", "unchanged")
    world.answers.compare(deep=True)


def test_a_client_stopped_halfway_starts_again(world: World, tmp_path: Path) -> None:
    entries = some_entries(world)
    halfway = start_load(world, entries, tmp_path)
    assert halfway.stdout is not None
    for _ in range(3):
        assert halfway.stdout.readline().strip().isdigit()
    halfway.kill()
    halfway.wait()
    live = sum(s["state"] == "live" for s in world.source.client.status([e.id for e in entries]))
    assert 3 * STEP <= live < LOAD, "it was not stopped halfway, so this proves nothing"
    again = start_load(world, entries, tmp_path)
    assert again.wait(timeout=600) == 0, again.stdout.read() if again.stdout else ""
    everything_is_there_once(world, entries)


def test_a_service_restarts_during_a_load(world: World, tmp_path: Path) -> None:
    if world.install.restart is None:
        pytest.fail("Give --restart-command, so that a service can be restarted during the load")
    entries = some_entries(world)
    load = start_load(world, entries, tmp_path)
    assert load.stdout is not None
    assert load.stdout.readline().strip() == str(STEP)
    with ThreadPoolExecutor(1) as pool:
        finish(load, pool.submit(world.install.restart))
    everything_is_there_once(world, entries)


def test_a_service_restarts_during_a_load_of_deletes(world: World, tmp_path: Path) -> None:
    """All of them are gone afterwards, whatever stood right before and after the stop, and what was not deleted is still there."""
    if world.install.restart is None:
        pytest.fail("Give --restart-command, so that a service can be restarted during the deletes")
    entries = some_entries(world)
    world.push.entries(*entries)
    kept, going = entries[:STEP], entries[STEP:]
    world.answers.compare(kept[0], going[0], going[-1])
    for entry in going:
        world.crm.delete(entry)
    load = start_load(world, going, tmp_path, delete=True)
    assert load.stdout is not None
    assert load.stdout.readline().strip() == str(STEP)
    with ThreadPoolExecutor(1) as pool:
        finish(load, pool.submit(world.install.restart))
    states = world.source.client.status([e.id for e in entries])
    assert [s["state"] for s in states] == ["live"] * len(kept) + ["deleted"] * len(going)
    world.answers.compare(*kept[:3], *going[:STEP + 2], going[-1])
