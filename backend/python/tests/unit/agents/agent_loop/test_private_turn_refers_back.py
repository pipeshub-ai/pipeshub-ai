"""Whether a request leans on the conversation, so a server-read turn keeps the last two exchanges: English, Hindi
(Devanagari) and Hinglish, by whole words."""

from __future__ import annotations

import pytest

from app.agents.agent_loop.private_turn import refers_back


@pytest.mark.parametrize("request_text", [
    "And what about section 3?",
    "List every finding in that report too.",
    "aur us report mein findings bhi batao",
    "उसमें section 3 के बारे में बताओ",
    "इस report के सारे findings बताओ",
    "पिछले document का पूरा summary दो",
    "दूसरा वाला पूरा पढ़ो",
    "woh wala report summarize karo",
    "usmein kya likha hai, sab batao",
    "pichhle wale ka poora summary",
    "dusra document list karo",
    "uske baare mein sab batao",
    "iske baare mein poora summary do",
    # Further forms: Hinglish, Devanagari, English.
    "isko detail mein samjhao",
    "ye wala document ka summary",
    "upar wali report ka summary do",
    "pehle wali file ka summary do",
    "unka summary do",
    "vo wali file",
    "वही रिपोर्ट पूरी बताओ",
    "उसी का सारांश दो",
    "इसका सारांश दो",
    "उनके सारे निष्कर्ष बताओ",
    "Same for the audit.",
    "Can you expand on point 4?",
])
def test_a_follow_up_leans_on_the_conversation(request_text: str) -> None:
    assert refers_back(request_text)


@pytest.mark.parametrize("request_text", [
    "List every finding in the internal audit report.",
    "Summarize the management action plan.",
    "What is the status of the plan?",           # "us" only as part of a word
    "Summarize the business plan.",
    "प्रबंधन योजना का पूरा सारांश दो",
    "Harbourline ka poora summary do",
])
def test_a_request_that_stands_alone_does_not(request_text: str) -> None:
    assert not refers_back(request_text)
