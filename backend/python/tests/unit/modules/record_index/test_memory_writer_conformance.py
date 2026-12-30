"""The reference writer of document v2 keeps the fenced-write contract every store's writer keeps."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.modules.record_index.memory_writer import InMemoryIndexWriter
from tests.unit.modules.record_index.conformance import Case, conformance_cases

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


async def _write_scope(writer: InMemoryIndexWriter, org_id: str, record_ids: Sequence[str],
                       payload: Mapping[str, Any]) -> None:
    writer.write_scope(org_id, record_ids, payload)


@pytest.mark.parametrize("case", conformance_cases(), ids=lambda c: c.__name__)
async def test_the_reference_writer_keeps_the_contract(case: Case) -> None:
    await case(InMemoryIndexWriter(), _write_scope)


async def test_a_scope_write_never_touches_an_attribute_field() -> None:
    writer = InMemoryIndexWriter()
    with pytest.raises(ValueError, match="attribute"):
        writer.write_scope("org", ["r1"], {"attr_kw": ["x=1"]})
