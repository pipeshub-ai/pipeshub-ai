"""The table sites: every cached model call of a table, one registry entry each, run unchanged in the pod or in core.

A table purpose is **one cached model call**. The site function renders the site's own template from the variables, calls
``cached_model_call`` with the site's own kind, parameters, output cap and ``cacheable`` rule, and returns the decoded answer.
Everything around the call (batching, the retry of a poor row batch, the rows an update keeps) stays in the pod.

``table_call`` is the only way the library and the two parsers make a table call: with a real model it runs the site; with
a remote record's handle it asks core, which runs the same site with its own model. Variables are strings and integers; the
pod sends each as the exact string the template would interpolate, so the rendered prompt, and with it the cache key, is
byte-for-byte what the site rendered in process.
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCeilingExceeded,
    TableCeilingReached,
    TablePurpose,
    TableTooLarge,
)
from app.utils.llm import LLMUnavailableError, provider_cannot_serve_now

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.services.paid_calls.context import RemoteRecord

MAX_VARIABLE_CHARS = 4 << 20
#: ``MAX_HEADER_COUNT_RETRIES`` of the Excel parser: the wrong answers a generation can carry into its next turn.
MAX_PRIOR_ATTEMPTS = 2
#: The most headers one list can carry (an earlier attempt's in ``prior``, or ``known_headers``): a sheet's column limit
#: (XFD), not the row limit. A header list is as long as a wide table is wide, so the row limit refused legitimate calls.
MAX_HEADERS = 16384
#: List variables that hold one entry per column; every other list holds at most a few entries per row.
_HEADER_LISTS = frozenset({"known_headers"})
_KEY = re.compile(r"^[A-Z2-7]{4}$")


class TableModelHandle:
    """What a remote record's pod holds in the model's place: not a model, and nothing in the pod can call it."""

    __slots__ = ("record",)

    def __init__(self, record: RemoteRecord) -> None:
        self.record = record


class RecordMustWait(LLMUnavailableError):
    """A table call the provider cannot serve now, for a record that is handed back and retried when it serves again, as
    for an image: no caller turns it into plain text. The provider's own error is its cause."""

    def __init__(self, cause: LLMUnavailableError) -> None:
        super().__init__(str(cause), retry_after=cause.retry_after, sent=cause.sent, provider=cause.provider)
        self.rate_limited = getattr(cause, "rate_limited", False)


@dataclass(frozen=True)
class Site:
    run: Callable[[Any, Mapping[str, Any], Any], Awaitable[Any]]   # (llm, variables, config_service) -> decoded answer | None
    variables: Mapping[str, type | tuple[type, ...]]
    optional: frozenset[str]
    encode: Callable[[Any], Any]
    decode: Callable[[Any], Any]


def _rendered(messages: list[Any]) -> str:
    return "\n".join(str(getattr(m, "content", m)) for m in messages)


async def call_summary_model(llm: Any, messages: list[Any]) -> Any:  # noqa: ANN401
    """The summary call through the LLM gateway: its cap, the provider's breaker and its 429 retries."""
    from app.services.llm_gateway.gateway import get_llm_gateway, provider_key
    from app.utils.opik import get_llm_invoke_config

    return await get_llm_gateway().invoke(
        llm, messages, provider=provider_key(llm), call_site="table_summary", config=get_llm_invoke_config(llm),
    )


async def _summary_text(llm: Any, messages: list[Any]) -> tuple[str, bool]:  # noqa: ANN401
    """The summary call; ``(text, truncated)`` as the parsers' own closures produced them."""
    from app.utils.aimodels import coerce_message_content_to_text
    from app.utils.is_truncated import is_truncated

    response = await call_summary_model(llm, messages)
    truncated = is_truncated(response)
    content = getattr(response, "content", None)
    if content is not None:
        text = coerce_message_content_to_text(content)
        return (text.split("</think>")[-1] if "</think>" in text else text), truncated
    text = response if isinstance(response, str) else str(response)
    return (text.split("</think>")[-1] if "</think>" in text else text), truncated


async def _structured_site(
    llm: Any, template: Any, schema: Any, variables: Mapping[str, Any], *, params: dict[str, Any], config_service: Any,  # noqa: ANN401
    cacheable: Callable[[Any], bool] = lambda _v: True, messages: list[Any] | None = None, rendered: str | None = None,
) -> Any:  # noqa: ANN401
    from app.services.paid_cache.access import cached_model_call
    from app.services.paid_cache.keys import KIND_EXCEL_HEADERS
    from app.utils.streaming import invoke_with_structured_output_and_reflection

    messages = messages if messages is not None else template.format_messages(**variables)
    return await cached_model_call(
        KIND_EXCEL_HEADERS,
        llm=llm,
        template=template,
        rendered=rendered if rendered is not None else _rendered(messages),
        params=params,
        # The first call's failure is raised, not returned as "no headers"; the parsers turn all but an outage into that.
        call=lambda: invoke_with_structured_output_and_reflection(llm, messages, schema, raise_call_errors=True),
        encode=lambda answer: answer.model_dump(),
        decode=schema.model_validate,
        cacheable=cacheable,
        config_service=config_service,
    )


async def csv_header_detection(llm: Any, v: Mapping[str, Any], config_service: Any) -> Any:  # noqa: ANN401
    from app.modules.parsers.excel.prompt_template import (
        CSVHeaderDetection,
        excel_header_detection_prompt,
    )

    return await _structured_site(
        llm, excel_header_detection_prompt, CSVHeaderDetection, {"rows_text": v["rows_text"]},
        params={"flow": "csv_detect"}, config_service=config_service, rendered=v["rows_text"],
    )


async def excel_header_detection(llm: Any, v: Mapping[str, Any], config_service: Any) -> Any:  # noqa: ANN401
    from app.modules.parsers.excel.prompt_template import (
        ExcelHeaderDetection,
        excel_header_detection_prompt,
    )

    return await _structured_site(
        llm, excel_header_detection_prompt, ExcelHeaderDetection, {"rows_text": v["rows_text"]},
        params={"flow": "detect"}, config_service=config_service, rendered=v["rows_text"],
    )


async def csv_header_generation(llm: Any, v: Mapping[str, Any], config_service: Any) -> Any:  # noqa: ANN401
    from app.modules.parsers.excel.prompt_template import (
        TableHeaders,
        csv_header_generation_prompt,
    )

    columns = v["column_count"]
    return await _structured_site(
        llm, csv_header_generation_prompt, TableHeaders,
        {"sample_data": v["sample_data"], "column_count": columns, "sample_count": v["sample_count"]},
        params={"flow": "csv_generate", "columns": columns}, config_service=config_service,
        cacheable=lambda generated: len(generated.headers) == columns,
    )


def header_count_reflection(generated_headers: list[str], column_count: int) -> str:
    """The turn that tells the model its header list had the wrong length (Excel header generation, attempts 2 and 3)."""
    return f"""Your previous response contained {len(generated_headers)} headers, but I need EXACTLY {column_count} headers.

Previous headers you provided: {generated_headers}

ERROR: You returned {len(generated_headers)} headers but the data has {column_count} columns.

Please correct your response:
- Analyze the sample data again carefully
- Count that there are {column_count} columns in the data
- Generate EXACTLY {column_count} headers, one for each column
- Verify your count before responding

Respond with ONLY a JSON object with EXACTLY {column_count} headers:
{{
    "headers": ["Header1", "Header2", ..., "Header{column_count}"]
}}"""


async def excel_header_generation(llm: Any, v: Mapping[str, Any], config_service: Any) -> Any:  # noqa: ANN401
    from langchain_core.messages import AIMessage, HumanMessage

    from app.modules.parsers.excel.prompt_template import (
        TableHeaders,
        excel_header_generation_prompt,
    )

    columns = v["column_count"]
    messages: list[Any] = list(excel_header_generation_prompt.format_messages(
        sample_data=v["sample_data"], column_count=columns, sample_count=v["sample_count"],
    ))
    for earlier in v.get("prior") or []:       # the conversation of the attempts that came back with the wrong count
        messages.append(AIMessage(content=json.dumps({"headers": earlier}, indent=2, ensure_ascii=False)))
        messages.append(HumanMessage(content=header_count_reflection(earlier, columns)))
    return await _structured_site(
        llm, excel_header_generation_prompt, TableHeaders, {}, params={"flow": "generate", "columns": columns},
        config_service=config_service, cacheable=lambda generated: len(generated.headers) == columns, messages=messages,
    )


async def _summary_site(llm: Any, v: Mapping[str, Any], config_service: Any) -> str | None:  # noqa: ANN401
    from app.modules.parsers.excel.prompt_template import table_summary_prompt
    from app.services.paid_cache.access import cached_model_call
    from app.services.paid_cache.keys import KIND_TABLE_SUMMARY

    messages = table_summary_prompt.format_messages(sample_data=v["sample_data"], headers=v["headers"])
    truncated = False

    async def paid_summary() -> str:
        nonlocal truncated
        text, truncated = await _summary_text(llm, messages)
        return text

    return await cached_model_call(
        KIND_TABLE_SUMMARY,
        llm=llm,
        template=table_summary_prompt,
        rendered=_rendered(messages),
        call=paid_summary,
        encode=lambda text: text,
        decode=str,
        cacheable=lambda text: bool(text.strip()) and not truncated,
        config_service=config_service,
    )


csv_summary = excel_summary = _summary_site


#: Functions, besides the registered site functions themselves, that may reach a paid entry point: they are the table sites'
#: own helpers, the accessor that acquires the model (in the pod outside a remote record, and in core), and core's model
#: acquisition. ``tests/unit/services/paid_calls/test_parsing_paid_references.py`` allows a reference to a paid
#: entry point only inside these, inside the site functions of ``sites()``, or on its baseline, which only shrinks.
SITE_SUPPORT: tuple[str, ...] = (
    "app.services.paid_calls.table_sites:_structured_site",
    "app.services.paid_calls.table_sites:_summary_site",
    "app.services.paid_calls.table_sites:_summary_text",
    "app.services.paid_calls.table_sites:call_summary_model",
    "app.services.paid_calls.accessors:indexing_table_model",
    "app.services.paid_calls.endpoint:acquire_table_model",
)


def site_scopes() -> set[str]:
    """``module:qualname`` of every function the registry names: each site's own function and ``SITE_SUPPORT``."""
    return {f"{site.run.__module__}:{site.run.__qualname__}" for site in sites().values()} | set(SITE_SUPPORT)


def sites() -> dict[TablePurpose, Site]:
    """The registry. The three library sites live in ``utils/table_enrichment.py`` beside the code that uses them."""
    return _sites()


@functools.cache
def _sites() -> dict[TablePurpose, Site]:
    from app.modules.parsers.excel.prompt_template import (
        CSVHeaderDetection,
        ExcelHeaderDetection,
        TableHeaders,
    )
    from app.utils import table_enrichment as te

    def structured(schema: Any) -> tuple[Callable[[Any], Any], Callable[[Any], Any]]:  # noqa: ANN401
        return (lambda answer: answer.model_dump()), schema.model_validate

    detect_vars = {"rows_text": str}
    generate_vars = {"sample_data": str, "column_count": int, "sample_count": int}
    summary_vars = {"sample_data": str, "headers": str}
    text = (lambda answer: answer), str
    none: frozenset[str] = frozenset()
    return {
        TablePurpose.CSV_HEADER_DETECTION: Site(csv_header_detection, detect_vars, none, *structured(CSVHeaderDetection)),
        TablePurpose.CSV_HEADER_GENERATION: Site(csv_header_generation, generate_vars, none, *structured(TableHeaders)),
        TablePurpose.CSV_SUMMARY: Site(csv_summary, summary_vars, none, *text),
        TablePurpose.EXCEL_HEADER_DETECTION: Site(excel_header_detection, detect_vars, none, *structured(ExcelHeaderDetection)),
        TablePurpose.EXCEL_HEADER_GENERATION: Site(
            excel_header_generation, {**generate_vars, "prior": list}, frozenset({"prior"}), *structured(TableHeaders),
        ),
        TablePurpose.EXCEL_SUMMARY: Site(excel_summary, summary_vars, none, *text),
        TablePurpose.TABLE_FIRST: Site(
            te.first_site, {"row_count": int, "keyed_rows_data": str, "keys": list, "known_headers": (list, type(None))},
            frozenset({"known_headers"}), *te.first_codec(),
        ),
        TablePurpose.TABLE_SUMMARY_HEADERS: Site(
            te.summary_headers_site, {"row_count": int, "numbered_rows_data": str, "known_headers": (list, type(None))},
            frozenset({"known_headers"}), *te.summary_headers_codec(),
        ),
        TablePurpose.TABLE_ROWS: Site(
            te.rows_site, {"table_summary": str, "row_count": int, "keyed_rows_data": str, "keys": list}, none, *te.rows_codec(),
        ),
    }


def _max_rows() -> int:
    from app.utils.table_enrichment import MAX_KEYED_ROWS

    return int(MAX_KEYED_ROWS)


#: Core's refusal reason for variables over ``MAX_VARIABLE_CHARS``.
TOO_LARGE = "variables_too_large"


def variable_chars(value: object) -> int:
    """The characters ``check_variables`` counts toward ``MAX_VARIABLE_CHARS``: every string, nested lists included."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(variable_chars(v) for v in value.values())
    if isinstance(value, list):
        return sum(variable_chars(v) for v in value)
    return 0


def check_variables(purpose: TablePurpose, variables: object) -> Site:
    """The site, when ``variables`` is exactly what it takes: no other field, the right types, every string and list within
    its size, and for keyed purposes row keys of the shape ``row_keys()`` gives. ``PaidCallRefused`` otherwise."""
    site = sites().get(purpose)
    if site is None:
        raise PaidCallRefused("unsupported_purpose")
    if not isinstance(variables, dict):
        raise PaidCallRefused("bad_variables")
    allowed = set(site.variables)
    if set(variables) - allowed or (allowed - site.optional) - set(variables):
        raise PaidCallRefused("bad_variables")
    for name, value in variables.items():
        kinds = site.variables[name]
        if isinstance(value, bool) or not isinstance(value, kinds):
            raise PaidCallRefused("bad_variables")
        if isinstance(value, str):
            continue
        if name == "prior":
            # The header lists of the earlier attempts, at most two, each a list of strings.
            if len(value) > MAX_PRIOR_ATTEMPTS or not all(
                isinstance(h, list) and all(isinstance(c, str) for c in h) and len(h) <= MAX_HEADERS for h in value
            ):
                raise PaidCallRefused("bad_variables")
        elif isinstance(value, list):
            limit = MAX_HEADERS if name in _HEADER_LISTS else _max_rows() * 4
            if not all(isinstance(item, str) for item in value) or len(value) > limit:
                raise PaidCallRefused("bad_variables")
    if variable_chars(variables) > MAX_VARIABLE_CHARS:
        raise PaidCallRefused(TOO_LARGE)
    if "keys" in variables:
        keys = variables["keys"]
        if len(keys) != variables["row_count"] or len(keys) > _max_rows() or len(set(keys)) != len(keys) or not all(
            _KEY.match(k) for k in keys
        ):
            raise PaidCallRefused("bad_keys")
    return site


async def table_call(
    llm: Any, purpose: TablePurpose, variables: dict[str, Any], *, config_service: Any = None,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    """The one way a table call is made. A real model: the site runs here. A remote record's handle: core runs it.

    Raises ``RecordMustWait`` when the provider cannot serve now, unless the record's retry would buy again an answer it
    already paid for: a document with more tables than the provider's quota would then pay for the same first ones on
    every retry and never finish. Decided here only, so tables running side by side cannot disagree.
    """
    if isinstance(llm, TableModelHandle):
        record = llm.record
        if variable_chars(variables) > MAX_VARIABLE_CHARS:
            raise TableTooLarge
        try:
            raw = await record.paid.table_purpose(record.run, purpose, variables)
        except PaidCeilingExceeded as exc:
            # Table enrichment is best-effort: this table gets plain text and the record completes.
            raise TableCeilingReached(exc.scope) from exc
        except PaidCallRefused as exc:
            # Core counts the same way; its refusal covers a core with a lower limit than this pod's.
            if exc.reason == TOO_LARGE:
                raise TableTooLarge from exc
            raise
        return None if raw is None else sites()[purpose].decode(raw)
    from app.services.paid_cache.access import retry_buys_nothing_twice

    try:
        return await sites()[purpose].run(llm, variables, config_service)
    except LLMUnavailableError as exc:
        if provider_cannot_serve_now(exc) and retry_buys_nothing_twice():
            raise RecordMustWait(exc) from exc
        raise


__all__ = [
    "SITE_SUPPORT", "TOO_LARGE", "RecordMustWait", "Site", "TableModelHandle", "check_variables", "site_scopes", "sites", "table_call",
    "variable_chars",
]
