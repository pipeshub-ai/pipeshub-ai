"""A value sent in ``filters`` never comes back in an error.

Each route builds its error text from its body model (the assistant's and the agent's ``ChatQuery``,
``SearchQuery``, ``GrepQuery``). Every form a client or a log line can receive is checked: the 400 text, the
friendly summary and detail, the agent's detail and the log-safe errors.
"""

from __future__ import annotations

import pytest
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ValidationError

import app.edition_config  # noqa: F401
from app.api.routes import agent, chatbot, knowledge_search, search
from app.utils.log_redaction import log_safe_validation_errors
from app.utils.validation_messages import (
    friendly_validation_errors,
    validation_error_text,
)

SECRET = "SECRETpriyaVALUE"
EMAIL_SECRET = "secret.priya@example.com"

FILTER_ATTACKS = {
    "secret role": {"people": [{"roles": [SECRET], "self": True}]},
    "email-shaped role": {"people": [{"roles": [EMAIL_SECRET], "self": True}]},
    "secret type": {"types": [SECRET]},
    "secret clause key": {"people": [{"roles": ["author"], "self": True, SECRET: True}]},
    "userId in a clause": {"people": [{"roles": ["author"], "self": True, "userId": SECRET}]},
    "bad email": {"people": [{"roles": ["author"], "emails": [f"{SECRET} not an email"]}]},
    "email too long": {"people": [{"roles": ["author"], "emails": [f"{SECRET}{'a' * 320}@example.com"]}]},
    "id too long": {"people": [{"roles": ["author"], "ids": [SECRET * 30]}]},
    "self is a string": {"people": [{"roles": ["author"], "self": SECRET}]},
    "self is an object": {"people": [{"roles": ["author"], "self": {"id": SECRET}}]},
    "people is a string": {"people": SECRET},
    "over the cap": {"people": [{"roles": ["author"], "ids": [f"{SECRET}{i}" for i in range(21)]}]},
}

MODELS: dict[str, tuple[type[BaseModel], dict[str, str]]] = {
    "assistant chat": (chatbot.ChatQuery, {"query": "q"}),
    "agent chat": (agent.ChatQuery, {"query": "q"}),
    "search": (search.SearchQuery, {"query": "q"}),
    "grep": (knowledge_search.GrepQuery, {"pattern": "q"}),
}


def _texts(exc: ValidationError) -> str:
    errors = jsonable_encoder(exc.errors(include_url=False), custom_encoder={Exception: str})
    summary, detail = friendly_validation_errors(errors)
    agent_detail = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
    return " ".join([validation_error_text(exc), summary, str(detail), agent_detail,
                     str(log_safe_validation_errors(errors))])


@pytest.mark.parametrize("model_name", list(MODELS))
@pytest.mark.parametrize("attack", list(FILTER_ATTACKS))
def test_a_refused_filter_is_not_echoed(model_name: str, attack: str) -> None:
    model, base = MODELS[model_name]
    with pytest.raises(ValidationError) as caught:
        model(**base, filters=FILTER_ATTACKS[attack])
    text = _texts(caught.value)
    assert SECRET not in text
    assert "priya" not in text.lower()
