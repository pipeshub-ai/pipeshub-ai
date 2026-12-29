"""An issue and a merge request of one GitLab can have the same id. They are two records, and the records an earlier
version stored under one id (``former_keys``) are put right by the first sync. Runs with the trash off and on."""

from __future__ import annotations

from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.gitlab.item_keys import (
    LAST_SYNC,
    is_in_line,
    merge_request_key,
)
from tests.support.gitlab_former_keys import former_keys

BOTH_TRASH_MODES = True


def _items(world, org) -> dict[str, Any]:
    """An issue and a merge request with one id, each with a file; one of each with an id of its own."""
    gl, p = world.gl, org["project"]
    plan, draft, kept = (gl.add_upload(p, name, text) for name, text in (("plan.txt", b"plan"), ("draft.txt", b"draft"), ("kept.txt", b"kept")))
    issue = gl.add_issue(p, "Secret plan", author=org["gus"], confidential=True, assignees=[org["gus"]], description=f"PLAN-TEXT {plan}")
    other = gl.add_issue(p, "Other issue", author=org["dev"])
    request = gl.add_mr(p, "Change", author=org["dev"], description=f"CHANGE-TEXT {draft}")
    alone = gl.add_mr(p, "Other change", author=org["dev"], description=f"ALONE-TEXT {kept}")
    request.id = issue.id
    return {"issue": issue, "other": other, "request": request, "alone": alone}


async def _in_line(world) -> bool:
    return is_in_line(await world.connector.record_sync_point.read_sync_point(LAST_SYNC) or {})


async def _assert_right(world, items: dict[str, Any]) -> None:
    diff = await world.diff()
    assert diff.clean(), diff
    assert "PLAN-TEXT" in await world.stream_text(str(items["issue"].id))
    assert "CHANGE-TEXT" in await world.stream_text(merge_request_key(items["request"].id))
    for key, kind in ((str(items["issue"].id), "tickets"), (merge_request_key(items["request"].id), "prs")):
        record = await world.record(key)
        held = [c for c in ("tickets", "prs") if await world.graph.get_nodes_by_field_in(c, "_key", [record.id], raise_on_error=True)]
        assert held == [kind]


async def test_one_id_is_two_records(world, org) -> None:
    items = _items(world, org)
    await world.sync()
    await _assert_right(world, items)

    world.gl.touch(items["issue"])
    await world.sync()
    await _assert_right(world, items)


async def test_what_was_stored_as_one_becomes_two_and_the_rest_keeps_its_record(world, org, monkeypatch) -> None:
    items = _items(world, org)
    with former_keys(monkeypatch):
        await world.sync()
        await world.sync()
    shared = await world.record(str(items["issue"].id))
    kept = {name: (await world.record(str(items[name].id))).id for name in ("other", "alone")}
    assert {d["externalRecordId"] for d in (await world.by_type("PULL_REQUEST")).values()} <= {str(items[n].id) for n in ("issue", "alone")}
    assert not (await world.diff()).clean(), "this is what goes wrong with one record for two items"
    world.producer.events.clear()

    await world.sync()

    await _assert_right(world, items)
    assert await world.graph.get_document(shared.id, CollectionNames.RECORDS.value) is None, "for good, not in the trash"
    assert (await world.record(str(items["other"].id))).id == kept["other"]
    assert (await world.record(merge_request_key(items["alone"].id))).id == kept["alone"]
    indexed = {e.get("payload", e).get("recordId") for _, e in world.producer.events if e.get("eventType") in ("newRecord", "updateRecord", "reindexRecord")}
    assert kept["alone"] not in indexed, "a merge request that only gets its key is not indexed again"


async def test_a_moved_merge_request_goes_with_its_files(world, org, monkeypatch) -> None:
    items = _items(world, org)
    with former_keys(monkeypatch):
        await world.sync()
    await world.sync()

    items["alone"].deleted = True
    await world.sync_confirmed()

    assert "Other change" not in await world.names("PULL_REQUEST")
    diff = await world.diff()
    assert diff.clean(), diff


async def test_a_query_that_fails_never_ends_in_done(world, org, monkeypatch) -> None:
    """A failed read must not look like "nothing left": the mark would leave what was stored as one open for good. Each
    query of the move fails once, below the provider's own error handling; the next attempt goes on."""
    items = _items(world, org)
    with former_keys(monkeypatch):
        await world.sync()
    client = getattr(world.graph, "client", None) or world.graph.http_client
    name = "execute_query" if hasattr(client, "execute_query") else "execute_aql"
    real = getattr(client, name)
    count = {"asked": 0, "fails_at": 0}

    async def broken(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        count["asked"] += 1
        if count["asked"] == count["fails_at"]:
            raise ConnectionError("the store does not answer")
        return await real(*args, **kwargs)

    while not await _in_line(world):
        count["fails_at"] += 1
        count["asked"] = 0
        monkeypatch.setattr(client, name, broken)
        try:
            await world.connector.bring_item_keys_in_line()
        except Exception:       # each store wraps it in an error of its own
            monkeypatch.setattr(client, name, real)
            assert not await _in_line(world), f"query {count['fails_at']} failed and the move is marked as done"
        finally:
            monkeypatch.setattr(client, name, real)
        assert count["fails_at"] < 80

    assert count["fails_at"] > 7, "every query of the move had its turn"
    await world.sync()
    await _assert_right(world, items)
