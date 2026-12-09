"""A failed graph write is logged by its action and code, never with the provider's own text (which can carry driver
detail); the caller gets the generic answer."""

from __future__ import annotations

from unittest.mock import MagicMock

from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService


def test_the_log_names_the_action_and_code_and_not_the_providers_text() -> None:
    service = KnowledgeBaseService(MagicMock(), MagicMock(), None)
    answer = service._mutation_failure({"success": False, "code": 500, "reason": "driver said SECRET-DETAIL"}, "rename this folder")
    logged = " ".join(str(a) for call in service.logger.error.call_args_list for a in call.args)
    assert "SECRET-DETAIL" not in logged and "rename this folder" in logged and "500" in logged
    assert answer["code"] == 500 and "SECRET-DETAIL" not in answer["reason"]
