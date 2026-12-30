"""An entry that is deleted and sent again under the same id starts with nobody: who read the earlier one keeps nothing,
whatever the new entry says about its access. Everything arrives over the push routes."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames as C
from tests.integration.graph_db.test_custom_source_doors import (
    d,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_old_text import (
    access,
    p,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_push_routes import (
    source,  # noqa: F401 - the fixture
)

if TYPE_CHECKING:
    from tests.integration.graph_db.test_custom_source_old_text import Pushed

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def _grants(p: Pushed, collection: str, key: str) -> list:  # noqa: F811
    return await p.provider.get_edges_to_node(f"{collection}/{key}", C.PERMISSION.value)


async def _refused(p: Pushed, path: str, kind: str, entry: dict) -> None:  # noqa: F811
    """A list file is not taken: the entry is refused by the name of the field, and nothing of it is stored."""
    answer = await p.source.send("POST", path, {kind: [entry]})
    [result] = answer.json()["results"]
    assert result["error"]["code"] == "invalid_entry" and "grantsRef" in str(result["error"]), answer.text


@pytest.mark.parametrize("bob_first", [False, True], ids=["list-file-only", "then-a-list"])
async def test_an_item_sent_again_after_its_delete_has_only_its_new_readers(p: Pushed, bob_first: bool) -> None:  # noqa: F811
    key = p.id("doc")
    assert await _grants(p, C.RECORDS.value, key)
    await p.send("/delete", deletes=[{"entity": "item", "id": "doc", "version": 2}])
    assert not await _grants(p, C.RECORDS.value, key), "the delete leaves no grant"
    assert await p.sees() == set()

    again = {"id": "doc", "version": 3, "title": "doc", "container": "box", "content": {"text": "new text"}, "restoreOf": 2}
    await _refused(p, "/items", "items", {**again, "access": access(3, grantsRef="list-1")})
    assert await p.record() is None
    assert await p.sees() == set()
    if bob_first:
        await p.item(4, "new text", container="box", access=access(4, "bob"), restoreOf=2)
        assert await p.world.readers(key) == {"bob"}
        assert await p.sees() == set(), "before its run nobody gets a text, not even the earlier one"
        await p.indexed()
        assert await p.sees() == {"bob"}, "after its run"


async def test_a_container_sent_again_after_its_delete_has_only_its_new_readers(p: Pushed) -> None:  # noqa: F811
    key = p.id("other", "container")
    assert await _grants(p, C.RECORD_GROUPS.value, key)
    await p.send("/delete", deletes=[{"entity": "container", "id": "other", "version": 2}])
    assert not await _grants(p, C.RECORD_GROUPS.value, key), "the delete leaves no grant"

    await _refused(p, "/containers", "containers",
                   {"id": "other", "version": 3, "name": "other", "access": access(3, grantsRef="list-1"), "restoreOf": 2})
    await p.boxes({"id": "other", "version": 4, "access": access(4, "cat"), "restoreOf": 2})
    await p.item(1, "a text", id="in-it", container="other", access=access(1, inherit="container"))
    await p.indexed("in-it")
    assert await p.sees("in-it") == {"cat"}
