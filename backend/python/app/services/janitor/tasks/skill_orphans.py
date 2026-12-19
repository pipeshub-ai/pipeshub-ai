"""``skillOrphans``: skill versions no live skill owns, and skill suggestions nobody acted on.

A version belongs to the live skill of its name that archived it, told by the generation both carry
(`GraphSkillStore._belongs_to`), never by a clock. It is an orphan when no live skill of the org archived it: an
earlier skill of the same name left it, or a delete whose file purge failed did. Orphans older than ``orphanGraphNodeMinAgeDays`` go, with the stored files only they name, as do candidates
older than ``skillCandidateMaxAgeDays``. Runs for real by default: it is the safety net behind a skill delete.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.janitor.tasks.orgs import advance, org_ids, position

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

NAME = "skillOrphans"
ORPHAN_AGE_ENV = "ORPHAN_MIN_AGE_SECONDS"
CANDIDATE_AGE_ENV = "SKILL_CANDIDATE_MAX_AGE_SECONDS"
PAGE = 500
_SKILLS = CollectionNames.AGENT_SKILLS.value
_VERSIONS = CollectionNames.AGENT_SKILL_VERSIONS.value
_CANDIDATES = CollectionNames.AGENT_SKILL_CANDIDATES.value
_PHASES = (_VERSIONS, _CANDIDATES)


class SkillOrphansTask:
    name = NAME
    interval_seconds = 86400.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ("orphanGraphNodeMinAgeDays", "skillCandidateMaxAgeDays")

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            return BatchResult()
        orgs = await org_ids(graph)
        where = position(ctx.cursor, orgs, _PHASES)
        if where is None:
            return BatchResult(cursor={})
        org, phase, after = where
        result = BatchResult()
        with for_org(org, job=f"janitor.{NAME}"):
            page = await graph.get_documents_paginated(
                phase, limit=PAGE, filters={"orgId": org}, sort_field="_key", after_key=after, raise_on_error=True,
            )
            result.processed = len(page)
            if phase == _VERSIONS:
                cutoff = ctx.now_ms - _window(ctx, ORPHAN_AGE_ENV, "orphanGraphNodeMinAgeDays")
                doomed = await orphan_versions(graph, org, page, cutoff)
            else:
                cutoff = ctx.now_ms - _window(ctx, CANDIDATE_AGE_ENV, "skillCandidateMaxAgeDays")
                doomed = [k for d in page if _older(d, cutoff) and (k := _key(d))]
            if doomed and not ctx.dry_run and phase == _VERSIONS:
                gone = set(doomed)
                doomed = await _purge_files(graph, org, [d for d in page if _key(d) in gone], ctx.logger)
            if doomed and not ctx.dry_run:
                await graph.delete_nodes(doomed, phase)
            result.deleted = len(doomed)
            if doomed and ctx.dry_run:
                ctx.logger.info("janitor %s dry-run: would delete %d %s of org %s", NAME, len(doomed), phase, org)
        last = _key(page[-1]) if page else None
        nxt = advance(orgs, _PHASES, org, phase, last, page_full=len(page) == PAGE)
        result.cursor = nxt or {}
        result.more = nxt is not None
        return result


async def orphan_versions(graph: IGraphDBProvider, org_id: str, versions: list[dict[str, Any]], cutoff: int) -> list[str]:
    """The keys among ``versions`` (one org's) that no live skill archived and that are older than ``cutoff``."""
    from app.agents.agent_loop.skills.graph_store import _of_creation

    live: dict[str, list[dict[str, Any]]] = {}
    doomed: list[str] = []
    for version in versions:
        key, name = _key(version), version.get("name")
        if not key or not isinstance(name, str) or not _older(version, cutoff):
            continue
        if name not in live:
            live[name] = await graph.get_nodes_by_filters(_SKILLS, {"orgId": org_id, "name": name}, raise_on_error=True) or []
        if any(_of_creation(org_id, version, skill) for skill in live[name]):
            continue
        # Read again, after the skills: the first edit of a skill from before generations stamps its history and
        # then the skill, so a page read before that edit would not match the skill as read now.
        fresh = await graph.get_document(key, _VERSIONS, raise_on_error=True)
        if fresh is None or _unstamped_under(fresh, live[name]):
            continue
        if not any(_of_creation(org_id, fresh, skill) for skill in live[name]):
            doomed.append(key)
    return doomed


def _unstamped_under(version: dict[str, Any], skills: list[dict[str, Any]]) -> bool:
    """A version from before generations, written while a live skill of its name existed. Its writer may not be
    the skill's author (an owner change, or a share withdrawn, before any edit stamped the history), and only a
    different generation proves it another creation's: such a version is kept. One dated before every live skill
    of its name is an earlier creation's."""
    at = int(version.get("createdAtTimestamp") or 0)
    return version.get("generation") is None and any(at >= int(s.get("createdAtTimestamp") or 0) for s in skills)


async def _purge_files(graph: IGraphDBProvider, org_id: str, versions: list[dict[str, Any]], logger: Any) -> list[str]:  # noqa: ANN401
    """Purges the stored files only ``versions`` name and returns their keys, to delete. A file the live skill of the
    name or a version kept of it names stays. When a purge fails no version is deleted, so the next pass tries again
    rather than leave files nothing names."""
    from app.agents.agent_loop.skills.graph_store import _holds_inline_files
    from app.agents.agent_loop.skills.resource_blobs import purge_many

    keys = {_key(v) for v in versions}
    files = _files(versions)
    for name in {v.get("name") for v in versions}:
        live = await graph.get_nodes_by_filters(_SKILLS, {"orgId": org_id, "name": name}, raise_on_error=True)
        kept = await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org_id, "name": name}, raise_on_error=True)
        mine = [v for v in versions if v.get("name") == name]
        if any(_holds_inline_files(doc) for doc in [*(live or []), *(kept or []), *mine]):
            # Its files are still moving out of the graph, which may hand a version kept a file these name: this
            # skill's versions and files wait for a pass after the move.
            files -= _files(mine)
            keys -= {_key(v) for v in mine}
            continue
        files -= _files([*(live or []), *(v for v in kept or [] if _key(v) not in keys)])
    try:
        await purge_many(org_id, files)
    except Exception:
        logger.warning("janitor %s: files of org %s could not all be purged; versions kept for the next pass", NAME, org_id, exc_info=True)
        return []
    return sorted(keys)


def _files(docs: list[dict[str, Any]]) -> set[str]:
    """The blob documents holding the files ``docs`` name (none for a document from before blob storage)."""
    return {str(d) for doc in docs for d in doc.get("resourceDocIds") or [] if d}


def _window(ctx: JanitorContext, env: str, key: str) -> int:
    seconds = env_seconds(env, ctx.settings.env)
    return int(seconds * 1000) if seconds is not None else ctx.settings.age_ms(key)


def _is_ms(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _older(doc: dict[str, Any], cutoff: int) -> bool:
    stamp = doc.get("createdAtTimestamp")
    return _is_ms(stamp) and stamp < cutoff


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


__all__ = ["NAME", "SkillOrphansTask", "orphan_versions"]
