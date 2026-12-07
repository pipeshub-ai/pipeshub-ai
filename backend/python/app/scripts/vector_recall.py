"""Operator command: measure how much of exact search a Qdrant collection's approximate search finds (recall@k).

    QDRANT_API_KEY=... python -m app.scripts.vector_recall --collection records --samples 50 --k 10 \\
        --config default --config ef=128 --config ef=256,oversampling=2 --config ef=64,rescore=false

It samples ``--samples`` stored points at random (with their vectors) and uses each as a query. Every
query runs once as exact search (``exact: true``, quantization ignored unless ``--truth quantized``)
and once per ``--config`` as approximate search; recall@k is the share of the exact top k the
approximate top k contains. The query point itself is dropped from both lists, so a point never
counts as finding itself. Prints recall and latency percentiles (client wall time and Qdrant's own
``time``) per config.

It only reads: random sample, count, collection info and search requests. Requests go one at a
time by default (``--concurrency``) with ``--sleep`` seconds after each, and every request body is
kept under ``--max-body-kb``. Exact search reads the full-precision vectors of every point the
filter admits, once per query: on a large collection whose vectors sit on disk that is a full scan
from disk per query and it evicts the page cache that approximate search lives on. The command
estimates that scan and refuses one above ``--max-exact-scan-gib`` per query unless
``--allow-large-scan`` is given; run it off-peak, with few samples, or with a filter.

Connection: ``--url`` or ``QDRANT_URL``, else ``http://$QDRANT_HOST:$QDRANT_PORT`` (localhost:6333).
The API key is read from the environment variable named by ``--api-key-env`` (``QDRANT_API_KEY``)
or from ``--api-key-file``; it is never printed.

Config keys (comma-separated ``key=value``): ``ef`` (hnsw_ef), ``rescore``, ``oversampling``,
``ignore`` (search the full-precision vectors, not the quantized ones), ``indexed_only``.
``default`` sends no search params: the collection's own defaults.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.services.vector_db.qdrant.memory_sizing import original_bytes

EXIT_FAILED = 2
SAMPLE_PAGE = 16
DEFAULT_MAX_BODY_KB = 100
TRUTH_FULL = "full"
TRUTH_QUANTIZED = "quantized"

_BOOL = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


@dataclass(frozen=True)
class SearchConfig:
    """One approximate-search setting to measure."""

    label: str
    hnsw_ef: int | None = None
    rescore: bool | None = None
    oversampling: float | None = None
    ignore_quantization: bool | None = None
    indexed_only: bool | None = None

    def params(self) -> dict[str, Any]:
        params: dict[str, Any] = {"exact": False}
        if self.hnsw_ef is not None:
            params["hnsw_ef"] = self.hnsw_ef
        if self.indexed_only is not None:
            params["indexed_only"] = self.indexed_only
        quantization: dict[str, Any] = {}
        if self.ignore_quantization is not None:
            quantization["ignore"] = self.ignore_quantization
        if self.rescore is not None:
            quantization["rescore"] = self.rescore
        if self.oversampling is not None:
            quantization["oversampling"] = self.oversampling
        if quantization:
            params["quantization"] = quantization
        return params


def _err(message: str) -> None:
    sys.stderr.write(message + "\n")


def _parse_bool(key: str, value: str) -> bool:
    try:
        return _BOOL[value.strip().lower()]
    except KeyError:
        raise ValueError(f"{key}={value!r} is not true or false") from None


def parse_config(spec: str) -> SearchConfig:
    """``ef=128,oversampling=2`` -> SearchConfig. ``default`` (or empty) sends no params."""
    text = spec.strip()
    if text in ("", "default"):
        return SearchConfig(label="default")
    values: dict[str, Any] = {}
    for part in text.split(","):
        key, sep, value = part.partition("=")
        key = key.strip().lower()
        if not sep or not value.strip():
            raise ValueError(f"{part!r} is not key=value")
        if key in ("ef", "hnsw_ef"):
            ef = int(value)
            if ef < 1:
                raise ValueError("ef must be at least 1")
            values["hnsw_ef"] = ef
        elif key == "rescore":
            values["rescore"] = _parse_bool(key, value)
        elif key == "oversampling":
            oversampling = float(value)
            if not math.isfinite(oversampling) or oversampling < 1:
                raise ValueError("oversampling must be a number of at least 1")
            values["oversampling"] = oversampling
        elif key in ("ignore", "ignore_quantization"):
            values["ignore_quantization"] = _parse_bool(key, value)
        elif key == "indexed_only":
            values["indexed_only"] = _parse_bool(key, value)
        else:
            raise ValueError(f"unknown config key {key!r} (ef, rescore, oversampling, ignore, indexed_only)")
    return SearchConfig(label=text, **values)


def truth_params(truth: str) -> dict[str, Any]:
    """Exact search; over the full-precision vectors unless ``truth`` is ``quantized``."""
    if truth == TRUTH_QUANTIZED:
        return {"exact": True, "quantization": {"rescore": True}}
    return {"exact": True, "quantization": {"ignore": True}}


def _compact(value: float) -> float:
    # Seven significant digits are what a float32 holds; the rest only makes the body longer.
    return float(f"{value:.7g}")


def query_body(
    vector: list[float],
    *,
    using: str | None,
    limit: int,
    params: dict[str, Any],
    query_filter: dict[str, Any] | None,
    max_body_bytes: int,
) -> bytes:
    """The JSON body of one ``/points/query`` request, refused when it is over ``max_body_bytes``."""
    body: dict[str, Any] = {
        "query": [_compact(x) for x in vector],
        "limit": limit,
        "params": params,
        "with_payload": False,
        "with_vector": False,
    }
    if using:
        body["using"] = using
    if query_filter:
        body["filter"] = query_filter
    data = json.dumps(body, separators=(",", ":")).encode()
    if len(data) > max_body_bytes:
        raise ValueError(f"a query body is {len(data)} bytes, over the {max_body_bytes}-byte limit")
    return data


def top_ids(points: list[dict[str, Any]], self_id: Any, k: int) -> list[Any]:  # noqa: ANN401 - Qdrant ids are int or str
    """The ids of the first ``k`` hits that are not the query point itself."""
    return [p["id"] for p in points if p.get("id") != self_id][:k]


def recall_at_k(approx: list[Any], exact: list[Any], k: int) -> float | None:
    """Share of the exact top k that the approximate top k holds; None when exact search found nothing."""
    truth = exact[:k]
    if not truth:
        return None
    return len(set(approx[:k]) & set(truth)) / len(truth)


def percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolated percentile (0-100) of ``values``; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * pct / 100.0
    lo, hi = math.floor(rank), math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)


def latency_summary(ms: list[float]) -> dict[str, float | None]:
    def r(v: float | None) -> float | None:
        return None if v is None else round(v, 2)

    return {"p50": r(percentile(ms, 50)), "p90": r(percentile(ms, 90)), "p99": r(percentile(ms, 99)),
            "max": r(max(ms) if ms else None)}


@dataclass
class ConfigResult:
    label: str
    params: dict[str, Any]
    recalls: list[float] = field(default_factory=list)
    client_ms: list[float] = field(default_factory=list)
    server_ms: list[float] = field(default_factory=list)
    errors: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "config": self.label,
            "params": self.params,
            "queries": len(self.client_ms),
            "errors": self.errors,
            "recall_mean": round(sum(self.recalls) / len(self.recalls), 4) if self.recalls else None,
            "recall_p10": None if not self.recalls else round(percentile(self.recalls, 10) or 0.0, 4),
            "recall_min": round(min(self.recalls), 4) if self.recalls else None,
            "client_ms": latency_summary(self.client_ms),
            "server_ms": latency_summary(self.server_ms),
        }


def pick_vector(info: dict[str, Any], requested: str | None) -> tuple[str | None, dict[str, Any]]:
    """The dense vector to query (None for an unnamed one) and its params (size, datatype), from the collection info."""
    vectors = ((info.get("config") or {}).get("params") or {}).get("vectors") or {}
    if "size" in vectors:
        if requested:
            raise ValueError(f"the collection has one unnamed vector; drop --using {requested}")
        return None, vectors
    named = {name: v for name, v in vectors.items() if isinstance(v, dict) and "size" in v}
    if requested:
        if requested not in named:
            raise ValueError(f"no dense vector named {requested!r}; the collection has {sorted(named)}")
        return requested, named[requested]
    if "dense" in named:
        return "dense", named["dense"]
    if len(named) == 1:
        name = next(iter(named))
        return name, named[name]
    raise ValueError(f"name the vector to query with --using; the collection has {sorted(named)}")


def exact_scan_bytes(matching_points: int, vector: dict[str, Any], truth: str) -> int:
    """What one exact query reads: every admitted point's vector, full precision (in its datatype) or int8."""
    dimension = int(vector["size"])
    per_point = dimension + 4 if truth == TRUTH_QUANTIZED else dimension * original_bytes(vector)
    return matching_points * per_point


def resolve_url(url: str | None, env: dict[str, str]) -> str:
    if url:
        return url.rstrip("/")
    if env.get("QDRANT_URL"):
        return env["QDRANT_URL"].rstrip("/")
    host = env.get("QDRANT_HOST") or "localhost"
    port = env.get("QDRANT_PORT") or "6333"
    return f"http://{host}:{port}"


def resolve_api_key(env_name: str, key_file: str | None, env: dict[str, str]) -> str | None:
    if key_file:
        return Path(key_file).read_text().strip() or None
    return (env.get(env_name) or "").strip() or None


class QdrantReader:
    """The few read-only REST calls the measurement needs, paced and one body size at most."""

    def __init__(
        self, client: Any, collection: str, *, concurrency: int, sleep_s: float,  # noqa: ANN401 - httpx.AsyncClient
        max_body_bytes: int | None = None,
    ) -> None:
        self._client = client
        self._base = f"/collections/{quote(collection, safe='')}"
        self._gate = asyncio.Semaphore(concurrency)
        self._sleep_s = sleep_s
        self._max_body_bytes = max_body_bytes

    async def _call(self, method: str, path: str, body: bytes | None = None) -> tuple[dict[str, Any], float]:
        # Every request, not only the queries: a large --filter makes the count and sample bodies large too.
        if body is not None and self._max_body_bytes is not None and len(body) > self._max_body_bytes:
            raise ValueError(f"a request body is {len(body)} bytes, over the {self._max_body_bytes}-byte limit")
        async with self._gate:
            start = time.perf_counter()
            response = await self._client.request(
                method, self._base + path, content=body,
                headers={"content-type": "application/json"} if body is not None else None,
            )
            elapsed_ms = (time.perf_counter() - start) * 1000
            if self._sleep_s:
                await asyncio.sleep(self._sleep_s)
        if response.status_code >= 400:
            try:
                detail = (response.json().get("status") or {}).get("error")
            except ValueError:
                detail = None
            raise RuntimeError(f"Qdrant answered {response.status_code} to {method} {self._base + path}: {detail or 'no detail'}")
        return response.json(), elapsed_ms

    async def info(self) -> dict[str, Any]:
        data, _ = await self._call("GET", "")
        return data.get("result") or {}

    async def count(self, query_filter: dict[str, Any] | None) -> int:
        body: dict[str, Any] = {"exact": False}
        if query_filter:
            body["filter"] = query_filter
        data, _ = await self._call("POST", "/points/count", json.dumps(body).encode())
        return int((data.get("result") or {}).get("count") or 0)

    async def sample(self, n: int, using: str | None, query_filter: dict[str, Any] | None) -> list[tuple[Any, list[float]]]:
        """Up to ``n`` distinct random points with their vectors, a page at a time."""
        found: dict[Any, list[float]] = {}
        stale_pages = 0
        while len(found) < n and stale_pages < 5:
            body: dict[str, Any] = {"query": {"sample": "random"}, "limit": min(SAMPLE_PAGE, n - len(found)),
                                    "with_payload": False, "with_vector": [using] if using else True}
            if query_filter:
                body["filter"] = query_filter
            data, _ = await self._call("POST", "/points/query", json.dumps(body).encode())
            before = len(found)
            for point in (data.get("result") or {}).get("points") or []:
                vector = point.get("vector")
                if isinstance(vector, dict):
                    vector = vector.get(using) if using else None
                if isinstance(vector, list) and point["id"] not in found:
                    found[point["id"]] = vector
            stale_pages = stale_pages + 1 if len(found) == before else 0
        return list(found.items())

    async def search(self, body: bytes) -> tuple[list[dict[str, Any]], float, float | None]:
        data, client_ms = await self._call("POST", "/points/query", body)
        server_s = data.get("time")
        points = (data.get("result") or {}).get("points") or []
        return points, client_ms, None if server_s is None else float(server_s) * 1000


async def measure(reader: QdrantReader, queries: list[tuple[Any, list[float]]], configs: list[SearchConfig], *,
                  using: str | None, k: int, truth: str, query_filter: dict[str, Any] | None,
                  max_body_bytes: int) -> tuple[ConfigResult, list[ConfigResult]]:
    exact = ConfigResult(label=f"exact ({truth})", params=truth_params(truth))
    results = [ConfigResult(label=c.label, params=c.params()) for c in configs]

    async def one(point_id: Any, vector: list[float]) -> None:  # noqa: ANN401
        def body(params: dict[str, Any]) -> bytes:
            return query_body(vector, using=using, limit=k + 1, params=params, query_filter=query_filter,
                              max_body_bytes=max_body_bytes)

        try:
            points, client_ms, server_ms = await reader.search(body(exact.params))
        except Exception as exc:
            exact.errors += 1
            _err(f"exact search failed: {exc}")
            return
        truth_ids = top_ids(points, point_id, k)
        exact.client_ms.append(client_ms)
        if server_ms is not None:
            exact.server_ms.append(server_ms)
        for result in results:
            try:
                points, client_ms, server_ms = await reader.search(body(result.params))
            except Exception as exc:
                result.errors += 1
                _err(f"search {result.label} failed: {exc}")
                continue
            recall = recall_at_k(top_ids(points, point_id, k), truth_ids, k)
            if recall is not None:
                result.recalls.append(recall)
            result.client_ms.append(client_ms)
            if server_ms is not None:
                result.server_ms.append(server_ms)

    await asyncio.gather(*(one(pid, vec) for pid, vec in queries))
    return exact, results


def render_table(report: dict[str, Any]) -> str:
    lines = [
        f"collection={report['collection']} points={report['points']} vector={report['vector'] or '(unnamed)'} "
        f"dim={report['dimension']} k={report['k']} queries={report['queries']} truth={report['truth']}",
        f"{'config':<36} {'recall':>7} {'p10':>6} {'min':>6} {'cli p50':>8} {'cli p90':>8} {'cli p99':>8} "
        f"{'srv p50':>8} {'srv p99':>8} {'err':>4}",
    ]
    for row in [report["exact"], *report["configs"]]:
        c, s = row["client_ms"], row["server_ms"]

        def f(v: float | None, w: int) -> str:
            return f"{'-' if v is None else v:>{w}}"

        lines.append(
            f"{row['config'][:36]:<36} {f(row['recall_mean'], 7)} {f(row['recall_p10'], 6)} {f(row['recall_min'], 6)} "
            f"{f(c['p50'], 8)} {f(c['p90'], 8)} {f(c['p99'], 8)} {f(s['p50'], 8)} {f(s['p99'], 8)} {row['errors']:>4}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.vector_recall",
        description="Measure a Qdrant collection's approximate-search recall@k against exact search (read-only).",
    )
    parser.add_argument("--collection", default="records")
    parser.add_argument("--url", help="Qdrant REST URL (default: QDRANT_URL, else http://$QDRANT_HOST:$QDRANT_PORT)")
    parser.add_argument("--api-key-env", default="QDRANT_API_KEY", help="environment variable holding the API key")
    parser.add_argument("--api-key-file", help="file holding the API key (instead of the environment)")
    parser.add_argument("--using", help="named dense vector to query (default: 'dense', or the only one)")
    parser.add_argument("--samples", type=int, default=20, help="stored points to use as queries")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--config", action="append", dest="configs", metavar="SPEC",
                        help="approximate-search setting, repeatable (e.g. ef=128,oversampling=2); default: 'default'")
    parser.add_argument("--filter", help="Qdrant filter JSON applied to the sample and to every search")
    parser.add_argument("--truth", choices=(TRUTH_FULL, TRUTH_QUANTIZED), default=TRUTH_FULL,
                        help="exact search over full-precision vectors (default) or over the quantized ones")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--sleep", type=float, default=0.2, help="seconds to wait after each request")
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds per request")
    parser.add_argument("--max-body-kb", type=int, default=DEFAULT_MAX_BODY_KB)
    parser.add_argument("--max-exact-scan-gib", type=float, default=2.0,
                        help="refuse when one exact query would read more than this, unless --allow-large-scan")
    parser.add_argument("--allow-large-scan", action="store_true")
    parser.add_argument("--json", action="store_true", help="print one JSON object instead of a table")
    return parser


async def run(args: argparse.Namespace, env: dict[str, str]) -> dict[str, Any]:
    import httpx

    if args.samples < 1 or args.k < 1 or args.concurrency < 1 or args.sleep < 0:
        raise ValueError("--samples, --k and --concurrency must be at least 1, --sleep at least 0")
    configs = [parse_config(s) for s in (args.configs or ["default"])]
    query_filter = json.loads(args.filter) if args.filter else None
    if query_filter is not None and not isinstance(query_filter, dict):
        raise ValueError("--filter must be a JSON object")
    api_key = resolve_api_key(args.api_key_env, args.api_key_file, env)
    headers = {"api-key": api_key} if api_key else {}

    async with httpx.AsyncClient(base_url=resolve_url(args.url, env), headers=headers, timeout=args.timeout) as client:
        reader = QdrantReader(client, args.collection, concurrency=args.concurrency, sleep_s=args.sleep,
                              max_body_bytes=args.max_body_kb * 1024)
        info = await reader.info()
        using, vector = pick_vector(info, args.using)
        dimension = int(vector["size"])
        matching = await reader.count(query_filter)
        scan = exact_scan_bytes(matching, vector, args.truth)
        scan_gib = scan / 1024**3
        _err(f"each exact query reads about {scan_gib:.2f} GiB ({matching} points x {dimension} dims, "
             f"{args.truth}); {args.samples} queries")
        if scan_gib > args.max_exact_scan_gib and not args.allow_large_scan:
            raise ValueError(f"one exact query would read {scan_gib:.2f} GiB, over --max-exact-scan-gib "
                             f"{args.max_exact_scan_gib}: add a --filter, use --truth quantized, or pass --allow-large-scan")
        queries = await reader.sample(args.samples, using, query_filter)
        if not queries:
            raise ValueError("the sample returned no points with a vector")
        exact, results = await measure(reader, queries, configs, using=using, k=args.k, truth=args.truth,
                                       query_filter=query_filter, max_body_bytes=args.max_body_kb * 1024)
    return {
        "collection": args.collection,
        "points": int(info.get("points_count") or 0),
        "vector": using,
        "dimension": dimension,
        "k": args.k,
        "queries": len(queries),
        "truth": args.truth,
        "filter": query_filter is not None,
        "exact": exact.summary(),
        "configs": [r.summary() for r in results],
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = asyncio.run(run(args, dict(os.environ)))
    except (ValueError, RuntimeError, OSError) as exc:
        _err(f"vector_recall: {exc}")
        return EXIT_FAILED
    except Exception as exc:  # httpx transport errors: name the class, never the request (it carries the key header)
        _err(f"vector_recall: {type(exc).__name__}")
        return EXIT_FAILED
    sys.stdout.write((json.dumps(report, indent=2) if args.json else render_table(report)) + "\n")
    if not any(c.get("recall_mean") is not None for c in report.get("configs", [])):
        # Every query failed (bodies over --max-body-kb, timeouts): the report is there to diagnose, not a measurement.
        _err("vector_recall: no exact/approximate comparison succeeded")
        return EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
