"""The durable harness keys its provider prompt cache to the run's person (``run_cache_principal``).

Two people's runs on one model open their system prompts with different salts, the same person's runs with the same
one, and every harness transport builder passes the run's principal: the run's loop transport, its resolved model and
its helper models.
"""

from __future__ import annotations

import ast
import inspect
from types import SimpleNamespace
from typing import Any

from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI

from app.agents.agent_loop.langchain_transport import LangChainTransport
from app.harness.assembly import loop as harness_loop
from app.harness.assembly import model as harness_model


def _langchain(transport: Any) -> LangChainTransport:  # noqa: ANN401
    seen: set[int] = set()
    stack = [transport]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, LangChainTransport):
            return node
        if hasattr(node, "__dict__"):
            stack.extend(value for value in vars(node).values() if hasattr(value, "__dict__"))
    raise AssertionError("no LangChain transport inside")


def _first_line(llm: Any, actor: str) -> str:  # noqa: ANN401
    run = SimpleNamespace(actor_id=actor)
    transport, _ = harness_model.build_transport(
        llm, model_name="m", model_key="k", cache_scope=("org-1", "session-1"),
        cache_principal=harness_model.run_cache_principal(run),
    )
    system = _langchain(transport)._cache.system("STABLE", "VOLATILE")[0].content
    text = system if isinstance(system, str) else system[0]["text"]
    return text.split("\n", 1)[0]


def test_two_peoples_runs_get_different_salts() -> None:
    for llm in (ChatAnthropic(model="claude-sonnet-4-5", api_key="x"), ChatOpenAI(model="gpt-5.5", api_key="x")):
        a, b, a_again = _first_line(llm, "user-a"), _first_line(llm, "user-b"), _first_line(llm, "user-a")
        assert a.startswith("<cache-scope id=") and a != b and a == a_again


def test_every_harness_transport_builder_passes_the_runs_principal() -> None:
    for module in (harness_loop, harness_model):
        tree = ast.parse(inspect.getsource(module))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "build_transport"
        ]
        assert calls, module.__name__
        for call in calls:
            keywords = {k.arg: ast.unparse(k.value) for k in call.keywords}
            assert keywords.get("cache_principal") == "run_cache_principal(run)", (module.__name__, keywords)
