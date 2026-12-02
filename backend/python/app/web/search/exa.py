from collections.abc import Sequence
from typing import Any

from app.web.deadline import Deadline
from app.web.models import WebResult
from app.web.search._api import KeyedProvider
from app.web.search._parse import collect, text, web_result
from app.web.site_rules import SiteRule, exclusion_rules

MAX_RESULTS = 10
# Exa's limit on listed domains, for each list.
MAX_INCLUDE_DOMAINS = 1200
MAX_EXCLUDE_DOMAINS = 1200


class ExaSearch(KeyedProvider):
    id = "exa"
    name = "Exa"

    async def search(self, query: str, deadline: Deadline) -> list[WebResult]:
        return await self._search({"query": query}, deadline)

    async def search_within(self, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
        """Results from the sites ``rules`` cover: Exa matches a domain with its subdomains, and a
        domain with a path as that section."""
        domains = list(dict.fromkeys(rule.site_term for rule in rules))[:MAX_INCLUDE_DOMAINS]
        return await self._search({"query": query, "includeDomains": domains}, deadline)

    async def search_excluding(self, query: str, rules: Sequence[SiteRule], deadline: Deadline) -> list[WebResult]:
        """Results without the sites ``rules`` block: Exa leaves out a domain with its subdomains, and a
        domain with a path as that section. A domain ending names no domain and is left to the gate."""
        kept = [rule for rule in exclusion_rules(query, rules, len(rules)) if not rule.is_ending]
        domains = list(dict.fromkeys(rule.site_term for rule in kept))[:MAX_EXCLUDE_DOMAINS]
        return await self._search({"query": query, **({"excludeDomains": domains} if domains else {})}, deadline)

    async def _search(self, request: dict[str, Any], deadline: Deadline) -> list[WebResult]:
        data = await self.post_json(
            "https://api.exa.ai/search",
            headers={"Authorization": f"Bearer {self.api_key()}", "Content-Type": "application/json"},
            # Summaries are billed per result and were only a fallback for missing highlights.
            payload={**request, "numResults": MAX_RESULTS, "contents": {"text": True, "highlights": True}},
            deadline=deadline,
        )
        return collect(self.id, data.get("results", []), MAX_RESULTS, self._result)

    def _result(self, item: dict) -> WebResult:
        highlights = item.get("highlights")
        joined = " ".join(text(h) for h in highlights if text(h)) if isinstance(highlights, list) else ""
        return web_result(self.id, item.get("url"), item.get("title"), joined or text(item.get("text")), item.get("publishedDate"))
