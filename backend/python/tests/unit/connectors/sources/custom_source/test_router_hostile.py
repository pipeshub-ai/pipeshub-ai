"""One organization that sends slow, broken or costly requests does not keep another from pushing.

The app runs behind a real server on a real socket: a client that goes away is seen only there.
"""

from __future__ import annotations

import asyncio
import json
import random
import threading
import time
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

import httpx
import pytest
import uvicorn
from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from typing_extensions import is_typeddict

from app import connectors_main
from app.connectors.sources.custom_source import contract, entrance, entries, router
from app.connectors.sources.custom_source.model import IngestContext
from app.connectors.sources.custom_source.places import Caps, Places, PlacesBusy
from tests.support.eventually import until
from tests.unit.connectors.sources.custom_source.test_admin_router import (
    world as admin,  # noqa: F401
)
from tests.unit.connectors.sources.custom_source.test_router import (
    BASE,
    NOTE,
    OTHER_ORG,
    SOURCE,
    World,
    Writer,
    token,
    world,  # noqa: F401
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import SimpleNamespace

OTHER = "conn-other"
TAGS = "storage://<img>" + "<b>" * (contract.LIMITS["inlineBytes"] // 3 - 5)


class Served:
    def __init__(self, world: World, port: int) -> None:  # noqa: F811
        self.world, self.port = world, port
        self.state = entrance.process(type("R", (), {"app": connectors_main.app}))
        self.open: list[asyncio.StreamWriter] = []

    def head(self, path: str, length: int | str, method: str = "POST") -> bytes:
        how = "Transfer-Encoding: chunked" if length == "chunked" else f"Content-Length: {length}"
        return (f"{method} {BASE}{path} HTTP/1.1\r\nHost: t\r\nAuthorization: Bearer {token()}\r\n"
                f"Content-Type: application/json\r\n{how}\r\n\r\n").encode()

    async def raw(self, sent: bytes) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        self.open.append(writer)
        writer.write(sent)
        await writer.drain()
        return reader, writer

    async def small(self, note: str = "theirs") -> tuple[httpx.Response, float]:
        """A small push of the other organization, and how long it took."""
        start = time.monotonic()
        async with httpx.AsyncClient(timeout=60) as client:
            answer = await client.post(
                f"http://127.0.0.1:{self.port}" + BASE.replace(SOURCE, OTHER) + "/items",
                json={"items": [{**NOTE, "id": note}]}, headers={"Authorization": f"Bearer {token()}"},
            )
        return answer, time.monotonic() - start

    def places(self) -> dict[str, tuple[int, int]]:
        named = {"places": self.state.places, "bodies": self.state.bodies, "reading": self.state.reading,
                 "decoding": self.state.decoding}
        return {n: (len(p._rule._held), len(p._rule._queue)) for n, p in named.items()}

    def empty(self) -> bool:
        return all(counts == (0, 0) for counts in self.places().values()) and not self.state.writes


@pytest.fixture
async def served(world: World, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Served]:  # noqa: F811
    theirs = IngestContext(OTHER_ORG, OTHER, "u", "c", "r")
    world.graph.apps.append({"id": OTHER, "orgId": OTHER_ORG, "isActive": True})

    async def bind(request, connector_id) -> IngestContext:
        return theirs if connector_id == OTHER else world.context

    monkeypatch.setattr(router.credentials, "bind", bind)
    server = uvicorn.Server(uvicorn.Config(connectors_main.app, host="127.0.0.1", port=0, lifespan="off", log_config=None))
    server.install_signal_handlers = lambda: None
    running = asyncio.ensure_future(server.serve())
    assert await until(lambda: server.started)
    one = Served(world, server.servers[0].sockets[0].getsockname()[1])
    await one.small("warm")
    try:
        yield one
    finally:
        for writer in one.open:
            writer.close()
        server.should_exit = server.force_exit = True
        await running


def page(count: int) -> bytes:
    return json.dumps({"items": [
        {**NOTE, "id": f"p{n}", "content": {"mimeType": "text/html", "text": TAGS}} for n in range(count)]}).encode()


@pytest.mark.parametrize("path", ["/items", "/items/access", "/status", "/uploads"])
async def test_slow_bodies_of_one_org_leave_another_free(served: Served, path: str) -> None:
    for _ in range(60):
        await served.raw(served.head(path, 1000) + b'{"items"')
    assert await until(lambda: sum(served.places()["bodies"]) >= 4), served.places()

    answer, took = await served.small()

    print("SLOW", path, served.places(), round(took, 2))
    assert answer.status_code == 200 and took < 4, (answer.text, took)
    held = served.places()["bodies"][0]
    assert held <= contract.LIMITS["readingPlacesPerOrg"] + 1


@pytest.mark.parametrize("how", ["closed", "reset", "short", "garbage-chunk"])
async def test_a_client_that_goes_while_it_sends_gives_everything_back(served: Served, how: str) -> None:
    for _ in range(12):
        chunked = how == "garbage-chunk"
        _, writer = await served.raw(served.head("/items", "chunked" if chunked else 5000)
                                     + (b"5\r\nabcde\r\nZZZ\r\n" if chunked else b'{"items":'))
        if how == "short":
            writer.write_eof()
        elif how != "garbage-chunk":
            await asyncio.sleep(0.01)
            writer.transport.abort() if how == "reset" else writer.close()

    assert await until(served.empty, timeout=20), served.places()
    assert (await served.small())[0].status_code == 200


async def test_clients_that_hang_up_in_the_middle_of_work_keep_their_places_only_while_it_runs(served: Served) -> None:
    release, seen = asyncio.Event(), []

    async def answer(method, changes) -> list:
        if changes[0].external_id == "theirs":
            return [Writer.applied(method, c) for c in changes]
        seen.append(len(changes))
        await release.wait()
        return [Writer.applied(method, c) for c in changes]

    served.world.writer.answer = answer
    body = json.dumps({"items": [NOTE]}).encode()
    writers = [(await served.raw(served.head("/items", len(body)) + body))[1] for _ in range(20)]
    assert await until(lambda: len(seen) == contract.LIMITS["requestsInFlight"])
    for writer in writers:
        writer.transport.abort()
    await asyncio.sleep(0.3)
    assert served.places()["places"][0] == contract.LIMITS["requestsInFlight"], "a place was given back while its write ran"
    reply, took = await served.small()
    assert reply.status_code == 200 and took < 4
    release.set()
    assert await until(served.empty, timeout=20), served.places()


async def test_costly_pages_of_one_org_leave_another_free(served: Served) -> None:
    body = page(7)
    readers = [(await served.raw(served.head("/items", len(body)) + body))[0] for _ in range(4)]
    assert await until(lambda: served.places()["decoding"][0] == 1)
    waits = []
    for n in range(8):
        reply, took = await served.small(f"theirs-{n}")
        assert reply.status_code == 200, reply.text
        waits.append(took)
    print("COSTLY", [round(w, 2) for w in waits], served.places())
    assert max(waits) < 8
    for reader in readers:
        status = await reader.readline()
        assert b"200" in status or b"503" in status, status


async def test_what_was_not_decoded_in_time_is_sent_again_until_all_is_saved(
    served: Served, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No entry is answered as applied that the writer did not get, nor the other way round."""
    monkeypatch.setattr(entries, "DECODE_SECONDS", 0.3)
    texts = {f"p{n}": {**NOTE, "id": f"p{n}", "content": {"mimeType": "text/html", "text": TAGS}} for n in range(5)}
    open_, rounds, first = dict(texts), 0, None
    while open_ and rounds < 8:
        rounds += 1
        served.world.writer.calls.clear()
        body = (await served.world.post("/items", {"items": list(open_.values())})).json()
        written = {c.external_id for call in served.world.writer.calls for c in call[2]}
        applied = {r["id"] for r in body["results"] if "error" not in r}
        late = {r["id"]: r["error"] for r in body["results"] if "error" in r}
        assert applied == written and applied | set(late) == set(open_)
        assert all((e["code"], e["retryable"]) == ("not_processed", True) and e["retryAfterSeconds"] >= 1 for e in late.values())
        first = first or late
        open_ = {i: open_[i] for i in late}
    print("ROUNDS", rounds)
    assert first and not open_


HEAVY = [
    ("PUT", "/schema", contract.SchemaRequest, {"properties": []}),
    ("POST", "/status", contract.StatusRequest, {"items": ["a"]}),
    ("POST", "/uploads/complete", contract.UploadIdsRequest, {"uploads": []}),
    ("POST", "/uploads/abort", contract.UploadIdsRequest, {"uploads": []}),
]


@pytest.mark.parametrize(("method", "path", "model", "body"), HEAVY)
async def test_no_body_is_checked_on_the_event_loop(
    world: World, monkeypatch: pytest.MonkeyPatch, method: str, path: str, model: type, body: dict,  # noqa: F811
) -> None:
    """A megabyte of unknown names costs seconds there, and every other request of the process waits for it."""
    where: list[int] = []
    check = model.model_validate

    def seen(value: object, **more: object) -> object:
        where.append(threading.get_ident())
        return check(value, **more)

    monkeypatch.setattr(model, "model_validate", seen)
    world.writer._content = None
    await world.send(method, path, body=body)
    assert where and threading.get_ident() not in where


async def test_a_busy_answer_says_nothing_of_other_orgs() -> None:
    """The same full source of one org, with and without others in line."""
    said = []
    for others in (0, 40):
        places = Places(Caps(process=6, org=2, source=1, urgent=2), wait_seconds=0.1)
        async with places.take("mine", "s"):
            line = [places._rule.request(f"other-{n}", "x") for n in range(others)]
            with pytest.raises(PlacesBusy) as busy:
                async with places.take("mine", "s"):
                    pass
            said.append(busy.value.retry_after_seconds)
            for ticket in line:
                places._rule.release(ticket)
    assert said[0] == said[1], said


@pytest.mark.parametrize("run", range(20))
async def test_places_are_given_back_whatever_happens(run: int) -> None:
    seed = random.SystemRandom().randrange(2**32)  # not a parameter: parallel workers must collect the same names
    rng = random.Random(seed)
    caps = Caps(process=6, org=3, source=2, urgent=2, upload=1)
    places = Places(caps, wait_seconds=0.02)
    most: dict[str, int] = {}

    async def one() -> None:
        org = f"o{rng.randrange(3)}"
        async with places.take(org, f"s{rng.randrange(2)}", urgent=rng.random() < 0.2, upload=rng.random() < 0.2) as work:
            held = [t for t in places._rule._held if not t.kept]
            assert len(held) <= caps.process - caps.urgent
            for name in {t.org for t in held}:
                most[name] = max(most.get(name, 0), sum(t.org == name for t in held))
            if rng.random() < 0.5:
                work.add(asyncio.ensure_future(asyncio.sleep(rng.random() * 0.03)))
            if rng.random() < 0.2:
                raise RuntimeError
            await asyncio.sleep(rng.random() * 0.02)

    tasks = []
    for _ in range(400):
        tasks.append(asyncio.ensure_future(one()))
        if rng.random() < 0.3:
            rng.choice(tasks).cancel()
        if rng.random() < 0.3:
            await asyncio.sleep(rng.random() * 0.005)
    ended = await asyncio.gather(*tasks, return_exceptions=True)
    assert not [e for e in ended if isinstance(e, AssertionError)], seed
    await asyncio.sleep(0.1)
    assert not places._rule._held and not places._rule._queue, seed
    assert max(most.values()) <= caps.org, seed


async def test_what_was_saved_is_answered_when_the_count_of_waiting_entries_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    async def fails(*_: object) -> int:
        raise ConnectionError("store gone")

    monkeypatch.setattr(router.problems, "resend_needed", fails)
    answer = await world.post("/items", {"items": [NOTE]})
    assert len(world.writer.calls) == 1
    assert answer.status_code == 200, answer.text


async def test_a_child_whose_container_was_cut_off_by_the_time_budget_may_be_sent_again(
    world: World, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The writer puts parents first, so a batch may name the child first. Cut in between, the child must not be
    refused for good: the client did send its container."""
    from tests.unit.connectors.sources.custom_source.test_router import ACCESS

    monkeypatch.setattr(entries, "DECODE_SECONDS", -1)
    got: list[str] = []

    async def answer(method, changes) -> list:
        got.extend(c.external_id for c in changes)
        return [Writer.applied(method, c) for c in changes]

    world.writer.answer = answer
    body = (await world.post("/containers", {"containers": [
        {"id": "child", "name": "C", "version": 1, "parent": "top", "access": ACCESS},
        {"id": "top", "name": "T", "version": 1, "access": ACCESS}]})).json()
    # The writer is given a child without its container, and refuses it with container_not_found, retryable false.
    assert "child" not in got or "top" in got, body


async def test_an_upload_cut_off_by_the_time_budget_may_be_sent_again(
    world: World, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(entries, "DECODE_SECONDS", -1)
    world.writer._content = None  # not asked: no entry is left to start
    file = {"entity": "item", "id": "f", "fileName": "a.pdf", "size": 1, "sha256": "0" * 64}
    body = (await world.post("/uploads", {"uploads": [{"id": "bad"}, file]})).json()
    first, second = (one["error"] for one in body["results"])
    assert (first["code"], first["retryable"]) == ("invalid_entry", False)
    assert (second["code"], second["retryable"]) == ("not_processed", True)


# ---- the one entrance -------------------------------------------------------------------------

PUSH, ADMIN = "/ingest", "/ingest-admin"
#: Answer without reading a body: a full sync is not offered; a credential is made without one.
NO_BODY = {
    f"{PUSH}/sessions", f"{PUSH}/sessions/{{sessionId}}/complete", f"{PUSH}/sessions/{{sessionId}}/abort",
    f"{ADMIN}/credentials", f"{ADMIN}/credentials/{{client_id}}",
}
#: Only take access away or delete: they carry no text and do not wait for a turn to be decoded.
NO_TURN = {f"{PUSH}/items/access", f"{PUSH}/access/changes", f"{PUSH}/delete"}
CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
CONNECTORS = "/api/v1/connectors/"


def bodies() -> list[tuple[str, str]]:
    """``(method, path below the source)`` of every route of the app under either prefix that may take a body: a new
    one is held to the entrance without being listed here."""
    found = set()
    for route in connectors_main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith(CONNECTORS):
            continue
        below = "/" + path.removeprefix(CONNECTORS).partition("/")[2]
        if below.split("/")[1] not in (PUSH[1:], ADMIN[1:]) or below in NO_BODY:
            continue
        found |= {(method, below) for method in route.methods & CHANGING}
    return sorted(found)


def test_the_route_table_holds_both_doors() -> None:
    """A route that takes a body and is not here was not looked at by the guards below."""
    push = ("items", "groups", "containers", "items/access", "access/changes", "delete", "status", "uploads",
            "uploads/complete", "uploads/abort")
    administering = ("settings", "readers", "explain", "held-emails/confirm", "credentials/{client_id}/revoke-and-close",
             "reopen")
    paths = {path for _, path in bodies()}
    assert {f"{PUSH}/schema", *(f"{PUSH}/{name}" for name in push)} <= paths, paths
    assert {path.removeprefix(ADMIN) for path in paths if path.startswith(ADMIN)} >= {f"/{name}" for name in administering}, paths


def _on_a_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class Watched:
    """What the entrance does, seen from outside: who held which place when the body was read and decoded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, app: object) -> None:
        self.decoded: list[tuple[bool, int]] = []
        self.held: list[int] = []
        read, stream = entries._read, Request.stream
        state = entrance.process(type("R", (), {"app": app}))

        def reading(body: bytes, limit: str) -> object:
            self.decoded.append((not _on_a_loop(), len(state.decoding._rule._held)))
            return read(body, limit)

        def streamed(request: Request) -> object:
            self.held.append(len(state.bodies._rule._held))
            return stream(request)

        monkeypatch.setattr(entries, "_read", reading)
        monkeypatch.setattr(Request, "stream", streamed)


@pytest.mark.parametrize(("method", "path"), [one for one in bodies() if one[1].startswith(PUSH + "/")])
async def test_every_push_body_comes_in_by_the_one_entrance(
    world: World, monkeypatch: pytest.MonkeyPatch, method: str, path: str,  # noqa: F811
) -> None:
    watched = Watched(monkeypatch, connectors_main.app)
    answer = await world.send(method, path.removeprefix(PUSH), body={"zz": 1})
    assert watched.held and all(watched.held), "the body was read without a place for it"
    assert watched.decoded == [(True, 0 if path in NO_TURN else 1)]
    assert answer.status_code == 400, answer.text
    error = answer.json()["detail"]
    assert error["reasonCode"] == "invalid_request"
    assert "zz" in [one["field"] for one in error.get("fieldErrors", [])], error


@pytest.mark.parametrize(("method", "path"), [one for one in bodies() if one[1].startswith(ADMIN + "/")])
def test_every_admin_body_comes_in_by_the_one_entrance(
    admin: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, method: str, path: str,  # noqa: F811
) -> None:
    watched = Watched(monkeypatch, admin.app)
    below = path.removeprefix(ADMIN).replace("{client_id}", "c-1")
    answer = admin.call(method, below, {"zz": 1}, headers={"If-Match": '"none"'})
    assert watched.held and all(watched.held), "the body was read without a place for it"
    assert watched.decoded == [(True, 1)]
    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"]["reasonCode"] == "invalid_request"


async def test_a_place_is_held_while_a_slow_body_is_read(served: Served) -> None:
    sent = b'{"items": []}'
    reader, writer = await served.raw(served.head("/items", len(sent)) + sent[:3])
    assert await until(lambda: served.places()["bodies"] == (1, 0)), served.places()
    writer.write(sent[3:])
    assert b" 200 " in await reader.readline()
    assert await until(served.empty), served.places()


async def test_a_refusal_lists_a_few_names_and_says_how_many_more(world: World) -> None:  # noqa: F811
    # More than ``namesPerObject`` names in the object of a request without entries is one error of its own.
    for method, path, sent in (("POST", "/items", 500), ("PUT", "/schema", 200)):
        answer = await world.send(method, path, body={f"z{n}": 0 for n in range(sent)})
        error = answer.json()["detail"]
        assert len(error["fieldErrors"]) == 10, error
        assert f"{sent - 10} more" in error["message"], error


def test_every_list_of_a_request_stops_at_its_first_wrong_item() -> None:
    """Else one body makes an error object for each of its items. Every model a request can reach is looked at,
    whatever it derives from; an object with names of the sender's cannot stop early, and is counted before."""
    #: Counted by ``entries._over_a_count``.
    counted = {"Attributes.values"}
    seen: set[type] = set()
    todo = [contract.SchemaRequest, contract.StatusRequest, contract.UploadIdsRequest, contract.SettingsRequest,
            contract.ReadersRequest, contract.ExplainRequest, contract.ConfirmHeldEmailRequest,
            contract.ReopenRequest, contract.RevokeAndCloseRequest,
            *(model for envelope, _, entry in contract.BATCHES.values() for model in (envelope, entry))]
    loose: list[str] = []

    def walk(annotation: object, metadata: list, where: str) -> None:
        if get_origin(annotation) is Annotated:
            inner, *more = get_args(annotation)
            walk(inner, [*metadata, *more], where)
            return
        origin = get_origin(annotation)
        flat = [one for item in metadata for one in (item, *getattr(item, "metadata", ()))]
        if origin is list and get_args(annotation)[0] is not Any and not any(
            getattr(one, "fail_fast", False) for one in flat
        ):
            loose.append(where)
        if origin is dict and where not in counted:
            loose.append(where)
        if isinstance(annotation, type) and (issubclass(annotation, BaseModel) or is_typeddict(annotation)):
            todo.append(annotation)
        # What a field says of an optional list is said of the list.
        passed = metadata if origin in (Union, UnionType) else []
        for arg in get_args(annotation):
            walk(arg, passed, where)

    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        if is_typeddict(model):
            for name, hint in get_type_hints(model, include_extras=True).items():
                walk(hint, [], f"{model.__name__}.{name}")
            continue
        for name, field in model.model_fields.items():
            walk(field.annotation, list(field.metadata), f"{model.__name__}.{name}")
    assert len(seen) > 30, seen
    assert not loose, loose


@pytest.mark.parametrize(("field", "entry"), [
    ("attributes.values", {"attributes": {"schemaVersion": 1, "values": {f"a{n}": None for n in range(100_000)}}}),
    ("content", {"content": {f"a{n}": None for n in range(100_000)}}),
    ("access", {"access": {f"a{n}": None for n in range(100_000)}}),
    ("content.blocks.blocks.0", {"content": {"blocks": {"blocks": [{f"a{n}": None for n in range(100_000)}]}}}),
    ("people.0", {"people": [{f"a{n}": None for n in range(257)}]}),
    ("attributes.values.a", {"attributes": {"schemaVersion": 1, "values": {"a": [None] * 100_000}}}),
    ("content.blocks.blocks", {"content": {"blocks": {"blocks": [{}] * 100_001}}}),
    ("content.blocks.block_groups", {"content": {"blocks": {"block_groups": [{}] * 20_001}}}),
], ids=["attributes", "content", "access", "one-block", "person", "values", "blocks", "groups"])
async def test_what_is_over_a_count_is_refused_before_the_model_with_one_error(
    world: World, monkeypatch: pytest.MonkeyPatch, field: str, entry: dict,  # noqa: F811
) -> None:
    asked: list[object] = []
    monkeypatch.setattr(contract.ItemEntry, "model_validate_json", asked.append)
    body = (await world.post("/items", {"items": [{**NOTE, **entry}]})).json()
    error = body["results"][0]["error"]
    assert error["code"] == "invalid_entry", body
    assert [one["field"] for one in error["fieldErrors"]] == [field], error
    assert not asked


async def test_an_object_with_too_many_names_refuses_a_request_without_entries(
    world: World, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    asked: list[object] = []
    monkeypatch.setattr(contract.StatusRequest, "model_validate", asked.append)
    most = contract.LIMITS["namesPerObject"]
    response = await world.post("/status", {"items": [{f"a{n}": None for n in range(most + 1)}]})
    detail = response.json()["detail"]
    assert (response.status_code, detail["reasonCode"]) == (400, "invalid_request"), detail
    assert [one["field"] for one in detail["fieldErrors"]] == ["items.0"], detail
    assert not asked


def test_no_object_of_a_request_needs_more_names_than_the_limit() -> None:
    """Every model a request can reach has fewer fields; the one object with names of the sender's is at the limit."""
    most = contract.LIMITS["namesPerObject"]
    assert contract.MAX_PROPERTIES <= most
    todo = [model for envelope, _, entry in contract.BATCHES.values() for model in (envelope, entry)]
    todo += [contract.SchemaRequest, contract.StatusRequest, contract.SettingsRequest, contract.ReadersRequest]
    seen: set[type] = set()
    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        hints = get_type_hints(model, include_extras=True) if is_typeddict(model) else {
            name: field.annotation for name, field in model.model_fields.items()
        }
        assert len(hints) <= most, model
        stack = list(hints.values())
        while stack:
            one = stack.pop()
            if isinstance(one, type) and (issubclass(one, BaseModel) or is_typeddict(one)):
                todo.append(one)
            stack.extend(get_args(one))
    assert len(seen) > 30, seen


@pytest.mark.parametrize(("method", "path"), [(m, p) for m, p, _, _ in HEAVY])
async def test_a_body_of_ids_or_a_schema_is_at_most_one_megabyte(
    world: World, method: str, path: str,  # noqa: F811
) -> None:
    answer = await world.send(method, path, content=b" " * (contract.LIMITS["urgentRequestBytes"] + 1))
    assert answer.status_code == 413, answer.text
    assert answer.json()["detail"]["details"]["limit"] == "urgentRequestBytes"


async def test_unknown_names_inside_a_schema_are_refused_before_the_model(
    world: World, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    asked: list[object] = []
    monkeypatch.setattr(contract.SchemaRequest, "model_validate", asked.append)
    one = {"name": "a", "type": "ENUM", "displayLabel": "A", "enumValues": [{"value": "x", "label": "X", "no": 1}]}
    answer = await world.send("PUT", "/schema", body={"properties": [one, {**one, "name": "b", "odd": 1}]})
    assert answer.status_code == 400, answer.text
    assert [f["field"] for f in answer.json()["detail"]["fieldErrors"]] == [
        "properties.0.enumValues.0.no", "properties.1.enumValues.0.no", "properties.1.odd"]
    assert not asked



@pytest.mark.parametrize("body", [
    {"properties": [{"enumValues": [{}] * 256}] * 256},
    {"properties": [{"aliases": [1] * 10}] * 256},
], ids=["options", "aliases"])
async def test_a_schema_that_is_wrong_everywhere_makes_a_few_errors(
    world: World, monkeypatch: pytest.MonkeyPatch, body: dict,  # noqa: F811
) -> None:
    """The errors are built all at once and hold the interpreter, whatever thread asks for them."""
    made: list[int] = []
    check = contract.SchemaRequest.model_validate

    def counted(value: object) -> object:
        try:
            return check(value)
        except ValidationError as e:
            made.append(e.error_count())
            raise

    monkeypatch.setattr(contract.SchemaRequest, "model_validate", counted)
    answer = await world.send("PUT", "/schema", body=body)
    assert answer.status_code == 400, answer.text
    assert made and made[0] < 20, made



async def test_an_urgent_request_keeps_its_place_while_its_body_is_still_read() -> None:
    state = entrance.Process()
    finish = threading.Event()

    async def decode(body: bytes, what: str, *, now_ms: int) -> None:
        await asyncio.to_thread(finish.wait, 5)

    async def request() -> None:
        async with state.places.take("o1", "s1", urgent=True) as work:
            await entrance.decoded(state, IngestContext("o1", "s1", "u", "c", "r"), b"{}", "/delete", 5,
                                  urgent=True, work=work)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(entrance, "decode_push", decode)
        task = asyncio.ensure_future(request())
        assert await until(lambda: len(state.places._rule._held) == 1)
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert len(state.places._rule._held) == 1, "the place was given back while the thread still ran"
        finish.set()
        assert await until(lambda: not state.places._rule._held)


@pytest.mark.parametrize(("route", "listed", "extra"), [
    ("/containers", "containers", {"name": "n"}), ("/items", "items", {}),
])
async def test_a_parent_sent_last_is_looked_at_first_so_that_every_send_gets_further(
    world: World, monkeypatch: pytest.MonkeyPatch, route: str, listed: str, extra: dict,  # noqa: F811
) -> None:
    """The time ends after one entry: the request is sent again, with what was not saved, until nothing is left."""
    from tests.unit.connectors.sources.custom_source.test_router import ACCESS

    monkeypatch.setattr(entries, "DECODE_SECONDS", -1)
    costly = {} if extra else {"content": {"mimeType": "text/html", "text": TAGS}}
    one = {**(extra or {k: v for k, v in NOTE.items() if k not in ("content", "id")}), "version": 1, "access": ACCESS}
    left = [{**one, **costly, "id": "grandchild", "parent": "child"}, {**one, **costly, "id": "child", "parent": "top"},
            {**one, "id": "top"}]
    saved: list[str] = []
    while left:
        body = (await world.post(route, {listed: left})).json()
        late = [r["id"] for r in body["results"] if "error" in r]
        assert all(r["error"]["code"] == "not_processed" for r in body["results"] if "error" in r), body
        assert len(late) < len(left), "a send saved nothing"
        saved += [entry["id"] for entry in left if entry["id"] not in late]
        left = [entry for entry in left if entry["id"] in late]
    assert saved == ["top", "child", "grandchild"]


@pytest.mark.parametrize("parents", [("b", "a"), ("a", None)], ids=["a ring", "itself"])
async def test_parents_that_go_round_are_all_looked_at(world: World, parents: tuple) -> None:  # noqa: F811
    from tests.unit.connectors.sources.custom_source.test_router import ACCESS

    one = {"name": "n", "version": 1, "access": ACCESS}
    answer = await world.post("/containers", {"containers": [
        {**one, "id": name, **({"parent": parent} if parent else {})} for name, parent in zip("ab", parents)]})
    assert answer.status_code == 200, answer.text
    assert [r["id"] for r in answer.json()["results"]] == ["a", "b"]
