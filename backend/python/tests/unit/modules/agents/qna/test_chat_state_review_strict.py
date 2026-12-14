"""A request starts with the review of retrieved results not strict; whatever sets up the request may turn it on."""

from unittest.mock import MagicMock

from app.modules.agents.qna.chat_state import build_initial_state
from app.modules.retrieval.retrieved_review import REVIEW_STRICT_STATE_KEY

DEPENDENCIES = {
    "llm": MagicMock(), "logger": MagicMock(), "retrieval_service": MagicMock(), "graph_provider": MagicMock(),
    "reranker_service": MagicMock(), "config_service": MagicMock(), "model_name": "m", "model_key": "k",
    "has_sql_connector": False,
}
USER = {"orgId": "org-1", "userId": "user-1", "userEmail": "user@test.com", "sendUserInfo": True}


def test_a_new_request_is_not_strict_whatever_the_client_sends() -> None:
    for query in ({"query": "q"}, {"query": "q", "review_strict": True}, {"query": "q", "reviewStrict": True}):
        state = build_initial_state(chat_query=query, user_info=USER, **DEPENDENCIES)
        assert state[REVIEW_STRICT_STATE_KEY] is False, "only the server's own setup may make a request strict"
