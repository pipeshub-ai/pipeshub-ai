from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    CandidateEdits,
    Skill,
    SkillCandidate,
    SkillConflictError,
    SkillFilter,
    SkillInUseError,
    SkillMatch,
    SkillMetadata,
    SkillProvenance,
    SkillReferentialUsage,
    SkillSource,
    SkillStatus,
    SkillVersionInfo,
    is_advertised,
)
from app.agent_loop_lib.modules.providers.skills.governor import (
    AutoApproveGovernor,
    ManualReviewGovernor,
    SkillGovernor,
)
from app.agent_loop_lib.modules.providers.skills.store import (
    SkillCandidateStore,
    SkillHistoryReader,
    SkillStore,
)
from app.agent_loop_lib.modules.providers.skills.tracker import SkillUsageTracker
from app.agent_loop_lib.modules.providers.skills.validator import SkillValidator

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.agent_loop_lib.core.types import AgentResult
    from app.agent_loop_lib.eval.decision_trace import DecisionTraceEntry
    from app.agent_loop_lib.modules.providers.skills.evaluator import SkillEvaluator
    from app.agent_loop_lib.modules.providers.skills.extractor import SkillExtractor
    from app.agent_loop_lib.modules.providers.skills.index import SkillIndex

"""`SkillManager` — the composition root / single authority for skills
(Layer analogous to `ContextManager`/`BudgetManager`): composes every ABC
below it, enforces validation on every write, keeps the index in sync, and
coordinates the learning loop. Nothing outside this module talks to
`SkillStore`/`SkillIndex`/`SkillUsageTracker` directly — tools and
middleware only ever call `SkillManager`.

**Sync catalog snapshot (prompt-path constraint):** `DefaultPromptBuilder.
build()` is synchronous and renders the skills overview every turn (see
agent/prompt.py — "cheap: string assembly, no I/O"). This manager therefore
keeps an in-memory read model (`self._catalog`, a `dict[str, SkillMetadata]`)
refreshed by `start()`/`refresh()` and kept current by every mutation, and
exposes the sync `catalog_snapshot()` for the prompt builder. Every other
operation is async.
"""

logger = logging.getLogger(__name__)

_CANDIDATES_SUBDIR = os.path.join("_meta", "candidates")


class SkillManagerConfig(BaseModel):
    skills_dir: str = "skills"                       # primary root: writable, owns _meta/
    extra_skills_dirs: list[str] = Field(default_factory=list)  # read-only roots
    auto_approve: bool = False                        # auto-approve learning-loop candidates
    write_approval: bool = False                      # require governance approval for all writes
    learning_enabled: bool = False
    max_candidates: int = 50
    catalog_render_limit: int = 40                     # above this, prompt shows categories + skill_search hint


def _default_governor(config: SkillManagerConfig) -> SkillGovernor:
    """`write_approval=True` always wins (even over `auto_approve=True`) —
    it's the stronger, "never auto-persist" knob."""
    if config.write_approval:
        return ManualReviewGovernor()
    return AutoApproveGovernor() if config.auto_approve else ManualReviewGovernor()


class SkillManager:
    def __init__(
        self,
        store: SkillStore,
        index: "SkillIndex",
        tracker: SkillUsageTracker,
        validator: SkillValidator | None = None,
        extractor: "SkillExtractor | None" = None,
        evaluator: "SkillEvaluator | None" = None,
        governor: SkillGovernor | None = None,
        config: SkillManagerConfig | None = None,
    ) -> None:
        self._store = store
        self._index = index
        self._tracker = tracker
        self._validator = validator or SkillValidator()
        self._extractor = extractor
        self._evaluator = evaluator
        self._config = config or SkillManagerConfig()
        self._governor = governor or _default_governor(self._config)
        self._catalog: dict[str, SkillMetadata] = {}
        self._candidates_dir = os.path.join(os.path.abspath(self._config.skills_dir), _CANDIDATES_SUBDIR)
        # Both delegate to the store when it opts in (isinstance check, not
        # a config flag — SOLID Interface Segregation: the manager doesn't
        # know or care WHICH store it has, only whether the extra surface
        # is there), else fall back to the filesystem-JSON queue below.
        self._history: SkillHistoryReader | None = store if isinstance(store, SkillHistoryReader) else None
        self._candidate_store: SkillCandidateStore | None = (
            store if isinstance(store, SkillCandidateStore) else None
        )

    @property
    def config(self) -> SkillManagerConfig:
        return self._config

    # ---- Lifecycle -------------------------------------------------------

    async def start(self) -> None:
        await self.refresh()

    async def refresh(self) -> None:
        """Rescan every root and rebuild the index + read model — the hook
        for a UI markdown editor or an out-of-process installer to make
        changes visible without a restart."""
        if hasattr(self._store, "refresh"):
            self._store.refresh()
        metadatas = await self._store.list_skills()
        self._catalog = {m.name: m for m in metadatas}
        await self._index.rebuild(metadatas)

    # ---- Progressive disclosure -------------------------------------------

    def catalog_snapshot(self) -> list[SkillMetadata]:
        """Tier 1, SYNC — read model only, for the prompt builder. Excludes
        DEPRECATED (still loadable by exact name, just not advertised — see
        `activate_skill`) and DISABLED (not loadable at all) skills."""
        return [m for m in self._catalog.values() if is_advertised(m)]

    async def get_skill(self, name: str) -> Skill:
        """Management lookup — returns the skill regardless of status,
        without recording an activation. Agent-facing loads must go
        through `activate_skill`, which refuses `DISABLED`."""
        skill = await self._store.get_skill(name)
        if skill is None:
            raise RegistryError(f"Skill {name!r} not found")
        return skill

    async def activate_skill(self, name: str, session_id: str | None = None) -> Skill:
        """Tier 2 — full body, on demand. Records the activation (for the
        usage tracker) whenever `session_id` is given. Refuses
        `SkillStatus.DISABLED` (reversible mute: not advertised AND not
        loadable) before tracking or returning; `DEPRECATED` stays
        loadable by exact name."""
        skill = await self.get_skill(name)
        if skill.metadata.status == SkillStatus.DISABLED:
            raise RegistryError(f"Skill {name!r} is disabled")
        if session_id is not None:
            await self._tracker.record_activation(name, session_id)
        return skill

    async def load_resource(self, name: str, path: str) -> str | bytes:
        """Tier 3 — a bundled resource file's contents: text, or the bytes of a binary file."""
        content = await self._store.get_resource(name, path)
        if content is None:
            raise RegistryError(f"Resource {path!r} not found for skill {name!r}")
        return content

    async def get_resources(self, name: str) -> dict[str, str | bytes]:
        """Bulk read of every bundled resource for `name` — `{path:
        content}`. Delegates to the store's `get_resources` (see
        `SkillReader.get_resources`); `SkillBundleResolver` calls this
        instead of one `load_resource` per path so staging a skill into the
        sandbox costs one read per skill, not one per file."""
        return await self._store.get_resources(name)

    async def owns(self, name: str) -> bool:
        """Whether the caller owns `name` (a builtin or a skill they created), as the store says. A store with no
        notion of an owner (the single-user filesystem store) answers yes for every skill."""
        owns = getattr(self._store, "owns", None)
        return True if owns is None else await owns(name)

    # ---- Search ------------------------------------------------------------

    async def search(
        self,
        query: str = "",
        *,
        category: str | None = None,
        subcategory: str | None = None,
        tags: list[str] | None = None,
        status: SkillStatus | None = None,
        source: SkillSource | None = None,
        limit: int = 10,
    ) -> list[SkillMatch]:
        filt = SkillFilter(
            query=query or None, category=category, subcategory=subcategory,
            tags=tags, status=status, source=source,
        )
        return await self._index.search(query, filt, limit=limit)

    async def list_skills(self, filter: SkillFilter | None = None) -> list[SkillMetadata]:
        return await self._store.list_skills(filter)

    async def get_categories(self) -> dict[str, list[str]]:
        return await self._index.get_categories()

    async def get_tags(self) -> list[str]:
        return await self._index.get_tags()

    # ---- CRUD (delegates to store, validates, updates index + read model) --

    async def create(
        self, name: str, content: str, category: str | None = None, subcategory: str | None = None,
        resources: Mapping[str, str | bytes] | None = None, *, provenance: SkillProvenance | None = None,
        change_note: str | None = None, approved_by: str | None = None,
    ) -> SkillMetadata:
        # Passed only when there is one: a store that records no provenance (or no history) keeps its own signature.
        extra: dict[str, Any] = {"provenance": provenance} if provenance is not None else {}
        extra.update(_noted(change_note))
        if approved_by:
            extra["approved_by"] = approved_by
        metadata = await self._store.create_skill(name, content, category, subcategory, resources, **extra)
        self._catalog[name] = metadata
        await self._index.add_entry(metadata)
        return metadata

    async def update(
        self,
        name: str,
        content: str,
        resources: dict[str, str] | None = None,
        *,
        expected_updated_at: int | None = None,
        change_note: str | None = None,
    ) -> SkillMetadata:
        metadata = await self._store.update_skill(
            name, content, resources, expected_updated_at=expected_updated_at, **_noted(change_note),
        )
        self._catalog[name] = metadata
        await self._index.update_entry(metadata)
        return metadata

    async def patch(
        self,
        name: str,
        old_string: str,
        new_string: str,
        *,
        expected_updated_at: int | None = None,
        change_note: str | None = None,
    ) -> bool:
        ok = await self._store.patch_skill(
            name, old_string, new_string, expected_updated_at=expected_updated_at, **_noted(change_note),
        )
        if ok:
            await self._resync_entry(name)
        return ok

    async def delete(self, name: str, *, detach: bool = False) -> bool:
        # The first read binds the whole delete to one skill. Usage is read by name, so
        # it belongs to that skill only while the binding still holds after it: a name
        # created again in between is a conflict before any usage decides or is returned.
        binding = await self._store.deletion_binding(name)
        usage = await self._store.get_referential_usage(name)
        if binding is not None and await self._store.deletion_binding(name) != binding:
            raise SkillConflictError(name, current_updated_at=0)
        if usage.has_dependent_skills or (usage.has_agents and not detach):
            raise SkillInUseError(
                name,
                used_by_agents=list(usage.used_by_agents),
                required_by_skills=list(usage.required_by_skills),
                other_agent_count=usage.other_agent_count,
                other_skill_count=usage.other_skill_count,
            )
        if usage.has_agents and detach:
            await self._store.detach_from_agents(name)
        ok = await self._store.delete_skill(name, expected=binding)
        if ok:
            self._catalog.pop(name, None)
            await self._index.remove_entry(name)
        return ok

    async def get_referential_usage(self, name: str) -> SkillReferentialUsage:
        return await self._store.get_referential_usage(name)

    async def deprecate(self, name: str, reason: str, replaced_by: str | None = None) -> bool:
        ok = await self._store.deprecate_skill(name, reason, replaced_by)
        if ok:
            await self._resync_entry(name)
            await self._governor.on_skill_deprecated(name, reason)
        return ok

    async def disable(self, name: str) -> SkillMetadata:
        """Reversible mute — ACTIVE -> DISABLED only. Distinct from
        `deprecate` (one-way, carries a reason/replacement, still loadable):
        this is purely "don't offer this to agents right now", undone by
        `enable`. Raises `RegistryError` if the skill doesn't exist or isn't
        currently `active` (e.g. already disabled, or deprecated — deprecate
        is a one-way street, not something `enable` reverses either)."""
        return await self._transition_status(name, from_status=SkillStatus.ACTIVE, to_status=SkillStatus.DISABLED)

    async def enable(self, name: str) -> SkillMetadata:
        """Reverses `disable` — DISABLED -> ACTIVE only. Never undeprecates
        a deprecated skill."""
        return await self._transition_status(name, from_status=SkillStatus.DISABLED, to_status=SkillStatus.ACTIVE)

    async def _transition_status(
        self, name: str, *, from_status: SkillStatus, to_status: SkillStatus,
    ) -> SkillMetadata:
        skill = await self._store.get_skill(name)
        if skill is None:
            raise RegistryError(f"Skill {name!r} not found")
        if skill.metadata.status != from_status:
            raise RegistryError(
                f"Skill {name!r} is {skill.metadata.status.value!r}, not {from_status.value!r} — cannot transition to {to_status.value!r}"
            )
        ok = await self._store.set_skill_status(name, to_status, from_status=from_status)
        if not ok:
            latest = await self._store.get_skill(name)
            if latest is None:
                raise RegistryError(f"Skill {name!r} not found")
            if latest.metadata.status != from_status:
                raise RegistryError(
                    f"Skill {name!r} is {latest.metadata.status.value!r}, not {from_status.value!r} — cannot transition to {to_status.value!r}"
                )
            raise RegistryError(
                f"Skill {name!r} was modified — cannot transition to {to_status.value!r}"
            )
        await self._resync_entry(name)
        return self._catalog[name]

    async def _resync_entry(self, name: str) -> None:
        skill = await self._store.get_skill(name)
        if skill is not None:
            self._catalog[name] = skill.metadata
            await self._index.update_entry(skill.metadata)

    # ---- Version history (delegates to the store, when supported) -------

    @property
    def supports_history(self) -> bool:
        return self._history is not None

    async def list_versions(self, name: str) -> list[SkillVersionInfo]:
        if self._history is None:
            raise RegistryError(
                "Version history is not supported by the configured skill store "
                "(no SkillHistoryReader wired) — see SkillManagerConfig/store docs."
            )
        return await self._history.list_versions(name)

    async def get_version(self, name: str, version: str) -> Skill | None:
        if self._history is None:
            raise RegistryError(
                "Version history is not supported by the configured skill store "
                "(no SkillHistoryReader wired) — see SkillManagerConfig/store docs."
            )
        return await self._history.get_version(name, version)

    async def rollback(self, name: str, version: str) -> SkillMetadata:
        if self._history is None:
            raise RegistryError(
                "Version history is not supported by the configured skill store "
                "(no SkillHistoryReader wired) — see SkillManagerConfig/store docs."
            )
        metadata = await self._history.rollback(name, version)
        self._catalog[name] = metadata
        await self._index.update_entry(metadata)
        return metadata

    # ---- Resource management -----------------------------------------------

    async def write_resource(self, name: str, path: str, content: str | bytes) -> bool:
        return await self._store.write_resource(name, path, content)

    async def remove_resource(self, name: str, path: str) -> bool:
        return await self._store.remove_resource(name, path)

    # ---- Learning loop -------------------------------------------------------

    async def learn_from_execution(
        self,
        result: "AgentResult",
        trajectory: dict | None = None,
        decision_trace: "list[DecisionTraceEntry] | None" = None,
        session_id: str | None = None,
        *,
        agent_key: str | None = None,
        run_id: str | None = None,
    ) -> list[SkillCandidate]:
        """Extract, quality-gate, and route candidates from a finished run.
        Returns every candidate that passed evaluation — each already
        tagged `status="approved"` (governor cleared it for immediate
        persistence; the caller, typically the skill_learning middleware,
        spawns the skill_writer sub-agent to author + persist the final
        SKILL.md via `skill_manage`, preserving "everything via tool calls"
        for the actual write) or `status="pending"` (already written to
        `_meta/candidates/` for human review via `get_pending_candidates`/
        `approve_candidate`/`reject_candidate`)."""
        if not self._config.learning_enabled or self._extractor is None:
            return []
        if not await self._extractor.should_extract(result):
            return []

        raw_candidates = await self._extractor.extract_candidates(
            result, trajectory, decision_trace, self.catalog_snapshot(),
        )
        accepted: list[SkillCandidate] = []
        for candidate in raw_candidates[: self._config.max_candidates]:
            candidate.source_session_id = session_id
            candidate.source_agent_key = agent_key
            candidate.source_run_id = run_id
            if self._evaluator is not None:
                passed, feedback = await self._evaluator.evaluate_candidate(candidate)
                if not passed:
                    logger.info("skill_learning: candidate %r rejected: %s", candidate.name, feedback)
                    continue

            if await self._governor.should_approve(candidate):
                candidate.status = "approved"
            else:
                candidate.status = "pending"
                await self.queue_candidate(candidate)
            accepted.append(candidate)
        return accepted

    async def queue_candidate(self, candidate: SkillCandidate) -> None:
        if self._candidate_store is not None:
            await self._candidate_store.queue_candidate(candidate)
            return
        os.makedirs(self._candidates_dir, exist_ok=True)
        path = os.path.join(self._candidates_dir, f"{candidate.candidate_id}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(candidate.model_dump(mode="json"), f, indent=2)

    async def get_pending_candidates(self) -> list[SkillCandidate]:
        if self._candidate_store is not None:
            return await self._candidate_store.get_pending_candidates()
        if not os.path.isdir(self._candidates_dir):
            return []
        candidates: list[SkillCandidate] = []
        for filename in sorted(os.listdir(self._candidates_dir)):
            if not filename.endswith(".json"):
                continue
            with open(os.path.join(self._candidates_dir, filename), "r", encoding="utf-8") as f:
                candidates.append(SkillCandidate(**json.load(f)))
        return candidates

    async def find_candidate(self, candidate_id: str) -> SkillCandidate | None:
        return await self._find_candidate(candidate_id)

    async def approve_candidate(
        self, candidate_id: str, edits: CandidateEdits | None = None, *, change_note: str | None = None,
        approved_by: str | None = None,
    ) -> SkillMetadata:
        """The candidate as a skill, with the reviewer's ``edits`` laid over it: one create, so one version. It is
        created by this manager's user, so the caller builds the manager as the candidate's owner-to-be;
        ``approved_by`` names the reviewer."""
        candidate = await self._find_candidate(candidate_id)
        if candidate is None:
            raise RegistryError(f"Candidate {candidate_id!r} not found")
        if edits is not None and not edits.empty:
            candidate = edits.applied_to(candidate)
        content = _candidate_to_skill_md(candidate)
        # A person approved it, but its text is still the learning run's: it keeps that run's label and
        # conversation (erased with it), as a reviewed memory does.
        recorded = candidate.label is not None or candidate.source_session_id is not None
        metadata = await self.create(
            candidate.name, content, candidate.category, candidate.subcategory,
            provenance=(
                SkillProvenance(label=candidate.label, session_id=candidate.source_session_id) if recorded else None
            ),
            change_note=change_note,
            approved_by=approved_by,
        )
        await self._remove_candidate(candidate_id)
        await self._governor.on_skill_created(metadata)
        return metadata

    async def reject_candidate(self, candidate_id: str) -> None:
        # Resolved through the same lookup as approve, so an id that is not this caller's answers as a missing id.
        if await self._find_candidate(candidate_id) is None:
            raise RegistryError(f"Candidate {candidate_id!r} not found")
        await self._remove_candidate(candidate_id)

    async def _find_candidate(self, candidate_id: str) -> SkillCandidate | None:
        for candidate in await self.get_pending_candidates():
            if candidate.candidate_id == candidate_id:
                return candidate
        return None

    async def _remove_candidate(self, candidate_id: str) -> None:
        if self._candidate_store is not None:
            await self._candidate_store.remove_candidate(candidate_id)
            return
        path = os.path.join(self._candidates_dir, f"{candidate_id}.json")
        if os.path.isfile(path):
            os.remove(path)

    # ---- Usage tracking --------------------------------------------------

    async def record_activation(self, name: str, session_id: str) -> None:
        await self._tracker.record_activation(name, session_id)

    async def record_outcome(self, name: str, session_id: str, success: bool, notes: str = "") -> None:
        await self._tracker.record_outcome(name, session_id, success, notes)

    async def evaluate_skill_health(self, name: str) -> tuple[str, str]:
        """(action, reason) where action is "keep"/"refine"/"deprecate" —
        see `SkillEvaluator.evaluate_existing`. Returns ("keep", ...) when
        no evaluator is configured."""
        experience = await self._tracker.get_experience(name)
        if self._evaluator is None:
            return "keep", "no evaluator configured"
        return await self._evaluator.evaluate_existing(experience)


def _noted(change_note: str | None) -> dict[str, str]:
    """The change note as a store keyword, only when there is one (a store without history takes none)."""
    note = (change_note or "").strip()
    return {"change_note": note} if note else {}


def _candidate_to_skill_md(candidate: SkillCandidate) -> str:
    """Render an approved/human-approved `SkillCandidate` into a full
    SKILL.md string, tagging its provenance as agent-created."""
    metadata = SkillMetadata(
        name=candidate.name,
        description=candidate.description,
        category=candidate.category,
        subcategory=candidate.subcategory,
        tags=list(candidate.tags),
        source=SkillSource.AGENT_CREATED,
        created_at=candidate.created_at,
        label=candidate.label,
    )
    import yaml
    frontmatter_yaml = yaml.safe_dump(metadata.to_frontmatter_dict(), sort_keys=False)
    return f"---\n{frontmatter_yaml}---\n\n{candidate.body.strip()}\n"
