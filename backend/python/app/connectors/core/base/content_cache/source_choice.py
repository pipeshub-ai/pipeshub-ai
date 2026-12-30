"""Which source serves the content of the held files: git (blob wants by sha) or the REST API.

The rule is time plus price, with no fixed cap:

* a REST call costs ``window / usable`` seconds of the account (``price``);
* the API route finishes when the account has the calls: now if it has them, else after the reset and as
  many further windows as the shortfall needs (calls already owed by other syncs come first);
* the git route costs its active time (per chunk connect plus server build, plus the want-mode bytes over
  the observed throughput) and one request per chunk, in the same currency;
* git wins only when it finishes sooner **and** its active time plus requests is cheaper than the calls the
  API route would spend.

Everything here is pure except ``OwedLedger``, which keeps the account's outstanding calls in the shared
key-value store. Unknown or unusable inputs never pick git (fail closed).
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol
from urllib.parse import quote, unquote

from app.connectors.core.base.content_cache.types import Budget, ContentSource, RepoKey

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from app.connectors.core.base.content_cache.git_spawn import FetchObservation

logger = logging.getLogger(__name__)

Mode = Literal["auto", "git", "api"]
INF = math.inf


class Reason(Enum):
    FORCED = "forced"
    NO_WORK = "no_work"
    UNPRICED = "unpriced"  # an input needed to price git is missing or not finite
    CHEAPER = "cheaper"  # git is both sooner and cheaper
    SLOWER = "slower"  # git would finish later than the API route
    DEARER = "dearer"  # git is sooner but costs more account-seconds than the calls it saves


DEFAULT_FULL_WINDOW = 5000  # GitHub's primary REST limit per hour for a token


@dataclass(frozen=True, slots=True)
class AccountWindow:
    """One account's REST pool as the last response reported it."""

    limit: int
    remaining: int
    reset_in_s: float
    window_s: float
    reserve_percent: int = 0

    @property
    def reserve(self) -> int:
        return math.ceil(self.limit * self.reserve_percent / 100)

    @property
    def usable_per_window(self) -> int:
        return max(0, self.limit - self.reserve)

    @property
    def usable_now(self) -> int:
        """Calls that may be spent before the reserve closes the pool (0 once the window has reset the pool is fresh)."""
        if self.reset_in_s <= 0:
            return self.usable_per_window
        return max(0, self.remaining - self.reserve)

    @property
    def price(self) -> float:
        """Seconds of the account one call costs."""
        usable = self.usable_per_window
        return self.window_s / usable if usable > 0 else INF


@dataclass(frozen=True, slots=True)
class GitRates:
    """Observed git behaviour for this account. All values come from observations or a derived bootstrap."""

    connect_s: float
    build_s: float  # server build per fetch; no warm-server effect, so paid on every chunk
    throughput_bps: float  # excluding the time to first byte
    want_factor: float = 1.0  # bytes received / blob bytes in want mode (about 2.4 in a first measurement; 1 until observed)
    requests_per_chunk: int = 1


@dataclass(frozen=True, slots=True)
class SourceInputs:
    n_need: int  # records whose content is needed and not already owed
    n_known: int  # of those, how many have a measured size
    known_bytes: int
    unknown_blob_bytes: float  # size to assume for each unmeasured blob (the chunk floor or the observed mean)
    outstanding: int  # calls already owed on the account (``OwedLedger.sum_for_account``)
    account: AccountWindow
    git: GitRates
    budget: Budget  # measured for one fetch
    fetch_anon_bytes: int  # anonymous memory one chunk fetch needs
    admit_wait_s: float = INF  # time until the budgets admit a chunk, used only when they do not now
    api_call_s: float = 0.0  # observed service time of one call
    oracle_calls: int = 0  # Trees API calls the size walk already cost in this decision

    @property
    def n_unknown(self) -> int:
        return self.n_need - self.n_known


@dataclass(frozen=True, slots=True)
class SourceDecision:
    source: ContentSource
    reason: Reason
    t_git_s: float
    t_api_s: float
    cost_git_s: float
    cost_api_s: float
    chunks: int
    bytes_est: int


def _finite_pos(x: float) -> bool:
    return math.isfinite(x) and x > 0


def _check(inp: SourceInputs) -> None:
    if inp.n_need < 0 or not 0 <= inp.n_known <= inp.n_need or inp.known_bytes < 0 or inp.outstanding < 0:
        raise ValueError("inconsistent counts")


def chunk_capacity(budget: Budget, want_factor: float) -> int:
    """Blob bytes one chunk may want so that its pack (blob bytes times the want factor) fits the disk budget."""
    if budget.disk_bytes <= 0 or not _finite_pos(want_factor):
        return 0
    return int(budget.disk_bytes / max(want_factor, 1.0))


def api_time(inp: SourceInputs) -> float:
    """Seconds until the account has made the calls: the owed ones first, then this decision's."""
    acct = inp.account
    usable_window = acct.usable_per_window
    if usable_window <= 0:
        return INF
    work = inp.n_need * max(inp.api_call_s, 0.0)
    shortfall = max(0, inp.outstanding + inp.n_need - acct.usable_now)
    if shortfall == 0:
        return work
    windows = math.ceil(shortfall / usable_window)
    return work + max(acct.reset_in_s, 0.0) + (windows - 1) * acct.window_s


def git_price(inp: SourceInputs) -> tuple[float, float, int, int] | None:
    """``(active_s, wait_s, chunks, bytes_est)``, or None when git cannot be priced from what is known."""
    g = inp.git
    if not (_finite_pos(g.throughput_bps) and _finite_pos(g.want_factor)):
        return None
    if not (math.isfinite(g.connect_s) and g.connect_s >= 0 and math.isfinite(g.build_s) and g.build_s >= 0):
        return None
    if not (math.isfinite(inp.unknown_blob_bytes) and inp.unknown_blob_bytes >= 0):
        return None
    bytes_est = inp.known_bytes + math.ceil(inp.n_unknown * inp.unknown_blob_bytes)
    cap = chunk_capacity(inp.budget, g.want_factor)
    admitted = inp.budget.disk_bytes > 0 and inp.budget.mem_anon_bytes >= inp.fetch_anon_bytes
    wait_s = 0.0 if admitted else inp.admit_wait_s
    if not admitted and not math.isfinite(wait_s):
        return None
    # A blob larger than a chunk is its own chunk, so the count is at least the bytes over the capacity.
    chunks = max(1, math.ceil(bytes_est / cap)) if cap > 0 else 1
    per_chunk = g.connect_s + g.build_s
    active = chunks * per_chunk + g.want_factor * bytes_est / g.throughput_bps
    return active, wait_s, chunks, bytes_est


def choose_source(inp: SourceInputs, mode: Mode = "auto") -> SourceDecision:
    """Pick the content source. Git iff it finishes sooner and costs less account time than the calls it replaces."""
    _check(inp)
    t_api = api_time(inp)
    price = inp.account.price
    cost_api = inp.n_need * price if math.isfinite(price) else INF
    priced = git_price(inp)
    if priced is None:
        t_git = cost_git = INF
        chunks = 0
        bytes_est = inp.known_bytes
    else:
        active, wait_s, chunks, bytes_est = priced
        t_git = active + wait_s
        requests = chunks * inp.git.requests_per_chunk + inp.oracle_calls
        cost_git = active + (requests * price if math.isfinite(price) else INF)

    def done(source: ContentSource, reason: Reason) -> SourceDecision:
        return SourceDecision(source, reason, t_git, t_api, cost_git, cost_api, chunks, bytes_est)

    if mode == "api":
        return done(ContentSource.API, Reason.FORCED)
    if mode == "git":
        return done(ContentSource.GIT, Reason.FORCED)
    if inp.n_need == 0:
        return done(ContentSource.API, Reason.NO_WORK)
    if priced is None:
        return done(ContentSource.API, Reason.UNPRICED)
    if not math.isfinite(cost_git):
        # The account has no usable pool (price is infinite): the API route cannot run, git is the only way.
        return done(ContentSource.GIT, Reason.CHEAPER) if math.isfinite(t_git) else done(ContentSource.API, Reason.UNPRICED)
    if not t_git < t_api:
        return done(ContentSource.API, Reason.SLOWER)
    if not cost_git < cost_api:
        return done(ContentSource.API, Reason.DEARER)
    return done(ContentSource.GIT, Reason.CHEAPER)


# What a git fetch is priced at before this account has been observed. They are priors, replaced by the first
# observations; none of them caps anything. ``want_factor`` is bytes received over the blob bytes wanted: a pack holds
# each object zlib-compressed (and deltified), so it is not larger than the blobs plus a small header per object;
# the live probe of 2,000 wants on a public repository measured 0.27.
BOOTSTRAP_GIT = GitRates(connect_s=1.0, build_s=0.5, throughput_bps=20e6, want_factor=1.0, requests_per_chunk=1)
# The gap between signs of life of a healthy fetch before one has been seen (the measured worst was 1.25 s).
PRIOR_GAP_S = 12.5  # (kept for callers that name it)


def git_rates(observed: ObservedRates, prior: GitRates = BOOTSTRAP_GIT) -> GitRates:
    """The rates the cost rule prices a fetch with: this account's observed medians, the prior for what has not been seen."""
    return GitRates(
        connect_s=observed.estimate("connect_s", prior.connect_s),
        build_s=observed.estimate("build_s", prior.build_s),
        throughput_bps=observed.estimate("throughput_bps", prior.throughput_bps),
        want_factor=observed.estimate("want_factor", prior.want_factor),
        requests_per_chunk=prior.requests_per_chunk,
    )


# What a host that has never been observed is given. They are priors, replaced by the first observations; they bound nothing
# once the account has a history. The throughput prior is the slowest the slice's own gate has measured end to end
# (1.1 GB of pack under a 300 MB memory limit, connectivity check included, took about 1,000 s).
PRIOR_FIRST_BYTE_S = 12.5
PRIOR_LOW_THROUGHPUT_BPS = 1e6
LOW_QUANTILE = 0.1
# the per-unit first-byte wait is read at a high quantile, not the maximum: one noisy sample cannot price every later repository
PER_UNIT_QUANTILE = 0.9
SLACK = 2.0  # a host a little slower than anything observed is alive: the limit is twice the worst expectation
# A chunk's server builds its pack (delta compression) before the first byte, in time proportional to its wants: measured live,
# 3.84 s for 9,333 wants and 8.72 s for 21,284 (0.41 ms each). A prior like the others; the account's own p90 replaces it when slower.
PRIOR_FIRST_BYTE_PER_WANT_S = 0.5e-3
# The fewest wants whose first byte prices a want: at the prior that is 0.5 s of pack build, above round-trip jitter. A smaller
# chunk's first byte is latency, and divided by a handful of wants it would price every later chunk.
MIN_WANTS_TO_PRICE = 1_000


def first_byte_limit_s(
    observed: ObservedRates, units: int, size_kb: float | None = None, *, first_listing: bool = False,
    kind: Literal["listing", "chunk"] = "listing",
) -> float:
    """How long a fetch may take to show its first received byte. The server enumerates before it sends, so the wait grows
    with the work (``units``: tree entries of a listing, wants of a chunk): the account's p99 of the first-byte times plus
    the p99 of the extra wait per unit it has shown beyond its fastest. Never a function of anything the host prints.

    A chunk is priced per want (never by what a listing's tree entries taught), at least at the prior, and never below the
    slowest honest first byte the priors measure."""
    # the worst first byte seen (not a percentile of a few samples: a loaded host shows up as an outlier, not as a tail)
    base = observed.estimate("connect_s", PRIOR_FIRST_BYTE_S, 1.0)
    if kind == "chunk":
        per_want = max(PRIOR_FIRST_BYTE_PER_WANT_S, observed.estimate("first_byte_per_want_s", 0.0, PER_UNIT_QUANTILE))
        return max(SLACK * (base + max(units, 0) * per_want), SLACK * PRIOR_FIRST_BYTE_S)
    per_unit = observed.estimate("first_byte_per_unit_s", 0.0, PER_UNIT_QUANTILE)
    wait = max(units, 0) * per_unit
    if first_listing or size_kb is not None:
        # a repository never listed: its size (known before the fetch, the entry count is not) and the server's seconds per KB
        # it has shown, when it has shown any; and never less than the slowest honest first byte the priors measure, with or
        # without a per-KB history (an account that predates it, or a repository without a size, is not priced as a small one)
        if size_kb is not None and size_kb > 0 and "first_byte_per_kb_s" in observed.to_dict():
            wait = size_kb * observed.estimate("first_byte_per_kb_s", 0.0, PER_UNIT_QUANTILE)
        return max(SLACK * (base + wait), SLACK * PRIOR_FIRST_BYTE_S)
    return SLACK * (base + wait)


def kill_sample_bps(fetch: FetchObservation) -> float | None:
    """The rate a fetch killed at its deadline showed, when it is a slow link and not a dead host: it had received at least
    a quarter (SLACK squared) of what it was expected to bring. A kill is never a sample of the account's history: this
    rate may lengthen only the retry of that same fetch (``fetch_limits(kill_bps=...)``), and a fetch that then finishes is
    what teaches the history."""
    if not fetch.killed or fetch.expected_bytes <= 0 or fetch.elapsed_s <= 0:
        return None
    if fetch.bytes_received * SLACK * SLACK < fetch.expected_bytes:
        return None
    return fetch.bytes_received / fetch.elapsed_s


def data_deadline_s(observed: ObservedRates, expected_bytes: float, key: str, kill_bps: float | None = None) -> float:
    """How long the data phase (the pack, and the silent connectivity check after it) may take: the expected bytes over a
    low percentile of the whole-run rate this account has shown for ``key``, the prior until one has been seen. ``kill_bps``
    is the rate this same fetch showed when it was killed: the retry is allowed the time it needs at that rate."""
    rate = observed.estimate(key, PRIOR_LOW_THROUGHPUT_BPS, LOW_QUANTILE)
    if kill_bps is not None and _finite_pos(kill_bps):
        rate = min(rate, kill_bps)
    # plus the fixed work after the first byte (index-pack's resolve, the connectivity check): the account's p99 of it
    after = observed.estimate("after_first_byte_s", PRIOR_FIRST_BYTE_S, 0.99)
    return SLACK * (max(expected_bytes, 0.0) / rate + after) if _finite_pos(rate) else INF


class Limits(NamedTuple):
    """The time limits of one fetch and the bytes it is expected to bring (what a kill's rate sample is judged against)."""

    first_byte_s: float
    deadline_s: float
    expected_bytes: float = 0.0


def fetch_limits(
    observed: ObservedRates, *, units: int, expected_bytes: float, key: str, factor: float = 1.0, kill_bps: float | None = None,
    size_kb: float | None = None, first_listing: bool = False, first_byte_cap_s: float | None = None,
    kind: Literal["listing", "chunk"] = "listing",
) -> Limits:
    """The limits of one fetch. ``factor`` is what earlier kills taught (doubling per kill). Both limits grow with it: the
    data deadline up to the slowest honest case measured for these bytes (the priors), and the first-byte wait up to that same
    fetch's grown deadline (a host that needs longer to say its first byte than the whole pack is allowed is dead), with at
    least one doubling of the account's own limit (on a slow account it is already above the data deadline). A deadline kill
    is also a rate sample (``observe_fetch``): the retry's deadline is then the bytes over that real rate, which is what
    lets a slow honest link finish. With the first-byte wait, the data deadline bounds what a hostile host can cost."""
    f = max(factor, 1.0)
    base = first_byte_limit_s(observed, units, size_kb, first_listing=first_listing, kind=kind)
    data = data_deadline_s(observed, expected_bytes, key, kill_bps)
    worst = SLACK * (max(expected_bytes, 0.0) / PRIOR_LOW_THROUGHPUT_BPS + PRIOR_FIRST_BYTE_S)
    grown = min(data * f, max(data, worst))
    # ``first_byte_cap_s``: a first listing's own growth may reach the slowest honest case for the repository's size (what the
    # caller bounds it by), not only the data deadline of the (small) listing
    first = min(base * f, max(2.0 * base, grown, first_byte_cap_s or 0.0))
    return Limits(first, first + grown, expected_bytes)


def chunk_expected_bytes(observed: ObservedRates, known: Iterable[tuple[str, int]], unknown: int, prior_blob_bytes: int) -> float:
    """The bytes a chunk is expected to bring: its known sizes plus its unknown members at this account's mean blob (the floor
    is the worst case for memory, not what to wait for), times the pack's observed ratio to the blob bytes."""
    mean = int(observed.estimate("blob_mean_bytes", prior_blob_bytes))
    return sum(size for _, size in known) + unknown * mean


def observe_fetch(observed: ObservedRates, fetch: FetchObservation) -> None:
    """Feeds one finished fetch to the rates: the time to the first received byte (and its growth per unit of work beyond the
    account's fastest), the whole-run rate, and for a want-mode chunk the bytes per second once flowing and the received
    bytes over the blob bytes wanted."""
    if fetch.killed:
        return  # a kill is not a finished fetch: ``kill_sample_bps`` is its only use, and only for its own retry
    if fetch.first_progress_s is not None:
        fastest = observed.estimate("connect_s", fetch.first_progress_s, 0.0)
        observed.observe("connect_s", fetch.first_progress_s)
        if fetch.units >= (MIN_WANTS_TO_PRICE if fetch.kind == "chunk" else 1):
            # the wait beyond the fastest first byte seen before (a full sync's listing, so a first chunk teaches its pack build)
            per_unit = max(0.0, fetch.first_progress_s - fastest) / fetch.units
            observed.observe("first_byte_per_want_s" if fetch.kind == "chunk" else "first_byte_per_unit_s", per_unit)
        if fetch.kind == "chunk":
            observed.observe("build_s", 0.0)
    fixed_work_s = observed.estimate("after_first_byte_s", 0.0, 0.0)  # the fastest seen before this fetch
    if fetch.first_progress_s is not None:
        observed.observe("after_first_byte_s", max(0.0, fetch.elapsed_s - fetch.first_progress_s))
    if fetch.bytes_received <= 0:
        return
    # A fetch is the time to its first byte (latency, learned above) plus the body over a bandwidth. The bandwidth is read from
    # the body phase only (the bytes over the time after the first byte), and only from a fetch whose body is long enough to
    # measure: long against its own latency (SLACK times it) and against the account's fastest fixed work after a first byte
    # (index-pack's resolve, the connectivity check: SLACK squared times it). A smaller fetch is latency and fixed work: it
    # teaches latency only, and cannot set the rate every later deadline is divided by.
    first = fetch.first_progress_s or 0.0
    flowing = fetch.elapsed_s - first
    fixed = fixed_work_s
    if flowing > 0 and flowing >= SLACK * first and flowing >= SLACK * SLACK * fixed:
        observed.observe("run_bps" if fetch.kind == "chunk" else "listing_bps", fetch.bytes_received / flowing)
        if fetch.kind == "chunk":
            observed.observe("throughput_bps", fetch.bytes_received / flowing)
    if fetch.kind == "chunk":
        observed.observe_want_factor(fetch.bytes_received, fetch.blob_bytes)


def wait_or_defer(t_wait_s: float, t_defer_s: float) -> Literal["wait", "defer"]:
    """A wait during a sync is bounded by deferral: wait only while it is not longer than the time to the next sync plus its listing."""
    if not math.isfinite(t_wait_s) or t_wait_s > t_defer_s:
        return "defer"
    return "wait"


def use_size_walk(
    walk_calls: int, price_s: float, oversize_bytes: int, rates: GitRates, chunks_saved: int = 0
) -> bool:
    """Run the Trees API walk for sizes iff its calls cost less than the download and chunks it avoids."""
    if walk_calls <= 0 or not math.isfinite(price_s) or not _finite_pos(rates.throughput_bps):
        return False
    saved = rates.want_factor * max(oversize_bytes, 0) / rates.throughput_bps
    saved += max(chunks_saved, 0) * (rates.connect_s + rates.build_s)
    return walk_calls * price_s < saved


@dataclass(frozen=True, slots=True)
class DeltaRates:
    delta_per_path_s: float  # diff-tree plus reconcile per changed path
    full_listing_s: float  # one tree-only listing
    full_per_path_s: float  # classification per listed path


def choose_delta(changed: int, total_paths: int, rates: DeltaRates) -> Literal["delta", "full_sync"]:
    """A delta whose per-path work exceeds a fresh listing and classification of the whole tree becomes a full sync."""
    if changed < 0 or total_paths < 0:
        raise ValueError("negative count")
    values = (rates.delta_per_path_s, rates.full_listing_s, rates.full_per_path_s)
    if not all(math.isfinite(v) and v >= 0 for v in values):
        return "full_sync"  # unknown cost of the delta path: the full sync is the one that is always correct
    delta = changed * rates.delta_per_path_s
    full = rates.full_listing_s + total_paths * rates.full_per_path_s
    return "full_sync" if full < delta else "delta"


class ObservedRates:
    """Decaying percentiles of observed rates (throughput, TTFB, want factor), kept with the sync checkpoint.

    Each new value ages the older ones by ``decay`` so one slow response never loosens an estimate for good,
    and the estimate is a weighted percentile (the median by default) rather than a maximum.
    """

    def __init__(self, *, decay: float = 0.9, keep: int = 64) -> None:
        if not 0 < decay < 1 or keep < 1:
            raise ValueError("decay must be in (0, 1) and keep at least 1")
        self._decay = decay
        self._keep = keep
        self._values: dict[str, list[float]] = {}

    def observe(self, kind: str, value: float) -> None:
        if not (math.isfinite(value) and value >= 0):
            return
        values = self._values.setdefault(kind, [])
        values.append(float(value))
        del values[: -self._keep]

    def observe_want_factor(self, bytes_received: int, blob_bytes: int) -> None:
        if bytes_received > 0 and blob_bytes > 0:
            self.observe("want_factor", bytes_received / blob_bytes)

    def estimate(self, kind: str, default: float, quantile: float = 0.5) -> float:
        values = self._values.get(kind)
        if not values:
            return default
        n = len(values)
        pairs = sorted((v, self._decay ** (n - 1 - i)) for i, v in enumerate(values))
        target = quantile * sum(w for _, w in pairs)
        acc = 0.0
        for value, weight in pairs:
            acc += weight
            if acc >= target:
                return value
        return pairs[-1][0]

    def to_dict(self) -> dict[str, list[float]]:
        return {k: list(v) for k, v in self._values.items()}

    @classmethod
    def from_dict(cls, data: Mapping[str, Sequence[float]] | None, **kwargs: float) -> ObservedRates:
        rates = cls(**kwargs)  # type: ignore[arg-type]
        for kind, values in (data or {}).items():
            if isinstance(kind, str) and isinstance(values, (list, tuple)):
                for v in values:
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        rates.observe(kind, float(v))
        return rates


# ---- owed-calls ledger -------------------------------------------------------------------------------------

LEDGER_ROOT = "/services/connectors/github/owed"
#: Every connector type that keeps a ledger.
LEDGER_TYPES = ("github", "gitlab")


def ledger_root(connector_type: str = "github") -> str:
    """The owed-calls ledger of one connector type: calls owed on one host's API quota are no other host's."""
    return f"/services/connectors/{quote(connector_type, safe='')}/owed"


class LedgerUnavailable(RuntimeError):
    """The shared store could not be read. The outstanding calls are unknown, so the caller must not assume zero."""


class KeyValueConfig(Protocol):
    """The slice of ``ConfigurationService`` the ledger uses."""

    async def get_config(self, key: str, default: object = None, *, raise_on_error: bool = False, **kw: object) -> object: ...
    async def set_config(self, key: str, value: object, **kw: object) -> bool: ...
    async def update_config(self, key: str, mutate: Callable[[Any], Any], **kw: object) -> bool: ...
    async def delete_config(self, key: str) -> bool: ...
    async def list_keys_in_directory(self, directory: str) -> list[str]: ...


def segment(value: str) -> str:
    if not value:
        raise ValueError("empty ledger key segment")
    out = quote(value, safe="")
    return out.replace(".", "%2E") if set(out) == {"."} else out


def path_below(directory: str, full_key: str) -> str | None:
    """What follows ``directory`` (which ends in "/") in a listed key; None for a key that is not in it. A store may list
    keys under a scope of its own (``{scope}/services/...``), so one leading segment is allowed. The key itself, scope
    included, is what a read or a delete takes."""
    scope, found, rest = full_key.partition(directory)
    return rest if found and "/" not in scope else None


async def owed_keys_of_connector(kv: KeyValueConfig, connector_id: str) -> list[str]:
    """What a connector left in the ledgers. They are filed by connector type and account, so nothing under its own
    directory names them, and its delete has to look here."""
    keys = []
    for connector_type in LEDGER_TYPES:
        root = f"{ledger_root(connector_type)}/"
        keys += [
            key for key in await kv.list_keys_in_directory(root)
            if (path_below(root, key) or "").split("/")[2:3] == [segment(connector_id)]
        ]
    return keys


def ledger_directory(account: str, connector_type: str = "github") -> str:
    return f"{ledger_root(connector_type)}/{segment(account)}/"


def ledger_key(account: str, key: RepoKey, connector_type: str = "github") -> str:
    return f"{ledger_root(connector_type)}/{segment(account)}/{segment(key.org_id)}/{segment(key.connector_id)}/{segment(key.repo_id)}"


def _parse_key(account: str, full_key: str, connector_type: str = "github") -> RepoKey | None:
    below = path_below(ledger_directory(account, connector_type), full_key)
    if below is None:
        return None
    parts = below.split("/")
    if len(parts) != 3 or not all(parts):
        return None
    return RepoKey(*(unquote(p) for p in parts))


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class AmortisedOutstanding:
    """The account's outstanding calls, read from the ledger no more often than the read pays for itself.

    ``OwedLedger.sum_for_account`` is one store read per key, so asking it before every repository's decision costs
    repositories times keys reads per sync. The cached sum is reused for ``overhead`` times the duration of the read
    that made it (so the reads take at most ``1 / overhead`` of the time), and the owner's own writes adjust it in
    place instead of invalidating it. An unreadable ledger is never cached.
    """

    def __init__(
        self,
        read: Callable[[], Awaitable[int]],
        *,
        overhead: float = 10.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._overhead = overhead
        self._now = monotonic
        self._value: int | None = None
        self._taken = 0.0
        self._cost = 0.0
        self.reads = 0

    async def get(self) -> int:
        if self._value is not None and self._now() - self._taken < self._overhead * self._cost:
            return self._value
        started = self._now()
        value = await self._read()
        self._taken = self._now()
        self._cost = self._taken - started
        self._value = value
        self.reads += 1
        return value

    def adjust(self, delta: int) -> None:
        if self._value is not None:
            self._value = max(0, self._value + delta)


class OwedLedger:
    """Calls owed per repository, keyed by account, org, connector and repository.

    The value is a snapshot of the calls the owner committed, plus ``persisted``: whether the owner has
    written all the records that make those calls pending in the graph. Readers never delete. The outstanding
    sum uses ``min(snapshot, pending_now)`` only for a persisted snapshot in the reader's own org (the graph
    count is scoped to that org); everything else counts at the snapshot, the safe upper bound.
    """

    def __init__(self, kv: KeyValueConfig, *, org_id: str, connector_id: str, connector_type: str = "github") -> None:
        self._kv = kv
        self._org_id = org_id
        self._connector_id = connector_id
        self._type = connector_type

    def _owns(self, key: RepoKey) -> bool:
        return key.org_id == self._org_id and key.connector_id == self._connector_id

    async def write(self, account: str, key: RepoKey, snapshot: int, *, persisted: bool) -> None:
        if not self._owns(key):
            raise PermissionError("a ledger key is written only by its owning connector")
        if _count(snapshot) is None:
            raise ValueError("snapshot must be a non-negative integer")
        owed = {"snapshot": snapshot, "persisted": bool(persisted)}
        try:
            stored = await self._kv.update_config(ledger_key(account, key, self._type), lambda _current: owed)
        except ConnectionError as e:
            raise LedgerUnavailable("owed snapshot not stored") from e
        if not stored:
            raise LedgerUnavailable("owed snapshot not stored")

    async def delete(self, account: str, key: RepoKey) -> None:
        """Only the owner removes its key (on drain, or when the repository leaves scope)."""
        if not self._owns(key):
            raise PermissionError("a ledger key is deleted only by its owning connector")
        await self._kv.delete_config(ledger_key(account, key, self._type))

    async def forget_other_accounts(self, current_account: str) -> int:
        """Removes this connector's keys filed under any account other than ``current_account``: the subtrees an older
        key scheme (a hash of the access token, which changes at every refresh) left behind. Only the owner's own
        (org, connector) keys are touched. Returns how many were removed."""
        root = f"{ledger_root(self._type)}/"
        try:
            keys = await self._kv.list_keys_in_directory(root)
        except Exception as exc:
            raise LedgerUnavailable("owed keys unreadable") from exc
        removed = 0
        for full_key in keys:
            below = path_below(root, full_key)
            if below is None:
                continue
            parts = below.split("/")
            if len(parts) != 4 or not all(parts):
                continue
            account, org, connector, _repo = (unquote(p) for p in parts)
            if account == current_account or (org, connector) != (self._org_id, self._connector_id):
                continue
            try:
                if await self._kv.delete_config(full_key):
                    removed += 1
            except Exception:
                logger.warning("owed ledger: an old key could not be removed")
        return removed

    async def sum_for_account(
        self,
        account: str,
        org_id: str,
        count_pending: Callable[[RepoKey], Awaitable[int]],
        *,
        full_window: int = DEFAULT_FULL_WINDOW,
    ) -> int:
        """A value that cannot be read as a snapshot counts as ``full_window`` calls (one whole window of the
        pool): the conservative answer for the REST quota, which only pushes a choice toward git or deferral."""
        try:
            keys = await self._kv.list_keys_in_directory(ledger_directory(account, self._type))
        except Exception as exc:
            raise LedgerUnavailable("owed keys unreadable") from exc
        total = 0
        for full_key in keys:
            key = _parse_key(account, full_key, self._type)
            if key is None:
                continue
            try:
                value = await self._kv.get_config(full_key, None, raise_on_error=True)
            except Exception as exc:
                raise LedgerUnavailable("owed snapshot unreadable") from exc
            if value is None:
                continue  # removed by its owner since the listing
            snapshot = _count(value.get("snapshot")) if isinstance(value, dict) else None
            if snapshot is None:
                logger.warning("owed ledger: a malformed snapshot counts as a full window")
                total += max(0, int(full_window))
                continue
            if isinstance(value, dict) and value.get("persisted") is True and key.org_id == org_id:
                try:
                    snapshot = min(snapshot, max(0, int(await count_pending(key))))
                except Exception:
                    logger.warning("owed ledger: pending count failed, using the snapshot")
            total += snapshot
        return total
