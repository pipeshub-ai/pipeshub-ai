"""Who gives way to whom at the model provider: chat, indexing and classification at once, against a stand-in provider.

    python tests/perf/bench_model_budget_priority.py run --situation known --seed 1 --out DIR [--checkout OTHER/backend/python]

What is real: the gateway, its cap, the shared budget and the fleet breaker of the checkout, the chat model and its SDK (built by
``aimodels``), HTTP, a Redis (``BENCH_REDIS_URL``), and one process for the provider, one for chat and one per indexing replica.
What is not: the provider, which only waits and refuses, and the files, which are waits around their model calls. A classify job that
a refusal ends is sent again as the stage does it: 30 to 45 s after the first failed send, 2 to 3 minutes after the second, failed
after the third; one that was never sent waits 15 s, 1, 4, then 5 minutes.

Time runs ``--scale`` times faster in every process alike (clocks, sleeps, timeouts and the store's clock), so the product's own
minutes are waited for in seconds. Every figure is in the product's time. ``--checkout`` runs the same load on another version.

Situations: ``known`` (the provider allows ``ROOM`` requests a minute and the model's entry says so; its embedding model ``EMBED_ROOM``), ``unknown`` (it allows as many
and nobody told us), ``queue`` (it serves 8 at once, refuses nothing and answers late), ``burst`` (as ``unknown``, a chat minute every
three), ``backlog`` (1,520 files in four minutes, two calls of five seconds each, a gateway that refuses more than 16 at once).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import logging
import os
import random
import selectors
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOM = 140  # requests a minute to the chat model
EMBED_ROOM = 500  # and to the embedding model, which has a limit of its own
PLACES = 8
SECONDS = {"known": 300, "unknown": 300, "queue": 900, "burst": 540, "backlog": 7200}
CHAT_PER_S = {"known": 0.5, "unknown": 0.5, "queue": 0.5, "burst": 1.5, "backlog": 0.33}
WARM = 60  # seconds left out of the figures: every version starts from an empty state
BURST = ((120, 180), (300, 360))
FILES, ARRIVE_S, GATE = 1520, 240, 16

_REAL = (time.time, time.monotonic, time.perf_counter)


class FastSelector(selectors.DefaultSelector):
    scale = 1.0

    def select(self, timeout=None):  # noqa: ANN201
        return super().select(None if timeout is None else timeout / self.scale)


def hurry(scale: float, base: float) -> asyncio.AbstractEventLoop:
    """Make this process's clocks run ``scale`` times faster from ``base`` on, and return a loop that waits accordingly."""
    wall, mono, perf = _REAL
    m0 = mono()
    time.time = lambda: base + (wall() - base) * scale
    time.monotonic = lambda: m0 + (mono() - m0) * scale
    time.perf_counter = lambda: (perf()) * scale
    FastSelector.scale = scale
    loop = asyncio.SelectorEventLoop(FastSelector())
    asyncio.set_event_loop(loop)
    return loop


# -- the provider ---------------------------------------------------------------------------------------------------------------


async def provider(args: argparse.Namespace) -> None:
    from aiohttp import web

    log: list[tuple] = []
    recent: collections.deque[float] = collections.deque()
    running = 0
    places = asyncio.Semaphore(PLACES)

    async def chat(request: web.Request) -> web.StreamResponse:
        nonlocal running
        body = await request.json()
        who, seconds = [*body["messages"][-1]["content"].split("|"), "0.2"][:2]
        who = who if who in ("query", "index", "classify") else "classify"  # the gateway asks "ping" before it trusts a provider again
        came = time.time()
        while recent and recent[0] <= came - 60:
            recent.popleft()
        s = args.situation
        full = running >= GATE if s == "backlog" else s != "queue" and len(recent) >= ROOM
        if full:
            log.append((came, who, 429, 0.0))
            wait = {} if s != "known" else {"Retry-After": str(round(max(0.5, recent[0] + 60 - came), 2))}
            return web.json_response({"error": {"message": "Rate limit reached", "type": "requests", "code": "rate_limit_exceeded"}}, status=429, headers=wait)
        recent.append(came)
        running += 1
        try:
            async with places if s == "queue" else contextlib.nullcontext():
                await asyncio.sleep(float(seconds))
        finally:
            running -= 1
        log.append((came, who, 200, time.time() - came))
        usage = {"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000}
        return web.json_response({
            "id": "x", "object": "chat.completion", "created": 1, "model": "standin", "usage": usage,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })

    embedded: collections.deque[float] = collections.deque()

    async def embed(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        who, came = str(body["input"][0]).split("|")[0], time.time()
        while embedded and embedded[0] <= came - 60:
            embedded.popleft()
        if args.situation not in ("queue", "backlog") and len(embedded) >= EMBED_ROOM:
            log.append((came, who, 429, 0.0))
            return web.json_response({"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}}, status=429)
        embedded.append(came)
        await asyncio.sleep(0.3)
        log.append((came, who, 200, 0.3))
        data = [{"object": "embedding", "index": i, "embedding": [0.1, 0.2, 0.3]} for i in range(len(body["input"]))]
        return web.json_response({"object": "list", "model": "embed", "data": data, "usage": {"prompt_tokens": 9, "total_tokens": 9}})

    app = web.Application()
    app.router.add_post("/v1/embeddings", embed)
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", args.port).start()
    while not args.stop.exists():  # noqa: ASYNC110 - the file is another process's
        await asyncio.sleep(1)
    write(args, "provider", log)


# -- the product's side -----------------------------------------------------------------------------------------------------------


def write(args: argparse.Namespace, name: str, data: object) -> None:
    (args.out / f"{name}.json").write_text(json.dumps(data))


def product(args: argparse.Namespace, name: str):  # noqa: ANN201
    """The checkout's own model, store and log, bound as a service binds them."""
    import redis.asyncio as aioredis

    from app.services.llm_gateway import fleet_breaker, rate_bucket, rate_bucket_lua
    from app.services.llm_gateway.embed_rate import embed_limiter_of
    from app.services.llm_gateway.fleet_redis import FleetRedis, bind_fleet_redis
    from app.utils.aimodels import get_embedding_model, get_generator_model

    logging.disable(logging.NOTSET)
    root = logging.getLogger()
    root.handlers[:] = [logging.NullHandler()]
    for logger in logging.Logger.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.handlers.clear()
            logger.propagate = True
    lines = logging.FileHandler(args.out / f"{name}.log")
    lines.addFilter(lambda r: r.getMessage().startswith(("model_budget.", "Indexing model calls")))
    from app.utils.logger import log_record_fields

    lines.setFormatter(type("Json", (logging.Formatter,), {"format": lambda _s, r: json.dumps(
        {"time": round(r.created, 3), "service": name, "message": r.getMessage(), **log_record_fields(r)}, default=str)})())
    root.addHandler(lines)
    root.setLevel(logging.INFO)

    rate_bucket.RATE_BUCKET_LUA = rate_bucket_lua.render(
        f"local t = redis.call('TIME'); local now = math.floor(({args.base} + ((tonumber(t[1]) + tonumber(t[2]) / 1000000) - {args.base}) * {args.scale}) * 1000000)"
    )
    client = aioredis.from_url(os.environ["BENCH_REDIS_URL"])
    fleet_breaker.bind_install_secret("bench")
    bind_fleet_redis(FleetRedis(lambda: client, args.namespace, clock_ms=lambda: int(time.time() * 1000)))
    rate_bucket.set_home_loop(asyncio.get_running_loop())
    configuration = {"model": "standin", "apiKey": "bench", "endpoint": f"http://127.0.0.1:{args.port}/v1"}
    if args.situation == "known":
        configuration["rateLimit"] = {"requestsPerMinute": ROOM}
    entry = {"provider": "openAICompatible", "configuration": configuration}
    embeddings = {**configuration, "model": "embed"}
    embedding_model = get_embedding_model("openAICompatible", {"provider": "openAICompatible", "configuration": embeddings})
    if args.situation == "known":
        embed_limiter_of(embedding_model).registry.set(embed_limiter_of(embedding_model).key, rate_bucket.RateLimits(rpm=EMBED_ROOM))
    return (lambda retries: get_generator_model("openAICompatible", entry, None, sdk_retries=retries)), embedding_model


async def chat(args: argparse.Namespace) -> None:
    build, embeddings = product(args, "chat")
    model, searches = build(None), []
    rng, t0, calls, tasks = random.Random(args.seed), args.start, [], set()

    async def ask(seconds: float) -> None:
        asked, outcome = time.time(), "ok"
        try:
            await model.ainvoke(f"query|{seconds:.2f}|" + "x" * 3000)
        except Exception as e:
            outcome = type(e).__name__
        calls.append((asked, time.time() - asked, seconds, outcome))

    async def search() -> None:
        asked, outcome = time.time(), "ok"
        try:
            await embeddings.aembed_query("search|what does the plan say")
        except Exception as e:
            outcome = type(e).__name__
        searches.append((asked, time.time() - asked, 0.3, outcome))

    await asyncio.sleep(t0 - time.time())
    while not args.stop.exists():
        await asyncio.sleep(rng.expovariate(CHAT_PER_S[args.situation]))
        if args.situation == "burst" and not any(a <= time.time() - t0 < b for a, b in BURST):
            continue
        for work in (ask(rng.lognormvariate(1.25, 0.35)), search()):
            task = asyncio.create_task(work)
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    await asyncio.wait(tasks or {asyncio.create_task(asyncio.sleep(0))}, timeout=30)
    write(args, "chat", calls)
    write(args, "search", searches)


async def indexing(args: argparse.Namespace) -> None:
    from app.services.llm_gateway.embed_rate import admission_scope, embed_limiter_of
    from app.services.llm_gateway.embedding_gateway import get_embedding_gateway
    from app.services.llm_gateway.gateway import (
        get_llm_gateway,
        llm_job,
        provider_key,
    )
    from app.utils import concurrency
    from app.utils.llm import LLMUnavailableError

    name = f"indexing{args.replica}"
    build, embeddings = product(args, name)
    model, limiter = build(0), embed_limiter_of(embeddings)
    gateway, rng = get_llm_gateway(), random.Random(args.seed * 100 + args.replica)
    ceiling = getattr(concurrency, "indexing_llm_ceiling", lambda: concurrency.MAX_CONCURRENT_INDEXING_LLM_CALLS)()
    in_job = getattr(concurrency, "indexing_llm_job", contextlib.nullcontext)
    backlog = args.situation == "backlog"
    ready: asyncio.PriorityQueue = asyncio.PriorityQueue()
    out: dict[str, list] = {"indexed": [], "classified": [], "failed": [], "limits": []}
    ids = iter(range(10**9))

    async def call(who: str, seconds: float, site: str) -> None:
        await gateway.invoke(model, f"{who}|{seconds:.2f}|" + "x" * 3000, provider=provider_key(model), call_site=site)

    def classify_later(due: float, came: float, sends: int, waits: int) -> None:
        ready.put_nowait((due, next(ids), came, sends, waits))

    try:
        from app.services.llm_gateway.throttle_pause import pause_of

        refusals = {"pause": pause_of(embeddings)}
    except ImportError:
        refusals = {}

    async def embed() -> None:
        """One batch of a file's blocks, as the vector store sends it: admitted by its bucket when the limit is known, else paused
        by the refusals its process has seen."""
        texts = ["embed|a block"]
        while True:
            try:
                if limiter is None or limiter.limits is None:
                    await get_embedding_gateway().call(lambda: embeddings.aembed_documents(texts), **refusals)
                else:
                    ticket = await limiter.bucket.admit(limiter.cost(texts))
                    with admission_scope(ticket):
                        await embeddings.aembed_documents(texts)
                    await limiter.bucket.settle(ticket, ticket.charged, ok=True)
                return
            except Exception as e:
                if not getattr(e, "rate_limited", False):
                    print("embed", type(e).__name__, str(e)[:200], file=sys.stderr, flush=True)
                await asyncio.sleep(max(2.0, getattr(e, "retry_after", None) or 0.0))

    async def index_files() -> None:
        """A sync that never runs out of files. One in five has a table, whose description needs the model."""
        while True:
            await asyncio.sleep(rng.uniform(1.0, 2.0))
            for _ in range(2):
                await embed()
            if rng.random() < 1 / 5:
                while True:
                    try:
                        await call("index", rng.lognormvariate(1.0, 0.3), "table_summary")
                        break
                    except LLMUnavailableError as e:
                        await asyncio.sleep(max(15.0, e.retry_after or 0.0))
                    except Exception:
                        await asyncio.sleep(15)
            out["indexed"].append(time.time())
            classify_later(time.time(), time.time(), 0, 0)

    async def arrive() -> None:
        for _ in range(FILES):
            await asyncio.sleep(ARRIVE_S / FILES)
            classify_later(time.time(), time.time(), 0, 0)

    async def classify(job: tuple) -> None:
        _, key, came, sends, waits = job
        # Two calls of a job: one for the classification, one for the summary.
        seconds = [random.Random(args.seed * 7919 + key * 2 + i).lognormvariate(1.56, 0.3) for i in range(2 if backlog else 1)]
        async with in_job():
            with llm_job(f"{name}:{key}"):
                try:
                    for s in seconds:
                        await call("classify", s, "classify")
                except Exception as e:
                    now = time.time()
                    if getattr(e, "sent", True):
                        if sends + 1 >= 3:
                            out["failed"].append(now)
                        else:
                            classify_later(now + (30 if sends == 0 else 120) * rng.uniform(1, 1.5), came, sends + 1, waits)
                    else:
                        wait = max((15, 60, 240, 300)[min(waits, 3)], getattr(e, "retry_after", None) or 0)
                        classify_later(now + wait, came, sends, waits + 1)
                    return
        out["classified"].append((time.time(), came))

    async def consumer() -> None:
        while True:
            job = await ready.get()
            if job[0] > time.time():
                ready.put_nowait(job)
                await asyncio.sleep(0.25)
                continue
            await classify(job)

    async def watch() -> None:
        while True:
            out["limits"].append((time.time(), gateway.limiter.limit, gateway.limiter.in_use))
            await asyncio.sleep(1)

    await asyncio.sleep(args.start - time.time())
    if not backlog:
        for _ in range(400):  # what an earlier sync left to classify
            classify_later(time.time(), time.time(), 0, 0)
    work = [arrive()] if backlog else [index_files() for _ in range(6)]
    tasks = [asyncio.create_task(c) for c in (*work, *(consumer() for _ in range(ceiling)), watch())]
    while not args.stop.exists():
        await asyncio.sleep(1)
        if backlog and len(out["classified"]) + len(out["failed"]) >= FILES:
            args.stop.touch()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    write(args, name, out)


# -- one run ---------------------------------------------------------------------------------------------------------------------


def run(args: argparse.Namespace) -> None:
    args.out.mkdir(parents=True, exist_ok=True)
    ours = args.out / ".benchmark-run"  # an interrupted run leaves it too
    if any(args.out.iterdir()) and not ours.exists():
        raise SystemExit(f"{args.out} holds files that are not an earlier run's")
    for old in args.out.iterdir():
        old.unlink()
    ours.touch()
    replicas = 1 if args.situation == "backlog" else 2
    base = _REAL[0]()
    start = base + 14 * args.scale  # the processes import the product first
    common = [
        "--situation", args.situation, "--seed", str(args.seed), "--out", str(args.out), "--scale", str(args.scale), "--port", str(args.port),
        "--base", f"{base:.3f}", "--start", f"{start:.3f}", "--namespace", f"bench{uuid.uuid4().hex[:8]}",
    ]
    env = {**os.environ, "PYTHONPATH": str(args.checkout), "LOG_LEVEL": "INFO"}
    env.pop("INDEXING_LLM_MAX_CONCURRENCY", None)
    roles = [["provider"], ["chat"], *(["indexing", "--replica", str(i)] for i in range(replicas))]
    with (args.out / "errors.txt").open("w") as errors:
        children = [
            subprocess.Popen([sys.executable, __file__, *role, *common], env=env, cwd=args.checkout, stdout=errors, stderr=errors) for role in roles
        ]
        ends = _REAL[0]() + 14 + SECONDS[args.situation] / args.scale
        stop = args.out / "stop"
        while _REAL[0]() < ends and not stop.exists() and all(c.poll() is None for c in children):
            time.sleep(0.2)
        stop.touch()
        for c in children:
            with contextlib.suppress(subprocess.TimeoutExpired):
                c.wait(60)
            if c.poll() is None:
                c.kill()
    (args.out / "run.json").write_text(json.dumps({"start": start, "situation": args.situation, "seed": args.seed, "scale": args.scale}))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("role", choices=("run", "provider", "chat", "indexing"))
    p.add_argument("--situation", choices=tuple(SECONDS), required=True)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[2])
    p.add_argument("--scale", type=float, default=5.0)
    p.add_argument("--port", type=int, default=18431)
    p.add_argument("--base", type=float, default=0.0)
    p.add_argument("--start", type=float, default=0.0)
    p.add_argument("--namespace", default="bench")
    p.add_argument("--replica", type=int, default=0)
    args = p.parse_args()
    args.stop = args.out / "stop"
    if args.role == "run":
        run(args)
        return
    loop = hurry(args.scale, args.base)
    loop.run_until_complete({"provider": provider, "chat": chat, "indexing": indexing}[args.role](args))
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
