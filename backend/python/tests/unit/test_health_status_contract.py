"""The /health contract the Node readiness route relies on.

`GET /api/v1/health/ready` counts a local service as up when its /health answers a 2xx whose `status` is
`healthy` or `degraded` (`SERVING_STATUSES` in
backend/nodejs/apps/src/modules/tokens_manager/routes/health-ready.route.ts). A service that answered a 2xx with
any other status would keep its pod not ready forever, so each service the route waits for (query, connectors,
indexing, Knowledge Hub read) must answer a 2xx only with one of those two, and must not answer one of those two
with anything but a 2xx. A new status word fails here: add it to the Node list too, or answer it with a 5xx.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NoReturn
from unittest.mock import MagicMock, patch

import pytest
from fastapi.responses import JSONResponse

import app.connectors_main as connectors_main
import app.indexing_main as indexing_main
import app.kh_read_main as kh_read_main
import app.query_main as query_main
from app.services.messaging.worker_loop import WorkerLoop

if TYPE_CHECKING:
    from types import ModuleType

SERVING = {"healthy", "degraded"}
NOT_SERVING = {"fail", "unhealthy"}
READY_ROUTE = Path(__file__).resolve().parents[3] / "nodejs/apps/src/modules/tokens_manager/routes/health-ready.route.ts"

SERVICES: dict[str, ModuleType] = {
    "query": query_main,
    "connectors": connectors_main,
    "indexing": indexing_main,
    "kh_read": kh_read_main,
}


def _is_2xx(code: int) -> bool:
    return 200 <= code < 300


def _assert_keeps_the_contract(response: JSONResponse) -> str:
    status = json.loads(bytes(response.body))["status"]
    assert _is_2xx(response.status_code) == (status in SERVING), (response.status_code, status)
    return status


def test_node_counts_the_same_statuses_as_up() -> None:
    match = re.search(r"SERVING_STATUSES[^=]*=\s*\[([^\]]*)\]", READY_ROUTE.read_text())
    assert match, f"SERVING_STATUSES not found in {READY_ROUTE}"
    assert set(re.findall(r"'([^']*)'", match.group(1))) == SERVING


class _Response(NamedTuple):
    where: str
    status_code: int | None  # None when the code is computed
    words: frozenset[str]


def _responses(source: str, filename: str, first_line: int) -> list[_Response]:
    """Every JSONResponse a /health handler returns, read from its source. Fails closed.

    The status words are read only from forms this check can follow: a dict literal with constant keys, a local
    name bound only to such literals and changed only through `name["key"] = …`, and a status that is a string
    literal, a conditional of literals, or a local name bound only to those. Anything else (`dict(…)`, a helper,
    `.update`, `.setdefault`, a computed key, a module constant, an attribute, an f-string) fails with its line, so a
    new status word cannot slip past in a form the check does not read.
    """
    tree = ast.parse(textwrap.dedent(source))
    (handler,) = [node for node in tree.body if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))]
    parents = {child: node for node in ast.walk(handler) for child in ast.iter_child_nodes(node)}

    def refuse(node: ast.AST, why: str) -> NoReturn:
        raise AssertionError(
            f"{filename}:{first_line + getattr(node, 'lineno', 1) - 1}: {why}; the /health contract check reads "
            "only literal status words in a dict literal (or a local bound to one), so write it that way"
        )

    bindings: dict[str, list[ast.AST]] = {}
    for node in ast.walk(handler):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(node.value)
                else:
                    for name in ast.walk(target):
                        if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                            bindings.setdefault(name.id, []).append(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bindings.setdefault(node.target.id, []).append(node.value if node.value is not None else node)
        elif isinstance(node, ast.NamedExpr):
            bindings.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, (ast.AugAssign, ast.For, ast.AsyncFor, ast.comprehension, ast.withitem)):
            target = node.optional_vars if isinstance(node, ast.withitem) else node.target
            for name in ast.walk(target) if target is not None else ():
                if isinstance(name, ast.Name):
                    bindings.setdefault(name.id, []).append(node)

    def words_of(expr: ast.AST) -> set[str]:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if isinstance(expr, ast.IfExp):
            return words_of(expr.body) | words_of(expr.orelse)
        if isinstance(expr, ast.Name) and expr.id in bindings:
            return set().union(*(words_of(value) for value in bindings[expr.id]))
        refuse(expr, f"status from `{ast.unparse(expr) if isinstance(expr, ast.expr) else type(expr).__name__}`")

    def dict_words(node: ast.Dict) -> set[str]:
        words: set[str] = set()
        for key, value in zip(node.keys, node.values):
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                refuse(node, f"content key `{ast.unparse(key) if key is not None else '**'}` is not a string literal")
            if key.value == "status":
                words |= words_of(value)
        return words

    def content_words(expr: ast.AST) -> set[str]:
        if isinstance(expr, ast.Dict):
            return dict_words(expr)
        if not (isinstance(expr, ast.Name) and expr.id in bindings):
            refuse(expr, f"content from `{ast.unparse(expr)}`")
        words: set[str] = set()
        for value in bindings[expr.id]:
            if not isinstance(value, ast.Dict):
                refuse(value, f"`{expr.id}` bound to something other than a dict literal")
            words |= dict_words(value)
        for use in ast.walk(handler):
            if not (isinstance(use, ast.Name) and use.id == expr.id and isinstance(use.ctx, ast.Load)):
                continue
            parent = parents[use]
            if isinstance(parent, ast.keyword) and parent.arg == "content":
                continue
            if not (isinstance(parent, ast.Subscript) and parent.value is use):
                refuse(use, f"`{expr.id}` used as `{ast.unparse(parent)}`, which can change it unseen")
            key = parent.slice
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                refuse(parent, f"`{ast.unparse(parent)}` has a key that is not a string literal")
            if isinstance(parent.ctx, ast.Del) and key.value == "status":
                refuse(parent, f"`{ast.unparse(parent)}` deletes the status")
            if isinstance(parent.ctx, ast.Store) and key.value == "status":
                assign = parents[parent]
                if not isinstance(assign, ast.Assign):
                    refuse(parent, f"`{ast.unparse(parent)}` changed by `{type(assign).__name__}`")
                words |= words_of(assign.value)
        return words

    responses: list[_Response] = []
    for node in ast.walk(handler):
        if isinstance(node, ast.Return) and not (
            isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == "JSONResponse"
        ):
            refuse(node, "returns something other than `JSONResponse(...)`")
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "JSONResponse"):
            continue
        kwargs = {keyword.arg: keyword.value for keyword in node.keywords}
        if node.args or set(kwargs) != {"status_code", "content"}:
            refuse(node, "JSONResponse without exactly `status_code=` and `content=` keywords")
        code = kwargs["status_code"]
        literal_code = code.value if isinstance(code, ast.Constant) and isinstance(code.value, int) else None
        words = content_words(kwargs["content"])
        if not words:
            refuse(node, "a response without a status")
        responses.append(_Response(f"{filename}:{first_line + node.lineno - 1}", literal_code, frozenset(words)))
    return responses


def _service_responses(module: ModuleType) -> list[_Response]:
    lines, first_line = inspect.getsourcelines(module.health_check)
    return _responses("".join(lines), inspect.getsourcefile(module.health_check) or module.__name__, first_line)


@pytest.mark.parametrize("name", SERVICES)
def test_each_service_answers_only_known_status_words(name: str) -> None:
    words = set().union(*(response.words for response in _service_responses(SERVICES[name])))
    assert words & SERVING, f"{name} /health never answers that it is up"
    assert words <= SERVING | NOT_SERVING, (
        f"{name} /health answers {sorted(words - SERVING - NOT_SERVING)}: the Node readiness route counts only "
        f"{sorted(SERVING)} as up, so answer a new word with a 5xx or add it to SERVING_STATUSES there"
    )


@pytest.mark.parametrize("name", SERVICES)
def test_a_literal_status_code_matches_its_status_words(name: str) -> None:
    for response in _service_responses(SERVICES[name]):
        if response.status_code is None:
            continue
        if _is_2xx(response.status_code):
            assert response.words <= SERVING, response
        else:
            assert not response.words & SERVING, response


_HEAD = "async def health_check(request):\n"
_WARMING = "    if request.app.state.warming:\n"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_WARMING + '        return JSONResponse(status_code=200, content=dict(status="warming"))\n', id="dict-call"),
        pytest.param(_WARMING + "        return JSONResponse(status_code=200, content=_warming_body())\n", id="helper"),
        pytest.param(
            '    content = {"status": "healthy"}\n' + _WARMING + '        content.update(status="warming")\n'
            "    return JSONResponse(status_code=200, content=content)\n",
            id="update",
        ),
        pytest.param(
            '    content = {"status": "healthy"}\n' + _WARMING + '        content.pop("status")\n'
            '        content.setdefault("status", "warming")\n    return JSONResponse(status_code=200, content=content)\n',
            id="setdefault",
        ),
        pytest.param(_WARMING + '        return JSONResponse(status_code=200, content={STATUS: "warming"})\n', id="constant-key"),
        pytest.param(_WARMING + "        return JSONResponse(status_code=200, content={**WARMING_BODY})\n", id="unpacked"),
        pytest.param(_WARMING + '        return JSONResponse(status_code=200, content={"status": WARMING})\n', id="module-constant"),
        pytest.param(_WARMING + '        return JSONResponse(status_code=200, content={"status": request.app.state.word})\n', id="attribute"),
        pytest.param(_WARMING + '        return JSONResponse(status_code=200, content={"status": f"warm{1}"})\n', id="f-string"),
        pytest.param(
            '    content = {"status": "healthy"}\n' + _WARMING + "        content[KEY] = \"warming\"\n"
            "    return JSONResponse(status_code=200, content=content)\n",
            id="computed-subscript",
        ),
        pytest.param(
            '    content = {"status": "healthy"}\n' + _WARMING + "        tweak(content)\n"
            "    return JSONResponse(status_code=200, content=content)\n",
            id="passed-to-a-call",
        ),
        pytest.param(
            '    content = {"status": "healthy"}\n' + _WARMING + '        del content["status"]\n'
            "    return JSONResponse(status_code=200, content=content)\n",
            id="deleted-status",
        ),
        pytest.param(_WARMING + '        return {"status": "warming"}\n', id="bare-dict-return"),
        pytest.param(_WARMING + '        return JSONResponse({"status": "warming"}, 200)\n', id="positional"),
    ],
)
def test_the_reader_fails_closed_naming_the_line(body: str) -> None:
    source = _HEAD + body + '    return JSONResponse(status_code=200, content={"status": "healthy"})\n'
    with pytest.raises(AssertionError, match=r"^handler\.py:(2|3|4|5): "):
        _responses(source, "handler.py", 1)


def test_the_reader_still_follows_the_forms_it_reads() -> None:
    source = (
        _HEAD
        + '    content: dict = {"status": "healthy", "timestamp": 1}\n'
        + '    overall = "fail" if request.down else ("degraded" if request.partly else "healthy")\n'
        + _WARMING
        + '        content["status"] = "unhealthy"\n'
        + '        return JSONResponse(status_code=503, content={"status": overall})\n'
        + "    return JSONResponse(status_code=200 if request.ok else 503, content=content)\n"
    )
    assert sorted(_responses(source, "handler.py", 1)) == [
        _Response("handler.py:6", 503, frozenset({"fail", "degraded", "healthy"})),
        _Response("handler.py:7", None, frozenset({"healthy", "unhealthy"})),
    ]


def _sync_consumers(**running: bool) -> list:
    return [(name, MagicMock(is_running=MagicMock(return_value=up))) for name, up in running.items()]


def _indexing_request() -> MagicMock:
    request = MagicMock()
    del request.app.state.governor
    del request.app.state.pipeline_runtime
    del request.app.state.cell_claim
    return request


def _indexing_container(failure: BaseException | None) -> MagicMock:
    worker = MagicMock(spec=WorkerLoop)
    worker.failure = failure
    container = MagicMock()
    container.worker_loop = worker
    container.kafka_consumers = []
    return container


Scenario = Callable[[pytest.MonkeyPatch], Awaitable[JSONResponse]]


async def _query_up(_: pytest.MonkeyPatch) -> JSONResponse:
    return await query_main.health_check()


async def _query_raises(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(query_main, "get_epoch_timestamp_in_ms", MagicMock(side_effect=[RuntimeError("x"), 1]))
    return await query_main.health_check()


async def _connectors_all_running(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(connectors_main, "_started_consumers", _sync_consumers(entity=True, sync=True, code_graph=True))
    return await connectors_main.health_check()


async def _connectors_optional_down(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(connectors_main, "_started_consumers", _sync_consumers(entity=True, sync=True, code_graph=False))
    return await connectors_main.health_check()


async def _connectors_required_down(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(connectors_main, "_started_consumers", _sync_consumers(entity=True, sync=False, code_graph=True))
    return await connectors_main.health_check()


async def _connectors_failed_to_start(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(connectors_main.app.state, "startup_error", "start failed", raising=False)
    return await connectors_main.health_check()


async def _connectors_raises(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(connectors_main, "component_health", MagicMock(side_effect=RuntimeError("x")))
    return await connectors_main.health_check()


async def _indexing_up(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(indexing_main, "container", _indexing_container(None))
    return await indexing_main.health_check(_indexing_request())


async def _indexing_worker_failed(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(indexing_main, "container", _indexing_container(SystemExit(1)))
    return await indexing_main.health_check(_indexing_request())


async def _indexing_raises(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(indexing_main, "container", _indexing_container(None))
    monkeypatch.setattr(indexing_main, "get_epoch_timestamp_in_ms", MagicMock(side_effect=[RuntimeError("x"), 1]))
    return await indexing_main.health_check(_indexing_request())


async def _kh_read_graph_open(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(kh_read_main.app.state, "graph_provider", object(), raising=False)
    return await kh_read_main.health_check()


async def _kh_read_graph_not_open(monkeypatch: pytest.MonkeyPatch) -> JSONResponse:
    monkeypatch.setattr(kh_read_main.app.state, "graph_provider", None, raising=False)
    return await kh_read_main.health_check()


@pytest.mark.parametrize(
    "scenario, expected",
    [
        (_query_up, (200, "healthy")),
        (_query_raises, (500, "unhealthy")),
        (_connectors_all_running, (200, "healthy")),
        (_connectors_optional_down, (200, "degraded")),
        (_connectors_required_down, (503, "fail")),
        (_connectors_failed_to_start, (503, "fail")),
        (_connectors_raises, (500, "fail")),
        (_indexing_up, (200, "healthy")),
        (_indexing_worker_failed, (503, "unhealthy")),
        (_indexing_raises, (500, "unhealthy")),
        (_kh_read_graph_open, (200, "healthy")),
        (_kh_read_graph_not_open, (503, "fail")),
    ],
    ids=lambda value: value.__name__.lstrip("_") if callable(value) else None,
)
async def test_each_state_answers_a_2xx_only_when_it_serves(
    scenario: Scenario, expected: tuple[int, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with patch.object(connectors_main, "_component_status", {}):
        response = await scenario(monkeypatch)
    status = _assert_keeps_the_contract(response)
    assert (response.status_code, status) == expected
