"""The direct SDK transports skip LangChain callbacks. A model carrying a callback that
must see every call (one that records token usage, say) still takes the direct arm under
`PIPESHUB_AGENT_TRANSPORT=direct`, its transport firing those callbacks (`spend_callbacks.py`)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.agents.agent_loop.direct_transport import meters_spend_through_callbacks


class _Stub:
    def __init__(self, **attrs) -> None:
        for k, v in attrs.items():
            setattr(self, k, v)


class _Metering:
    meters_model_spend = True


class _Tracing:
    """Any other callback, e.g. a tracer."""


def _openai(callbacks: object = None) -> _Stub:
    return type("ChatOpenAI", (_Stub,), {})(
        openai_api_key=SecretStr("sk-x"), model_name="gpt-5.6-luna", temperature=1.0,
        reasoning=None, use_responses_api=False, request_timeout=60.0, callbacks=callbacks,
    )


class _Manager:
    def __init__(self, handlers: list) -> None:
        self.handlers = handlers


@pytest.mark.parametrize(
    ("callbacks", "metered"),
    [(None, False), ([], False), ([_Tracing()], False), ([_Tracing(), _Metering()], True), (_Manager([_Metering()]), True)],
    ids=["none", "empty", "tracer", "metering-list", "metering-manager"],
)
def test_a_model_is_metered_only_when_a_callback_says_so(callbacks: object, *, metered: bool) -> None:
    assert meters_spend_through_callbacks(_openai(callbacks)) is metered


@pytest.mark.parametrize("callbacks", [[_Metering()], [_Tracing()]], ids=["metered", "traced"])
def test_the_harness_takes_the_direct_arm_for_any_model(monkeypatch: pytest.MonkeyPatch, callbacks: list) -> None:
    from app.harness.assembly import model as harness_model

    monkeypatch.setenv("PIPESHUB_AGENT_TRANSPORT", "direct")
    built: list = []

    class _LangChain:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            built.append("langchain")

    monkeypatch.setattr("app.agents.agent_loop.langchain_transport.LangChainTransport", _LangChain)
    monkeypatch.setattr("app.agents.agent_loop.prompt_cache.cache_strategy_for", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "app.agents.agent_loop.direct_transport.build_direct_transport",
        lambda *_a, **_k: type("_Direct", (), {"keep_provider_state": lambda self: None})(),
    )
    monkeypatch.setattr("app.agents.agent_loop.output_cap_transport.with_output_cap", lambda t, *_a, **_k: t)
    monkeypatch.setattr("app.agents.agent_loop.image_guard.with_image_cap", lambda t, *_a, **_k: t)

    _transport, name = harness_model.build_transport(_openai(callbacks), model_name="gpt-5.6-luna", model_key="k")

    assert name == "direct"
    assert built == []


@pytest.mark.parametrize(("callbacks", "wrapped"), [([_Metering()], True), ([_Tracing()], False)])
def test_a_metered_models_direct_transport_fires_its_spend_callbacks(
    monkeypatch: pytest.MonkeyPatch, callbacks: list, *, wrapped: bool,
) -> None:
    from app.agents.agent_loop import direct_transport
    from app.agents.agent_loop.spend_callbacks import SpendCallbacksTransport

    sdk = object()
    monkeypatch.setattr(direct_transport, "_sdk_transport", lambda *_a, **_k: sdk)

    transport = direct_transport.build_direct_transport(_openai(callbacks), model_name="gpt-5.6-luna")

    assert isinstance(transport, SpendCallbacksTransport) is wrapped
    assert (transport is sdk) is not wrapped


def test_no_direct_path_is_still_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.agent_loop import direct_transport

    monkeypatch.setattr(direct_transport, "_sdk_transport", lambda *_a, **_k: None)

    assert direct_transport.build_direct_transport(_openai([_Metering()])) is None
