"""A project feature turned off in GitLab hides its content from every member, so PipesHub must stop showing it."""

from typing import Any

import pytest
import requests

from tests.integration.gitlab_simulated.helpers import pid

PARTS = ["repository", "issues", "merge_requests"]


def _turn(project: Any, part: str, on: bool) -> None:  # noqa: ANN401
    setattr(project, f"{part}_enabled", on)


def _fill(gl: Any, p: Any, dev: Any) -> None:  # noqa: ANN401
    gl.add_issue(p, "Plain issue", author=dev)
    gl.add_issue(p, "Secret issue", author=dev, confidential=True)
    gl.add_mr(p, "A change", author=dev)


async def _counts(world: Any) -> dict[str, int]:  # noqa: ANN401
    return {kind: len(await world.by_type(kind)) for kind in ("TICKET", "PULL_REQUEST", "CODE_FILE")}


@pytest.mark.parametrize("part", PARTS)
async def test_a_feature_turned_off_hides_its_content(world, org, part) -> None:
    gl, p = world.gl, org["project"]
    _fill(gl, p, org["dev"])
    await world.sync()
    before = await _counts(world)
    assert all(before.values()), before

    _turn(p, part, False)
    await world.sync()

    after = await _counts(world)
    kinds = {"repository": ("CODE_FILE", "PULL_REQUEST"), "issues": ("TICKET",), "merge_requests": ("PULL_REQUEST",)}[part]
    for kind in before:
        assert (after[kind] == 0) if kind in kinds else (after[kind] == before[kind]), (kind, before, after)
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.parametrize("part", PARTS)
async def test_a_feature_turned_back_on_brings_its_content_back(world, org, part) -> None:
    gl, p = world.gl, org["project"]
    _fill(gl, p, org["dev"])
    await world.sync()
    before = await _counts(world)
    _turn(p, part, False)
    await world.sync()

    _turn(p, part, True)
    await world.sync()

    assert await _counts(world) == before
    diff = await world.diff()
    assert diff.clean(), diff


def _get(world: Any, path: str) -> requests.Response:  # noqa: ANN401
    session = requests.Session()
    session.trust_env = False
    return session.get(f"{world.gl.base_url}{path}", headers={"PRIVATE-TOKEN": world.gl.sync_token.value}, timeout=30)


async def test_disabled_features_answer_as_gitlab_does(world, org) -> None:
    gl, p = world.gl, org["project"]
    mr = gl.add_mr(p, "A change", author=org["dev"])
    body = _get(world, pid(p)).json()
    assert (body["repository_access_level"], body["issues_access_level"], body["merge_requests_access_level"]) == \
        ("enabled", "enabled", "enabled")
    assert body["default_branch"] == "main"

    p.merge_requests_enabled = False
    assert _get(world, pid(p)).json()["merge_requests_access_level"] == "disabled"
    assert _get(world, f"{pid(p)}/merge_requests").status_code == 403
    assert _get(world, f"{pid(p)}/merge_requests/{mr.iid}").status_code == 403

    p.merge_requests_enabled = True
    p.repository_enabled = False
    body = _get(world, pid(p)).json()
    assert "default_branch" not in body
    assert (body["repository_access_level"], body["merge_requests_access_level"]) == ("disabled", "disabled")
    assert _get(world, f"{pid(p)}/repository/tree").status_code == 403
    assert _get(world, f"{pid(p)}/merge_requests").status_code == 403

    p.repository_enabled = True
    p.issues_enabled = False
    gl.add_issue(p, "Hidden by the switch", author=org["dev"])
    listing = _get(world, f"{pid(p)}/issues")
    assert (listing.status_code, listing.json()) == (200, [])
    assert _get(world, f"{pid(p)}/issues/1").status_code == 404

    empty = gl.add_project(org["group"], "empty-repo", members={org["dev"]: 30})
    empty.commits.clear()
    empty.branches.clear()
    assert _get(world, pid(empty)).json()["default_branch"] == "main"


async def test_an_empty_repository_syncs_without_error_or_code(world, org) -> None:
    gl = world.gl
    empty = gl.add_project(org["group"], "empty-repo", members={org["dev"]: 30})
    empty.commits.clear()
    empty.branches.clear()
    world.configure(empty)
    gl.add_issue(empty, "Only an issue", author=org["dev"])

    assert await world.sync() is None

    assert not await world.by_type("CODE_FILE")
    assert await world.names("TICKET") == ["Only an issue"]


_KINDS = {"repository": ("CODE_FILE", "PULL_REQUEST"), "issues": ("TICKET",), "merge_requests": ("PULL_REQUEST",)}


async def _sync_any(world: Any) -> bool:  # noqa: ANN401
    """One sync that may end incomplete; True when it completed."""
    try:
        await world.sync()
        return True
    except Exception:
        return False


def _fill_staggered(gl: Any, p: Any, dev: Any) -> None:  # noqa: ANN401
    """Items hours apart: a checkpoint left at the newest item's time would exclude the older ones."""
    gl.add_issue(p, "Old issue", author=dev)
    gl.add_mr(p, "Old change", author=dev)
    gl.clock.advance(3 * 3600)
    gl.add_issue(p, "Secret issue", author=dev, confidential=True)
    gl.add_mr(p, "Mid change", author=dev)
    gl.clock.advance(3 * 3600)
    gl.add_issue(p, "New issue", author=dev)
    gl.add_mr(p, "New change", author=dev)


@pytest.mark.parametrize("part", PARTS)
async def test_off_twice_then_on_then_off_stays_consistent(world, org, part) -> None:
    gl, p = world.gl, org["project"]
    _fill(gl, p, org["dev"])
    await world.sync()
    before = await _counts(world)
    _turn(p, part, False)
    for _ in range(2):
        await world.sync()
        assert (await world.diff()).clean()
    off = await _counts(world)
    _turn(p, part, True)
    await world.sync()
    assert await _counts(world) == before
    assert (await world.diff()).clean()
    _turn(p, part, False)
    await world.sync()
    assert await _counts(world) == off
    assert (await world.diff()).clean()


@pytest.mark.parametrize("fault", ["record_delete", "checkpoint_delete"])
@pytest.mark.parametrize("part", PARTS)
async def test_a_removal_cut_short_then_the_part_turned_back_on_brings_everything_back(
    world, org, part, fault, monkeypatch,
) -> None:
    """The removal stops after some records (or at the checkpoints) and the part is turned back on before a
    healthy run: the next run must list it in full, not from a checkpoint the removal left behind."""
    gl, p = world.gl, org["project"]
    _fill_staggered(gl, p, org["dev"])
    await world.sync()
    before = await _counts(world)

    state = {"calls": 0}
    if fault == "record_delete":
        target, name = world.connector.data_entities_processor, "on_record_deleted"
    else:
        target, name = world.connector.record_sync_point, "delete_sync_point"
    real = getattr(target, name)

    async def flaky(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        state["calls"] += 1
        if state["calls"] == (2 if fault == "record_delete" else 1):
            raise RuntimeError("store write failed")
        return await real(*a, **k)

    monkeypatch.setattr(target, name, flaky)
    _turn(p, part, False)
    assert not await _sync_any(world)
    monkeypatch.setattr(target, name, real)

    _turn(p, part, True)
    await world.sync()
    assert await _counts(world) == before
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.parametrize("trash", [True], ids=["trash-on"])
@pytest.mark.parametrize("part", PARTS)
async def test_trashed_records_are_not_removed_or_announced_again_while_the_part_stays_off(
    world, org, part, trash, monkeypatch,
) -> None:
    """With the trash on, a removed record stays in the graph as a trashed node: later runs while the part is still
    off must not count it, delete it again or announce it again."""
    from app.connectors.sources.gitlab.features import ProjectFeatures

    gl, p = world.gl, org["project"]
    _fill(gl, p, org["dev"])
    await world.sync()
    sent: list[str] = []
    deleted: list[str] = []

    async def announce(self: Any, part_name: str, project_path: str) -> bool:  # noqa: ANN401
        sent.append(part_name)
        return True  # the broker took it

    monkeypatch.setattr(ProjectFeatures, "_announce", announce)
    processor = world.connector.data_entities_processor
    real = processor.on_record_deleted

    async def count(record_id: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        deleted.append(record_id)
        return await real(record_id, *a, **k)

    monkeypatch.setattr(processor, "on_record_deleted", count)
    _turn(p, part, False)
    for _ in range(3):
        await world.sync()
    assert (await world.diff()).clean()
    assert sent.count(part.replace("_", " ")) == 1, sent
    assert deleted and len(deleted) == len(set(deleted)), "a trashed record was deleted again"


@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_read_error_while_on_does_not_block_the_next_removal(world, org, part, monkeypatch) -> None:
    gl, p = world.gl, org["project"]
    _fill_staggered(gl, p, org["dev"])
    await world.sync()
    _turn(p, part, False)
    await world.sync()
    points = world.connector.record_sync_point
    real = points.read_sync_point

    async def flaky(key: str) -> Any:  # noqa: ANN401
        if "feature-off" in key:
            raise RuntimeError("sync point store unavailable")
        return await real(key)

    monkeypatch.setattr(points, "read_sync_point", flaky)
    _turn(p, part, True)
    await _sync_any(world)
    monkeypatch.setattr(points, "read_sync_point", real)
    _turn(p, part, False)
    await _sync_any(world)
    await _sync_any(world)
    kinds = {"repository": ("CODE_FILE", "PULL_REQUEST"), "issues": ("TICKET",), "merge_requests": ("PULL_REQUEST",)}[part]
    after = await _counts(world)
    assert all(after[k] == 0 for k in kinds), after
    assert (await world.diff()).clean()
