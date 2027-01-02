"""The keyword merge cites the copy a review of the call chose for a record, once its own check admits the record."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.utils.pattern_match import merge_pattern_match_results

PM = "app.utils.pattern_match"


async def _merge(cite_as: dict[str, str] | None) -> tuple[list[dict], list[list[str]]]:
    read: list[list[str]] = []
    graph = AsyncMock()
    graph.get_accessible_containers = AsyncMock(return_value=None)
    graph.filter_accessible_virtual_record_ids = AsyncMock(return_value={"g": "r-g1", "h": "r-h"})

    async def records(*, record_ids: list[str], org_id: str, **_: Any) -> list[dict]:  # noqa: ANN401
        read.append(list(record_ids))
        return []

    graph.get_records_by_record_ids = AsyncMock(side_effect=records)
    with patch(f"{PM}.resolve_user_key", AsyncMock(return_value=None)), \
            patch(f"{PM}.learn_app_types", AsyncMock()), \
            patch(f"{PM}._excluded_demo_apps", AsyncMock(return_value=set())):
        out = await merge_pattern_match_results(
            raw_records=[{"virtual_record_id": "g"}, {"virtual_record_id": "h"}],
            virtual_record_id_to_result={}, user_id="u1", org_id="o1", blob_store=AsyncMock(),
            graph_provider=graph, is_multimodal_llm=False, logger_instance=logging.getLogger("t"),
            **({"cite_as": cite_as} if cite_as is not None else {}),
        )
    return out, read


@pytest.mark.asyncio
async def test_an_admitted_record_is_read_as_the_chosen_copy() -> None:
    _, read = await _merge({"g": "r-g2"})
    assert sorted(read[0]) == ["r-g2", "r-h"]


@pytest.mark.asyncio
async def test_without_a_choice_the_check_picks_the_copy() -> None:
    _, read = await _merge(None)
    assert sorted(read[0]) == ["r-g1", "r-h"]


@pytest.mark.asyncio
async def test_a_choice_for_a_record_the_check_did_not_admit_adds_nothing() -> None:
    _, read = await _merge({"x": "r-x"})
    assert "r-x" not in read[0]
