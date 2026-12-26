"""A chat turn's evidence and history as `/chat/stream` receives them, for tests that drive the real route with a
scripted model and read what the model was sent.

`fake_prefetch` stands in for `prefetch_retrieval`: it renders a fixed set of passages through the turn's own
`CitationRefMapper`, as the real one does, so citation ids and their resolution behave as in production.
"""

from __future__ import annotations

import re
from typing import Any

from app.agents.agent_loop.prompt_cache.principal import cache_principal
from app.agents.chat_modes.prefetch import PrefetchResult
from app.ai_mode.cache_params import cache_scope_line
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url

FRONTEND = "https://app.example.com"
# Three records, two passages each, about one product; the ids look like the graph's.
RECORDS: dict[str, dict[str, Any]] = {
    "vr-backup": {"id": "rec-backup-0001", "record_name": "Backup and Restore Guide", "origin": "UPLOAD"},
    "vr-sla": {"id": "rec-sla-0002", "record_name": "Service Level Agreement", "origin": "UPLOAD"},
    "vr-trash": {"id": "rec-trash-0003", "record_name": "Trash and Retention", "origin": "UPLOAD"},
}
PASSAGES: list[tuple[str, int, str]] = [
    ("vr-backup", 3, "Snapshots run every 14 days at 03:00 UTC and are kept for 90 days."),
    ("vr-backup", 7, "A restore from a snapshot takes up to four hours for a 500 GB workspace."),
    ("vr-sla", 2, "Monthly uptime below 99.9 percent earns a service credit of 10 percent of the monthly fee."),
    ("vr-sla", 5, "Service credits are capped at 30 percent of the monthly fee and must be claimed within 30 days."),
    ("vr-trash", 1, "Deleted files stay in the trash for 30 days, after which they are purged."),
    ("vr-trash", 4, "An admin can restore a purged file from a snapshot within the snapshot retention window."),
]


def block_url(vrid: str, block_index: int) -> str:
    return build_block_web_url(FRONTEND, RECORDS[vrid]["id"], block_index)


def final_results() -> list[dict[str, Any]]:
    return [
        {
            "virtual_record_id": vrid,
            "block_index": index,
            "block_type": "text",
            "content": text,
            "block_web_url": block_url(vrid, index),
            "metadata": {"recordId": RECORDS[vrid]["id"], "recordName": RECORDS[vrid]["record_name"]},
        }
        for vrid, index, text in PASSAGES
    ]


def records_by_vrid() -> dict[str, dict[str, Any]]:
    return {vrid: {**record, "virtual_record_id": vrid} for vrid, record in RECORDS.items()}


async def fake_prefetch(**kwargs: Any) -> PrefetchResult | None:  # noqa: ANN401 - prefetch_retrieval's keywords
    """`prefetch_retrieval` with fixed passages; skips a follow-up unless forced, as the real one does."""
    if kwargs.get("previous_conversations") and not kwargs.get("force"):
        return None
    mapper: CitationRefMapper = kwargs.get("ref_mapper") or CitationRefMapper()
    lines = []
    for unit in final_results():
        ref = mapper.get_or_create_ref(unit["block_web_url"])
        name = RECORDS[unit["virtual_record_id"]]["record_name"]
        lines.append(f"Record: {name}\nCitation ID: {ref}\n{unit['content']}")
    return PrefetchResult(
        formatted_context="\n\n".join(lines),
        final_results=final_results(),
        virtual_record_id_to_result=records_by_vrid(),
        tool_records=list(records_by_vrid().values()),
        citation_ref_mapper=mapper,
        is_empty=False,
        ranked_results=final_results(),
    )


def answer_citing(vrid: str, block_index: int, text: str) -> str:
    """An answer as Node stores it: the model's refs already turned into numbered links to the block."""
    return f"{text} [1]({block_url(vrid, block_index)})"


# What changes between runs and is not the layout: run, call and record ids minted per request.
_VOLATILE = [
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{24}\b"), "<objectid>"),
]


def asker_scope_line() -> str:
    """The line that opens the system prompt of a turn asked by ``user-1`` of ``org-1``, the caller of the tests' request."""
    return cache_scope_line("org-1", cache_principal({"userId": "user-1"}))


def stable(text: str) -> str:
    # Its id follows from the deployment's SECRET_KEY. Only the asker's own line is renamed: any other stays as it was sent.
    text = text.replace(asker_scope_line().strip(), "<cache-scope id=ASKER/>")
    for pattern, replacement in _VOLATILE:
        text = pattern.sub(replacement, text)
    return text
