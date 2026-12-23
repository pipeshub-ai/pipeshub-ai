"""A query worker runs a set number of chat turns at once; the rest wait, in order, before they read anything."""
import asyncio

import pytest

from app.api.middlewares import turn_gate
from app.api.middlewares.turn_gate import TurnGate


class _App:
    def __init__(self) -> None:
        self.running, self.most, self.order = 0, 0, []
        self.go = asyncio.Event()

    async def __call__(self, scope, receive, send) -> None:
        self.running += 1
        self.most = max(self.most, self.running)
        self.order.append(scope["n"])
        try:
            await self.go.wait()
            if scope.get("fail"):
                raise RuntimeError("the turn failed")
        finally:
            self.running -= 1


def _turn(gate, n, path="/api/v1/chat/stream", method="POST", sent=None, **extra) -> asyncio.Task:
    async def send(m) -> None:
        (sent if sent is not None else []).append(m)

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}
    return asyncio.create_task(gate({"type": "http", "method": method, "path": path, "n": n, **extra}, receive, send))


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_turns_over_the_limit_wait_in_order_and_a_failed_turn_gives_its_place_back() -> None:
    app = _App()
    gate = TurnGate(app, limit=2)
    tasks = [_turn(gate, n, path=p, fail=n == 0) for n, p in enumerate(["/api/v1/chat", "/api/v1/agent/a1/chat/stream", "/api/v1/agent/a1/chat", "/api/v1/chat/stream"])]
    await _settle()
    assert app.order == [0, 1]
    app.go.set()
    assert [type(r) for r in await asyncio.gather(*tasks, return_exceptions=True)] == [RuntimeError, type(None), type(None), type(None)]
    assert app.order == [0, 1, 2, 3] and app.most == 2


@pytest.mark.parametrize(("path", "method"), [("/api/v1/chat/cancel", "POST"), ("/api/v1/chat/attachments/upload", "POST"), ("/api/v1/search", "POST"), ("/api/v1/chat", "GET")])
async def test_what_is_not_a_turn_does_not_wait(path, method) -> None:
    app = _App()
    gate = TurnGate(app, limit=1)
    first, other = _turn(gate, 0), _turn(gate, 1, path=path, method=method)
    await _settle()
    assert app.order == [0, 1]
    app.go.set()
    await asyncio.gather(first, other)


async def test_a_turn_that_waited_too_long_is_told_to_try_again() -> None:
    app, sent = _App(), []
    gate = TurnGate(app, limit=1, max_wait=0.01)
    first, late = _turn(gate, 0), _turn(gate, 1, sent=sent)
    await late
    # the same sentence is on Node's list of texts a reader may see (reader-friendly.ts): change both
    assert b"PipesHub is answering a lot of questions right now. Please try again in a minute." in sent[1]["body"]
    assert sent[0]["status"] == 503 and (b"retry-after", b"30") in sent[0]["headers"] and app.order == [0]
    app.go.set()
    await first


def test_a_turn_is_let_in_while_its_signed_header_is_still_valid() -> None:
    assert turn_gate.MAX_WAIT_SECONDS < 60      # RESOLVED_TURN_TTL_S, resolved-turn.ts


@pytest.mark.parametrize(("raw", "want"), [("", 40), ("0", 0), ("12", 12)])
def test_the_limit_is_the_setting(monkeypatch, raw, want) -> None:
    monkeypatch.setenv(turn_gate.TURNS_ENV, raw)
    assert turn_gate.turns_per_worker() == want


def test_a_setting_that_is_no_number_is_refused(monkeypatch) -> None:
    monkeypatch.setenv(turn_gate.TURNS_ENV, "many")
    with pytest.raises(ValueError, match=turn_gate.TURNS_ENV):
        turn_gate.turns_per_worker()


async def test_the_connection_of_a_turn_is_closed_with_it_and_others_are_kept() -> None:
    async def app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-a", b"1")]})
        await send({"type": "http.response.body", "body": b""})

    turn, other = [], []
    gate = TurnGate(app, limit=1)
    await _turn(gate, 0, sent=turn)
    await _turn(gate, 1, path="/api/v1/search", sent=other)
    assert turn[0]["headers"] == [(b"x-a", b"1"), (b"connection", b"close")] and len(turn) == 2
    assert other[0]["headers"] == [(b"x-a", b"1")]
