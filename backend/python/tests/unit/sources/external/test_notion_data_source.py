"""NotionDataSource: a request that raised answers its failure class, never the exception's text."""

import asyncio
import inspect
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.sources.client.notion.notion import NotionResponse
from app.sources.external.notion.notion import NotionDataSource
from app.utils.error_class import failure_reason

_SENTINELS = ("secret_abc123", "Alice", "alice.moreau@example.test")
_RAISED = "token secret_abc123 filter value Alice <alice.moreau@example.test>"


class _RaisingHttp:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}


    def get_base_url(self) -> str:
        return "https://api.notion.test/v1"

    async def execute(self, request: object) -> object:
        raise RuntimeError(_RAISED)


def _data_source() -> NotionDataSource:
    client = MagicMock()
    client.get_client.return_value.get_client.return_value = _RaisingHttp()
    return NotionDataSource(client)


def _requests() -> list[str]:
    return sorted(name for name, fn in inspect.getmembers(NotionDataSource, inspect.iscoroutinefunction)
                  if not name.startswith("_"))


def _argument(param: inspect.Parameter) -> Any:
    text = str(param.annotation)
    if "Dict" in text or "dict" in text:
        return {"k": "v"}
    if "List" in text or "list" in text:
        return [{"k": "v"}]
    if "bool" in text:
        return True
    if "int" in text:
        return 1
    if "bytes" in text:
        return b"x"
    return "x1"


def test_every_request_method_is_covered() -> None:
    assert len(_requests()) >= 30


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """``send_file_upload`` posts multipart through httpx itself, not the HTTP client: it must not reach the network."""
    from app.sources.external.notion import notion as data_source_module

    monkeypatch.setattr(data_source_module.httpx, "AsyncClient", MagicMock(side_effect=RuntimeError(_RAISED)))


@pytest.mark.parametrize("name", _requests())
def test_a_request_that_raised_answers_its_class_and_keeps_the_exception(name: str) -> None:
    method = getattr(_data_source(), name)
    kwargs = {
        p.name: _argument(p) for p in inspect.signature(method).parameters.values()
        if p.default is inspect.Parameter.empty and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)
    }
    response = asyncio.run(method(**kwargs))
    assert isinstance(response, NotionResponse) and not response.success
    assert response.error == failure_reason(RuntimeError(_RAISED))
    assert isinstance(response.exception, RuntimeError)
    shown = json.dumps(response.to_dict(), default=str) + repr(response)
    assert not any(v.lower() in shown.lower() for v in _SENTINELS)


def test_the_kept_exception_is_left_out_of_the_dict_and_json() -> None:
    response = NotionResponse(success=False, error="internal (RuntimeError)", exception=RuntimeError(_RAISED))
    assert "exception" not in response.to_dict()
    assert json.loads(response.to_json())["error"] == "internal (RuntimeError)"
    assert response.exception is not None
