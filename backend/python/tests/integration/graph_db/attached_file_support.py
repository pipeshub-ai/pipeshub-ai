"""A question with a file attached, from the turn's real set-up to its tools, on a real graph store.

An attached file is part of the question. It is read by itself, so it must not change which records the turn may read:
the content search and ``find_records`` answer as they do for the same question without the file, whatever the person,
the project or nobody chose. The set-up is the real one, of the classic loop (``prepare_chat_state``) and of the agent
harness (``build_chat_environment``, which runs it on a claimed run). ``Harness`` is that of ``search_e2e_support``.
"""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops import search as search_ops
from app.agents.actions.knowledge_graph.ops.record_query import execute_find_records
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    RECORD_QUERY_PROVIDER_METHOD,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.agents.chat_modes.policy import resolve_chat_mode_policy
from app.agents.chat_modes.setup import prepare_chat_state
from app.harness.assembly.chat import build_chat_environment
from app.harness.assembly.context import RunContext
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.integration.graph_db.search_e2e_support import (
    GREP2,
    QUERY,
    VEC,
    Harness,
    listed,
)
from tests.unit.agents.adapter.conftest import FakeChatModel
from tests.unit.harness.assembly import world as w
from tests.unit.modules.retrieval.people_oracle import app_of, token
from tests.unit.modules.retrieval.people_world import MEI, ORG_A

if TYPE_CHECKING:
    from collections.abc import Mapping

LOG = logging.getLogger("attached-file-it")
MODE = "internal_search"
# The attached file: a record Mei may open, of no source she chooses below.
ATTACHED = VEC
FILES = [{"field": "record_type", "in": ["FILE"]}]


def _attachment(harness: Harness) -> dict[str, str]:
    record = harness.world.records[ATTACHED]
    return {"recordId": ATTACHED, "recordName": record["name"], "mimeType": record["mimeType"], "virtualRecordId": record["vrid"], "extension": "pdf"}


async def classic(harness: Harness, filters: Mapping[str, Any], attachments: list[dict[str, str]], project: dict[str, Any] | None) -> dict[str, Any]:
    """The state a ``/chat/stream`` turn starts with."""
    org = harness.store.org(ORG_A)
    setup = await prepare_chat_state(
        {"query": QUERY, "chatMode": MODE, "filters": dict(filters), "attachments": attachments, "previous_conversations": [],
         "allowedFilters": project},
        {"userId": token(MEI), "orgId": org, "userEmail": "mei@acme.test", "sendUserInfo": True},
        FakeChatModel(), resolve_chat_mode_policy(MODE), LOG, retrieval_service=harness.retrieval, graph_provider=harness.store.provider,
        reranker_service=None, config_service=harness.config(), org_info=None, model_name="m", model_key="k", is_multimodal_llm=False,
        system_prompts_config={}, client_name="pipeshub-ai", org_id=org,
    )
    return {**setup.chat_state, "prefetch_filters": setup.query_info["filters"]}


async def durable(harness: Harness, filters: Mapping[str, Any], attachments: list[dict[str, str]], _project: dict[str, Any] | None) -> dict[str, Any]:
    """The state a harness run of the assistant starts with."""
    org = harness.store.org(ORG_A)
    spec = w.pinned_spec(tool_ids=[], kb=[], apps=list(filters.get("apps") or []), agent=False, strict_scope=False,
                         chat={"mode": MODE, "internalSearch": True})
    claimed = RunContext.from_claim(w.claim(spec, query=QUERY, chat_mode=MODE, attachments=attachments))
    run = claimed.model_copy(update={"org_id": org, "actor_id": token(MEI)})
    services = w.Services(agent={}, org=org)
    services.graph, services.retrieval, services.config = harness.store.provider, harness.retrieval, harness.config()
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    environment = await build_chat_environment(run, services, await w.model_factory(port)(run, services))
    assert environment.chat is not None
    return {**environment.context.tool_state, "prefetch_filters": environment.chat.setup.query_info["filters"]}


LOOPS = {"classic": classic, "harness": durable}


async def _reads(harness: Harness, state: dict[str, Any]) -> dict[str, Any]:
    """What the turn's tools and its upfront search read."""
    state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True)
    found = await search_ops.execute_search(dict(state), QUERY)
    count = None
    if harness.store.provider.serves(RECORD_QUERY_PROVIDER_METHOD):  # a store that cannot is not offered the tool
        ok, counted = await execute_find_records(dict(state), where=FILES)
        total = re.search(r"Total: ([\d,]+)", counted)
        assert ok and total, counted
        count = int(total.group(1))
    upfront = await harness.retrieval.search_with_filters(
        queries=[QUERY], user_id=token(MEI), org_id=harness.store.org(ORG_A), filter_groups=dict(state["prefetch_filters"]), limit=50)
    return {
        "content search": listed(harness.world, found if isinstance(found, str) else str(found)),
        "find_records": count,
        "upfront search": {r["metadata"]["virtualRecordId"] for r in upfront.get("searchResults") or []},
    }


async def check_an_attached_file_does_not_change_what_is_read(harness: Harness, loop: str) -> None:
    harness.index.only = None
    await harness.load()
    org = harness.store.org(ORG_A)
    second = app_of({**harness.world.records[GREP2], "org": org})
    chosen: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {
        "nothing": ({}, None), "one source": ({"apps": [second], "kb": []}, None),
    }
    if loop == "classic":  # Node sends a project's bound beside the filters
        chosen["a project"] = ({"apps": [second], "kb": [], "strictScope": True}, {"apps": [second]})
        chosen["a project without a source"] = ({"apps": [], "kb": [], "strictScope": True}, {"apps": []})
    attached = _attachment(harness)
    read: dict[str, dict[str, Any]] = {}
    with harness.running():
        for name, (filters, project) in chosen.items():
            plain, with_file = [await LOOPS[loop](harness, filters, files, project) for files in ([], [attached])]
            # The file is still the turn's: whatever reads it asks for this list, not for a filter.
            assert (plain["attachment_record_ids"], with_file["attachment_record_ids"]) == ([], [attached["virtualRecordId"]]), name
            read[name] = await _reads(harness, plain)
            assert await _reads(harness, with_file) == read[name], name
    # Not equal because both read nothing.
    assert GREP2 in read["nothing"]["content search"] and VEC in read["nothing"]["content search"], read
    counts = harness.store.provider.serves(RECORD_QUERY_PROVIDER_METHOD)
    if counts:
        assert read["nothing"]["find_records"] > read["one source"]["find_records"] == 1, read
    assert read["one source"]["upfront search"] == {harness.world.records[GREP2]["vrid"]}, read
    if loop == "classic":
        assert read["a project"] == read["one source"]
        assert read["a project without a source"] == {"content search": set(), "find_records": 0 if counts else None, "upfront search": set()}
