"""The embedding-throughput scenarios: one provider profile, a limit, and the records each process embeds at once.

A process is one OS process running the production ``VectorStore`` with ``records[k]`` records in their embed phase at once
(the index permits held by records in that phase). ``records = (2, 0, 0, 0)`` is four live processes of which one is loaded.

Latency profiles (fake provider): ``fast`` is 300 ms + 0.02 ms/token (an OpenAI-like small request), ``slow`` is
2.5 s + 0.5 ms/token (about 3 s per request), ``run4`` is 4 s + 0.02 ms/token (a hosted provider at about 4 s per request).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

FAST = (300.0, 0.02)
SLOW = (2500.0, 0.5)
RUN4 = (4000.0, 0.02)


@dataclass(frozen=True)
class Scenario:
    rpm: float
    tpm: float
    latency: tuple[float, float]
    records: tuple[int, ...]                 # records at once, per process; len = number of live processes
    mode: str = "retry-after"
    provider: str = "openAI"                 # openAI: remote path; openAICompatible on a private address: local-CPU path
    query_rpm_frac: float = 0.0              # a query driver sends this fraction of the RPM limit as queries
    fixed_records: int = 0                   # >0: one process embeds this many records one after another (parity runs)
    docs_per_record: int = 2500
    unlimited_provider: bool = False         # the fake enforces nothing (parity: no limit configured anywhere)
    note: str = field(default="", compare=False)

    @property
    def processes(self) -> int:
        return len(self.records)

    @property
    def base_ms(self) -> float:
        return self.latency[0]

    @property
    def per_token_ms(self) -> float:
        return self.latency[1]


def _a_fast(r: int) -> Scenario:
    return Scenario(3000, 1_000_000, FAST, (r,) * 4)


SCENARIOS: dict[str, Scenario] = {
    "a_fast-r4": _a_fast(4),
    "a_fast-r16": _a_fast(16),
    "a_slow-r1": Scenario(3000, 1_000_000, SLOW, (1,)),
    # A hosted provider at ~4 s per request, 2 records embedding per process, 1M TPM binds (the RPM is not a limit).
    "run4-p1": Scenario(100_000, 1_000_000, RUN4, (2,)),
    "run4-p4": Scenario(100_000, 1_000_000, RUN4, (2, 2, 2, 2)),
    # One loaded process among four live ones. Before any limiter this is the same load as run4-p1 (the idle processes
    # send nothing), so it must read the same numbers; with a shared limit the loaded one must still reach the fleet target.
    "t1e": Scenario(100_000, 1_000_000, RUN4, (2, 0, 0, 0)),
    # The product default of seven records at once in one process, against the same provider: the records supply enough batches
    # to use the limit (P = 1, R = 2 cannot: two records hold about 75k tokens, and one record's batches cannot start before the
    # bucket has spaced them).
    "t1f": Scenario(100_000, 1_000_000, RUN4, (7,)),
    "low": Scenario(500, 200_000, SLOW, (4,) * 4),
    # RPM binds (short texts, large TPM); queries at 25% of the RPM limit on the same key.
    "rpm_search": Scenario(600, 10_000_000, FAST, (4, 4), query_rpm_frac=0.25),
}

# Parity runs (no limit configured anywhere): a fixed number of records, one process, one record at a time, an unlimited fake.
PARITY: dict[str, Scenario] = {
    "no_rate_limit": Scenario(1e9, 1e12, FAST, (1,), fixed_records=5, docs_per_record=500, unlimited_provider=True),
    "local": Scenario(1e9, 1e12, FAST, (1,), provider="openAICompatible", fixed_records=5, docs_per_record=500,
                      unlimited_provider=True),
}

T1_IDS = ("a_fast-r4", "a_fast-r16", "run4-p1", "run4-p4", "a_slow-r1", "t1e", "t1f")

# Rows whose number depends on how many records the process holds: also run with no ``rateLimit`` configured against a provider that
# enforces nothing (the control), to read how much of the limit a process of that shape can supply at all.
CONTROL_IDS = ("run4-p1", "a_slow-r1", "t1e", "t1f")


def scaled(sc: Scenario, **changes) -> Scenario:
    return replace(sc, **changes)
