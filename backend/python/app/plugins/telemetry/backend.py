"""Metrics backend abstraction.

This is the ONLY module that knows about ``prometheus_client``; the rest of the
telemetry package (and every call site) works against these interfaces, so the
underlying metrics library can be swapped without touching call sites.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Protocol

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from app.plugins.telemetry.flag import record_if_collecting, telemetry_enabled

if TYPE_CHECKING:
    from collections.abc import Sequence


class CounterHandle(Protocol):
    def inc(self, *labels: str, value: float = 1.0) -> None: ...


class GaugeHandle(Protocol):
    def set(self, *labels: str, value: float) -> None: ...
    def clear(self) -> None: ...


class HistogramHandle(Protocol):
    def observe(self, *labels: str, value: float) -> None: ...


class MetricsBackend(ABC):
    """A metrics registry capable of creating instruments and serializing them."""

    @abstractmethod
    def counter(self, name: str, help: str, labels: Sequence[str]) -> CounterHandle: ...

    @abstractmethod
    def gauge(self, name: str, help: str, labels: Sequence[str]) -> GaugeHandle: ...

    @abstractmethod
    def histogram(
        self, name: str, help: str, labels: Sequence[str], buckets: Sequence[float]
    ) -> HistogramHandle: ...

    @abstractmethod
    def serialize(self) -> str:
        """Serialize all registered metrics in the backend's exposition format."""
        ...

    @abstractmethod
    def reset(self) -> None:
        """Drop all recorded series."""
        ...

    def snapshot(self) -> list[tuple[str, str, dict[str, str], float]]:
        """Current counters and gauges as ``(sample name, "counter" | "gauge", labels, value)``.

        A counter's name ends in ``_total`` and its value is cumulative.
        Histograms are left out. Read by the usage telemetry v3 sender.
        """
        return []


def _child(metric: Counter | Gauge | Histogram, labels: Sequence[str]) -> Counter | Gauge | Histogram:
    """The series to write: ``labels()`` raises on a metric declared without labels."""
    return metric.labels(*labels) if labels else metric


def _zero(metric: Counter | Gauge | Histogram) -> None:
    """Reset a metric declared without labels, which has no ``clear()``."""
    for attr in ("_value", "_sum"):
        value = getattr(metric, attr, None)
        if value is not None:
            value.set(0)
    for bucket in getattr(metric, "_buckets", ()):
        bucket.set(0)


class _PromCounter:
    def __init__(self, metric: Counter) -> None:
        self._metric = metric

    def inc(self, *labels: str, value: float = 1.0) -> None:
        record_if_collecting(lambda: _child(self._metric, labels).inc(value))


class _PromGauge:
    def __init__(self, metric: Gauge) -> None:
        self._metric = metric

    def set(self, *labels: str, value: float) -> None:
        record_if_collecting(lambda: _child(self._metric, labels).set(value))

    def clear(self) -> None:
        self._metric.clear()


class _PromHistogram:
    def __init__(self, metric: Histogram) -> None:
        self._metric = metric

    def observe(self, *labels: str, value: float) -> None:
        record_if_collecting(lambda: _child(self._metric, labels).observe(value))


class PrometheusBackend(MetricsBackend):
    """``prometheus_client`` implementation of :class:`MetricsBackend`."""

    def __init__(self) -> None:
        # Dedicated registry (not the global default) so the pusher controls
        # exactly what is exported and a double import can't raise
        # duplicate-registration errors.
        self._registry = CollectorRegistry()
        self._instruments: list[Counter | Gauge | Histogram] = []

    def counter(self, name: str, help: str, labels: Sequence[str]) -> CounterHandle:
        metric = Counter(name, help, list(labels), registry=self._registry)
        self._instruments.append(metric)
        return _PromCounter(metric)

    def gauge(self, name: str, help: str, labels: Sequence[str]) -> GaugeHandle:
        metric = Gauge(name, help, list(labels), registry=self._registry)
        self._instruments.append(metric)
        return _PromGauge(metric)

    def histogram(
        self, name: str, help: str, labels: Sequence[str], buckets: Sequence[float]
    ) -> HistogramHandle:
        metric = Histogram(name, help, list(labels), registry=self._registry, buckets=tuple(buckets))
        self._instruments.append(metric)
        return _PromHistogram(metric)

    def serialize(self) -> str:
        return generate_latest(self._registry).decode("utf-8")

    def snapshot(self) -> list[tuple[str, str, dict[str, str], float]]:
        samples: list[tuple[str, str, dict[str, str], float]] = []
        for family in self._registry.collect():
            if family.type not in ("counter", "gauge"):
                continue
            for sample in family.samples:
                if family.type == "counter" and not sample.name.endswith("_total"):
                    continue  # the ``_created`` timestamp
                samples.append((sample.name, family.type, dict(sample.labels), float(sample.value)))
        return samples

    def reset(self) -> None:
        for metric in self._instruments:
            if getattr(metric, "_labelnames", ()):
                metric.clear()
            else:
                _zero(metric)


class _NoopCounter:
    def inc(self, *labels: str, value: float = 1.0) -> None:
        pass


class _NoopGauge:
    def set(self, *labels: str, value: float) -> None:
        pass

    def clear(self) -> None:
        pass


class _NoopHistogram:
    def observe(self, *labels: str, value: float) -> None:
        pass


class NoopBackend(MetricsBackend):
    """Backend used when telemetry is switched off: instruments accept every
    call and record nothing, so call sites need no flag checks of their own."""

    def counter(self, name: str, help: str, labels: Sequence[str]) -> CounterHandle:  # noqa: A002 - the MetricsBackend interface names it
        return _NoopCounter()

    def gauge(self, name: str, help: str, labels: Sequence[str]) -> GaugeHandle:  # noqa: A002 - the MetricsBackend interface names it
        return _NoopGauge()

    def histogram(
        self, name: str, help: str, labels: Sequence[str], buckets: Sequence[float]  # noqa: A002
    ) -> HistogramHandle:
        return _NoopHistogram()

    def serialize(self) -> str:
        return ""

    def reset(self) -> None:
        pass


# Families for the install's own operators: the pusher leaves them out of what it sends, so their labels (model names,
# routes) never leave the install.
LOCAL_ONLY_PREFIXES = ("pipeshub_llm_cache_", "pipeshub_llm_call_gap_seconds")

# One backend per process, owned by the telemetry layer. Chosen at import because
# every metric module creates its instruments at import.
METRICS_BACKEND: MetricsBackend = PrometheusBackend() if telemetry_enabled() else NoopBackend()
