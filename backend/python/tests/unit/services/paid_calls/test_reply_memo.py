"""A response lost after core served a call costs no second provider call.

``RemotePaidCalls`` sends a call again when the connection resets, and treats a reset as "refused". When core did not store the
answer (a cut-off page, an empty page, an incomplete row batch) the repeat would pay the provider again. Core keeps each served
answer in Redis under the run, keyed by the purpose and the request, so a repeat is answered from it.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import fakeredis
import httpx
import pytest

from app.modules.parsers.excel.prompt_template import (
    KeyedRowDescription,
    KeyedRowDescriptions,
)
from app.services.paid_calls.interface import PageRef, TablePurpose, VlmMarkdown
from tests.unit.services.paid_calls.support import (
    Fabric,
    grant_context,
    make_world,
    remote_for,
)
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_remote_equivalence import (
    KEYS,
    results,
    variables,
)


class DropOnce(Fabric):
    """Answers, then resets the connection: the caller sees a failure of a call that core already served."""

    def __init__(self, hosts: dict[str, object], suffix: str) -> None:
        super().__init__(hosts)
        self.suffix = suffix
        self.dropped = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        if request.url.path.endswith(self.suffix) and not self.dropped:
            self.dropped += 1
            await response.aread()
            raise httpx.ReadError("connection reset after the server answered", request=request)
        return response


class Core:
    """Charges, then answers; ``cacheable`` False models an answer core does not store (a cut-off or an empty page)."""

    def __init__(self, cacheable: bool) -> None:
        self.cacheable = cacheable
        self.provider_calls = 0
        self.stored: set[int] = set()

    async def __call__(self, config_service: Any, logger: Any, *, org_id, image, media_type, page, charge) -> Any:  # noqa: ANN401
        if page.page_number in self.stored:
            return VlmMarkdown(page.page_number, "text")
        await charge(page.page_number)
        self.provider_calls += 1
        if self.cacheable:
            self.stored.add(page.page_number)
            return VlmMarkdown(page.page_number, "text")
        return VlmMarkdown(page.page_number, "partial", truncated=True, resend_possible=True)


@pytest.mark.parametrize("cacheable", [True, False])
async def test_a_dropped_ocr_answer_is_not_paid_twice(cacheable: bool) -> None:
    core = Core(cacheable)
    world = make_world(reader=core)
    fabric = DropOnce({"core": world.app}, "/ocr/page")
    paid = remote_for(fabric)
    run = await paid.open_run(grant_context(jti=f"j{cacheable}"), orphan={})
    answer = await paid.ocr_page(run, b"img", "image/png", PageRef(1, 0))
    assert fabric.dropped == 1
    assert core.provider_calls == 1, "one logical call, one provider call"
    assert answer.truncated is (not cacheable)


async def test_a_dropped_table_answer_core_does_not_store_is_not_paid_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """An incomplete row batch is returned and not stored; its repeat after a lost response is the memo's."""

    def half(schema: type, _messages: list, _n: int) -> Any:  # noqa: ANN401
        if schema is KeyedRowDescriptions:
            return KeyedRowDescriptions(descriptions=[KeyedRowDescription(key=KEYS[0], description="only the first")])
        return None

    provider = install_provider(monkeypatch, Provider(behave=half))
    remote = await open_remote()
    fabric = DropOnce({"core": remote.world.app}, "/table/call")
    remote.paid._client = httpx.AsyncClient(transport=fabric)
    with paid_cache(monkeypatch) as store:
        answer = await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, variables()[TablePurpose.TABLE_ROWS])
    assert fabric.dropped == 1
    assert provider.total == 1, "one logical call, one provider call"
    assert answer["descriptions"][0]["description"] == "only the first"
    assert results(store) == {}, "nothing was written to the paid cache"
    # and one count, not two: the table counters saw a single missed call
    counters = remote.world.deps.ceilings._counters
    assert counters._n["pcc:jti1:t:rows"] == len(KEYS)


async def test_a_memo_belongs_to_its_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another run of the same grant, and the same record under another grant, ask for the memo's request and pay for
    their own. All runs share one endpoint and one Redis, so a memo keyed without its run would answer them."""

    def half(schema: type, _messages: list, _n: int) -> Any:  # noqa: ANN401
        if schema is KeyedRowDescriptions:
            return KeyedRowDescriptions(descriptions=[KeyedRowDescription(key=KEYS[0], description="only the first")])
        return None

    provider = install_provider(monkeypatch, Provider(behave=half))
    given = variables()[TablePurpose.TABLE_ROWS]
    first = await open_remote(jti="jti-a")
    with paid_cache(monkeypatch) as store:
        await first.paid.table_purpose(first.run, TablePurpose.TABLE_ROWS, given)
        await first.paid.table_purpose(first.run, TablePurpose.TABLE_ROWS, given)   # a repeat in the same run: the memo
        assert provider.total == 1
        same_grant = await open_remote(jti="jti-a", world=first.world)              # another run, the same grant
        assert same_grant.run.token != first.run.token
        await same_grant.paid.table_purpose(same_grant.run, TablePurpose.TABLE_ROWS, given)
        assert provider.total == 2
        other_grant = await open_remote(jti="jti-b", world=first.world)             # the same record, another grant
        await other_grant.paid.table_purpose(other_grant.run, TablePurpose.TABLE_ROWS, given)
        assert provider.total == 3
    assert results(store) == {}


async def test_a_request_answered_while_it_waited_for_its_claim_is_not_paid_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A twin request stores its answer and frees the digest between this request's memo read and its claim: the claim
    succeeds, and the memo, read again under it, answers."""
    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    store = remote.world.deps.run_store
    claim = store.claim_inflight
    twin = {"answer": None}

    async def twin_finishes_first(run_id: str, digest: str) -> str | None:
        await store.memo_set(run_id, digest, json.dumps(twin["answer"]))
        return await claim(run_id, digest)

    given = variables()[TablePurpose.TABLE_ROWS]
    with paid_cache(monkeypatch):
        twin["answer"] = await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, given)
    provider = install_provider(monkeypatch, Provider())
    other = await open_remote(world=remote.world)
    monkeypatch.setattr(store, "claim_inflight", twin_finishes_first)
    with paid_cache(monkeypatch):
        answer = await other.paid.table_purpose(other.run, TablePurpose.TABLE_ROWS, given)
    assert provider.total == 0, "the memo the twin stored answered; the provider was not paid again"
    assert answer == twin["answer"]
    keys = [k async for k in remote.world.redis.scan_iter(match="*busy*")]
    assert keys == [], "the claim taken to read the memo again was released"


async def test_an_ocr_page_answered_while_it_waited_for_its_claim_is_not_paid_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = Core(cacheable=False)
    world = make_world(reader=core)
    store = world.deps.run_store
    claim = store.claim_inflight
    stored = {
        "success": True, "kind": "vlm", "page_number": 1, "markdown": "from the twin", "truncated": False,
        "resend_possible": False, "sent": 1,
    }

    async def twin_finishes_first(run_id: str, digest: str) -> str | None:
        await store.memo_set(run_id, digest, json.dumps(stored))
        return await claim(run_id, digest)

    monkeypatch.setattr(store, "claim_inflight", twin_finishes_first)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="j-race"), orphan={})
    answer = await paid.ocr_page(run, b"img", "image/png", PageRef(1, 0))
    assert core.provider_calls == 0
    assert answer.markdown == "from the twin"
    assert [k async for k in world.redis.scan_iter(match="*busy*")] == []


class Slow(Core):
    """A provider call that outlasts the claim's expiry, noting whether the claim was still held at its end."""

    def __init__(self, world_redis: Any, seconds: float) -> None:  # noqa: ANN401
        super().__init__(cacheable=False)
        self.redis = world_redis
        self.seconds = seconds
        self.held_at_end: list[bool] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        await asyncio.sleep(self.seconds)
        self.held_at_end.append(bool([k async for k in self.redis.scan_iter(match="*busy*")]))
        return await super().__call__(*args, **kwargs)


async def test_a_call_longer_than_the_claim_keeps_its_claim_until_it_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider work can outlast the claim's expiry. Unrenewed, the claim lapses mid-call and a twin request on another
    replica takes the digest and pays the provider again; renewed, the twin is told to wait."""
    from app.services.paid_calls import run_state

    monkeypatch.setattr(run_state, "INFLIGHT_TTL_S", 1)
    monkeypatch.setattr(run_state, "INFLIGHT_RENEW_S", 0.2)
    redis = fakeredis.FakeAsyncRedis()
    core = Slow(redis, seconds=1.6)
    world = make_world(reader=core, redis=redis)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="j-slow"), orphan={})
    await paid.ocr_page(run, b"img", "image/png", PageRef(1, 0))
    assert core.held_at_end == [True], "the claim outlived its own expiry while the call ran"
    assert [k async for k in redis.scan_iter(match="*busy*")] == [], "and was freed when the call settled"


async def test_a_closed_run_keeps_none_of_its_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    """The memo belongs to the run; ``close_run`` deletes it (it would otherwise sit in Redis until expiry)."""
    from app.services.paid_calls.interface import RunOutcome

    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    redis = remote.world.redis
    with paid_cache(monkeypatch):
        await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, variables()[TablePurpose.TABLE_ROWS])
    before = [k async for k in redis.scan_iter(match="*memo*")] + [k async for k in redis.scan_iter(match="*memos*")]
    assert before, "the call left a memo entry"
    await remote.paid.close_run(remote.run, RunOutcome.COMPLETED)
    after = [k async for k in redis.scan_iter(match="*memo*")]
    assert after == [], after


def test_the_models_core_holds_per_org_are_bounded() -> None:
    """``_MODELS`` is an LRU; a long-running core serving many orgs does not keep one model per org forever."""
    import asyncio

    from app.services.paid_calls import endpoint

    endpoint._MODELS.clear()

    class Built:
        pass

    cfg = object()

    async def fill() -> None:
        import app.utils.llm as llm_mod

        async def fake(*_a: Any, **_k: Any) -> tuple[Built, dict]:  # noqa: ANN401
            return Built(), {}

        original = llm_mod.get_llm_for_role
        llm_mod.get_llm_for_role = fake  # type: ignore[assignment]
        try:
            for n in range(endpoint.MAX_HELD_MODELS + 50):
                await endpoint.acquire_table_model(cfg, f"org-{n}")
        finally:
            llm_mod.get_llm_for_role = original  # type: ignore[assignment]

    asyncio.run(fill())
    assert len(endpoint._MODELS) == endpoint.MAX_HELD_MODELS
    # The oldest orgs left, the newest stayed: a policy that evicted the newest entry fails here.
    assert (id(cfg), "org-0") not in endpoint._MODELS
    assert (id(cfg), f"org-{endpoint.MAX_HELD_MODELS + 49}") in endpoint._MODELS
    endpoint._MODELS.clear()


def test_a_hit_refreshes_the_models_lru_order() -> None:
    """The model an org used lately is not the one evicted."""
    import asyncio

    from app.services.paid_calls import endpoint

    endpoint._MODELS.clear()

    async def go() -> None:
        import app.utils.llm as llm_mod

        async def fake(*_a: Any, **_k: Any) -> tuple[object, dict]:  # noqa: ANN401
            return object(), {}

        original = llm_mod.get_llm_for_role
        llm_mod.get_llm_for_role = fake  # type: ignore[assignment]
        try:
            cfg = object()
            await endpoint.acquire_table_model(cfg, "org-hot")
            for n in range(endpoint.MAX_HELD_MODELS + 20):
                await endpoint.acquire_table_model(cfg, f"org-{n}")
                assert (id(cfg), "org-hot") in endpoint._MODELS, f"the model in use was evicted at org {n}"
                await endpoint.acquire_table_model(cfg, "org-hot")        # a hit, every time
        finally:
            llm_mod.get_llm_for_role = original  # type: ignore[assignment]
        assert (id(cfg), "org-hot") in endpoint._MODELS

    asyncio.run(go())
    endpoint._MODELS.clear()


async def test_close_deletes_the_memos_in_one_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run with many memos closes with one ``DEL`` for them, not a round trip each."""
    from app.services.paid_calls.interface import RunOutcome

    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    redis = remote.world.redis
    deletes: list[int] = []
    real = redis.delete

    async def counting(*keys: Any) -> Any:  # noqa: ANN401
        deletes.append(len(keys))
        return await real(*keys)

    monkeypatch.setattr(redis, "delete", counting)
    with paid_cache(monkeypatch):
        for n in range(6):
            given = {**variables()[TablePurpose.CSV_SUMMARY], "sample_data": f"[{n}]"}
            await remote.paid.table_purpose(remote.run, TablePurpose.CSV_SUMMARY, given)
    await remote.paid.close_run(remote.run, RunOutcome.COMPLETED)
    assert any(n >= 6 for n in deletes), deletes
