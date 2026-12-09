"""Registers the fake provider as the org's multimodal chat model on a running stack, for ``parsing-page-ocr-cost.yml``.

    PIPESHUB_BASE_URL=http://localhost:3000 PIPESHUB_TEST_USER_EMAIL=... PIPESHUB_TEST_USER_PASSWORD=... \
        python perf/seed_fake_ai.py http://fake-ai:8080/v1

Uses the same seeding as the cost-class benchmark (``bench_costclass.register_fake_ai``). Prints the seeded model count.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for path in (_HERE, _HERE.parent):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _load() -> tuple[object, object]:
    """``(PipeshubClient, bench_costclass)``. The benchmark module puts ``helper/`` on the path that holds the client, so it is
    imported first."""
    import bench_costclass as bench
    from pipeshub_client import PipeshubClient

    return PipeshubClient, bench


def main(endpoint: str) -> int:
    PipeshubClient, bench = _load()

    base_url = os.environ["PIPESHUB_BASE_URL"].rstrip("/")
    os.environ["PIPESHUB_BASE_URL"] = base_url
    bench.ensure_credentials(base_url)
    client = PipeshubClient(base_url=base_url, timeout_seconds=60)
    seeded = bench.register_fake_ai(client, endpoint, fake_embeddings=False)
    print(f"seeded {len(seeded)} model(s)")
    return 0 if seeded else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
