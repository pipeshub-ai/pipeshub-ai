"""Decoding an embeddings response body: exact vectors, typed errors, an event loop that keeps running, and speed."""

from __future__ import annotations

import base64
import json
import time
from typing import TYPE_CHECKING

import numpy as np
import pytest
from openai._models import construct_type
from openai.types import CreateEmbeddingResponse

from app.utils.embedding_response_decoder import (
    EmbeddingResponseError,
    decode_embedding_response,
)
from tests.unit.utils.embedding_fake_server import make_vectors

if TYPE_CHECKING:
    from collections.abc import Callable


def _body(items: list, **extra: object) -> bytes:
    return json.dumps({"object": "list", "data": items, "model": "m", **extra}).encode()


def _b64(vector: list[float]) -> str:
    return base64.b64encode(np.asarray(vector, dtype="<f4").tobytes()).decode()


def _sdk_vectors(body: bytes) -> list[list[float]]:
    """What the OpenAI SDK's own parse (and its base64 post-parse) makes of the same body."""
    response = construct_type(type_=CreateEmbeddingResponse, value=json.loads(body))
    out = []
    for item in response.data:
        raw = item.embedding
        out.append(np.frombuffer(base64.b64decode(raw), dtype="float32").tolist() if isinstance(raw, str) else raw)
    return out


class TestDecodesLikeTheSdk:
    def test_float_lists_are_element_exact(self) -> None:
        vectors = [[0.1 * i + 1e-9, -2.5e-7 * i, 3.14159265358979] for i in range(1, 6)]
        body = _body([{"index": i, "embedding": v} for i, v in enumerate(vectors)])
        decoded = decode_embedding_response(body)
        assert decoded.embeddings == vectors == _sdk_vectors(body)

    def test_base64_is_float32_exact(self) -> None:
        vectors = make_vectors(4, 16)
        body = _body([{"index": i, "embedding": _b64(v)} for i, v in enumerate(vectors)])
        decoded = decode_embedding_response(body)
        assert decoded.embeddings == vectors == _sdk_vectors(body)

    def test_both_encodings_of_the_same_vectors_agree_and_may_mix_in_one_body(self) -> None:
        vectors = make_vectors(3, 12)
        floats = decode_embedding_response(_body([{"embedding": v} for v in vectors]))
        packed = decode_embedding_response(_body([{"embedding": _b64(v)} for v in vectors]))
        mixed = decode_embedding_response(_body([{"embedding": vectors[0]}, {"embedding": _b64(vectors[1])}, {"embedding": vectors[2]}]))
        assert floats.embeddings == packed.embeddings == mixed.embeddings == vectors

    def test_usage_and_model_are_carried_through(self) -> None:
        usage = {"prompt_tokens": 5, "total_tokens": 5}
        decoded = decode_embedding_response(_body([{"embedding": [1.0, 2.0]}], usage=usage))
        response = decoded.as_response()
        assert response["usage"] == usage
        assert response["model"] == "m"
        assert response["data"][0] == {"object": "embedding", "index": 0, "embedding": [1.0, 2.0]}

    def test_integers_in_a_list_become_floats(self) -> None:
        decoded = decode_embedding_response(_body([{"embedding": [1, 2, 3]}]))
        assert decoded.embeddings == [[1.0, 2.0, 3.0]]
        assert all(type(x) is float for x in decoded.embeddings[0])


NAN_BASE64 = base64.b64encode(np.array([1.0, np.nan], dtype="<f4").tobytes()).decode()
GOOD = [0.5, 1.5]


@pytest.mark.parametrize(
    ("label", "body", "expected_count"),
    [
        ("not json", b"<html>bad gateway</html>", None),
        ("truncated json", b'{"data": [{"embedding": [0.1, 0.2', None),
        ("empty body", b"", None),
        ("a list at the top", b"[1, 2]", None),
        ("no data", b'{"object": "list"}', None),
        ("empty data", _body([]), None),
        ("data is not a list", b'{"data": {"a": 1}}', None),
        ("item without embedding", _body([{"index": 0}]), None),
        ("item is not an object", _body([1, 2]), None),
        ("wrong count", _body([{"embedding": GOOD}]), 2),
        ("ragged dimensions", _body([{"embedding": GOOD}, {"embedding": [1.0]}]), None),
        ("ragged across encodings", _body([{"embedding": GOOD}, {"embedding": _b64([1.0])}]), None),
        ("empty vector", _body([{"embedding": []}]), None),
        ("nan literal", b'{"data": [{"embedding": [NaN, 1.0]}]}', None),
        ("infinity literal", b'{"data": [{"embedding": [Infinity, 1.0]}]}', None),
        ("overflowing number", b'{"data": [{"embedding": [1e999, 1.0]}]}', None),
        ("negative overflowing number", b'{"data": [{"embedding": [1.0, -1e999]}]}', None),
        ("overflowing integer", b'{"data": [{"embedding": [1.0, 1%s]}]}' % (b"0" * 400), None),
        ("-infinity literal", b'{"data": [{"embedding": [-Infinity, 1.0]}]}', None),
        ("not utf-8", b'{"data": [{"embedding": [1.0]}], "model": "\xff"}', None),
        ("a surrogate in the bytes", b'{"data": [{"embedding": [1.0]}], "model": "\xed\xa0\x80"}', None),
        ("an escaped surrogate", b'{"data": [{"embedding": [1.0]}], "model": "\\ud800"}', None),
        ("a surrogate in a usage key", b'{"data": [{"embedding": [1.0]}], "usage": {"\\ud800": 1}}', None),
        ("overflowing usage", b'{"data": [{"embedding": [1.0]}], "usage": {"total_tokens": 1e400}}', None),
        ("overflowing nested usage", b'{"data": [{"embedding": [1.0]}], "usage": {"details": [{"n": -1e400}]}}', None),
        ("overflowing usage integer", b'{"data": [{"embedding": [1.0]}], "usage": {"total_tokens": 1%s}}' % (b"0" * 400), None),
        ("nested past the recursion limit", b"[" * 100_000 + b"]" * 100_000, None),
        ("string element", _body([{"embedding": [1.0, "2.0"]}]), None),
        ("null element", _body([{"embedding": [1.0, None]}]), None),
        ("bool element", _body([{"embedding": [True, False]}]), None),
        ("nested list", _body([{"embedding": [[1.0], [2.0]]}]), None),
        ("embedding is a number", _body([{"embedding": 3}]), None),
        ("base64 nan", _body([{"embedding": NAN_BASE64}]), None),
        ("base64 not whole floats", _body([{"embedding": base64.b64encode(b"123456").decode()}]), None),
        ("base64 garbage", _body([{"embedding": "not base64 !!"}]), None),
        ("base64 empty", _body([{"embedding": ""}]), None),
    ],
)
def test_malformed_bodies_raise_a_typed_error_and_return_nothing(label: str, body: bytes, expected_count: int | None) -> None:
    with pytest.raises(EmbeddingResponseError):
        decode_embedding_response(body, expected_count=expected_count)


def _realistic_float_body(count: int = 50, dims: int = 3072) -> bytes:
    rng = np.random.default_rng(11)
    # About 13 characters per number, as a gateway sends (40 KB per 3072-float vector).
    vectors_text = np.round(rng.standard_normal((count, dims)), 9).tolist()
    return _body([{"index": i, "embedding": v} for i, v in enumerate(vectors_text)], usage={"prompt_tokens": 1, "total_tokens": 1})


def _cpu(fn: Callable[[], object]) -> float:
    best = float("inf")
    for _ in range(5):
        start = time.thread_time()
        fn()
        best = min(best, time.thread_time() - start)
    return best


@pytest.mark.perf
def test_decoding_50_float_vectors_costs_a_fifth_of_the_sdk_parse() -> None:
    """Relative to the SDK parse of the same body in the same run: no host-clock bound.

    About 1/14 when measured (json.loads is most of it); 1/5 leaves room for a loaded CI host.
    """
    body = _realistic_float_body()
    decode_embedding_response(body)  # warm numpy
    ours = _cpu(lambda: decode_embedding_response(body, expected_count=50))
    sdk = _cpu(lambda: construct_type(type_=CreateEmbeddingResponse, value=json.loads(body)))
    assert ours <= sdk / 5, f"decode {ours * 1000:.1f} ms vs SDK {sdk * 1000:.1f} ms"
