"""A transport shared across runs (the model gateway keeps one per configured model) opens each request's system
prompt with the salt of the call it is sending (``CallOptions.cache_salt``), not one fixed when it was built: two
people's calls through one transport share no cacheable prefix."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from harness_core.gateway.model_gateway import ModelGateway
from harness_core.logs import HarnessLog
from harness_core.models.call_options import CallOptions, call_options
from harness_core.models.transports.anthropic import AnthropicTransport
from harness_core.models.transports.openai import OpenAITransport
from harness_core.models.transports.prompt_cache import OpenAICachePlan

BUILT = "<cache-scope id=built/>\n"
ALICE = "<cache-scope id=alice/>\n"
BOB = "<cache-scope id=bob/>\n"


def _anthropic_first(transport: AnthropicTransport) -> str:
    blocks = transport._build_system_kwargs(None, ["Stable instructions.", "Record text."])
    assert blocks
    return blocks[0]["text"]


def _openai_first(transport: OpenAITransport) -> str:
    system = transport._format_messages([], None, ["Stable instructions.", "Record text."])[0]["content"]
    return system if isinstance(system, str) else system[0]["text"]


def _gemini_first() -> Any:  # noqa: ANN401
    pytest.importorskip("google.genai")
    from harness_core.models.transports.gemini import GeminiTransport

    return GeminiTransport(api_key="x", model="gemini-3-flash", cache_salt=BUILT)


class TestTransportsTakeTheCallsSalt:
    def test_anthropic(self) -> None:
        transport = AnthropicTransport(api_key="x", model="claude-sonnet-4-5", cache_salt=BUILT)
        assert _anthropic_first(transport).startswith(BUILT)
        with call_options(CallOptions(cache_salt=ALICE)):
            alice = _anthropic_first(transport)
        with call_options(CallOptions(cache_salt=BOB)):
            bob = _anthropic_first(transport)
        assert alice.startswith(ALICE) and bob.startswith(BOB)
        assert BUILT not in alice + bob

    def test_anthropic_built_with_no_salt(self) -> None:
        # The gateway's Anthropic, Bedrock and Vertex transports are built with none.
        transport = AnthropicTransport(api_key="x", model="claude-sonnet-4-5")
        with call_options(CallOptions(cache_salt=ALICE)):
            assert _anthropic_first(transport).startswith(ALICE)

    def test_openai(self) -> None:
        transport = OpenAITransport(api_key="x", model="gpt-5.6", cache_plan=OpenAICachePlan(salt=BUILT))
        assert _openai_first(transport).startswith(BUILT)
        with call_options(CallOptions(cache_salt=ALICE)):
            assert _openai_first(transport).startswith(ALICE)
        with call_options(CallOptions(cache_salt=BOB)):
            assert _openai_first(transport).startswith(BOB)

    def test_gemini(self) -> None:
        transport = _gemini_first()
        assert transport._build_config(None, None, ["Stable."]).system_instruction.startswith(BUILT)
        with call_options(CallOptions(cache_salt=ALICE)):
            assert transport._build_config(None, None, ["Stable."]).system_instruction.startswith(ALICE)

    def test_no_call_salt_keeps_the_built_one(self) -> None:
        # Negative control: a call that names no salt (a loop run's own transport) keeps the one it was built with.
        transport = AnthropicTransport(api_key="x", model="claude-sonnet-4-5", cache_salt=BUILT)
        with call_options(CallOptions(cache_key="k")):
            assert _anthropic_first(transport).startswith(BUILT)


class TestGatewaySaltsEachCallForItsRunsPerson:
    def _options(self, line: Any, actor: str | None, tenant: str = "org-1") -> CallOptions:  # noqa: ANN401
        gateway = ModelGateway.__new__(ModelGateway)
        gateway._cache_shards = 4
        gateway._cache_scope_line = line
        request = SimpleNamespace(parallel_tool_calls=None, cache_key=None, dropped=())
        subject = SimpleNamespace(tenant=tenant, run_key="run-1")
        grant = SimpleNamespace(actor=actor)
        return gateway._call_options(request, subject, grant, object(), HarnessLog.named("test"))  # type: ignore[arg-type]

    def test_the_salt_is_keyed_to_the_runs_org_and_actor(self) -> None:
        seen: list[tuple[str, str]] = []

        def line(org: str, principal: str) -> str:
            seen.append((org, principal))
            return f"<cache-scope id={org}:{principal}/>\n"

        alice = self._options(line, "user-a")
        bob = self._options(line, "user-b")
        other_org = self._options(line, "user-a", tenant="org-2")
        assert alice.cache_salt == "<cache-scope id=org-1:user-a/>\n"
        assert len({alice.cache_salt, bob.cache_salt, other_org.cache_salt}) == 3
        assert seen == [("org-1", "user-a"), ("org-1", "user-b"), ("org-2", "user-a")]

    def test_a_gateway_with_no_salt_source_sets_none(self) -> None:
        assert self._options(None, "user-a").cache_salt is None


class TestProductionGatewayLine:
    def test_keyed_to_org_and_person(self) -> None:
        from app.agents.agent_loop.prompt_cache import scope_salt
        from app.ai_mode import cache_params
        from app.model_gateway_main import provider_cache_scope_line
        from harness_core.models.transports.prompt_cache import CacheScope

        cache_params.reset_for_tests()  # the test deployment secret (tests/conftest.py)
        try:
            alice = provider_cache_scope_line("org-1", "user-a")
            assert alice == scope_salt(CacheScope("org-1", principal_id="user-a"))
            assert alice != provider_cache_scope_line("org-1", "user-b")
            assert alice != provider_cache_scope_line("org-2", "user-a")
        finally:
            cache_params.reset_for_tests()

    def test_without_the_secret_a_line_keyed_to_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.ai_mode import cache_params
        from app.model_gateway_main import provider_cache_scope_line

        cache_params.reset_for_tests()
        monkeypatch.setattr("app.utils.encryption.secret_key_ring.deployment_ring", lambda: None)
        monkeypatch.delenv("SECRET_KEY", raising=False)
        try:
            first, second = provider_cache_scope_line("org-1", "user-a"), provider_cache_scope_line("org-1", "user-a")
            assert first.startswith("<cache-scope id=") and first != second
        finally:
            cache_params.reset_for_tests()
