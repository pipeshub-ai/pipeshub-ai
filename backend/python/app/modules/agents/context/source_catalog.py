"""SourceCatalog — the single source of truth for knowledge-source rendering.

Every connector ID appears in exactly one place: `SourceCatalog.render()`.
All other prompt sections that formerly re-listed sources use this module.

Finding H (plan): there are two prompt shapes.
  - Agent route (`/agent/{id}/chat/stream`): `agent_knowledge` is populated,
    IDs are actionable → `ids_actionable=True`.
  - Chat route (`/chat/stream`): `agent_knowledge` is empty, only
    `available_connectors` (type names only, no UUIDs) is present →
    `ids_actionable=False`.

Callers use `from_state(state)` which detects the shape automatically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.modules.agents.capability_summary import (
    classify_knowledge_sources,
    format_connector_filter_lines,
)
from app.modules.agents.context.named_sources import NamedSources, named_sources_in
from app.modules.agents.context.retrieval_routing import build_routing_guidance


# Connector type of the bundled Acme Corp sample data.
DEMO_APP = "demo"

# Mirrors the chat landing ("Acme Corp, a small fictional company loaded as
# demo data"), so answers and UI describe the same thing.
_DEMO_SEARCH_RULE = " Leave the organization's name out of searches of the Demo source."

DEMO_SOURCE_NOTE = (
    "**Demo data.** The Demo source holds sample records for Acme Corp, a small "
    "fictional company loaded into this workspace so people can try it out; its "
    "records carry GitHub, Jira, Slack, Google Drive and ServiceNow labels. Only "
    "records from the Demo source are Acme Corp's: never call a record from any "
    "other source (a Collection, another connector) Acme Corp's, and never present "
    "an Acme Corp fact as the user's organization's. When you answer from Acme Corp "
    "records, name Acme Corp (\"Acme Corp's on-call policy is ...\"). Do not decline "
    "or discard them only because this workspace's organization has a different name."
    + _DEMO_SEARCH_RULE
)

# When the demo is all the request can search there is no real data to protect,
# so it answers "our" questions instead of standing aside as a fallback.
DEMO_ONLY_SOURCE_NOTE = (
    "**Demo data.** The Demo source, the only knowledge here, is sample data provided "
    "for this workspace: records for Acme Corp, a small fictional company, labelled "
    "GitHub, Jira, Slack, Google Drive and ServiceNow. Answer from it as from this "
    "workspace's own data, \"our\" questions included, and say the answer comes from the "
    "demo data (\"In the Acme Corp demo data, the on-call policy is ...\"). The "
    "organization's different name is expected: never decline Demo records because of it."
    + _DEMO_SEARCH_RULE
)

# Whether anything besides the demo has an indexed record; set per request when
# the demo is a source (see demo_data.chat.note_org_real_data), else absent.
ORG_HAS_REAL_DATA_KEY = "org_has_real_data"


def _unnamed_entry(retrieval: str, *, listed: bool, picked: bool) -> str:
    """The one line for the sources the run searches but no prompt names (`named_sources`)."""
    if picked and not listed:
        return (
            "- **The sources picked for this question** — searched with the access of the person asking, and not "
            f"listed by name because other people read this answer. Call `{retrieval}` without `source_ids` to search them."
        )
    if listed:
        return (
            "- **More of what the person asking can read** — searched too, and not listed by name because "
            f"other people read this answer. Call `{retrieval}` without `source_ids` to include it."
        )
    return (
        "- **Everything the person asking can read** — every collection and connected app they can open, "
        "searched with their access. Other people read this answer, so these sources are not listed by "
        f"name: call `{retrieval}` without `source_ids` to search them all; there is no need to list them first."
    )


_NEUTRAL_PRIVATE_LABEL = "My private collection"


def _own_private_names(state: dict[str, Any]) -> frozenset[str]:
    """The names a person's own private collection is created with, "<name or address>'s Private", when the prompt may
    not say who is asking; empty when it may."""
    if state.get("send_user_info", True) is not False:
        return frozenset()
    info = state.get("user_info") or {}
    who = (state.get("user_email"), *(info.get(k) for k in ("userEmail", "email", "fullName", "name", "displayName")))
    return frozenset(f"{w.strip()}'s Private".casefold() for w in who if isinstance(w, str) and w.strip())


class SourceKind(StrEnum):
    KB = "kb"
    APP = "app"


@dataclass(frozen=True)
class KnowledgeSource:
    """One searchable source — either a KB collection or an app connector."""

    label: str
    kind: SourceKind
    app: str          # connector type key (e.g. "confluence"); "" for KB
    source_id: str    # connector_id / record_group_id; "" when no id (KB-no-id case)
    scope_lines: tuple[str, ...] = field(default_factory=tuple)  # type: ignore[assignment]
    #: A connected app's limit reaches only some of its folders or files.
    partly_shared: bool = False
    #: The files uploaded to the project this chat belongs to.
    project_files: bool = False

    @property
    def list_files_param(self) -> str:
        """Parameter name to pass this source's ID to `knowledgehub.list_files`.

        The two tools disagree on how a KB id is passed:
          - KB collection  → `record_group_ids`  (knowledge_hub.py:451)
          - app connector  → `connector_ids`
        """
        if self.kind == SourceKind.KB:
            return "record_group_ids"
        return "connector_ids"

    @property
    def retrieval_param(self) -> str:
        """The parameter name is always `connector_ids` for
        `retrieval.search_internal_knowledge` — a KB's id is its connector_id."""
        return "connector_ids"


@dataclass(frozen=True)
class SourceCatalog:
    """Immutable per-request catalog of all knowledge sources.

    Build once via `from_state(state)`, then pass to every section that
    needs to mention a source or its ID.
    """

    sources: tuple[KnowledgeSource, ...]
    ids_actionable: bool  # False on the chat route — see Finding H
    # ORG_HAS_REAL_DATA_KEY; None when unknown.
    org_real_data: bool | None = None
    #: The run also searches sources this catalog does not list (`NamedSources.unnamed`).
    unnamed: bool = False
    #: Those are sources the request picked (`NamedSources.picked`).
    picked: bool = False

    # ---------------------------------------------------------------------------
    # Factory
    # ---------------------------------------------------------------------------

    @classmethod
    def from_state(cls, state: dict[str, Any], *, named: NamedSources | None = None) -> "SourceCatalog":
        """Build a catalog from a `ChatState` / `tool_state` dict, listing only
        the sources the turn's model calls may name (`named`, else the ones the
        turn's context stored in the state).

        Two input shapes are supported:
          1. named `agent_knowledge` → agent route; IDs actionable.
          2. no named knowledge, but named `available_connectors` →
             chat route; IDs withheld (ids_actionable=False).
        """
        named = named if named is not None else named_sources_in(state)
        agent_knowledge = [dict(k) for k in named.knowledge]
        connector_configs: dict = state.get("connector_configs") or {}

        if agent_knowledge:
            classified = classify_knowledge_sources(
                agent_knowledge,
                connector_configs=connector_configs if isinstance(connector_configs, dict) else None,
            )
            sources: list[KnowledgeSource] = []
            own_private_names = _own_private_names(state)
            for s in classified:
                kind = SourceKind.KB if s.get("source_type") == "kb" else SourceKind.APP
                label = s.get("label", "")
                if kind == SourceKind.KB and label.strip().casefold() in own_private_names:
                    label = _NEUTRAL_PRIVATE_LABEL
                scope: list[str] = []
                for fl in format_connector_filter_lines(s.get("filters")):
                    scope.append(fl)
                sources.append(KnowledgeSource(
                    label=label,
                    kind=kind,
                    app=s.get("type_key", "") if kind == SourceKind.APP else "",
                    source_id=s.get("connector_id", ""),
                    scope_lines=tuple(scope),
                    partly_shared=bool(s.get("partly_shared")),
                    project_files=bool(s.get("project_files")),
                ))
            return cls(
                sources=tuple(sources),
                ids_actionable=True,
                org_real_data=state.get(ORG_HAS_REAL_DATA_KEY),
                unnamed=named.unnamed,
                picked=named.picked,
            )

        # Chat route fallback: available_connectors gives type names only
        available_connectors = named.connectors
        sources_chat: list[KnowledgeSource] = []
        seen_types: set[str] = set()
        for c in available_connectors:
            t = (c.get("type") or "").upper()
            if t and t not in seen_types:
                seen_types.add(t)
                sources_chat.append(KnowledgeSource(
                    label=t,
                    kind=SourceKind.APP,
                    app=t.lower(),
                    source_id="",  # no UUID on chat route
                ))
        return cls(
            sources=tuple(sources_chat),
            ids_actionable=False,
            org_real_data=state.get(ORG_HAS_REAL_DATA_KEY),
            unnamed=named.unnamed,
            picked=named.picked,
        )

    # ---------------------------------------------------------------------------
    # Queries
    # ---------------------------------------------------------------------------

    def is_empty(self) -> bool:
        return not self.sources and not self.unnamed

    def duplicate_apps(self) -> tuple[str, ...]:
        """App type keys that appear more than once (same-type duplicate connectors)."""
        counts: dict[str, int] = {}
        for s in self.sources:
            if s.kind == SourceKind.APP and s.app:
                counts[s.app] = counts.get(s.app, 0) + 1
        return tuple(k for k, v in counts.items() if v > 1)

    def live_only_apps(self, toolset_apps: frozenset[str]) -> tuple[str, ...]:
        """App type keys that have toolset tools but NO indexed knowledge entry.

        These are the services that should be queried via their live API alone —
        retrieval has no snapshot for them. Derives the list dynamically rather
        than hardcoding "Slack, Outlook, Gmail, Calendar". None when the run
        searches sources it does not list: which of them are indexed is unknown.
        """
        if self.unnamed:
            return ()
        indexed_apps = frozenset(
            s.app.lower() for s in self.sources
            if s.kind == SourceKind.APP and s.app
        )
        return tuple(sorted(toolset_apps - indexed_apps))

    def has_demo(self) -> bool:
        """Whether the Acme Corp sample data is one of the sources."""
        return any(s.kind == SourceKind.APP and s.app == DEMO_APP for s in self.sources)

    def demo_only(self) -> bool:
        """Whether the demo is the only knowledge this request can search.

        Another connector always counts: it may sync later or answer live. A
        Collection counts unless nothing besides the demo is indexed, since every
        user owns an empty one. The chat route also searches Collections it does
        not list, so there only a known "no real data" makes the demo the only one.
        """
        if not self.has_demo():
            return False
        others = [s for s in self.sources if not (s.kind == SourceKind.APP and s.app == DEMO_APP)]
        if any(s.kind == SourceKind.APP for s in others):
            return False
        no_real_data = self.org_real_data is False
        if others and not no_real_data:
            return False
        return self.ids_actionable or no_real_data

    def demo_note(self) -> str:
        if not self.has_demo():
            return ""
        return DEMO_ONLY_SOURCE_NOTE if self.demo_only() else DEMO_SOURCE_NOTE

    def kb_sources(self) -> tuple[KnowledgeSource, ...]:
        return tuple(s for s in self.sources if s.kind == SourceKind.KB)

    def app_sources(self) -> tuple[KnowledgeSource, ...]:
        return tuple(s for s in self.sources if s.kind == SourceKind.APP)

    # ---------------------------------------------------------------------------
    # Renderer
    # ---------------------------------------------------------------------------

    def render(self, tool_names: list[str] | None = None, *, people_and_companies: bool = False) -> str:
        """Return the canonical source-table text.

        This is the ONE place in the entire prompt where connector IDs appear.
        Every other section references the catalog by label, never by ID.
        Also the sole place the duplicate-connector warning
        (``build_routing_guidance``) renders — directly under the table it
        disambiguates, rather than a separate section elsewhere.

        When ``tool_names`` is provided the header resolves tool references to
        their granted spellings (double-underscore form), so the printed names
        are callable.  Omitting it falls back to the dotted canonical forms.

        ``people_and_companies``: the entity tools return colleagues and
        companies (the request's knowledge-graph policy), so the Entities
        paragraph names them.
        """
        if self.is_empty():
            return ""

        from app.modules.agents.context.tool_names import granted

        _tool_names = tool_names or []
        retrieval = (
            granted("knowledgegraph.search", _tool_names)
            or granted("retrieval.search_internal_knowledge", _tool_names)
            or "knowledgegraph__search"
        )
        navigate = (
            granted("knowledgegraph.navigate", _tool_names)
            or "knowledgegraph__navigate"
        )
        list_files = (
            granted("knowledgegraph.list_files", _tool_names)
            or granted("knowledgehub.list_files", _tool_names)
            or "knowledgegraph__list_files"
        )

        lines: list[str] = [
            "## Knowledge Sources",
            "",
        ]

        # Canonical knowledge-system block — always rendered when has_knowledge,
        # regardless of ids_actionable. On the chat route (ids_actionable=False)
        # the model has no concrete IDs to pass, so the per-source ID table is
        # omitted, but the structural model and tool mapping still help the agent
        # decide which tool to use for what kind of question.
        lookup = granted("knowledgegraph.lookup_record", _tool_names)
        fetch = granted("knowledgegraph.fetch_record", _tool_names)
        # Only an agent actually granted search_entities gets the Entities
        # paragraph; the exploration child is granted it with the other entity
        # tools (`reads_entities`). find_records_by_entity is named
        # literally: it unlocks mid-run, and the prompt text must not change.
        search_entities = granted("knowledgegraph.search_entities", _tool_names)
        search_by_entities = granted("knowledgegraph.search_by_entities", _tool_names)
        find_by_person = granted("knowledgegraph.find_records_by_person", _tool_names)
        find_records = granted("knowledgegraph.find_records", _tool_names)
        content_search = (
            granted("knowledgegraph.search", _tool_names)
            or granted("retrieval.search_internal_knowledge", _tool_names)
        )
        exploration_agent = granted("internal_exploration_agent", _tool_names)
        if not lookup:
            lookup = "knowledgegraph__lookup_record"
        lines.extend([
            "**The knowledge system.** A source (an app connector or a KB) holds record "
            "groups (a project, space, drive, folder), which hold records (one ticket, page, "
            "file), and a record holds its content as blocks. Records nest — an epic over its "
            "stories, a page over its child pages. Every record has a Record ID and a Location "
            "showing where it sits.",
            "",
            "**Every tool returns metadata or content.**",
            f"- `{retrieval}(query=...)` — content. The top-ranked blocks from the best-matching "
            "records. Not all blocks of any record, and not every record that matches: it is a "
            "ranked sample, so its result set is never a complete list of what exists.",
            f"- `{list_files}(query=...)`, `{lookup}(identifiers=[...])`, "
            f'`{navigate}(node_id="<id>")` — metadata: Record IDs, fields, and structure. No content.',
            *(
                [f"- `{fetch}(record_ids=[...])` — one whole record, all of it."]
                if fetch else []
            ),
            "",
            "**Combining them.** Search finds a starting point by wording; navigate on a "
            "record's Location or Record ID reveals what search structurally cannot — siblings, "
            "children, linked records, and the group's total count. For a question that must be "
            "exhaustive (\"all\", \"how many\", \"every\"), do not count search results: navigate "
            "the record group or scope list_files to one source, then read what matters.",
            "",
        ])
        if search_entities:
            if content_search:
                entity_content_hint = (
                    f"To search content inside an entity, pass its id as "
                    f"`{content_search}(query=..., entity_ids=[...])`."
                )
            elif exploration_agent:
                entity_content_hint = (
                    f"To search content inside an entity, ask `{exploration_agent}` to run "
                    "search with `entity_ids=[...]` set to its id."
                )
            else:
                entity_content_hint = ""
            lines.extend([
                ("**Entities.** Records are tagged with departments, categories, subcategories, "
                "topics and languages; record groups (project, space, folder, channel)"
                f"{', colleagues, companies' if people_and_companies else ''} and record titles are indexed. "
                "When a question names one, call "
                f"`{search_entities}(query=...)`: it returns the entity's type, the apps it "
                "appears in, and a few openable records for the best matches. "
                + (
                    f'`{find_records}(where=[{{"entity": {{"type": entityType, "id": entityId}}}}])` lists and '
                    "counts the records connected to one entity. "
                    if find_records else
                    "`knowledgegraph__find_records_by_entity(entity_id=...)` (available after "
                    f"{search_entities}) lists the records connected to one entity, newest first, "
                    "paging with `cursor` copied from its output. "
                )
                + entity_content_hint).rstrip(),
                *(
                    [
                        f"For named people, organizations, products or places, `{search_by_entities}"
                        "(mentions=[...])` takes the names directly and searches the records that "
                        "mention them, or where they appear together with `match=\"all\"`."
                    ]
                    if search_by_entities else []
                ),
                "",
            ])
        if find_by_person:
            lines.extend([
                "For what a person is assigned, reported, created or leads (\"my tickets\"), call "
                f"`{find_by_person}(person=...)`, not a text search.",
                "",
            ])
        # ID-specific header — only when connector IDs are actionable (agent route).
        # On the chat route the model has no IDs to pass so we skip this instruction.
        if self.ids_actionable:
            lines.extend([
                f"Pass a source's id as `source_ids: [\"<id>\"]` to "
                f"`{retrieval}` or `{list_files}`, "
                f"and as `node_id` to `{navigate}`. "
                "Both KB ids and app connector ids are accepted as `source_ids`.",
                "",
            ])

        for s in self.sources:
            if not self.ids_actionable:
                # Chat route: no UUIDs — just name the type
                lines.append(f"- {s.label}")
                continue

            if s.partly_shared:
                # Without the id: passed as a source id, it would reach the
                # parts this connection was not given.
                kind = "KB collection" if s.kind == SourceKind.KB else f"app: {s.app}"
                lines.append(
                    f"- **{s.label}** — {kind} — only part of it is shared through this "
                    f"connection; find that part with `{retrieval}` or `{list_files}` "
                    "without source_ids"
                )
                continue

            if s.project_files and s.source_id:
                lines.append(
                    f"- **{s.label}** — KB collection — id `{s.source_id}` — the files uploaded "
                    "to the project this chat belongs to. When the person refers to the "
                    "project's files or documents (\"the file in the project\", \"our project "
                    "docs\"), search here first, passing this id as `source_ids`, or list them "
                    f"with `{list_files}`, before any other source."
                )
                continue

            if s.kind == SourceKind.KB:
                if s.source_id:
                    line = f"- **{s.label}** — KB collection — id `{s.source_id}`"
                else:
                    line = f"- **{s.label}** — KB collection (omit connector_ids to search full KB)"
            else:
                line = f"- **{s.label}** — app: {s.app} — id `{s.source_id}`"
                if s.scope_lines:
                    line += " — " + "; ".join(s.scope_lines)

            lines.append(line)

        if self.unnamed:
            lines.append(_unnamed_entry(retrieval, listed=bool(self.sources), picked=self.picked))

        if self.has_demo():
            lines.append("")
            lines.append(self.demo_note())

        routing = build_routing_guidance(self)
        if routing:
            lines.append("")
            lines.append(routing)

        return "\n".join(lines)
