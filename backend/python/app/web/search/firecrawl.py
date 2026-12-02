from collections.abc import Sequence
from typing import Any

import httpx

from app.web.deadline import Deadline
from app.web.errors import WebError
from app.web.firecrawl import NAME, firecrawl_endpoint
from app.web.models import WebResult
from app.web.search._parse import collect, web_result
from app.web.site_rules import (
    EXCLUDED_PER_QUERY,
    MAX_SITE_QUERIES,
    SITES_PER_QUERY,
    SiteRule,
    exclusion_rules,
    site_domains,
)

MAX_RESULTS = 10


class FirecrawlSearch:
    id = "firecrawl"
    name = NAME

    def __init__(self, configuration: dict[str, Any], http: httpx.AsyncClient) -> None:
        self._endpoint = firecrawl_endpoint(configuration, self.id)
        self.cooldown_key = self._endpoint.cooldown_key("firecrawl-search")

    async def search(self, query: str, deadline: Deadline) -> list[WebResult]:
        return await self._search({"query": query}, deadline)

    async def search_within(self, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
        """Results from the sites ``rules`` cover, through Firecrawl's ``includeDomains``. Firecrawl turns the
        list into ``site:`` operators, so the sites go a few at a time, as for any engine; a section rule
        searches its whole site and the gate drops the rest."""
        domains = list(dict.fromkeys(rule.host for rule in rules))
        chunks = [domains[i:i + SITES_PER_QUERY] for i in range(0, len(domains), SITES_PER_QUERY)][:MAX_SITE_QUERIES]
        found: list[WebResult] = []
        for chunk in chunks:
            try:
                found += await self._search({"query": query, "includeDomains": chunk}, deadline)
            except WebError:
                if found:  # the sites already searched answered; the rest are left to the general search
                    break
                raise
        return found

    async def search_excluding(self, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
        """Results without the sites ``rules`` block, through Firecrawl's ``excludeDomains`` (``-site:``
        operators on its side, so as few as for any engine)."""
        domains = site_domains(exclusion_rules(query, rules, len(rules)))[:EXCLUDED_PER_QUERY]
        return await self._search({"query": query, **({"excludeDomains": domains} if domains else {})}, deadline)

    async def _search(self, request: dict[str, Any], deadline: Deadline) -> list[WebResult]:
        data = await self._endpoint.call("POST", "/v2/search", deadline, json={**request, "limit": MAX_RESULTS})
        found = data.get("data")
        # v2 groups results by kind ({"web": [...]}); v1 servers answer a plain list.
        listed = found.get("web", []) if isinstance(found, dict) else found
        return collect(self.id, listed, MAX_RESULTS, lambda item: web_result(
            self.id, item.get("url"), item.get("title"), item.get("description"),
        ))
