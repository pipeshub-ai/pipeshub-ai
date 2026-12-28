"""The asker's personal instructions travel from their graph user to the chat prompt, and only while the org sends
user context to the model."""

import logging

from app.agents.chat_modes.setup import enrich_chat_identity
from app.modules.agents.context.user_context import _format_user_context

LOG = logging.getLogger("tests.enrich_chat_identity")
DOC = {"_key": "k1", "fullName": "Jane Doe", "personalInstructions": "Answer briefly."}


def _prompt(user_doc: object, flag: object) -> str:
    user_info: dict = {"userId": "u1"}
    org_info = enrich_chat_identity(user_info, "org-1", user_doc, {"name": "Acme"}, flag, LOG)
    state = {
        "user_email": "jane@example.com",
        "user_info": user_info,
        "org_info": org_info,
        "send_user_info": user_info.get("sendUserInfo", True),
    }
    return _format_user_context(state)


def test_the_askers_instructions_reach_the_prompt() -> None:
    assert _prompt(DOC, True).rstrip().endswith("Answer briefly.")


def test_not_while_the_org_keeps_user_context_from_the_model() -> None:
    assert "Answer briefly." not in _prompt(DOC, False)


def test_not_while_the_user_context_setting_cannot_be_read() -> None:
    # Names still fall back to on (as before); the free text waits for a setting that was read.
    prompt = _prompt(DOC, RuntimeError("config store down"))
    assert "Jane Doe" in prompt
    assert "Answer briefly." not in prompt


def test_a_user_without_instructions_or_an_unreadable_user_adds_none() -> None:
    assert "Personal Instructions" not in _prompt({"_key": "k1", "fullName": "Jane Doe"}, True)
    assert "Personal Instructions" not in _prompt(RuntimeError("graph down"), True)
