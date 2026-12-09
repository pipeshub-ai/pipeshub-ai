"""A fake llama.cpp server for the AI mode's wire tests, served through ``httpx.MockTransport`` (no socket).

It keeps one prompt cache per slot as llama.cpp does without SWA: a request reuses the longest common token prefix
of its rendered prompt with what its slot holds (prompt plus answer), and reports ``timings.cache_n`` and
``prompt_n``. Without ``id_slot`` it picks the slot whose cache shares the longest prefix (llama.cpp's similarity
choice). It records every path it is asked for, so a test can check ``/slots`` was never read, and refuses a request
without the API key when one is set. A structural test on it is a unit check of the request shape; the isolation
gate itself runs against a real server (``tests/integration/ai_mode/test_local_llama_live.py``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

_TOKEN = re.compile(r"\S+|\s+")


def render(body: dict[str, Any]) -> list[str]:
    """The prompt as tokens: tool declarations inside the system turn (as Gemma's template does), then each turn."""
    parts: list[str] = []
    messages = body.get("messages") or []
    tools = json.dumps(body.get("tools"), sort_keys=True) if body.get("tools") else ""
    for index, message in enumerate(messages):
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        parts.append(f"<turn {message.get('role')}> ")
        parts.append(str(content or ""))
        if index == 0 and message.get("role") == "system" and tools:
            parts.append(f" <tools> {tools}")
        parts.append(" <end> ")
    parts.append("<turn assistant> ")
    return _TOKEN.findall("".join(parts))


def common_prefix(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


@dataclass
class FakeLlama:
    total_slots: int = 2
    n_ctx: int = 8192
    api_key: str | None = None
    answer: str = "ok"
    slots: list[list[str]] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    headers: list[dict[str, str]] = field(default_factory=list)
    raw: list[bytes] = field(default_factory=list)
    sent: int = 0
    # Added to every reported cache_n: a server that reuses more than it should (the tripwire's test).
    extra_reuse: int = 0

    def __post_init__(self) -> None:
        self.slots = [[] for _ in range(self.total_slots)]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent += 1
        path = request.url.path
        self.paths.append(path)
        if self.api_key and request.headers.get("authorization") != f"Bearer {self.api_key}" and path not in (
            "/health", "/v1/models"
        ):
            return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/props":
            return httpx.Response(200, json={
                "default_generation_settings": {"n_ctx": self.n_ctx, "params": {}},
                "total_slots": self.total_slots, "model_alias": "/models/gemma-4-E4B_q4_0-it.gguf",
                "build_info": "b12921-08dc1cea9",
            })
        if path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "gemma", "owned_by": "llamacpp"}]})
        if path.endswith("/chat/completions"):
            return self._complete(request)
        return httpx.Response(404, json={"error": {"message": "not found"}})

    def _complete(self, request: httpx.Request) -> httpx.Response:
        self.raw.append(bytes(request.content))
        body = json.loads(request.content)
        self.bodies.append(body)
        self.headers.append(dict(request.headers))
        tokens = render(body)
        slot = body.get("id_slot")
        if not isinstance(slot, int) or slot < 0:
            slot = max(range(self.total_slots), key=lambda i: common_prefix(self.slots[i], tokens))
        cache_n = common_prefix(self.slots[slot], tokens) if body.get("cache_prompt", True) else 0
        cache_n = min(cache_n + self.extra_reuse, len(tokens) - 1)
        answer = _TOKEN.findall(self.answer)
        self.slots[slot] = tokens + answer
        timings = {"cache_n": cache_n, "prompt_n": len(tokens) - cache_n, "predicted_n": len(answer)}
        if body.get("stream"):
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": self.answer}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "timings": timings},
            ]
            payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=payload.encode())
        return httpx.Response(200, json={
            "id": "c1", "object": "chat.completion", "created": 1, "model": "gemma",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self.answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": len(tokens), "completion_tokens": len(answer), "total_tokens": len(tokens) + 1},
            "timings": timings,
        })

    def static_prefix_tokens(self, body: dict[str, Any]) -> int:
        """Tokens up to the first non-system message: what every conversation may share."""
        system = [m for m in body.get("messages", []) if m.get("role") == "system"]
        return len(render({**body, "messages": system})) - 1
