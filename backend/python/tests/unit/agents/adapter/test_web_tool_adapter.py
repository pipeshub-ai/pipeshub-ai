"""`WebToolAdapter` (`app/agents/agent_loop/web_tool_adapter.py`) — restores
`ToolHandlerRegistry.format_message`'s citation formatting (the `url/
Citation ID:` marker and `CitationRefMapper` registration) for the dynamic
`web_search`/`fetch_url` tools, on top of `PipesHubStructuredToolAdapter`'s
plain success/failure handling."""

from __future__ import annotations

from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from app.agents.agent_loop.web_tool_adapter import (
    WebToolAdapter,
    accumulate_web_records,
    is_web_payload,
)
from app.utils.chat_helpers import CitationRefMapper
from tests.unit.agents.adapter.conftest import make_context


class _WebSearchArgs(BaseModel):
    query: str


def _web_search_tool(payload: dict[str, Any] | str) -> StructuredTool:
    async def _run(**_kwargs: Any) -> Any:
        return payload

    return StructuredTool.from_function(
        name="web_search", description="Search the web", args_schema=_WebSearchArgs, coroutine=_run,
    )


def _fetch_url_tool(payload: dict[str, Any] | str) -> StructuredTool:
    async def _run(**_kwargs: Any) -> Any:
        return payload

    return StructuredTool.from_function(
        name="fetch_url", description="Fetch a URL", args_schema=_WebSearchArgs, coroutine=_run,
    )


def _web_search_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "result_type": "web_search",
        "query": "python 3.12 release",
        "web_results": [
            {
                "title": "Python 3.12 release notes",
                "link": "https://docs.python.org/3.12/whatsnew/3.12.html",
                "snippet": "Python 3.12 was released with several new features.",
            },
        ],
    }
    payload.update(overrides)
    return payload


def _url_content_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "result_type": "url_content",
        "url": "https://example.com/report",
        "blocks": [{"type": "text", "content": "The report says the sky is blue."}],
    }
    payload.update(overrides)
    return payload


class TestIsWebPayload:
    def test_web_search_result_type_is_web_payload(self) -> None:
        assert is_web_payload(_web_search_payload()) is True

    def test_url_content_result_type_is_web_payload(self) -> None:
        assert is_web_payload(_url_content_payload()) is True

    def test_failed_envelope_is_not_web_payload(self) -> None:
        """A failed web call must reach the model as fetch_url_tool.py's/
        web_search_tool.py's own plain error text, not get reformatted as
        if it were a successful "Blocks of content..." envelope."""
        assert is_web_payload({"ok": False, "error": "rate limited"}) is False

    def test_non_dict_payload_is_not_web_payload(self) -> None:
        assert is_web_payload("plain string result") is False
        assert is_web_payload(None) is False

    def test_shape_sniffing_without_result_type(self) -> None:
        assert is_web_payload({"web_results": []}) is True
        assert is_web_payload({"blocks": []}) is True

    def test_unrelated_dynamic_tool_payload_is_not_web_payload(self) -> None:
        assert is_web_payload({"ok": True, "rows": [{"a": 1}]}) is False


class TestAccumulateWebRecords:
    def test_appends_new_records(self) -> None:
        tool_state: dict[str, Any] = {}
        accumulate_web_records(
            tool_state, [{"url": "https://example.com/a", "content": "A content", "title": "A"}],
        )
        assert tool_state["web_records"] == [
            {"url": "https://example.com/a", "content": "A content", "title": "A"},
        ]

    def test_dedupes_by_url_across_calls(self) -> None:
        tool_state: dict[str, Any] = {
            "web_records": [{"url": "https://example.com/a", "content": "first", "title": "A"}],
        }
        accumulate_web_records(
            tool_state, [{"url": "https://example.com/a", "content": "duplicate", "title": "A dup"}],
        )
        assert len(tool_state["web_records"]) == 1
        assert tool_state["web_records"][0]["content"] == "first"

    def test_drops_records_with_no_content(self) -> None:
        """A citation with no content is useless (`normalize_citations_and_
        chunks` skips it at citation time anyway) — don't pad `web_records`
        with entries no citation pass will ever use."""
        tool_state: dict[str, Any] = {}
        accumulate_web_records(tool_state, [{"url": "https://example.com/empty", "content": ""}])
        assert tool_state.get("web_records") == []

    def test_drops_records_with_no_url(self) -> None:
        tool_state: dict[str, Any] = {}
        accumulate_web_records(tool_state, [{"content": "some content"}])
        assert tool_state.get("web_records") == []

    def test_empty_records_list_is_a_no_op(self) -> None:
        tool_state: dict[str, Any] = {}
        accumulate_web_records(tool_state, [])
        assert "web_records" not in tool_state


class TestWebToolAdapterExecute:
    async def test_web_search_success_formats_through_registry_and_populates_sources(self) -> None:
        context = make_context()
        adapter = WebToolAdapter(_web_search_tool(_web_search_payload()), "dynamic", "web_search", context)

        output = await adapter.execute(query="python 3.12 release")

        assert output.success is True
        # The registry-formatted text carries the `url/Citation ID:` marker
        # the model needs in order to cite anything — the raw JSON dump
        # `PipesHubStructuredToolAdapter` would have produced does not.
        assert "url/Citation ID:" in output.data
        assert "Python 3.12 release notes" in output.data
        assert len(output.sources) == 1
        assert output.sources[0].title == "Python 3.12 release notes"

    async def test_web_search_populates_tool_state_web_records(self) -> None:
        context = make_context()
        adapter = WebToolAdapter(_web_search_tool(_web_search_payload()), "dynamic", "web_search", context)

        await adapter.execute(query="python 3.12 release")

        records = context.tool_state["web_records"]
        assert len(records) == 1
        assert records[0]["content"] == "Python 3.12 was released with several new features."

    async def test_web_search_registers_citation_ref_mapper_entry(self) -> None:
        """`display_url_for_llm` (called from inside `format_message`) is
        what registers each block's URL into the shared `CitationRefMapper`
        — the tiny `refN` ids the model actually emits in its answer."""
        context = make_context()
        ref_mapper = CitationRefMapper()
        context.tool_state["citation_ref_mapper"] = ref_mapper
        adapter = WebToolAdapter(_web_search_tool(_web_search_payload()), "dynamic", "web_search", context)

        await adapter.execute(query="python 3.12 release")

        assert len(ref_mapper.ref_to_url) == 1

    async def test_fetch_url_success_formats_through_registry(self) -> None:
        context = make_context(config_service=None)
        adapter = WebToolAdapter(_fetch_url_tool(_url_content_payload()), "dynamic", "fetch_url", context)

        output = await adapter.execute(url="https://example.com/report")

        assert output.success is True
        assert "url/Citation ID:" in output.data
        assert "The report says the sky is blue." in output.data
        assert len(output.sources) == 1
        assert output.sources[0].url is not None

    async def test_fetch_url_populates_tool_state_web_records(self) -> None:
        context = make_context(config_service=None)
        adapter = WebToolAdapter(_fetch_url_tool(_url_content_payload()), "dynamic", "fetch_url", context)

        await adapter.execute(url="https://example.com/report")

        records = context.tool_state["web_records"]
        assert len(records) == 1
        assert records[0]["content"] == "The report says the sky is blue."

    async def test_failed_tool_call_is_not_reformatted(self) -> None:
        context = make_context()
        adapter = WebToolAdapter(_fetch_url_tool({"ok": False, "error": "not found"}), "dynamic", "fetch_url", context)

        output = await adapter.execute(url="https://example.com/missing")

        assert output.success is False
        assert context.tool_state["web_records"] == []

    async def test_underlying_exception_still_wraps_as_failure(self) -> None:
        async def _boom(**_kwargs: Any) -> Any:
            raise ValueError("network error")

        structured_tool = StructuredTool.from_function(
            name="fetch_url", description="Fetch a URL", args_schema=_WebSearchArgs, coroutine=_boom,
        )
        context = make_context()
        adapter = WebToolAdapter(structured_tool, "dynamic", "fetch_url", context)

        output = await adapter.execute(url="https://example.com/x")

        assert output.success is False
        assert "network error" in output.error

    async def test_non_web_shaped_success_payload_passes_through_unchanged(self) -> None:
        """Some other dynamic tool wrapped by `WebToolAdapter` by mistake
        (or a future web tool with a differently-shaped success payload)
        must not be mangled — only a recognized web envelope gets
        reformatted."""
        context = make_context()
        structured_tool = _web_search_tool({"ok": True, "rows": [{"a": 1}]})
        adapter = WebToolAdapter(structured_tool, "dynamic", "web_search", context)

        output = await adapter.execute(query="x")

        assert output.success is True
        assert context.tool_state["web_records"] == []
        assert output.sources == []

    async def test_no_web_results_still_formats_header_with_empty_sources(self) -> None:
        context = make_context()
        adapter = WebToolAdapter(
            _web_search_tool(_web_search_payload(web_results=[])), "dynamic", "web_search", context,
        )

        output = await adapter.execute(query="obscure query with no hits")

        assert output.success is True
        assert "url/Citation ID:" not in output.data
        assert output.sources == []
        assert context.tool_state.get("web_records") == []


class TestWebToolAdapterResultView:
    """The step card lists what the call found, keyed by the text the call returned."""

    async def test_search_view_lists_every_result(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        adapter = WebToolAdapter(_web_search_tool(_web_search_payload()), "dynamic", "web_search", make_context())
        output = await adapter.execute(query="python 3.12 release")
        view = adapter.result_view({}, ToolResult(tool_call_id="c1", name="dynamic__web_search", content=output.data))
        assert view["kind"] == "records"
        assert view["rows"][0]["url"] == "https://docs.python.org/3.12/whatsnew/3.12.html"
        assert "ref" not in str(view)

    async def test_page_view_names_the_page(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        payload = _url_content_payload(title="The report")
        adapter = WebToolAdapter(_fetch_url_tool(payload), "dynamic", "fetch_url", make_context())
        output = await adapter.execute(query="x")
        view = adapter.result_view({}, ToolResult(tool_call_id="c1", name="dynamic__fetch_url", content=output.data))
        assert view["fields"][0] == {"label": "Page", "value": "The report"}

    async def test_failed_call_has_no_view(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        failed = {"ok": False, "error_type": "blocked", "error": "blocked"}
        adapter = WebToolAdapter(_web_search_tool(failed), "dynamic", "web_search", make_context())
        output = await adapter.execute(query="x")
        assert adapter.result_view({}, ToolResult(tool_call_id="c1", name="dynamic__web_search", content=output.data)) is None


# Two distinct 1x1 PNGs, as data URIs.
_PNG_A = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
_PNG_B = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
_PAGE_IMAGES = [
    {"url": "https://example.com/a.png", "alt": "Revenue chart"},
    {"url": "https://example.com/b.png", "alt": ""},
    {"url": "https://example.com/c.png", "alt": ""},
]


class _Loader:
    """Stands in for the run's gated image fetch: one data URI (or None) per address asked."""

    def __init__(self, answers: dict[str, str | None] | Exception | None = None) -> None:
        self.answers = answers if answers is not None else {}
        self.asked: list[list[str]] = []

    async def __call__(self, urls: list[str]) -> list[str | None]:
        self.asked.append(list(urls))
        if isinstance(self.answers, Exception):
            raise self.answers
        return [self.answers.get(url) for url in urls]


class TestSendPageImages:
    """"Send images to LLM": a fetched page's first images go to a model that reads images,
    after the page's text, through the request-wide image admission."""

    @staticmethod
    def _adapter(loader: _Loader | None, *, max_images: int = 3, multimodal: bool = True, images=None) -> WebToolAdapter:
        payload = _url_content_payload(images=_PAGE_IMAGES if images is None else images)
        options = {"image_loader": loader, "max_images": max_images} if loader is not None else {}
        return WebToolAdapter(
            _fetch_url_tool(payload), "dynamic", "fetch_url",
            make_context(config_service=None, is_multimodal_llm=multimodal), **options,
        )

    async def test_the_pages_images_follow_its_text(self) -> None:
        from app.agent_loop_lib.core.messages import ImagePart, TextPart

        loader = _Loader({"https://example.com/a.png": _PNG_A, "https://example.com/b.png": _PNG_B})
        output = await self._adapter(loader, max_images=2).execute(url="https://example.com/report")

        assert output.success is True
        assert isinstance(output.data[0], TextPart) and "The report says the sky is blue." in output.data[0].text
        assert [type(part) for part in output.data[1:]] == [ImagePart, ImagePart]
        assert loader.asked == [["https://example.com/a.png", "https://example.com/b.png"]]
        assert len(output.sources) == 1

    async def test_only_the_first_max_images_are_read(self) -> None:
        loader = _Loader({})
        await self._adapter(loader, max_images=1).execute(url="https://example.com/report")
        assert loader.asked == [["https://example.com/a.png"]]

    async def test_off_by_default_no_image_is_read(self) -> None:
        output = await self._adapter(None).execute(url="https://example.com/report")
        assert isinstance(output.data, str)

    async def test_a_model_that_does_not_read_images_is_sent_the_text_alone(self) -> None:
        loader = _Loader({"https://example.com/a.png": _PNG_A})
        output = await self._adapter(loader, multimodal=False).execute(url="https://example.com/report")
        assert isinstance(output.data, str) and "[image" not in output.data
        assert loader.asked == []

    async def test_images_that_could_not_be_read_leave_the_text_alone(self) -> None:
        output = await self._adapter(_Loader({})).execute(url="https://example.com/report")
        assert isinstance(output.data, str) and "The report says the sky is blue." in output.data

    async def test_a_failing_image_fetch_never_fails_the_page(self) -> None:
        output = await self._adapter(_Loader(RuntimeError("boom"))).execute(url="https://example.com/report")
        assert output.success is True and isinstance(output.data, str)

    async def test_a_page_without_images_asks_for_none(self) -> None:
        loader = _Loader({})
        output = await self._adapter(loader, images=[]).execute(url="https://example.com/report")
        assert isinstance(output.data, str) and loader.asked == []

    async def test_an_image_the_admission_refuses_is_named_in_the_text(self) -> None:
        """The same image twice: the second is a duplicate, and the model is told one was left out."""
        from app.agent_loop_lib.core.messages import ImagePart, TextPart

        loader = _Loader({"https://example.com/a.png": _PNG_A, "https://example.com/b.png": _PNG_A})
        output = await self._adapter(loader, max_images=2).execute(url="https://example.com/report")

        assert sum(isinstance(part, ImagePart) for part in output.data) == 1
        assert "[image on the page not shown: duplicate]" in [p.text for p in output.data if isinstance(p, TextPart)]

    async def test_the_step_card_view_survives_every_image_being_refused(self) -> None:
        """The request's image cap is already spent: the text comes back with the reasons, and
        the card must still find its view under that string."""
        from app.agent_loop_lib.core.types import ToolResult
        from app.utils.image_admission import ImageAdmission
        from app.utils.image_policy import permissive_policy

        adapter = self._adapter(_Loader({"https://example.com/a.png": _PNG_A}), max_images=1)
        adapter._context.tool_state["image_admission"] = ImageAdmission(permissive_policy(0))

        output = await adapter.execute(url="https://example.com/report")

        assert isinstance(output.data, str) and "[image on the page not shown:" in output.data
        view = adapter.result_view({}, ToolResult(tool_call_id="c1", name="dynamic__fetch_url", content=output.data))
        assert view is not None and view["fields"][0]["label"] == "Page"

    async def test_the_step_card_view_survives_a_page_sent_with_images(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        adapter = self._adapter(_Loader({"https://example.com/a.png": _PNG_A}))
        output = await adapter.execute(url="https://example.com/report")
        view = adapter.result_view({}, ToolResult(tool_call_id="c1", name="dynamic__fetch_url", content=output.data))
        assert view is not None and view["fields"][0]["label"] == "Page"


class TestHiddenByPolicy:
    """A search whose results a policy cut says so on the step card and to the model."""

    async def test_the_summary_counts_the_hidden_results(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        adapter = WebToolAdapter(
            _web_search_tool(_web_search_payload(hidden_by_policy=3)), "dynamic", "web_search", make_context(),
        )
        output = await adapter.execute(query="python 3.12 release")
        assert "3 results hidden by your organization's web policy" in output.data
        result = ToolResult(tool_call_id="c1", name="dynamic__web_search", content=output.data, sources=output.sources)
        summary = adapter.summarize_result({"query": "q"}, result)
        assert summary.startswith("Found 1 result")
        assert summary.endswith("3 results hidden by your organization's web policy.")

    async def test_every_result_hidden_still_says_so(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        adapter = WebToolAdapter(
            _web_search_tool(_web_search_payload(web_results=[], hidden_by_policy=1)), "dynamic", "web_search",
            make_context(),
        )
        output = await adapter.execute(query="q")
        result = ToolResult(tool_call_id="c1", name="dynamic__web_search", content=output.data, sources=output.sources)
        assert adapter.summarize_result({"query": "q"}, result).endswith(
            "1 result hidden by your organization's web policy."
        )

    async def test_nothing_hidden_leaves_the_usual_summary(self) -> None:
        from app.agent_loop_lib.core.types import ToolResult

        adapter = WebToolAdapter(_web_search_tool(_web_search_payload()), "dynamic", "web_search", make_context())
        output = await adapter.execute(query="q")
        result = ToolResult(tool_call_id="c1", name="dynamic__web_search", content=output.data, sources=output.sources)
        assert adapter.summarize_result({"query": "q"}, result) is None
