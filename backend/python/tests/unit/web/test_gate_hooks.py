"""The access gate's optional hooks (``app.web.ports``): how a gate's search scope, approved sites,
agent note and policy refusals shape web search, page reads and what the step card shows. The gate here
is a small test double; the defaults (a gate without the hooks) change nothing."""

import json
import re
from dataclasses import dataclass, field

import httpx
import pytest

from app.agent_loop_lib.tools.base import ToolOutput
from app.agents.agent_loop.web_tool_adapter import _named_refusal, hidden_line
from app.web.chain import ChainFailed, Cooldowns
from app.web.config import web_settings
from app.web.deadline import Deadline
from app.web.errors import AccessDenied, Blocked, RateLimited
from app.web.models import Attempt, CallerContext, WebPage, WebResult
from app.web.ports import (
    AccessDecision,
    AccessRequest,
    agent_note,
    is_approved,
    request_rule,
    search_scope,
)
from app.web.search.exa import ExaSearch
from app.web.search.firecrawl import FirecrawlSearch
from app.web.search.tavily import TavilySearch
from app.web.services import (
    APPROVED_SHARE,
    MERGED_RESULTS,
    WebFetchService,
    WebSearchService,
)
from app.web.site_rules import SearchScope, SiteRule, url_parts
from app.web.tools.fetch_url import create_fetch_url_tool
from app.web.tools.views import search_view
from app.web.tools.web_search import create_web_search_tool

CALLER = CallerContext(org_id="org-1", user_id="user-1", conversation_id="conv-1")
REFUSED = "This site is refused by a policy."


def result(url: str, source: str = "engine") -> WebResult:
    return WebResult(url=url, title=url, snippet="s", source=source)


def _covered(rules: tuple[SiteRule, ...], url: str) -> bool:
    parts = url_parts(url)
    return parts is not None and any(rule.matches(*parts) for rule in rules)


@dataclass
class ScopedGate:
    """A gate that refuses ``refused`` sites as a policy, searches ``within`` first (or only), and asks
    providers to leave ``refused`` out."""

    refused: tuple[SiteRule, ...] = ()
    within: tuple[SiteRule, ...] = ()
    only: bool = False
    note: str = ""
    searched: list[tuple[AccessRequest, tuple[Attempt, ...]]] = field(default_factory=list)

    async def check(self, request: AccessRequest) -> AccessDecision:
        if request.action == "search":
            return AccessDecision(True)
        if _covered(self.refused, request.target) or (self.only and not _covered(self.within, request.target)):
            return AccessDecision(False, REFUSED, "Answer from other sites.", policy=True)
        return AccessDecision(True)

    async def after_search(self, request: AccessRequest, attempts: tuple[Attempt, ...]) -> None:
        self.searched.append((request, attempts))

    def search_scope(self) -> SearchScope:
        return SearchScope(within=self.within, only=self.only, excluded=self.refused)

    def is_approved(self, url: str) -> bool:
        return _covered(self.within, url) and not _covered(self.refused, url)

    def agent_note(self) -> str:
        return self.note


@dataclass
class Engine:
    """A search provider that answers by query: a ``site:`` query gets ``restricted``, any other (a ``-site:``
    exclusion included) ``general``."""

    id: str = "engine"
    cooldown_key: str = "engine"
    general: list[WebResult] | Exception = field(default_factory=list)
    restricted: list[WebResult] | Exception = field(default_factory=list)
    queries: list[str] = field(default_factory=list)

    async def search(self, query: str, deadline: Deadline) -> list[WebResult]:
        self.queries.append(query)
        answer = self.restricted if re.search(r"(?:^|[\s(])site:", query) else self.general
        if isinstance(answer, Exception):
            raise answer
        return answer


@dataclass
class NativeEngine(Engine):
    """A provider with its own include and exclude lists (as Tavily, Exa and Firecrawl have)."""

    within: list[tuple[str, tuple[SiteRule, ...]]] = field(default_factory=list)
    excluded: list[tuple[str, tuple[SiteRule, ...]]] = field(default_factory=list)

    async def search_within(self, query: str, rules, deadline: Deadline) -> list[WebResult]:
        self.within.append((query, tuple(rules)))
        if isinstance(self.restricted, Exception):
            raise self.restricted
        return self.restricted

    async def search_excluding(self, query: str, rules, deadline: Deadline) -> list[WebResult]:
        self.excluded.append((query, tuple(rules)))
        return self.general if isinstance(self.general, list) else []


def search_service(engine: Engine, gate: object) -> WebSearchService:
    return WebSearchService([engine], gate, cooldowns=Cooldowns())


LEFT_OUT = (SiteRule("left-out.example"),)
FDA = (SiteRule("fda.gov"),)


class TestDefaults:
    def test_a_gate_without_hooks_changes_nothing(self) -> None:
        gate = object()
        assert search_scope(gate) == SearchScope()
        assert is_approved(gate, "https://fda.gov/") is False
        assert agent_note(gate) == ""
        assert request_rule(gate) is None

    async def test_a_plain_gate_searches_as_before(self) -> None:
        engine = Engine(general=[result("https://ok.org/")])
        outcome = await search_service(engine, ScopedGate()).search("pricing", CALLER)
        assert engine.queries == ["pricing"]
        assert [r.url for r in outcome.results] == ["https://ok.org/"]
        assert outcome.hidden == 0 and not outcome.approved_first


class TestExclusions:
    async def test_an_engine_gets_minus_site_operators(self) -> None:
        engine = Engine(general=[result("https://left-out.example/a"), result("https://ok.org/")])
        outcome = await search_service(engine, ScopedGate(refused=LEFT_OUT)).search("pricing", CALLER)
        assert engine.queries == ["pricing -site:left-out.example"]
        # An engine that ignores the operator still shows nothing refused: the gate checks every result.
        assert [r.url for r in outcome.results] == ["https://ok.org/"]
        assert outcome.hidden == 1

    async def test_a_provider_with_an_exclude_list_gets_the_rules(self) -> None:
        engine = NativeEngine(general=[result("https://ok.org/")])
        await search_service(engine, ScopedGate(refused=LEFT_OUT)).search("pricing", CALLER)
        assert engine.excluded == [("pricing", LEFT_OUT)] and engine.queries == []

    async def test_the_approved_pass_is_not_given_exclusions(self) -> None:
        engine = Engine(general=[result("https://ok.org/")], restricted=[result("https://fda.gov/a")])
        await search_service(engine, ScopedGate(refused=LEFT_OUT, within=FDA)).search("q", CALLER)
        assert sorted(engine.queries) == ["q -site:left-out.example", "q site:fda.gov"]


class TestApprovedFirst:
    async def test_approved_results_come_first_and_are_marked(self) -> None:
        engine = Engine(
            general=[result("https://blog.example/a"), result("https://www.fda.gov/general-hit")],
            restricted=[result("https://www.fda.gov/drugs")],
        )
        outcome = await search_service(engine, ScopedGate(within=FDA)).search("aspirin", CALLER)
        assert [r.url for r in outcome.results] == [
            "https://www.fda.gov/drugs", "https://www.fda.gov/general-hit", "https://blog.example/a",
        ]
        assert [r.approved for r in outcome.results] == [True, True, False]
        assert outcome.approved_first and outcome.approved_sites == 1 and not outcome.approved_only

    async def test_the_wider_web_always_has_room(self) -> None:
        engine = Engine(
            general=[result(f"https://web{i}.example/") for i in range(10)],
            restricted=[result(f"https://fda.gov/{i}") for i in range(10)],
        )
        outcome = await search_service(engine, ScopedGate(within=FDA)).search("q", CALLER)
        assert len(outcome.results) == MERGED_RESULTS
        assert sum(r.approved for r in outcome.results) == APPROVED_SHARE

    async def test_a_failed_approved_pass_still_answers_from_the_web(self) -> None:
        engine = Engine(general=[result("https://web.example/")], restricted=RateLimited("slow down", source="engine"))
        outcome = await search_service(engine, ScopedGate(within=FDA)).search("q", CALLER)
        assert [r.url for r in outcome.results] == ["https://web.example/"]

    async def test_both_passes_failing_is_an_error(self) -> None:
        engine = Engine(general=Blocked("no", source="engine"), restricted=Blocked("no", source="engine"))
        with pytest.raises(ChainFailed):
            await search_service(engine, ScopedGate(within=FDA)).search("q", CALLER)

    async def test_only_the_approved_sites_are_searched_in_only_mode(self) -> None:
        engine = Engine(general=[result("https://web.example/")], restricted=[result("https://fda.gov/a")])
        outcome = await search_service(engine, ScopedGate(within=FDA, only=True)).search("q", CALLER)
        assert engine.queries == ["q site:fda.gov"]
        assert outcome.approved_only and [r.url for r in outcome.results] == ["https://fda.gov/a"]

    async def test_a_provider_with_its_own_filter_gets_the_rules(self) -> None:
        engine = NativeEngine(restricted=[result("https://fda.gov/a")])
        await search_service(engine, ScopedGate(within=FDA, only=True)).search("q", CALLER)
        assert engine.within == [("q", FDA)]

    async def test_a_domain_ending_uses_site_operators_even_with_a_filter(self) -> None:
        engine = NativeEngine(restricted=[result("https://cdc.gov/a")])
        await search_service(engine, ScopedGate(within=(SiteRule("gov", subdomains_only=True),), only=True)).search("q", CALLER)
        assert engine.within == [] and engine.queries == ["q site:gov"]


class RedirectingFetcher:
    id = "fake"
    cooldown_key = "fake"

    def __init__(self, redirect_to: str | None = None) -> None:
        self.redirect_to = redirect_to

    async def fetch(self, url: str, deadline: Deadline, *, allow_hop=None) -> WebPage:
        if self.redirect_to and not await allow_hop(self.redirect_to):
            raise Blocked("redirect refused")
        return WebPage(url=self.redirect_to or url, title="T", blocks=(), fetched_by=self.id)


def fetch_service(gate: object, fetcher: RedirectingFetcher | None = None) -> WebFetchService:
    return WebFetchService([fetcher or RedirectingFetcher()], gate, cooldowns=Cooldowns())


class TestRefusals:
    async def test_a_policy_refusal_says_so_to_the_model_and_the_card(self) -> None:
        with pytest.raises(AccessDenied) as e:
            await fetch_service(ScopedGate(refused=LEFT_OUT)).fetch("https://left-out.example/pricing", CALLER)
        payload = e.value.to_tool_payload()
        assert payload["error"] == REFUSED and payload["hint"] == "Answer from other sites." and payload["policy"] is True

    async def test_a_redirect_a_policy_refuses_is_reported_as_that_refusal(self) -> None:
        fetcher = RedirectingFetcher(redirect_to="https://left-out.example/landing")
        with pytest.raises(AccessDenied) as e:
            await fetch_service(ScopedGate(refused=LEFT_OUT), fetcher).fetch("https://short.example/xyz", CALLER)
        assert e.value.message == REFUSED and e.value.policy

    async def test_any_other_refused_redirect_stays_a_failed_fetch(self) -> None:
        class AddressGate:
            async def check(self, request: AccessRequest) -> AccessDecision:
                return AccessDecision("internal" not in request.target, "not a public address")

            async def after_search(self, request: AccessRequest, attempts: tuple[Attempt, ...]) -> None:
                return None

        fetcher = RedirectingFetcher(redirect_to="https://internal.example/")
        with pytest.raises(ChainFailed):
            await fetch_service(AddressGate(), fetcher).fetch("https://short.example/xyz", CALLER)

    async def test_a_redirect_to_an_allowed_site_is_followed(self) -> None:
        fetcher = RedirectingFetcher(redirect_to="https://ok.org/landing")
        outcome = await fetch_service(ScopedGate(refused=LEFT_OUT), fetcher).fetch("https://short.example/xyz", CALLER)
        assert outcome.value.url == "https://ok.org/landing"


class TestToolPayloads:
    async def test_search_marks_approved_results_and_says_how_it_searched(self) -> None:
        engine = Engine(general=[result("https://web.example/a")], restricted=[result("https://fda.gov/a")])
        payload = json.loads(await create_web_search_tool(search_service(engine, ScopedGate(within=FDA)), CALLER).ainvoke({"query": "q"}))
        assert [r.get("approved", False) for r in payload["web_results"]] == [True, False]
        assert payload["search_scope"] == {"approved_only": False, "approved_sites": 1}
        assert "approved" in payload["hint"] and "note" not in payload

    async def test_only_mode_with_nothing_found_says_so(self) -> None:
        engine = Engine(restricted=[])
        payload = json.loads(await create_web_search_tool(
            search_service(engine, ScopedGate(within=FDA, only=True)), CALLER).ainvoke({"query": "q"}))
        assert payload["ok"] and payload["web_results"] == []
        assert payload["note"].startswith("No results found in your organization's approved sites")

    async def test_a_plain_search_has_no_scope_fields(self) -> None:
        engine = Engine(general=[result("https://web.example/a")])
        payload = json.loads(await create_web_search_tool(search_service(engine, ScopedGate()), CALLER).ainvoke({"query": "q"}))
        assert "search_scope" not in payload and "approved" not in payload["web_results"][0]
        assert "hidden_by_policy" not in payload

    async def test_hidden_results_are_counted(self) -> None:
        engine = Engine(general=[result("https://left-out.example/a"), result("https://docs.left-out.example/b"), result("https://ok.org/")])
        payload = json.loads(await create_web_search_tool(
            search_service(engine, ScopedGate(refused=LEFT_OUT)), CALLER).ainvoke({"query": "q"}))
        assert payload["hidden_by_policy"] == 2

    async def test_a_page_on_an_approved_site_is_marked(self) -> None:
        tool = create_fetch_url_tool(fetch_service(ScopedGate(within=FDA)), CALLER)
        payload = json.loads(await tool.ainvoke({"url": "https://www.fda.gov/drugs"}))
        assert payload.get("approved") is True

    def test_the_tool_card_shows_which_results_are_approved(self) -> None:
        view = search_view({
            "search_scope": {"approved_only": False, "approved_sites": 1},
            "web_results": [{"title": "A", "link": "https://fda.gov/a", "approved": True}, {"title": "B", "link": "https://b.example/"}],
        })
        assert view["columns"][-1] == "Source"
        assert [row["cells"][-1] for row in view["rows"]] == ["Org-approved", ""]


class TestStepCard:
    async def test_a_policy_refusal_gets_the_policy_blocked_code(self) -> None:
        tool = create_fetch_url_tool(fetch_service(ScopedGate(refused=LEFT_OUT)), CALLER)
        payload = json.loads(await tool.ainvoke({"url": "https://left-out.example/pricing"}))
        output = _named_refusal(ToolOutput(success=False, error=json.dumps(payload)))
        assert output.error_code == "policy_blocked" and output.error == json.dumps(payload)

    def test_any_other_failure_keeps_its_code(self) -> None:
        failed = ToolOutput(success=False, error=json.dumps({"ok": False, "error_type": "timeout"}))
        assert _named_refusal(failed).error_code is None
        assert _named_refusal(ToolOutput(success=False, error="plain text")).error_code is None

    def test_the_hidden_line_counts(self) -> None:
        assert hidden_line(1) == "1 result hidden by your organization's web policy."
        assert hidden_line(3).startswith("3 results hidden")


class TestSettings:
    def test_web_settings_keep_every_other_stored_setting(self) -> None:
        stored = {"includeImages": "yes", "maxImages": 9999, "rules": {"x": [1]}}
        assert web_settings(stored) == {"rules": {"x": [1]}, "includeImages": False, "maxImages": 3}
        assert web_settings(None) == {"includeImages": False, "maxImages": 3}


def mock_client(seen: list[dict], body: dict) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestProviderLists:
    RULES = (SiteRule("mayo.example"), SiteRule("quora.com", subdomains_only=True),
             SiteRule("openping.in", path="/hello"), SiteRule("io", subdomains_only=True))

    async def test_tavily_lists_domains(self) -> None:
        seen: list[dict] = []
        tavily = TavilySearch({"apiKey": "k"}, mock_client(seen, {"results": [{"title": "T", "url": "https://fda.gov/a"}]}))
        rules = [SiteRule("fda.gov"), SiteRule("who.int", path="/publications"), SiteRule("fda.gov", subdomains_only=True)]
        await tavily.search_within("q", rules, Deadline.after(5))
        assert seen[0]["include_domains"] == ["fda.gov", "who.int"]

    async def test_tavily_excludes_plain_domains_named_first(self) -> None:
        seen: list[dict] = []
        tavily = TavilySearch({"apiKey": "k"}, mock_client(seen, {"results": []}))
        await tavily.search_excluding("quora answers", self.RULES, Deadline.after(5))
        assert seen[0]["exclude_domains"] == ["quora.com", "mayo.example"]

    async def test_a_provider_is_sent_no_empty_list(self) -> None:
        seen: list[dict] = []
        tavily = TavilySearch({"apiKey": "k"}, mock_client(seen, {"results": []}))
        await tavily.search_excluding("q", (SiteRule("io", subdomains_only=True),), Deadline.after(5))
        await tavily.search("q", Deadline.after(5))
        assert "exclude_domains" not in seen[0] and "include_domains" not in seen[1]

    async def test_exa_lists_domains_with_sections(self) -> None:
        seen: list[dict] = []
        exa = ExaSearch({"apiKey": "k"}, mock_client(seen, {"results": []}))
        await exa.search_within("q", [SiteRule("fda.gov"), SiteRule("who.int", path="/publications")], Deadline.after(5))
        await exa.search_excluding("q", self.RULES, Deadline.after(5))
        assert seen[0]["includeDomains"] == ["fda.gov", "who.int/publications"]
        assert seen[1]["excludeDomains"] == ["mayo.example", "quora.com", "openping.in/hello"]

    async def test_firecrawl_uses_its_own_include_and_exclude_lists(self) -> None:
        sent: list[dict] = []
        firecrawl = FirecrawlSearch({"apiKey": "k"}, httpx.AsyncClient())

        async def call(method: str, path: str, deadline: Deadline, json: dict) -> dict:
            sent.append(json)
            return {"data": {"web": []}}

        firecrawl._endpoint.call = call  # type: ignore[method-assign]
        await firecrawl.search_excluding("q", self.RULES, Deadline.after(5))
        approved = [SiteRule(f"s{i}.gov") for i in range(10)] + [SiteRule("who.int", path="/pubs")]
        await firecrawl.search_within("q", approved, Deadline.after(5))
        assert sent[0] == {"query": "q", "excludeDomains": ["mayo.example", "quora.com"], "limit": 10}
        assert [s["includeDomains"] for s in sent[1:]] == [[f"s{i}.gov" for i in range(8)], ["s8.gov", "s9.gov", "who.int"]]
