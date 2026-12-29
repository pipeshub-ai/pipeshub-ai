"""The client against the stand-in: format, errors and retries. Says nothing about PipesHub."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from client import GaveUp, PushClient, Refused, _parts
from source_app.export import file_of
from standin import Standin, Stop

if TYPE_CHECKING:
    from world import World

NOW = int(time.time() * 1000)


def note(item_id: str, **more: object) -> dict:
    return {"id": item_id, "version": NOW, "title": item_id, "content": {"mimeType": "text/plain", "text": item_id},
            "access": {"version": NOW, "inheritFrom": "none", "grants": []}, **more}


@pytest.fixture
def client(world: World) -> PushClient:
    return world.source.client


def sent(standin: Standin, path: str = "/items") -> list[list[str]]:
    return [[e["id"] for e in next(iter(body.values()))] for p, body in standin.calls if p == path]


def test_the_shortest_first_call(client: PushClient) -> None:
    assert client.push("/items", "items", [note("note-1")]) == [
        {"index": 0, "entity": "item", "id": "note-1", "content": "applied", "access": "applied",
         "recordId": client.status(["note-1"])[0]["recordId"]}]


def test_a_lost_answer_is_sent_again_and_saves_nothing_twice(client: PushClient, standin: Standin) -> None:
    standin.faults = ["lost"]
    assert client.push("/items", "items", [note("a")])[0]["content"] == "unchanged"
    assert client.about()["counts"]["live"] == 1


def test_no_answer_and_a_busy_server_are_waited_for(client: PushClient, standin: Standin) -> None:
    standin.faults = ["drop", Stop(503, "server_busy", Retry_After="0"), Stop(503, None, Retry_After="Wed, 23 Dec 2026 10:00:00 GMT"),
                      Stop(500, None), Stop(408, "body_timeout"), Stop(429, None)]
    assert client.push("/items", "items", [note("a")])[0]["content"] == "applied"


def test_busy_does_not_use_up_the_tries_but_failing_does(client: PushClient, standin: Standin) -> None:
    standin.faults = [Stop(503, "server_busy")] * 40
    assert client.push("/items", "items", [note("a")])[0]["content"] == "applied"
    standin.faults = [Stop(500, None)] * 8
    with pytest.raises(GaveUp):
        client.push("/items", "items", [note("b")])


def test_retry_after_is_followed(client: PushClient, standin: Standin) -> None:
    waited: list[float] = []
    client._sleep = waited.append
    standin.faults = [Stop(503, "server_busy", Retry_After="17")]
    client.push("/items", "items", [note("a")])
    assert 17 <= waited[0] <= 17 * 1.3


def test_an_expired_token_is_renewed_and_a_revoked_credential_stops(client: PushClient, standin: Standin, world: World) -> None:
    client.push("/items", "items", [note("a")])
    standin.expire_tokens()
    assert client.push("/items", "items", [note("a")])[0]["content"] == "unchanged"
    standin.sources[world.source.id]["credentials"].clear()
    with pytest.raises(Refused) as refused:
        client.push("/items", "items", [note("a")])
    assert refused.value.status == 401


def test_only_entries_that_may_be_tried_again_go_again(client: PushClient, standin: Standin) -> None:
    """The time ran out after two entries. The bad one is not repeated; every result lands in its own place."""
    items = [note("x1"), note("bad", colour="red"), note("late", container="missing"), note("x4")]
    standin.calls.clear()
    standin.faults = [2]
    results = client.push("/items", "items", items)
    assert sent(standin) == [["x1", "bad", "late", "x4"], ["late", "x4"]]
    assert [r["id"] for r in results] == ["x1", "bad", "late", "x4"]
    assert [(r.get("error") or {}).get("code") for r in results] == [None, "invalid_entry", "container_not_found", None]


def test_an_urgent_call_is_filled_to_one_megabyte(client: PushClient, standin: Standin) -> None:
    client.push("/items", "items", [note(f"{'long' * 250}{i}") for i in range(100)])
    standin.calls.clear()
    grants = [{"type": "user", "email": f"{'x' * 200}{n}@example.com"} for n in range(90)]
    access = {"version": NOW + 1, "inheritFrom": "none", "grants": grants}
    results = client.push("/items/access", "items", [{"id": f"{'long' * 250}{i}", "access": access} for i in range(100)])
    assert [r["access"] for r in results] == ["applied"] * 100
    assert [p for p, _ in standin.calls] == ["/items/access"] * 3


def test_a_refusal_stops_and_keeps_what_earlier_parts_saved(client: PushClient, standin: Standin) -> None:
    standin.faults = [None, Stop(409, "source_paused")]
    with pytest.raises(Refused) as refused:
        client.push("/items", "items", [note(f"n{i}") for i in range(150)])
    assert (refused.value.status, refused.value.reason) == (409, "source_paused")
    assert [r["content"] for r in refused.value.results if r] == ["applied"] * 100


def test_a_request_is_filled_by_count_grants_and_bytes() -> None:
    assert [len(p) for p in _parts([note(str(i)) for i in range(250)])] == [100, 100, 50]
    many = {"version": 1, "inheritFrom": "none", "grants": [{"type": "user", "email": "a@b.co"}] * 1000}
    assert [len(p) for p in _parts([note(str(i), access=many) for i in range(25)])] == [10, 10, 5]
    megabyte = {"mimeType": "text/plain", "text": "x" * 1_000_000}
    assert [len(p) for p in _parts([note(str(i), content=megabyte) for i in range(20)])] == [8, 8, 4]


def test_a_file_goes_up_once_and_storage_may_be_down_for_a_moment(world: World, standin: Standin) -> None:
    """The second time PipesHub has the file, and says what to push it with: the client needs no second way."""
    file = world.crm.entry("file", "Contract", only=("dana",))
    standin.store_down = 2
    world.push.entries(file)
    before = len(sent_uploads(standin))
    assert world.push.entries(file)[0]["content"] == "unchanged"
    assert sent_uploads(standin)[before:] == ["/uploads"], "the second time nothing is uploaded"


def sent_uploads(standin: Standin) -> list[str]:
    return [p for p, _ in standin.calls if p.startswith("/uploads")]


def test_no_pipeshub_token_goes_to_the_storage(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    import requests
    seen = []
    real = requests.request
    monkeypatch.setattr(requests, "request", lambda m, u, **k: seen.append((u, k.get("headers"))) or real(m, u, **k))
    file = world.crm.entry("file", "Contract", only=("dana",))
    assert world.source.client.upload(file.id, "a.pdf", file_of(file))["result"] == "ready"
    assert ["Authorization" in h for u, h in seen if "/bucket/" in u] == [False]
