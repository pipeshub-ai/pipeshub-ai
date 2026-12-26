"""Autom web search: Google results by default, Bing when the configuration's ``engine`` says so."""

from typing import Any

import httpx

from app.web.deadline import Deadline
from app.web.models import WebResult
from app.web.search._api import KeyedProvider
from app.web.search._parse import collect, web_result

MAX_RESULTS = 10
BASE_URL = "https://api.autom.dev/v1"
ENGINES = ("google", "bing")


class AutomSearch(KeyedProvider):
    id = "autom"
    name = "Autom"

    def __init__(self, configuration: dict[str, Any], http: httpx.AsyncClient) -> None:
        super().__init__(configuration, http)
        engine = configuration.get("engine")
        self._engine = engine if engine in ENGINES else ENGINES[0]

    async def search(self, query: str, deadline: Deadline) -> list[WebResult]:
        params: dict[str, Any] = {"query": query}
        # Only Google takes a result count; Bing answers its own page size.
        if self._engine == "google":
            params["num"] = MAX_RESULTS
        data = await self.get_json(
            f"{BASE_URL}/{self._engine}/search",
            headers={"x-api-key": self.api_key(), "Accept": "application/json"},
            params=params,
            deadline=deadline,
        )
        return collect(self.id, data.get("organic_results"), MAX_RESULTS, lambda item: web_result(
            self.id, item.get("link"), item.get("title"), item.get("snippet"), item.get("date"),
        ))

