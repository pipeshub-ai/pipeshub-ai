"""Web search and fetch for one caller: access checks, fallback across sources, deadlines."""

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from app.web.budget import WebBudget
from app.web.chain import ChainFailed, ChainOutcome, Cooldowns, InFlight, run_chain
from app.web.deadline import Deadline
from app.web.errors import AccessDenied, InvalidUrl, WebError
from app.web.fetch.images import fetch_image_data_uri
from app.web.models import Attempt, CallerContext, WebPage, WebResult
from app.web.ports import (
    AccessDecision,
    AccessRequest,
    ContentFetcher,
    SearchProvider,
    WebAccessGate,
    is_approved,
    search_scope,
)
from app.web.site_rules import SiteRule, excluding_query, site_queries
from app.web.url import canonical_url

SEARCH_DEADLINE_S = 12.0
SEARCH_ATTEMPT_S = 5.0
FETCH_DEADLINE_S = 20.0
FETCH_ATTEMPT_S = 15.0
# Shared by every image of one page: past it the page is answered without the rest.
IMAGES_DEADLINE_S = 10.0
# Images of one page read at once: each may be MAX_IMAGE_MB, held in memory until it is sent.
IMAGES_IN_FLIGHT = 4
# Results one search returns when approved sites are searched first, and how many of them the
# approved sites may take, so the wider web always has room even when an approved page is stale.
MERGED_RESULTS = 10
APPROVED_SHARE = 7

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchOutcome:
    query: str
    results: tuple[WebResult, ...]
    served_by: str
    attempts: tuple[Attempt, ...]
    # How the gate's scope shaped this search: its sites searched first, or the only ones searched.
    approved_first: bool = False
    approved_only: bool = False
    approved_sites: int = 0
    # Results a policy the gate applies left out, which the step card counts.
    hidden: int = 0


async def search_within(provider: SearchProvider, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
    """``provider``'s results for ``query`` from the sites ``rules`` cover. A provider with its own
    domain filter (``search_within``) gets the rules; any other gets ``site:`` operators, a few
    sites a query. The gate still checks every result, so a provider that ignores the filter only
    costs results, never shows a page it should not."""
    native = getattr(provider, "search_within", None)
    if callable(native) and not any(rule.is_ending for rule in rules):
        return await native(query, rules, deadline)
    found: list[WebResult] = []
    for restricted in site_queries(query, rules):
        try:
            found += await provider.search(restricted, deadline)
        except WebError:
            if found:  # the sites already searched answered; the rest are left to the general search
                break
            raise
    return found


async def search_excluding(provider: SearchProvider, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
    """``provider``'s results for ``query``, asked to leave out the sites ``rules`` cover. A provider with its
    own exclude list (``search_excluding``) gets the rules; any other gets ``-site:`` operators for the few
    the query is likeliest to bring back. Only a hint, so a search fills its results with sites it may show:
    the gate still checks every result."""
    if not rules:
        return await provider.search(query, deadline)
    native = getattr(provider, "search_excluding", None)
    if callable(native):
        return await native(query, rules, deadline)
    return await provider.search(excluding_query(query, rules), deadline)


def _canonical_or_none(url: str) -> str | None:
    try:
        return canonical_url(url)
    except ValueError:
        return None


def _denied(decision: AccessDecision) -> AccessDenied:
    return AccessDenied(
        decision.reason or "Web access to this is not allowed", source="gate", hint=decision.hint,
        policy=decision.policy,
    )


class _Guarded:
    def __init__(self, gate: WebAccessGate, budget: WebBudget | None) -> None:
        self._gate = gate
        self._budget = budget

    async def _require(self, request: AccessRequest) -> None:
        decision = await self._gate.check(request)
        if not decision.allowed:
            raise _denied(decision)

    async def _allowed(self, url: str, caller: CallerContext) -> bool:
        target = _canonical_or_none(url)
        return target is not None and (await self._gate.check(AccessRequest("fetch", target, caller))).allowed


class WebSearchService(_Guarded):
    def __init__(
        self,
        providers: Sequence[SearchProvider],
        gate: WebAccessGate,
        *,
        cooldowns: Cooldowns,
        budget: WebBudget | None = None,
        clock: Callable[[], float] = time.monotonic,
        in_flight: InFlight | None = None,
    ) -> None:
        super().__init__(gate, budget)
        self._providers = tuple(providers)
        self._cooldowns = cooldowns
        self._clock = clock
        self._in_flight = in_flight

    async def search(self, query: str, caller: CallerContext) -> SearchOutcome:
        """Results from the first provider that answers, deduplicated by page, without any the
        caller may not open. The gate's ``search_scope`` shapes it: sites to leave out are asked of
        the providers, and sites to search are searched alongside the general search and ranked
        first, or alone (``only``). Raises a ``WebError``."""
        request = AccessRequest("search", query, caller)
        await self._require(request)
        if self._budget is not None:
            self._budget.take_search()
        scope = search_scope(self._gate)

        def everywhere(provider: SearchProvider, deadline: Deadline) -> Awaitable[list[WebResult]]:
            return search_excluding(provider, query, scope.excluded, deadline)

        if not scope.within:
            outcome = await self._run(request, everywhere)
            shown, hidden = await self._visible(outcome.value, caller)
            return SearchOutcome(query, shown, outcome.served_by, outcome.attempts, hidden=hidden)

        def within(provider: SearchProvider, deadline: Deadline) -> Awaitable[list[WebResult]]:
            return search_within(provider, query, scope.within, deadline)

        if scope.only:
            outcome = await self._run(request, within)
            shown, hidden = await self._visible(outcome.value, caller)
            return SearchOutcome(
                query, shown, outcome.served_by, outcome.attempts,
                approved_first=True, approved_only=True, approved_sites=len(scope.within), hidden=hidden,
            )

        restricted, general = await asyncio.gather(
            self._run(request, within),
            self._run(request, everywhere),
            return_exceptions=True,
        )
        for outcome in (general, restricted):
            if isinstance(outcome, BaseException) and not isinstance(outcome, WebError):
                raise outcome
        if isinstance(general, WebError) and isinstance(restricted, WebError):
            raise general
        answered = [o for o in (general, restricted) if isinstance(o, ChainOutcome)]
        found = [
            *(restricted.value if isinstance(restricted, ChainOutcome) else []),
            *(general.value if isinstance(general, ChainOutcome) else []),
        ]
        shown, hidden = await self._visible(found, caller)
        return SearchOutcome(
            query,
            _approved_first(shown),
            answered[0].served_by,
            tuple(a for o in answered for a in o.attempts),
            approved_first=True,
            approved_sites=len(scope.within),
            hidden=hidden,
        )

    async def _run(
        self, request: AccessRequest, search: Callable[[SearchProvider, Deadline], Awaitable[list[WebResult]]],
    ) -> ChainOutcome[list[WebResult]]:
        """One pass over the providers. The gate is told of each pass: each is a search a provider
        answers, and may charge for."""
        try:
            outcome = await run_chain(
                self._providers,
                search,
                Deadline.after(SEARCH_DEADLINE_S, self._clock),
                attempt_s=SEARCH_ATTEMPT_S,
                cooldowns=self._cooldowns,
                in_flight=self._in_flight,
            )
        except ChainFailed as e:
            await self._gate.after_search(request, e.attempts)
            raise
        await self._gate.after_search(request, outcome.attempts)
        return outcome

    async def _visible(self, results: Sequence[WebResult], caller: CallerContext) -> tuple[tuple[WebResult, ...], int]:
        """``results`` the caller may see, each page once and approved ones marked; and how many a
        policy the gate applies left out."""
        unique: dict[str, WebResult] = {}
        for result in results:
            # One malformed link (a bad port, a broken IPv6 literal) costs that result, not the search.
            key = _canonical_or_none(result.url) if result.url.lower().startswith(("http://", "https://")) else None
            if key is not None:
                unique.setdefault(key, result)
        decisions = await asyncio.gather(*(self._gate.check(AccessRequest("fetch", url, caller)) for url in unique))
        shown = tuple(
            dataclasses.replace(result, approved=True) if is_approved(self._gate, result.url) else result
            for result, decision in zip(unique.values(), decisions, strict=True)
            if decision.allowed
        )
        return shown, sum(1 for decision in decisions if decision.policy)


def _approved_first(results: Sequence[WebResult]) -> tuple[WebResult, ...]:
    """Approved results first, up to ``APPROVED_SHARE``; then the rest of the web; then any approved
    results left over; ``MERGED_RESULTS`` in all."""
    approved = [r for r in results if r.approved]
    others = [r for r in results if not r.approved]
    return tuple([*approved[:APPROVED_SHARE], *others, *approved[APPROVED_SHARE:]][:MERGED_RESULTS])


class WebFetchService(_Guarded):
    def __init__(
        self,
        fetchers: Sequence[ContentFetcher],
        gate: WebAccessGate,
        *,
        cooldowns: Cooldowns,
        budget: WebBudget | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(gate, budget)
        self._fetchers = tuple(fetchers)
        self._cooldowns = cooldowns
        self._clock = clock

    def is_approved(self, url: str) -> bool:
        """Whether ``url`` (a page read through this service) is one the gate marks approved."""
        return is_approved(self._gate, url)

    async def fetch(self, url: str, caller: CallerContext) -> ChainOutcome[WebPage]:
        """The page's text, from the first fetcher that reads it. The gate is asked about the URL
        and about every redirect. Raises a ``WebError``."""
        target = _canonical_or_none(url)
        if target is None:
            raise InvalidUrl(f"{url!r} is not a valid web address", source="gate")
        await self._require(AccessRequest("fetch", target, caller))
        if self._budget is not None:
            self._budget.take_page()

        refused: list[AccessDecision] = []  # redirects a policy refused

        async def allow_hop(target: str) -> bool:
            hop = _canonical_or_none(target)
            decision = await self._gate.check(AccessRequest("fetch", hop, caller)) if hop is not None else None
            if decision is not None and decision.policy:
                refused.append(decision)
            return decision is not None and decision.allowed

        try:
            outcome = await run_chain(
                self._fetchers,
                lambda fetcher, deadline: fetcher.fetch(url, deadline, allow_hop=allow_hop),
                Deadline.after(FETCH_DEADLINE_S, self._clock),
                attempt_s=FETCH_ATTEMPT_S,
                cooldowns=self._cooldowns,
            )
        except WebError as e:
            # The page redirected to a site a policy refuses: that refusal, not the fetchers' failure, is
            # why, and the step card says so.
            if refused:
                raise _denied(refused[0]) from e
            raise
        # Where the page came from, whoever followed the way there: a browser's script redirect or a
        # remote fetcher's own redirects are not hops ``allow_hop`` saw.
        landed = _canonical_or_none(outcome.value.url)
        if landed is not None and landed != target:
            await self._require(AccessRequest("fetch", landed, caller))
        return outcome

    async def fetch_images(self, urls: Sequence[str], caller: CallerContext) -> list[str | None]:
        """Each of ``urls`` as a ``data:`` URI, in order, or None where the gate refuses it or
        it cannot be read (not an image, too large, unreachable, out of time). The gate is asked
        about every image and every redirect, as for a page. Never raises: an image is extra."""
        deadline = Deadline.after(IMAGES_DEADLINE_S, self._clock)
        gate = asyncio.Semaphore(IMAGES_IN_FLIGHT)

        async def allow_hop(target: str) -> bool:
            return await self._allowed(target, caller)

        async def one(url: str) -> str | None:
            try:
                if not await self._allowed(url, caller):
                    return None
                async with gate:
                    return await fetch_image_data_uri(url, deadline, allow_hop=allow_hop)
            except WebError as e:
                logger.info("Page image not read (%s): %s", e.error_type, e.message)
            except Exception:
                logger.warning("Page image not read", exc_info=True)
            return None

        return list(await asyncio.gather(*(one(url) for url in urls)))
