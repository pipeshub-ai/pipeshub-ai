"""The exact-text scan inside a search tells the answer's label nothing: what it finds is not shown yet, and the search
notes what it shows. Naming every hit kept answers from people over files no model had read."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.modules.agents.privacy.ledger import LabelLedger, bind_ledger, current_ledger
from app.modules.agents.qna.chat_state import remember_record_ids
from app.utils import pattern_match as pm


class Notes(LabelLedger):
    labels = True

    def __init__(self) -> None:
        self.records: set[str] = set()

    def shown(self, *, records: Any = (), vrids: Any = (), nodes: Any = (), call_id: str | None = None) -> None:  # noqa: ANN401
        self.records.update(records)


async def test_what_the_scan_finds_is_not_noted_as_shown() -> None:
    async def scan(**_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        # As ``find_records`` and its batch do for whatever they find.
        remember_record_ids({}, ["found-1", "found-2"])
        return [{"virtual_record_id": "v1"}]

    with (
        bind_ledger(notes := Notes()),
        patch.object(pm, "check_pattern_match_eligible", AsyncMock(return_value=True)),
        patch.object(pm, "resolve_connector_ids_for_search", AsyncMock(return_value=["c1"])),
        patch.object(pm, "run_pattern_match", scan),
    ):
        found = await pm.execute_pattern_match_pipeline(
            query="budget report", config_service=MagicMock(), org_id="o1", user_id="u1",
            graph_provider=MagicMock(), filters=None, logger_instance=MagicMock(),
        )
        assert current_ledger() is notes
        remember_record_ids({}, ["shown-1"])
    assert found == [{"virtual_record_id": "v1"}]
    assert notes.records == {"shown-1"}
