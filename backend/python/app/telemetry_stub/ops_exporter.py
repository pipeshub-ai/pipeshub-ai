import time
from collections.abc import Callable, Mapping
from typing import Any


def exporter_from_env(
    governor: Any,  # noqa: ANN401
    service: str,
    identity: Callable[[], Mapping[str, Any]] | None = None,
) -> None:
    return None


def publish_counters_at_exit(service: str, metrics: Callable[[], dict[str, list[list[Any]]]]) -> bool:
    return False


def set_record_status_counts(
    counts: Mapping[str, int] | None, *, fresh_until: float = float("inf"), clock: Callable[[], float] = time.monotonic,
) -> None:
    return None
