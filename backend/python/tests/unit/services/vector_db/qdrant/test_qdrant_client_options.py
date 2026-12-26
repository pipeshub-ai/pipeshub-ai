"""Each per-loop Qdrant client is built from its own copy of the gRPC options.

The client library writes its user agent into the ``grpc_options`` dict it is given. When every client shared one
dict, the second client received that key, warned about it, and the stored settings that ``connect()`` compares on
a reconnect no longer matched what was configured.
"""

import asyncio
import warnings

import pytest

from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService


class _StampingClient:
    """Stands in for the library's client, which writes its user agent into the ``grpc_options`` it is given."""

    received: list[dict] = []

    def __init__(self, **kwargs: object) -> None:
        options = kwargs["grpc_options"]
        assert isinstance(options, dict)
        type(self).received.append(dict(options))
        options["grpc.primary_user_agent"] = "python-client/test"

    async def close(self) -> None:
        return None


async def test_each_client_gets_its_own_grpc_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QDRANT_TLS_ENABLED", raising=False)
    monkeypatch.setattr(_StampingClient, "received", [])
    monkeypatch.setattr("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient", _StampingClient)
    service = QdrantService(QdrantConfig(host="qdrant", port=6333, api_key="k", prefer_grpc=True))

    await service.connect()
    # A thread has no running loop, so this is a second client, as the indexing worker's loop gets one.
    await asyncio.to_thread(service._get_client_for_current_loop)

    assert len(_StampingClient.received) == 2
    assert all("grpc.primary_user_agent" not in options for options in _StampingClient.received)
    assert _StampingClient.received[0] == _StampingClient.received[1]

    await service.connect()
    assert len(_StampingClient.received) == 2, "a reconnect with the same settings keeps its clients"


async def test_a_second_client_does_not_warn_about_the_user_agent() -> None:
    service = QdrantService(QdrantConfig(host="localhost", port=9, api_key="", prefer_grpc=True))
    service._client_kwargs = {
        "host": "localhost",
        "port": 9,
        "grpc_port": 9,
        "prefer_grpc": True,
        "check_compatibility": False,
        "grpc_options": {"grpc.keepalive_time_ms": 30000},
    }

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        first = service._get_client_for_current_loop()
        second = await asyncio.to_thread(service._get_client_for_current_loop)

    assert first is not second
    assert [str(w.message) for w in caught if "grpc.primary_user_agent" in str(w.message)] == []
    assert service._client_kwargs["grpc_options"] == {"grpc.keepalive_time_ms": 30000}
