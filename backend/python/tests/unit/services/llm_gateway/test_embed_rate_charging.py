"""What an embedding request costs: expected HTTP requests by the configured provider, tokens, and the wire true-up."""

from __future__ import annotations

import pytest

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb
from tests.unit.services.llm_gateway.embed_rate_support import WireEmbeddings, World


class _Client:
    def __init__(self, chunk_size: int | None = None) -> None:
        if chunk_size is not None:
            self.chunk_size = chunk_size


def _adapter(provider: str, client: object | None = None) -> er.EmbeddingRateAdapter:
    return er.EmbeddingRateAdapter(provider, {"apiKey": "k", "model": "m"}, "m", client or _Client(), registry=rb.LimitsRegistry())


@pytest.mark.parametrize(
    ("provider", "client", "n", "expected"),
    [
        ("openAI", _Client(1000), 2500, 3),
        ("openAI", _Client(), 2500, 3),  # no chunk_size attribute: the library default, 1,000
        ("openAI", _Client(10), 25, 3),  # read through the client, not assumed
        ("azureOpenAI", _Client(), 4097, 3),  # Azure's default is 2,048
        ("azureOpenAI", _Client(), 2048, 1),
        ("litellmProxy", _Client(1000), 2500, 3),  # an OpenAI-protocol proxy counts like OpenAI
        ("openAICompatible", _Client(1000), 1001, 2),
        ("openAI", _Client(1000), 1, 1),
        ("bedrock", _Client(), 17, 17),  # one request per text
        ("cohere", _Client(), 50, 1),  # every other provider: one request per call
        ("voyage", _Client(), 5, 1),
    ],
)
def test_expected_requests_by_configured_provider(provider: str, client: object, n: int, expected: int) -> None:
    assert _adapter(provider, client).expected_requests(n) == expected


def test_expected_requests_reads_the_client_through_wrappers() -> None:
    inner = _Client(10)
    wrapped = er.RateLimitedEmbeddings(WireEmbeddings(), _adapter("openAI", inner))  # type: ignore[arg-type]
    # the adapter of a wrapped client still sees the chunk size of the real one
    wrapped_adapter = er.EmbeddingRateAdapter("openAI", {}, "m", wrapped, registry=rb.LimitsRegistry())
    assert wrapped_adapter.chunk_size() == 1000  # the wrapped WireEmbeddings reports its own chunk_size
    assert er.EmbeddingRateAdapter("openAI", {}, "m", inner, registry=rb.LimitsRegistry()).expected_requests(25) == 3


def test_cost_uses_exact_tokens_when_given_and_an_estimate_otherwise(monkeypatch: pytest.MonkeyPatch) -> None:
    # the estimator downloads a tokenizer on first use; a stand-in keeps the test off the network
    monkeypatch.setattr("app.modules.transformers.vectorstore._token_len", lambda text: len(text.split()))
    adapter = _adapter("bedrock")
    assert adapter.cost(["a", "b"], exact_tokens=123) == rb.Cost(requests=2, input_tokens=123)
    estimate = adapter.cost(["hello world", "x"])
    assert estimate.requests == 2
    assert estimate.input_tokens == 3  # "hello world" and "x": three words


def test_unknown_provider_is_one_request_and_trued_up_by_the_wire() -> None:
    world = World(WireEmbeddings(requests_per_call=3), provider="someNewProvider")
    assert world.adapter.expected_requests(40) == 1
    world.wrapper.embed_documents(["a", "b"])
    # charged 1 before the call, +2 once the wire showed 3
    assert world.bucket.requests == 3


def test_bedrock_per_text_and_true_up() -> None:
    world = World(WireEmbeddings(requests_per_call=4), provider="bedrock")
    world.wrapper.embed_documents(["a", "b", "c", "d"])
    assert world.bucket.requests == 4  # n expected, wire agreed: no extra debit
    world.bucket.debits.clear()
    world.wrapper.embed_documents(["a", "b"])  # n = 2 expected but the client sent 4
    assert world.bucket.requests == 4


def test_a_wire_that_counted_nothing_leaves_the_charge_standing() -> None:
    # a client whose requests the hooks do not see (no wire hook installed): the expected cost is all there is
    client = WireEmbeddings(requests_per_call=0)
    world = World(client, provider="bedrock")
    world.wrapper.embed_documents(["a", "b", "c"])
    assert world.bucket.requests == 3
