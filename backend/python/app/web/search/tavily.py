from collections.abc import Sequence
from typing import Any

from app.web.deadline import Deadline
from app.web.models import WebResult
from app.web.search._api import KeyedProvider
from app.web.search._parse import collect, web_result
from app.web.site_rules import SiteRule, exclusion_rules, site_domains

MAX_RESULTS = 10
# Tavily refuses a request listing more domains than these.
MAX_INCLUDE_DOMAINS = 300
MAX_EXCLUDE_DOMAINS = 150


class TavilySearch(KeyedProvider):
    id = "tavily"
    name = "Tavily"

    async def search(self, query: str, deadline: Deadline) -> list[WebResult]:
        return await self._search({"query": query}, deadline)

    async def search_within(self, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
        """Results from the sites ``rules`` cover. Tavily filters by domain only (it includes
        subdomains), so a section rule searches its whole site and the gate drops the rest."""
        domains = list(dict.fromkeys(rule.host for rule in rules))[:MAX_INCLUDE_DOMAINS]
        return await self._search({"query": query, "include_domains": domains}, deadline)

    async def search_excluding(self, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
        """Results without the sites ``rules`` block, those the query names first when the list is long."""
        domains = site_domains(exclusion_rules(query, rules, len(rules)))[:MAX_EXCLUDE_DOMAINS]
        return await self._search({"query": query, **({"exclude_domains": domains} if domains else {})}, deadline)

    async def _search(self, request: dict[str, Any], deadline: Deadline) -> list[WebResult]:
        data = await self.post_json(
            "https://api.tavily.com/search",
            headers={"Content-Type": "application/json"},
            # "basic" costs one credit per search, "advanced" two; snippets are enough here.
            payload={"api_key": self.api_key(), **request, "max_results": MAX_RESULTS, "search_depth": "basic"},
            deadline=deadline,
        )
        return collect(self.id, data.get("results", []), MAX_RESULTS, lambda item: web_result(
            self.id, item.get("url"), item.get("title"), item.get("content"), item.get("published_date"),
        ))
