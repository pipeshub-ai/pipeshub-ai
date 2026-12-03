"""How long a large embeddings reply holds the event loop, with and without the response adapter.

A unit test must not gate on a scheduling limit (a descheduled test process, or a machine that decodes the fixture quickly, fails it for
nothing); where the decode runs is asserted there by thread identity. This measures the stall itself (the unit file's former wall-clock checks, a 50 x 3072 float reply
through the client with no stretch of 20 ms in which the loop could not run, are read from this output).

Run from backend/python, on a quiet machine:

    python tests/perf/bench_embedding_loop_stall.py [--runs 5]

Not collected by pytest (no ``test_`` prefix).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.utils.aimodels import get_embedding_model
from tests.unit.utils.embedding_fake_server import FakeEmbeddingServer, make_vectors


class _Big(FakeEmbeddingServer):
    def vectors_for(self, count: int) -> list[list[float]]:
        return make_vectors(count, 30000)


async def _worst_stall_ms(adapted: bool) -> float:
    server = _Big(mode="float").start()
    try:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": server.base_url}}
        target = "app.utils.embedding_response_adapter.decode_embedding_responses"
        with nullcontext() if adapted else patch(target, new=lambda model: model):
            model = get_embedding_model("together", config)
            await model.aembed_query("warm")
            worst, stop, tick = 0.0, False, 0.002

            async def beat() -> None:
                nonlocal worst
                last = time.perf_counter()
                while not stop:
                    await asyncio.sleep(tick)
                    now = time.perf_counter()
                    worst = max(worst, now - last - tick)
                    last = now

            task = asyncio.create_task(beat())
            await asyncio.sleep(0.05)
            worst = 0.0
            await model.aembed_documents(["a", "b", "c"])
            stop = True
            await task
        return worst * 1000.0
    finally:
        server.stop()


async def main(runs: int) -> None:
    for adapted in (False, True):
        worst = [await _worst_stall_ms(adapted) for _ in range(runs)]
        print(f"adapter {'on ' if adapted else 'off'}: worst loop stall {min(worst):7.1f} ms (best of {runs}), {max(worst):7.1f} ms (worst)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=5)
    asyncio.run(main(parser.parse_args().runs))
