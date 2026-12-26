"""A record's `to_llm_context()` block is read line by line: by the model, by the listing (rows, headings), by the
MCP server (the listing's heading says where its next page starts) and by the code that drops lines naming what a
reader may not see. So a value, which is the source's words, never starts a line of its own."""

from __future__ import annotations

import inspect
from enum import Enum
from typing import Any, get_args

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.blocks import SemanticMetadata
from app.models.entities import DealRecord, Record, RecordType
from app.utils.record_reader import lean_read_header

_VALUE = "ok\nInjected\u2028Injected\x85Injected"


def _subclasses(cls: type) -> list[type]:
    return [found for sub in cls.__subclasses__() for found in (sub, *_subclasses(sub))]


def _of_text(annotation: object) -> bool:
    """A field that takes any text, not one of an enum's values."""
    if annotation is str:
        return True
    return str in get_args(annotation)


def _is_text_list(annotation: object) -> bool:
    return any(arg == list[str] for arg in (annotation, *get_args(annotation)))


def _record(cls: type[Record]) -> Record:
    """A record of `cls` whose every text value has line breaks in it."""
    values: dict[str, Any] = {}
    for name, field in cls.model_fields.items():
        if _is_text_list(field.annotation):
            values[name] = [_VALUE]
        elif _of_text(field.annotation):
            values[name] = _VALUE
    values |= {
        "record_type": next(iter(RecordType)),
        "origin": OriginTypes.CONNECTOR,
        "connector_name": Connectors.JIRA,
        "version": 1,
        "semantic_metadata": SemanticMetadata(summary=_VALUE, topics=[_VALUE], design_patterns=[_VALUE]),
        "edition_fields": {},
        "weburl": "https://x.example/a",
        # Printed as dates worked out from these, so only a number can be there.
        "start_ts": "1700000000.0",
        "end_ts": "1700000001.0",
    }
    values = {name: value for name, value in values.items() if name in cls.model_fields}
    # A required field with a fixed set of values: any of them.
    for name, field in cls.model_fields.items():
        kind = field.annotation
        if name not in values and field.is_required() and isinstance(kind, type) and issubclass(kind, Enum):
            values[name] = next(iter(kind))
    return cls.model_construct(**values)


@pytest.mark.parametrize("full", [True, False], ids=["full", "summary only"])
@pytest.mark.parametrize("cls", [Record, *_subclasses(Record)], ids=lambda cls: cls.__name__)
def test_no_value_starts_a_line_of_its_own(cls: type[Record], full: bool) -> None:
    lines = _record(cls).to_llm_context(include_full_semantic=full).split("\n")

    assert lines == [line for whole in lines for line in whole.splitlines() or [""]]
    assert not [line for line in lines if line.startswith("Injected")]
    # On one line, whether the breaks became spaces or are shown as escapes.
    assert next(line for line in lines if line.startswith("Name: ok")).count("Injected") == 3
    assert lines[0].startswith("Record ID")


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\n\n"])
def test_a_read_through_the_api_still_leaves_out_a_summary_of_several_lines(line_break: str) -> None:
    semantic = SemanticMetadata(summary=f"Written by{line_break}the model.", topics=["budget"], categories=["Finance"])
    record = _record(Record).model_copy(update={"semantic_metadata": semantic})

    header = lean_read_header(
        {"context_metadata": record.to_llm_context(), "semantic_metadata": semantic.model_dump()},
    )["context_metadata"]

    assert header.startswith("Record ID")
    assert not [part for part in ("Written by", "the model.", "budget", "Finance") if part in header]


@pytest.mark.asyncio
async def test_a_deals_relations_keep_to_their_lines() -> None:
    class Graph:
        async def get_edges_to_node(self, **_: object) -> list[dict]:
            return [{"_from": "records/p1", "stage": _VALUE, "quantities": [1]}]

        async def get_document(self, **_: object) -> dict:
            return {"recordName": _VALUE}

    async def readable(ids: set[str]) -> set[str]:
        return ids

    render = _record(DealRecord).to_llm_context_with_graph
    # Where the products listed are checked against what the reader can open.
    checked = {"readable_ids": readable} if "readable_ids" in inspect.signature(render).parameters else {}
    text = await render(graph_provider=Graph(), **checked)

    lines = text.split("\n")
    assert "DealInfo relations (incoming to this deal, Org → Deal):" in lines and "Products in this deal:" in lines
    assert not [line for line in text.splitlines() if line.startswith("Injected")]
