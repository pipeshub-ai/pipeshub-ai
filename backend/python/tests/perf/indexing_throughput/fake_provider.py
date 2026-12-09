"""Fake OpenAI-compatible embeddings provider with enforced RPM/TPM limits, for the embedding-throughput harness.

``POST /v1/embeddings`` answers like OpenAI (base64 float32 when ``encoding_format=base64``, which the openai SDK asks for
by default, or a float list; ``usage.prompt_tokens``). Vectors are deterministic: a hash of the text picks one of 4,096 fixed
unit vectors.

Limits are token buckets refilled continuously at ``rpm/60`` requests/s and ``tpm/60`` tokens/s, holding ``burst_s`` seconds
of the limit (default 10 s; the value is also in ``budgets.json``). A request that does not fit gets a 429 in one of three
styles: ``retry-after`` (``Retry-After: <whole seconds>``), ``reset`` (only ``x-ratelimit-*`` headers) or ``none``.

Load is counted **at receipt**, before the bucket decides: every request received is *offered* load, whether it is then
accepted or answered 429, and it is put in the second it arrived in (not the second its answer left). Accepted load is a
second series. A client that is paced correctly offers no more than the limit; one that is not shows it here even when the
provider turned the excess away.

Tokens are ``max(1, len(text) // 4)`` (a token array counts its length). Latency is ``base_ms + per_token_ms * tokens`` times
a lognormal jitter. A request whose ``model`` starts with ``query-`` is counted as a query (a second pair of counters) and is
limited by the same buckets. ``GET /stats`` returns totals, the per-second timeline and the 60 s and 10 s window maxima;
``POST /config`` replaces the settings and resets buckets and stats.

    python -m tests.perf.indexing_throughput.fake_provider --port 18080
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import functools
import hashlib
import math
import random
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
from aiohttp import web

BOX = web.AppKey("box", dict)

# Columns of one timeline row (one second of receipts).
OFF_REQ, OFF_TOK, LIM_REQ, ACC_TOK, ACC_INPUTS, Q_OFF_REQ, Q_LIM_REQ, LIM_TOK = range(8)
ROW_WIDTH = 8
COLUMN_NAMES = ("offered_requests", "offered_tokens", "limited_requests", "accepted_tokens", "accepted_inputs",
                "query_offered_requests", "query_limited_requests", "limited_tokens")


@dataclass
class Settings:
    rpm: float = 3000
    tpm: float = 1_000_000
    mode: str = "retry-after"     # retry-after | reset | none
    base_ms: float = 300.0
    per_token_ms: float = 0.02
    jitter: float = 0.25
    burst_s: float = 10.0         # bucket capacity, in seconds of the limit
    dim: int = 1536


class Bucket:
    def __init__(self, per_minute: float, burst_s: float) -> None:
        self.rate = per_minute / 60.0
        self.cap = max(1.0, self.rate * burst_s)
        self.level = self.cap
        self.t = time.monotonic()

    def _refill(self, now: float) -> None:
        now = max(now, self.t)          # a caller with an older clock reading must not take credit back
        self.level = min(self.cap, self.level + (now - self.t) * self.rate)
        self.t = now

    def wait_for(self, amount: float, now: float) -> float:
        """Seconds until ``amount`` fits (0 when it fits now). An amount over capacity waits for a full bucket."""
        self._refill(now)
        need = min(amount, self.cap) - self.level
        return 0.0 if need <= 0 else need / self.rate

    def take(self, amount: float) -> None:
        self.level -= amount


def window_max(series: dict[int, int], width: int) -> int:
    """Largest sum over ``width`` consecutive seconds of a sparse per-second series (idle seconds count as zero)."""
    if not series:
        return 0
    lo, hi = min(series), max(series)
    best = run = 0
    for s in range(lo, hi + 1):
        run += series.get(s, 0)
        if s - width >= lo:
            run -= series.get(s - width, 0)
        best = max(best, run)
    return best


class State:
    def __init__(self, s: Settings) -> None:
        self.s = s
        self.req = Bucket(s.rpm, s.burst_s)
        self.tok = Bucket(s.tpm, s.burst_s)
        self.t0 = time.monotonic()
        self.timeline: dict[int, list[int]] = {}
        self.batch_sizes: dict[int, int] = {}      # inputs per accepted request -> count
        self.in_flight = 0
        self.peak_in_flight = 0
        self.bodies_started = 0       # requests whose receipt began, before the body is read
        self.bodies_cut = 0           # requests whose sender went away before the body was complete
        rng = np.random.default_rng(11)
        bank = rng.standard_normal((4096, s.dim)).astype(np.float32)
        self.bank = bank / np.linalg.norm(bank, axis=1, keepdims=True)
        self.b64 = [base64.b64encode(v.tobytes()).decode() for v in self.bank]
        self.lists = None  # built lazily: only a client that asks for floats needs them

    def row(self, second: int) -> list[int]:
        return self.timeline.setdefault(second, [0] * ROW_WIDTH)

    def series(self, column: int) -> dict[int, int]:
        return {s: r[column] for s, r in self.timeline.items() if r[column]}


@functools.cache
def _encoder() -> Any:  # noqa: ANN401 - tiktoken's Encoding, or None
    try:
        import tiktoken

        return tiktoken.get_encoding("cl100k_base")
    except Exception as e:  # without a tokenizer the fake counts like a character estimate, and the numbers are not comparable
        print(f"WARNING fake provider: no cl100k tokenizer ({type(e).__name__}); counting len//4", file=sys.stderr, flush=True)
        return None


def _tokens(item: object) -> int:
    if isinstance(item, str):
        # A provider counts with its own tokenizer, as the client does (cl100k for the OpenAI models). len // 4 is 1.4x what that
        # gives on this text, so a bucket that charged the client's count ran over the limit and read as a limiter fault.
        enc = _encoder()
        if enc is not None:
            return max(1, len(enc.encode(item, disallowed_special=())))
        return max(1, len(item) // 4)
    if isinstance(item, list):
        return max(1, len(item))
    return 1


def _key(item: object) -> int:
    raw = item.encode() if isinstance(item, str) else repr(item).encode()
    return int.from_bytes(hashlib.blake2b(raw, digest_size=4).digest(), "little") % 4096


def _fmt_reset(seconds: float) -> str:
    return f"{seconds:.3f}s" if seconds < 60 else f"{int(seconds // 60)}m{seconds % 60:.0f}s"


async def embeddings(request: web.Request) -> web.Response:
    received = time.monotonic()                     # the receipt clock: before the body is read
    st: State = request.app[BOX]["state"]
    s = st.s
    st.bodies_started += 1
    try:
        body = await request.json()
    except (ConnectionResetError, asyncio.CancelledError):
        st.bodies_cut += 1
        # The sender went away mid-body (the driver cancels its in-flight requests when the run ends). There is nothing
        # to count or answer; returning quietly keeps a traceback per cut request out of the provider log.
        return web.Response(status=499)
    inputs = body.get("input")
    if isinstance(inputs, (str,)) or (isinstance(inputs, list) and inputs and isinstance(inputs[0], int)):
        inputs = [inputs]
    tokens = sum(_tokens(x) for x in inputs)
    is_query = str(body.get("model", "")).startswith("query-")
    row = st.row(int(received - st.t0))
    row[OFF_REQ] += 1
    row[OFF_TOK] += tokens
    if is_query:
        row[Q_OFF_REQ] += 1
    now = time.monotonic()            # admission time: the bucket clocks never run on the (older) receipt clock
    wait = max(st.req.wait_for(1, now), st.tok.wait_for(tokens, now))
    if wait > 0:
        row[LIM_REQ] += 1
        row[LIM_TOK] += tokens
        if is_query:
            row[Q_LIM_REQ] += 1
        headers: dict[str, str] = {}
        if s.mode == "retry-after":
            headers["Retry-After"] = str(max(1, math.ceil(wait)))
        elif s.mode == "reset":
            headers.update({
                "x-ratelimit-limit-requests": str(int(s.rpm)),
                "x-ratelimit-remaining-requests": str(max(0, int(st.req.level))),
                "x-ratelimit-reset-requests": _fmt_reset(st.req.wait_for(1, now)),
                "x-ratelimit-limit-tokens": str(int(s.tpm)),
                "x-ratelimit-remaining-tokens": str(max(0, int(st.tok.level))),
                "x-ratelimit-reset-tokens": _fmt_reset(st.tok.wait_for(tokens, now)),
            })
        return web.json_response(
            {"error": {"message": "Rate limit reached (bench)", "type": "requests", "param": None, "code": "rate_limit_exceeded"}},
            status=429, headers=headers,
        )
    st.req.take(1)
    st.tok.take(tokens)
    row[ACC_TOK] += tokens
    row[ACC_INPUTS] += len(inputs)
    st.batch_sizes[len(inputs)] = st.batch_sizes.get(len(inputs), 0) + 1
    st.in_flight += 1
    st.peak_in_flight = max(st.peak_in_flight, st.in_flight)
    try:
        delay = (s.base_ms + s.per_token_ms * tokens) / 1000.0 * random.lognormvariate(0.0, s.jitter)
        await asyncio.sleep(delay)
    finally:
        st.in_flight -= 1
    b64 = body.get("encoding_format") == "base64"
    if not b64 and st.lists is None:
        st.lists = [v.tolist() for v in st.bank]
    data = [
        {"object": "embedding", "index": i, "embedding": (st.b64 if b64 else st.lists)[_key(x)]}
        for i, x in enumerate(inputs)
    ]
    return web.json_response({
        "object": "list", "data": data, "model": body.get("model", "bench"),
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    })


def _totals(tl: dict[int, list[int]]) -> dict[str, int]:
    return {name: sum(r[i] for r in tl.values()) for i, name in enumerate(COLUMN_NAMES)}


async def stats(request: web.Request) -> web.Response:
    st: State = request.app[BOX]["state"]
    tot = _totals(st.timeline)
    offered_req = st.series(OFF_REQ)
    offered_tok = st.series(OFF_TOK)
    accepted_req = {s: r[OFF_REQ] - r[LIM_REQ] for s, r in st.timeline.items() if r[OFF_REQ] - r[LIM_REQ]}
    return web.json_response({
        "settings": asdict(st.s),
        "elapsed_s": round(time.monotonic() - st.t0, 2),
        "columns": list(COLUMN_NAMES),
        "totals": tot,
        "offered_requests": tot["offered_requests"],
        "accepted_requests": tot["offered_requests"] - tot["limited_requests"],
        "limited": tot["limited_requests"],
        "window_max": {
            "offered_requests_60s": window_max(offered_req, 60), "offered_tokens_60s": window_max(offered_tok, 60),
            "offered_requests_10s": window_max(offered_req, 10), "offered_tokens_10s": window_max(offered_tok, 10),
            "accepted_requests_60s": window_max(accepted_req, 60), "accepted_tokens_60s": window_max(st.series(ACC_TOK), 60),
        },
        "batch_sizes": {str(k): v for k, v in sorted(st.batch_sizes.items())},
        "peak_in_flight": st.peak_in_flight,
        "bodies_started": st.bodies_started, "bodies_cut": st.bodies_cut,
        "timeline": {str(k): v for k, v in sorted(st.timeline.items())},
    })


async def configure(request: web.Request) -> web.Response:
    body = await request.json()
    request.app[BOX]["state"] = State(Settings(**{**asdict(Settings()), **body}))
    return web.json_response({"ok": True, "settings": asdict(request.app[BOX]["state"].s)})


def make_app(settings: Settings) -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app[BOX] = {"state": State(settings)}
    app.router.add_post("/v1/embeddings", embeddings)
    app.router.add_get("/stats", stats)
    app.router.add_post("/config", configure)
    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18080)
    args = ap.parse_args()
    web.run_app(make_app(Settings()), host=args.host, port=args.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
