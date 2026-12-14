"""A request starts with no chosen records and no failure mark, whatever the client sends; only the server's own
setup (``apply_chosen_records``) may set them."""

from unittest.mock import MagicMock

from app.modules.agents.qna.chat_state import build_initial_state
from app.modules.retrieval.chosen_records import (
    CHOSEN_RECORD_IDS_STATE_KEY,
    CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY,
)

DEPENDENCIES = {
    "llm": MagicMock(), "logger": MagicMock(), "retrieval_service": MagicMock(), "graph_provider": MagicMock(),
    "reranker_service": MagicMock(), "config_service": MagicMock(), "model_name": "m", "model_key": "k",
    "has_sql_connector": False,
}
USER = {"orgId": "org-1", "userId": "user-1", "userEmail": "user@test.com", "sendUserInfo": True}


def test_a_new_request_has_no_chosen_records_whatever_the_client_sends() -> None:
    sent = {
        "query": "q", "chosen_record_ids": ["rec-evil"], "chosenRecordIds": ["rec-evil"],
        "chosen_records_unavailable": True, "chosenRecordsUnavailable": True,
    }
    for query in ({"query": "q"}, sent):
        state = build_initial_state(chat_query=query, user_info=USER, **DEPENDENCIES)
        assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ()
        assert state[CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY] is False
        assert state["review_strict"] is False
