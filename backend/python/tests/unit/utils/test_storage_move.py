"""post_move_tree: what a refused move raises, and that the answer's body (which quotes stored
paths, and so record names) never reaches the exception."""

import pytest

from app.utils.storage_move import MoveTreeError, MoveTreeSourceMissing, post_move_tree

BODY = '{"error":{"code":"STORAGE_NOT_FOUND","metadata":{"src":"org/PipesHub/records/c/[PP-682] Seat"}}}'


class _Resp:
    def __init__(self, status: int, body: str) -> None:
        self.status, self._body = status, body

    async def json(self, content_type: str | None = "application/json") -> object:
        import json
        return json.loads(self._body)

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Session:
    def __init__(self, resp: _Resp) -> None:
        self.resp, self.body = resp, None

    def post(self, url: str, *, json: dict, headers: dict) -> _Resp:
        self.body = json
        return self.resp


@pytest.mark.asyncio
async def test_a_404_raises_source_missing_without_the_body() -> None:
    with pytest.raises(MoveTreeSourceMissing) as caught:
        await post_move_tree(_Session(_Resp(404, BODY)), "http://node", {}, "a", "b", virtual_record_ids=["v"])
    assert (caught.value.status_code, caught.value.code) == (404, "STORAGE_NOT_FOUND")
    assert "PP-682" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, body", [(503, '{"error":{"code":"SERVICE_UNAVAILABLE"}}'), (502, "<html>bad gateway</html>")])
async def test_any_other_refusal_is_a_move_error_not_source_missing(status: int, body: str) -> None:
    with pytest.raises(MoveTreeError) as caught:
        await post_move_tree(_Session(_Resp(status, body)), "http://node", {}, "a", "b")
    assert not isinstance(caught.value, MoveTreeSourceMissing)
    assert caught.value.status_code == status
    assert "html" not in str(caught.value)


@pytest.mark.asyncio
async def test_a_move_that_worked_returns_the_answer() -> None:
    session = _Session(_Resp(200, '{"moved": 1}'))
    assert await post_move_tree(session, "http://node", {}, "a", "b", virtual_record_ids=["v"]) == {"moved": 1}
    assert session.body == {"oldPath": "a", "newPath": "b", "virtualRecordIds": ["v"]}
