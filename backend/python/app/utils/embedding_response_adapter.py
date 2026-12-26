"""Make an embeddings client decode its responses with ``embedding_response_decoder``.

Three families of client send the OpenAI wire protocol through the OpenAI SDK, and all three parse the reply with the
SDK's per-float model constructor on whichever thread awaits it (the event loop, for the async ones):

- LangChain's ``OpenAIEmbeddings`` (openAI, azureAI, azureOpenAI, openAICompatible, openRouter, lmStudio, litellmProxy),
  which reads a dict reply (``response["data"][i]["embedding"]``);
- the repo's ``TogetherEmbeddings`` (``app.utils.custom_embeddings``), which reads a dict reply as well;
- LangChain's ``FireworksEmbeddings``, which reads attributes (``response.data[i].embedding``) and has a sync client only.

The adapter swaps the ``create`` of each SDK embeddings resource on the instance for one that sends the same request
through the SDK's raw-response path (so headers, retries, timeouts, status errors and the HTTP client are the SDK's own)
and decodes the body here, on a thread when it is large, instead of in the SDK's constructor. A client that reads
attributes gets a reply built without validating each float (``model_construct``), one object per vector.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any, Literal, TypeVar, cast

import openai
from langchain_openai.embeddings import OpenAIEmbeddings
from openai.resources.embeddings import AsyncEmbeddings, Embeddings
from openai.types import CreateEmbeddingResponse, Embedding
from openai.types.create_embedding_response import Usage

from app.utils.embedding_response_decoder import (
    OFF_LOOP_BODY_BYTES,
    DecodedEmbeddings,
    decode_embedding_response,
)

_Model = TypeVar("_Model")

# How a client reads the reply: as a dict, or as the SDK's model (attributes).
_Shape = Literal["dict", "model"]


def _expected_count(kwargs: dict[str, Any]) -> int | None:
    """How many vectors a request asks for: a string is one input, a flat list of token ids is one input, and any other list holds one input per item."""
    inputs: object = kwargs.get("input")
    if isinstance(inputs, str):
        return 1
    if not isinstance(inputs, list) or not inputs:
        return None
    items = cast("list[Any]", inputs)
    if all(isinstance(item, int) and not isinstance(item, bool) for item in items):
        return 1
    return len(items)


def _sdk_model(decoded: DecodedEmbeddings) -> CreateEmbeddingResponse:
    """The SDK's own reply type around already validated vectors: no per-float work, one small object per vector."""
    usage = decoded.usage or {}
    return CreateEmbeddingResponse.model_construct(
        object="list",
        model=decoded.model or "",
        data=[
            Embedding.model_construct(object="embedding", index=index, embedding=vector)
            for index, vector in enumerate(decoded.embeddings)
        ],
        usage=Usage.model_construct(
            prompt_tokens=usage.get("prompt_tokens", 0), total_tokens=usage.get("total_tokens", 0)
        ),
    )


def _decode(body: bytes, expected: int | None, shape: _Shape) -> Any:  # noqa: ANN401 - a dict or the SDK's model
    decoded: DecodedEmbeddings = decode_embedding_response(body, expected_count=expected)
    return decoded.as_response() if shape == "dict" else _sdk_model(decoded)


def _decoding_create(resource: Embeddings, shape: _Shape) -> Any:  # noqa: ANN401 - replaces a method of an SDK resource
    send = resource.with_raw_response.create

    def create(**kwargs: Any) -> Any:  # noqa: ANN401 - the SDK's own keyword arguments
        raw = send(**kwargs)
        return _decode(raw.http_response.content, _expected_count(kwargs), shape)

    return create


def _async_decoding_create(resource: AsyncEmbeddings, off_loop_bytes: int, shape: _Shape) -> Any:  # noqa: ANN401 - replaces a method of an SDK resource
    send = resource.with_raw_response.create

    async def create(**kwargs: Any) -> Any:  # noqa: ANN401 - the SDK's own keyword arguments
        raw = await send(**kwargs)
        body = raw.http_response.content
        expected = _expected_count(kwargs)
        if len(body) < off_loop_bytes:
            return _decode(body, expected, shape)
        return await asyncio.to_thread(_decode, body, expected, shape)

    return create


def _named_class(module: str, name: str) -> type | None:
    """A class of a module only if it is loaded: an instance of it cannot exist otherwise, and importing it here
    would load a vendor package (or the custom embeddings) for every model built."""
    loaded = sys.modules.get(module)
    found = getattr(loaded, name, None)
    return found if isinstance(found, type) else None


def _sync_resource(client: object) -> Embeddings | None:
    """The embeddings resource of a client that is either that resource or the SDK's root client."""
    if isinstance(client, openai.OpenAI):
        client = client.embeddings
    return client if isinstance(client, Embeddings) else None


def _async_resource(client: object) -> AsyncEmbeddings | None:
    if isinstance(client, openai.AsyncOpenAI):
        client = client.embeddings
    return client if isinstance(client, AsyncEmbeddings) else None


def _shape_of(model: object) -> _Shape | None:
    """How ``model`` reads a reply, or ``None`` when this adapter does not know the model."""
    if isinstance(model, OpenAIEmbeddings):
        return "dict"
    together = _named_class("app.utils.custom_embeddings", "TogetherEmbeddings")
    if together is not None and isinstance(model, together):
        return "dict"
    fireworks = _named_class("langchain_fireworks.embeddings", "FireworksEmbeddings")
    if fireworks is not None and isinstance(model, fireworks):
        return "model"
    return None


def decode_embedding_responses(model: _Model, *, off_loop_bytes: int = OFF_LOOP_BODY_BYTES) -> _Model:
    """Install the decoding ``create`` on the SDK embeddings resources of an OpenAI-protocol embeddings model.

    Idempotent. Only the models named in the module docstring are adapted, each answered in the shape it reads; any
    other model, and a client the model does not have (an unavailable sync client), is left as it is. On the async
    path a body of ``off_loop_bytes`` or more is decoded on a thread, a smaller one inline (the hop would cost more
    than the decode).
    """
    shape = _shape_of(model)
    if shape is None:
        return model
    sync = _sync_resource(getattr(model, "client", None))
    if sync is not None and "create" not in vars(sync):
        sync.create = _decoding_create(sync, shape)  # type: ignore[method-assign]
    asynchronous = _async_resource(getattr(model, "async_client", None))
    if asynchronous is not None and "create" not in vars(asynchronous):
        asynchronous.create = _async_decoding_create(asynchronous, off_loop_bytes, shape)  # type: ignore[method-assign]
    return model
