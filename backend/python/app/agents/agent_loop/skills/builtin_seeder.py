"""`BuiltinSkillSeeder` — the local-only first cut of the future npm
`SkillPackInstaller`: resolve a pack -> validate each SKILL.md via
`SkillValidator` -> bulk-import via the store's create/update, with
provenance stamped. Here "resolve" is `load_skills_from_dir(packs_root)`
(the in-repo `builtin_packs/` directory) instead of an npm tarball fetch —
upgrading to a real installer later is swapping the resolver, not
rebuilding the pipeline (see the plan's Phase 4 note).

**Per-org seeded copies, not a shared global row**: each org gets its own
`agentSkills` doc per builtin skill, created under a dedicated system
identity (`SEED_IDENTITY`) distinct from any real user — this is what lets
`_is_unmodified` tell "seeded, never touched" apart from "a human or the
skill_writer sub-agent edited this" using the exact same `updatedBy` field
`GraphSkillStore` already stamps on every write. The moment an org edits a
builtin-sourced skill, `updatedBy` becomes their id and this seeder never
silently overwrites it again on a later pack upgrade.

Callers must pass a `GraphSkillStore` constructed with
`user_id=SEED_IDENTITY` (see `skills_wiring.py`) — NOT the store used for
the rest of that request's skill operations, which is bound to the real
acting user. Reusing the real-user store here would stamp every seeded
skill's `createdBy` as that user, making it indistinguishable from a
human-authored one and defeating fork-detection for the very next user in
that org.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import (
    Skill,
    SkillConflictError,
    SkillFilter,
    SkillMetadata,
    SkillSource,
)
from app.agent_loop_lib.modules.providers.skills.loader import (
    load_skills_from_dir,
    read_resources,
    render_skill_md,
)
from app.agent_loop_lib.modules.providers.skills.validator import SkillValidator

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.agents.agent_loop.skills.graph_store import GraphSkillStore

__all__ = ["BuiltinSkillSeeder", "SEED_IDENTITY", "builtin_pack_roots"]

logger = logging.getLogger(__name__)

SEED_IDENTITY = "system:builtin-seeder"


def builtin_pack_roots(root: str) -> list[str]:
    """The in-repo `builtin_packs/` and the directories of packs the edition adds (`edition_services`)."""
    from app import edition_services

    return [root, *edition_services.extra_builtin_pack_roots()]


class BuiltinSkillSeeder:
    def __init__(self, packs_root: str | Sequence[str], *, validator: SkillValidator | None = None) -> None:
        validator = validator or SkillValidator()
        roots = [packs_root] if isinstance(packs_root, str) else list(packs_root)
        self._packs: list[Skill] = [skill for root in roots for skill in load_skills_from_dir(root)]
        if not self._packs:
            # Zero packs means the SKILL.md files didn't ship with the build
            # (e.g. a `**/*.md` .dockerignore rule stripping them from the
            # image) — without this guard the seeder is a silent no-op and
            # every org just sees an empty catalog with nothing in the logs.
            raise RuntimeError(
                f"BuiltinSkillSeeder: no skill packs found under {packs_root!r} — "
                "the builtin SKILL.md files are missing from this deployment "
                "(packaging/COPY problem?)"
            )
        names = [skill.metadata.name for skill in self._packs]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            # Files are keyed by pack name: two packs of one name would be seeded with each other's files.
            raise RuntimeError(f"BuiltinSkillSeeder: more than one pack named {', '.join(repeated)} under {roots!r}")
        for skill in self._packs:
            # Fails process startup loudly on a broken in-repo pack rather
            # than silently skipping it forever — this is our own content,
            # not a third-party skill `load_skills_from_dir` is right to be
            # lenient about.
            validator.validate_skill(skill, expected_name=skill.metadata.name)
        self._resources = {
            skill.metadata.name: (
                read_resources(skill.root_dir, skill.resources) if skill.root_dir else {}
            )
            for skill in self._packs
        }

    @property
    def pack_versions(self) -> dict[str, str]:
        """`{name: pack_version}` snapshot of the in-repo packs — the cheap
        pre-check callers use to skip a sync round-trip entirely when an
        org's catalog is already current (see `skills_wiring.py`)."""
        return {
            skill.metadata.name: (skill.metadata.pack_version or skill.metadata.version)
            for skill in self._packs
        }

    async def sync(self, store: "GraphSkillStore") -> bool:
        """Idempotent by construction: `create_skill`/`update_skill` are
        upserts keyed by `{org_id}_{name}` (`graph_store.py`'s org-isolation
        tests already cover this), so concurrent seed attempts from
        parallel requests converge safely without needing a lock. Every
        write still goes through `SkillValidator`, gets a real revision
        snapshot in `agentSkillVersions`, and is audit-logged by
        `AuditGovernor` when it's layered on top — builtin skills are
        first-class citizens of the versioning/governance machinery
        already built, not a special case.

        Returns whether every pack is settled: written at its current
        version, or left alone because the org edited it. A write that
        failed is logged and returns False, so a caller can retry."""
        existing = {
            m.name: m
            for m in await store.list_skills(SkillFilter(source=SkillSource.BUILTIN))
        }
        settled = True
        for skill in self._packs:
            current = existing.get(skill.metadata.name)
            if current is None:
                settled = await self._create(store, skill) and settled
            elif current.pack_version != skill.metadata.pack_version:
                settled = await self._maybe_upgrade(store, skill, current) and settled
            else:
                settled = await self._finish(store, current) and settled
        return settled

    @property
    def packs(self) -> tuple[Skill, ...]:
        return tuple(self._packs)

    def seeded_files(self, skill: Skill) -> dict[str, str]:
        """What a seeded copy holds: the content `GraphSkillStore.content_files` serves for it."""
        return {**self._pack_resources(skill), "SKILL.md": render_skill_md(skill)}

    def _pack_resources(self, skill: Skill) -> dict[str, str]:
        """Pack file contents loaded once in `__init__` — `sync` must not
        re-read the tree on the event loop."""
        return dict(self._resources.get(skill.metadata.name, {}))

    async def _create(self, store: "GraphSkillStore", skill: Skill) -> bool:
        try:
            await store.create_skill(
                skill.metadata.name, render_skill_md(skill),
                skill.metadata.category, skill.metadata.subcategory,
                resources=self._pack_resources(skill),
            )
            logger.info("builtin_seeder: seeded %r (pack v%s)", skill.metadata.name, skill.metadata.pack_version)
            return True
        except RegistryError:
            # One name per org (`{org}_{name}`, SLASH1 O2): a member's own skill keeps the name; the org goes without
            # this builtin rather than failing its seed. Settled: retrying cannot change it.
            logger.info("builtin_seeder: %r is taken by an org skill; builtin not seeded", skill.metadata.name)
            return True
        except Exception:
            logger.exception("builtin_seeder: failed to seed builtin skill %r", skill.metadata.name)
            return False

    async def _finish(self, store: "GraphSkillStore", current: SkillMetadata) -> bool:
        """A builtin already at its pack version gets its relation edges rewritten: a create that stored it but
        failed to write them, and could not be undone, is finished here."""
        try:
            await store.finish_relations(current)
            return True
        except Exception:
            logger.exception("builtin_seeder: failed to write the edges of builtin skill %r", current.name)
            return False

    async def _maybe_upgrade(self, store: "GraphSkillStore", skill: Skill, current: SkillMetadata) -> bool:
        if not await self._is_unmodified(store, skill.metadata.name):
            logger.info(
                "builtin_seeder: %r has org edits (pack v%s -> v%s available) — skipping auto-upgrade",
                skill.metadata.name, current.pack_version, skill.metadata.pack_version,
            )
            return True
        try:
            expected = int(current.updated_at) if current.updated_at is not None else None
            await store.update_skill(
                skill.metadata.name,
                render_skill_md(skill),
                resources=self._pack_resources(skill),
                expected_updated_at=expected,
                status=current.status,
            )
            logger.info(
                "builtin_seeder: upgraded %r from pack v%s to v%s",
                skill.metadata.name, current.pack_version, skill.metadata.pack_version,
            )
            return True
        except SkillConflictError:
            logger.info(
                "builtin_seeder: %r changed during upgrade (pack v%s -> v%s) — skipping",
                skill.metadata.name, current.pack_version, skill.metadata.pack_version,
            )
        except Exception:
            logger.exception("builtin_seeder: failed to upgrade builtin skill %r", skill.metadata.name)
        return False

    async def _is_unmodified(self, store: "GraphSkillStore", name: str) -> bool:
        provenance = await store.get_provenance(name)
        if provenance is None:
            return True
        return provenance.get("updated_by") in (None, SEED_IDENTITY)
