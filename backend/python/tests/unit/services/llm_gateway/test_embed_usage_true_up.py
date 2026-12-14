"""The bucket charges an estimate of an embedding request's tokens; the provider's own count (``usage.prompt_tokens``) trues it up."""

from __future__ import annotations

import httpx
import pytest

from app.modules.transformers.embed_admission import Attempt
from app.services.llm_gateway import embed_rate, wire
from app.services.llm_gateway.rate_bucket import BucketKey, Cost, Ticket


def _client(usage: dict | None, status: int = 200, sync: bool = False) -> httpx.AsyncClient | httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"data": [], "usage": usage} if usage is not None else {"data": []}
        return httpx.Response(status, json=body)

    cls, transport = (httpx.Client, httpx.MockTransport(handler)) if sync else (httpx.AsyncClient, httpx.MockTransport(handler))
    client = cls(transport=transport)
    wire.install_wire_hook(client)
    return client


class _Bucket:
    def __init__(self) -> None:
        self.actual: list[Cost | None] = []

    async def settle(self, ticket: Ticket, actual: Cost | None, *, ok: bool) -> None:
        self.actual.append(actual)


class _Adapter:
    def __init__(self) -> None:
        self.bucket = _Bucket()


async def test_the_providers_count_is_read_from_the_response_and_settles_the_charge() -> None:
    ticket = Ticket(BucketKey("k"), 1, Cost(1, 1_000), 0.0)
    async with _client({"prompt_tokens": 1_417, "total_tokens": 1_417}) as client:  # type: ignore[union-attr]
        with embed_rate.admission_scope(ticket):
            await client.post("http://provider.test/v1/embeddings", json={"input": ["x"]})
    assert ticket.wire_requests == 1 and ticket.wire_tokens == 1_417
    adapter = _Adapter()
    await Attempt(adapter, ticket, None, ticket.charged).settle(ok=True)
    assert adapter.bucket.actual == [Cost(requests=1, input_tokens=1_417)]


async def test_without_usage_the_charge_stands() -> None:
    ticket = Ticket(BucketKey("k"), 1, Cost(1, 1_000), 0.0)
    async with _client(None) as client:  # type: ignore[union-attr]
        with embed_rate.admission_scope(ticket):
            await client.post("http://provider.test/v1/embeddings", json={})
    assert ticket.wire_tokens is None
    adapter = _Adapter()
    await Attempt(adapter, ticket, None, ticket.charged).settle(ok=True)
    assert adapter.bucket.actual == [Cost(requests=1, input_tokens=1_000)]


async def test_fan_out_requests_add_up() -> None:
    ticket = Ticket(BucketKey("k"), 1, Cost(2, 10), 0.0)
    async with _client({"prompt_tokens": 40}) as client:  # type: ignore[union-attr]
        with embed_rate.admission_scope(ticket):
            await client.post("http://provider.test/v1/embeddings", json={})
            await client.post("http://provider.test/v1/embeddings", json={})
    assert (ticket.wire_requests, ticket.wire_tokens) == (2, 80)


@pytest.mark.parametrize("path,status", [("/v1/chat/completions", 200), ("/v1/embeddings", 429)])
async def test_only_a_successful_embeddings_response_is_read(path: str, status: int) -> None:
    ticket = Ticket(BucketKey("k"), 1, Cost(1, 10), 0.0)
    async with _client({"prompt_tokens": 99}, status=status) as client:  # type: ignore[union-attr]
        with embed_rate.admission_scope(ticket):
            await client.post(f"http://provider.test{path}", json={})
    assert ticket.wire_tokens is None


def test_the_sync_client_reads_it_too() -> None:
    ticket = Ticket(BucketKey("k"), 1, Cost(1, 10), 0.0)
    with _client({"prompt_tokens": 7}, sync=True) as client, embed_rate.admission_scope(ticket):  # type: ignore[union-attr]
        client.post("http://provider.test/v1/embeddings", json={})
    assert ticket.wire_tokens == 7


async def test_a_response_without_usage_keeps_its_share_of_the_charge() -> None:
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(200, json={"data": [], "usage": {"prompt_tokens": 500}} if calls[0] == 1 else {"data": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    wire.install_wire_hook(client)
    ticket = Ticket(BucketKey("k"), 1, Cost(2, 1_000), 0.0)  # two requests of about 500 tokens each
    async with client:
        with embed_rate.admission_scope(ticket):
            await client.post("http://provider.test/v1/embeddings", json={})
            await client.post("http://provider.test/v1/embeddings", json={})
    adapter = _Adapter()
    await Attempt(adapter, ticket, None, ticket.charged).settle(ok=True)
    settled = adapter.bucket.actual[0]
    assert settled is not None and settled.input_tokens >= 1_000, f"settled {settled}: the unreported request was refunded"


def _sequence_client(responses: list[tuple[int, dict | None]], sync: bool) -> httpx.AsyncClient | httpx.Client:
    answers = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        status, usage = next(answers)
        return httpx.Response(status, json={"data": [], "usage": usage} if usage is not None else {"data": []})

    client = (httpx.Client if sync else httpx.AsyncClient)(transport=httpx.MockTransport(handler))
    wire.install_wire_hook(client)
    return client


@pytest.mark.parametrize("sync", [False, True])
async def test_a_failed_send_keeps_its_share_when_a_later_send_reports_usage(sync: bool) -> None:
    """A retry inside one admitted attempt: the first send gets a 503, the second reports 300 tokens. The failed send's share of
    the 1,000-token charge (half) stays charged. Mutation: only a 200 is tallied, and the settle charges 300."""
    ticket = Ticket(BucketKey("k"), 1, Cost(2, 1_000), 0.0)
    client = _sequence_client([(503, None), (200, {"prompt_tokens": 300})], sync)
    with embed_rate.admission_scope(ticket):
        if sync:
            with client:  # type: ignore[union-attr]
                client.post("http://provider.test/v1/embeddings", json={})  # type: ignore[union-attr]
                client.post("http://provider.test/v1/embeddings", json={})  # type: ignore[union-attr]
        else:
            async with client:  # type: ignore[union-attr]
                await client.post("http://provider.test/v1/embeddings", json={})  # type: ignore[union-attr]
                await client.post("http://provider.test/v1/embeddings", json={})  # type: ignore[union-attr]
    assert (ticket.wire_requests, ticket.wire_tokens, ticket.wire_unreported) == (2, 300, 1)
    adapter = _Adapter()
    await Attempt(adapter, ticket, None, ticket.charged).settle(ok=True)
    assert adapter.bucket.actual == [Cost(requests=2, input_tokens=800)]
