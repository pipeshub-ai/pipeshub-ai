import asyncio
from typing import Any

import httpx

from app.web.deadline import Deadline
from app.web.errors import TimedOut, UpstreamError, WebError
from app.web.models import WebResult
from app.web.search._api import KeyedProvider
from app.web.search._parse import collect, text, web_result

MAX_RESULTS = 10


class ContextSearch(KeyedProvider):
    id = "context"
    name = "Context.dev"

    def __init__(self, configuration: dict[str, Any], http: httpx.AsyncClient) -> None:
        key = text(configuration.get("apiKey"))
        super().__init__({"apiKey": "" if "${" in key or "<MISSING:" in key else key}, http)

    async def search(self, query: str, deadline: Deadline) -> list[WebResult]:
        key = self.api_key()
        failure = None
        data = {}
        try:
            async with asyncio.timeout(deadline.remaining()):
                data = await self.post_json(
                    "https://api.context.dev/v1/search",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    payload={"query": query, "index": {"id": "web", "highlights": {}}, "limit": MAX_RESULTS},
                    deadline=deadline,
                )
        except TimeoutError:
            failure = TimedOut("Context.dev search timed out", source=self.id)
        except WebError as error:
            # Keep the typed failure without retaining transport/JSON causes that may contain credentials.
            failure = type(error)(error.message, source=self.id, status=error.status, retry_after_s=error.retry_after_s)
        except (ValueError, TypeError):
            failure = UpstreamError("Context.dev could not process the search request", source=self.id)
        if failure is not None:
            raise failure from None
        return collect(self.id, data.get("results"), MAX_RESULTS, self._result)

    def _result(self, item: dict[str, Any]) -> WebResult:
        highlights = item.get("highlights")
        joined = " ".join(text(h) for h in highlights if text(h)) if isinstance(highlights, list) else ""
        return web_result(self.id, item.get("url"), item.get("title"), joined or text(item.get("description")), item.get("published_at"))
