"""Hindi and Hinglish whole-document requests are judged so on a fixed-tool Private turn by structure, not by a word
alone: a quantifier beside a document word, a summary word with a request verb, "मुख्य बिंदु", a doubled question,
"संक्षेप में". Pinpoint questions that share those words ("पूरा नाम", "har mahine", "pure profit") stay ordinary.
Cloud and the standard profile keep the English check alone, on both of the router's paths."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.agent_loop_lib.core.messages import ToolCall
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
from app.agents.agent_loop.router import _whole_in_hindi, select_loop_and_goal
from app.agents.chat_modes.hindi_intent import whole_document_in_hindi
from app.agents.chat_modes.private_mode import CLOUD_PROFILE
from app.modules.agents.record_escalation.policy import needs_whole_document
from tests.unit.agents.actions.knowledge_graph.test_fetch_private_budget import _cpu
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

WHOLE_DEVANAGARI = [
    "वार्षिक रिपोर्ट का पूरा निचोड़ बताइए।", "खरीद नीति की हर शर्त गिनाओ।", "इस अनुबंध में क्या-क्या लिखा है, विस्तार से बताओ।",
    "बैठक के कार्यवृत्त का सार दीजिए।", "सुरक्षा मानक के सारे नियम बताओ।", "परियोजना योजना के सभी चरणों की सूची चाहिए।",
    "ऑडिट रिपोर्ट के मुख्य बिंदु क्या हैं?", "कर्मचारी पुस्तिका को संक्षेप में समझाओ।", "जोखिम रजिस्टर में दर्ज हर जोखिम बताओ।",
    "आपूर्ति समझौते की संपूर्ण जानकारी दो।", "नीति दस्तावेज़ का सारांश हिंदी में दो।", "रोडमैप के समस्त लक्ष्य बताइए।",
    "पूरी प्रस्तुति का सार क्या है?", "प्रशिक्षण मैनुअल के प्रत्येक अध्याय का सार दो।", "बजट फ़ाइल में कौन-कौन सी मदें हैं?",
    # Fresh.
    "पूरी रिपोर्ट का सारांश दो", "प्रबंधन कार्य योजना की पूरी सूची दो", "इस योजना के सारे जोखिम बताओ",
]
WHOLE_HINGLISH = [
    "annual report ka poora nichod batao", "purchase policy ki har shart ginao",
    "is contract mein kya kya likha hai detail mein batao", "meeting minutes ka saar do",
    "security standard ke saare rules batao", "project plan ke sabhi phases ki list chahiye",
    "audit report ke mukhya bindu kya hain", "employee handbook ko short mein samjhao",
    "risk register ke har risk ke baare mein batao", "supply agreement ki sampurn jaankari do",
    "policy document ka saransh do", "roadmap ke saare goals batao", "puri presentation ka khulasa karo",
    "training manual ke har chapter ka saar do", "budget file mein kaun kaun se items hain",
    # Fresh.
    "management action plan ke saare actions batao", "Harbourline overview ki saari obligations kya hain?",
]
PINPOINT_HINDI = [
    "प्रबंधक का पूरा नाम क्या है?", "सब से पहले क्या हुआ था?", "हर महीने बैठक किस दिन होती है?",
    "क्या सभी कर्मचारी को छुट्टी मिलती है, कितने दिन?", "पूरी राशि कितनी है?", "जोखिम अधिकारी कौन है?", "सारांश किसने लिखा?",
    "हर बार कौन मंज़ूरी देता है?", "पूरे साल का बजट कितना है?", "सब ठीक है क्या प्रोजेक्ट में?",
    "manager ka pura naam kya hai", "sab se pehle kya hua", "har mahine meeting kis din hoti hai",
    "kya sabhi employees ko chhutti milti hai", "puri amount kitni hai", "risk officer kaun hai",
    "har baar approval kaun deta hai", "poore saal ka budget kitna hai", "sab theek hai kya project mein",
    "saar kisne likha",
    # Fresh.
    "सारांश की तारीख क्या है?", "पूरा पता बताओ", "har din kitne orders aate hain", "saar ka matlab kya hai",
    "sab log kab milenge", "पूरी टीम कहाँ बैठती है?",
]
PINPOINT_ENGLISH = [
    "What is the pure profit margin in Q3?", "What colour is the sari in the brand guide?", "Who chairs the SAB committee?",
    "Is the Saar plant listed?", "When did Har Gobind join?", "What does the pure-play clause say about exclusivity?",
    "Who signed the Sari supplier contract?", "What is the main points table header?", "Is the sab account active?",
    "How pure is the sample?",
    # Fresh.
    "Is Saar the supplier for Q4?", "What is the har value in the sensor log?",
]


@pytest.mark.parametrize("request_text", WHOLE_DEVANAGARI)
def test_a_devanagari_whole_document_request(request_text: str) -> None:
    assert whole_document_in_hindi(request_text)


@pytest.mark.parametrize("request_text", WHOLE_HINGLISH)
def test_a_hinglish_whole_document_request(request_text: str) -> None:
    assert needs_whole_document(None, request_text) or whole_document_in_hindi(request_text)


@pytest.mark.parametrize("request_text", PINPOINT_HINDI + PINPOINT_ENGLISH)
def test_a_pinpoint_question_is_not_judged_whole_by_the_hindi_check(request_text: str) -> None:
    assert not whole_document_in_hindi(request_text)


def test_the_hindi_check_adds_no_false_positive_to_the_english_one() -> None:
    # The router ORs the two on a fixed-tool turn; any pinpoint question it judges whole is the English check's own
    # (the same on base and in cloud), never this one's.
    english = {q for q in PINPOINT_HINDI + PINPOINT_ENGLISH if needs_whole_document(None, q)}
    composed = {q for q in PINPOINT_HINDI + PINPOINT_ENGLISH if needs_whole_document(None, q) or whole_document_in_hindi(q)}
    assert composed == english


def test_only_a_fixed_tool_turn_reads_hindi_whole_document_requests() -> None:
    cpu = SimpleNamespace(tool_state={PROFILE_STATE_KEY: _cpu()})
    cloud = SimpleNamespace(tool_state={PROFILE_STATE_KEY: CLOUD_PROFILE})
    assert _whole_in_hindi(cpu, WHOLE_DEVANAGARI[0])
    assert not _whole_in_hindi(cloud, WHOLE_DEVANAGARI[0])
    assert not _whole_in_hindi(SimpleNamespace(tool_state={}), WHOLE_DEVANAGARI[0])


async def _route(chat_mode: str, query: str, profile: Any) -> bool:  # noqa: ANN401
    context = make_context()
    if profile is not None:
        context.tool_state[PROFILE_STATE_KEY] = profile
    transport = ScriptedTransport().add_tool_call(
        ToolCall(id="tc1", name="task_complete", arguments={"output": query}),
    )
    registry = TransportRegistry()
    registry.register("langchain", lambda: transport)
    await select_loop_and_goal(
        chat_mode=chat_mode, query=query, llm=FakeChatModel(), context=context, transport_registry=registry,
    )
    return bool(context.needs_whole_document)


@pytest.mark.parametrize("chat_mode", ["quick", "react"], ids=["no-intent-call", "intent-call"])
async def test_both_router_paths_apply_it_on_a_fixed_tool_turn_only(chat_mode: str) -> None:
    whole, pinpoint = "पूरी रिपोर्ट का सारांश दो", "प्रबंधक का पूरा नाम क्या है?"
    assert await _route(chat_mode, whole, _cpu())
    assert not await _route(chat_mode, pinpoint, _cpu())
    assert not await _route(chat_mode, whole, CLOUD_PROFILE)
    assert not await _route(chat_mode, whole, None)


# A second, fresh set of whole-document requests in each language.
WHOLE_DEVANAGARI_2 = [
    "खरीद नीति के सभी प्रावधान बताइए।", "सुरक्षा रिपोर्ट का सारांश दीजिए।", "पूरी योजना संक्षेप में समझाओ।",
    "अनुबंध की हर शर्त गिनाओ।", "बैठक में कौन-कौन से निर्णय हुए?", "ऑडिट के सारे निष्कर्ष बताओ।",
    "इस पुस्तिका के मुख्य बिंदु क्या हैं?", "रोडमैप में क्या-क्या लक्ष्य हैं?", "पूरे दस्तावेज़ का निचोड़ दो।",
    "मानक के प्रत्येक खंड का सार बताइए।", "बजट की सारी मदें गिनाओ।", "कार्यवृत्त का सार चाहिए।",
    "नई नीति में सभी बदलाव बताओ।", "प्रस्तुति के सब पन्ने संक्षेप में बताओ।", "जोखिम रजिस्टर की पूरी सूची दो।",
]
WHOLE_HINGLISH_2 = [
    "kharid policy ke saare provisions batao", "security report ka saransh dijiye", "poora plan short mein samjhao",
    "contract ki har shart ginao", "meeting mein kaun kaun se decisions hue", "audit ke saare findings batao",
    "is handbook ke mukhya bindu kya hain", "roadmap mein kya kya goals hain", "poore document ka nichod do",
    "standard ke har section ka saar batao", "budget ke saare items ginao", "minutes ka khulasa karo",
    "nayi policy ke sabhi changes batao", "presentation ki saari slides short mein batao", "risk register ki poori list do",
]
# Pinpoint questions built like whole-document requests: a quantifier and a document word in a who or when question,
# a doubled question about people, "संक्षेप में" before a pinpoint, and English with "do".
SHAPED_PINPOINT = [
    "पूरी रिपोर्ट किसने लिखी?", "हर रिपोर्ट की तारीख क्या है?", "कौन कौन बैठक में आया था?", "संक्षेप में बताओ बजट कितना है।",
    "मुख्य बिंदु किसने तय किए?", "सभी नियम कब लागू हुए?", "हर शर्त पर हस्ताक्षर किसने किए?", "क्या क्या नाम सूची में पहला है?",
    "har report ki date kya hai", "kaun kaun meeting mein aaya tha", "short mein batao budget kitna hai",
    "sabhi rules kab lagu hue",
    "What do the pure terms of the lease say about rent?", "Do all sari items ship from Surat?",
    "What do Saar plant reports say about output?", "What do the sari items cost?",
]


@pytest.mark.parametrize("request_text", WHOLE_DEVANAGARI_2 + WHOLE_HINGLISH_2)
def test_a_second_set_of_whole_document_requests(request_text: str) -> None:
    assert needs_whole_document(None, request_text) or whole_document_in_hindi(request_text)


def test_pinpoint_questions_built_like_whole_document_requests_stay_ordinary() -> None:
    # Two are still judged whole: "हर रिपोर्ट की तारीख क्या है?" and its Hinglish twin ask a fact of every report,
    # with no who, when or where word to say so. Any third is a regression.
    flagged = [q for q in SHAPED_PINPOINT if whole_document_in_hindi(q)]
    assert set(flagged) <= {"हर रिपोर्ट की तारीख क्या है?", "har report ki date kya hai"}, flagged


@pytest.mark.parametrize("request_text", [
    # A who or when question with a request verb and every other shape of a whole-document request.
    "सारांश किसने लिखा, बताओ",
    "पूरी रिपोर्ट किसने लिखी, बताओ",
    "mukhya bindu kisne tay kiye, batao",
    "saare rules kab lagu hue, batao",
    "Who wrote the poori report ka saransh? batao",
])
def test_a_who_or_when_question_is_never_a_whole_document_request(request_text: str) -> None:
    assert not whole_document_in_hindi(request_text)


def test_briefly_counts_unless_a_pinpoint_follows() -> None:
    assert whole_document_in_hindi("कर्मचारी पुस्तिका को संक्षेप में समझाओ।")
    assert not whole_document_in_hindi("संक्षेप में बताओ बजट कितना है।")
    assert whole_document_in_hindi("employee handbook ko short mein samjhao")
    assert not whole_document_in_hindi("short mein batao budget kitna hai")
