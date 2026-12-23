"""`GraphSkillSource`: the harness's `SkillContentSource` port over `GraphSkillStore`.

Lives beside the store rather than in `app.harness` because the harness
never imports the legacy agent packages; the harness receives it injected.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills.resource_blobs import SkillResourcesUnavailable
from app.utils.error_class import error_text
from harness_core.skills import (
    SKILL_ENTRYPOINT,
    SkillBundleInvalid,
    SkillBundleLimits,
    SkillBundleUnavailable,
    SkillPin,
    SkillRef,
    legacy_skill_pin_digest,
    skill_bundle_digest,
    skill_bundle_manifest_digest,
    validate_skill_files,
)
from harness_core.workspace.types import normalize_workspace_file_path

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_logger = logging.getLogger(__name__)

# Reads only; never stamped on a document.
SKILL_READER_IDENTITY = "system:skill-bundles"


def manifest_digest(manifest: Mapping[str, tuple[str, int]]) -> str | None:
    """`skill_bundle_digest(validate_skill_files(files))` from each file's sha256 and size (what the digest covers),
    without the files; None where `validate_skill_files` would refuse the bundle."""
    limits = SkillBundleLimits()
    if not manifest or len(manifest) > limits.max_files:
        return None
    entries: dict[str, dict[str, str | int]] = {}
    aliases: set[str] = set()
    total = 0
    for path, (sha256, size) in manifest.items():
        try:
            canonical = normalize_workspace_file_path(path)
        except ValueError:
            return None
        total += size
        if canonical.casefold() in aliases or size > limits.max_file_bytes or total > limits.max_total_bytes:
            return None
        aliases.add(canonical.casefold())
        entries[canonical] = {"sha256": sha256, "size": size}
    return skill_bundle_manifest_digest(entries) if SKILL_ENTRYPOINT in entries else None  # pyright: ignore[reportArgumentType]


@dataclass(frozen=True, slots=True)
class PinnedSkillHead:
    """What a pin holds, without its files: its SKILL.md and the paths of the files beside it."""

    skill_md: bytes
    paths: tuple[str, ...]


def _bundle_digest(files: Mapping[str, bytes]) -> str | None:
    try:
        return skill_bundle_digest(validate_skill_files(files))
    except SkillBundleInvalid:
        return None


class SkillFilesUnreadable(SkillBundleUnavailable):
    """A pinned skill's files could not be read from blob storage (unreachable, or a file that no longer matches the
    hash stored for it). Retrying later may help; other bytes are never served in their place."""

    reason = "skill_files_unavailable"


def _head_of(files: Mapping[str, bytes]) -> PinnedSkillHead:
    return PinnedSkillHead(files.get(SKILL_ENTRYPOINT, b""), tuple(p for p in files if p != SKILL_ENTRYPOINT))


# A digest names exactly the bytes of a bundle, so a cached bundle never goes stale: whether it is trusted is still
# decided each time, only the download is saved.
CHECKED_BUNDLES: OrderedDict[str, Mapping[str, bytes]] = OrderedDict()
CHECKED_BUNDLES_MAX_BYTES = 32 * 1024 * 1024


def keep_bundle(cache: OrderedDict[str, Mapping[str, bytes]], digest: str | None, files: Mapping[str, bytes]) -> None:
    """Keeps files that were read and hashed to ``digest``, dropping the least recently used over the limit."""
    if digest is None or sum(len(data) for data in files.values()) > CHECKED_BUNDLES_MAX_BYTES:
        return
    cache[digest] = files
    while sum(len(data) for kept in cache.values() for data in kept.values()) > CHECKED_BUNDLES_MAX_BYTES:
        _ = cache.popitem(last=False)


async def check_document(store: GraphSkillStore, org_id: str, doc: Mapping[str, Any], trust: SkillCheck) -> str | None:
    """The digest a pin of this stored document names (None: no valid content to pin), once ``trust`` admits it. One
    document is judged and named, so an edit in between cannot swap what was checked. Only an imported skill's files
    are read, and only when ``trust`` cannot decide by the digest: it is made of the sha256 the document records for
    each file, and every read of a file is refused when its bytes do not match that. ``SkillUntrusted``;
    ``SkillResourcesUnavailable`` when an imported skill's files cannot be read."""
    from app.harness.supply_chain.skills import IMPORTED, skill_source

    content = doc.get("content") or ""
    if not isinstance(content, str):
        return None
    name = doc["name"]
    try:
        digest = manifest_digest(store.document_manifest(doc))
    except (ValueError, SkillResourcesUnavailable):
        _logger.warning("skill %r version %r: unreadable file list, no digest to pin", name, doc.get("version"))
        digest = None
    if skill_source({SKILL_ENTRYPOINT: content.encode("utf-8")}) != IMPORTED:
        return digest
    if digest is not None and await trust.check_by_digest(org_id, name, digest):
        return digest
    files = CHECKED_BUNDLES.get(digest) if digest is not None else None
    if digest is None or files is None:
        files = await store.document_file_bytes(doc)
        keep_bundle(CHECKED_BUNDLES, digest, files)
    else:
        CHECKED_BUNDLES.move_to_end(digest)
    await trust.check(org_id, name, digest or "", files)
    return digest


class GraphSkillSource:
    """A skill's files as bytes: text files are their UTF-8 text, binary files their own bytes."""

    def __init__(self, graph: IGraphDBProvider) -> None:
        self._graph = graph

    def _store(self, tenant_id: str) -> GraphSkillStore:
        return GraphSkillStore(self._graph, tenant_id, SKILL_READER_IDENTITY)

    async def files(self, tenant_id: str, skill: SkillRef) -> Mapping[str, bytes] | None:
        store = self._store(tenant_id)
        doc = await store.content_document(skill.name, skill.version)
        return await store.document_file_bytes(doc) if doc is not None else None

    async def versions(self, tenant_id: str, name: str) -> Sequence[str]:
        return await self._store(tenant_id).content_versions(name)

    async def exists(self, tenant_id: str, name: str) -> bool:
        """Whether the skill is in the store now; the versions a deleted skill left in its log do not count."""
        return await self._store(tenant_id).content_files(name) is not None

    async def content_digest(self, tenant_id: str, skill: SkillRef) -> str | None:
        """The digest admission pins for `skill`; None when it has no valid content to pin. Read from metadata: no
        file is downloaded."""
        try:
            manifest = await self._store(tenant_id).content_manifest(skill.name, skill.version)
        except SkillResourcesUnavailable:
            # Only a document whose file columns cannot be paired up raises here (no file is read): it has no
            # content a run could pin, so the skill is left out, as a skill with no valid content is.
            _logger.warning("skill %r version %r: unreadable file list, not pinned", skill.name, skill.version)
            return None
        return manifest_digest(manifest) if manifest is not None else None

    async def trusted_digest(self, tenant_id: str, skill: SkillRef, trust: SkillCheck) -> str | None:
        """`content_digest` of a skill a run may be given (`check_document`). ``SkillBundleUnavailable`` when it may
        not: untrusted, gone, or imported with files that cannot be read to check."""
        store = self._store(tenant_id)
        doc = await store.content_document(skill.name, skill.version)
        if doc is None:
            raise SkillBundleUnavailable(f"No content of skill {skill.name!r} is stored")
        try:
            return await check_document(store, tenant_id, doc, trust)
        except SkillResourcesUnavailable as exc:
            raise SkillFilesUnreadable(f"The files of skill {skill.name!r} can't be read right now") from exc

    async def content_with_digest(self, tenant_id: str, skill: SkillRef) -> tuple[str | None, Mapping[str, bytes]] | None:
        """`files` and the digest of exactly those bytes (None when they are no valid bundle), from one read of the
        stored content: a check over the files is a check of that digest. None for an unknown skill or version."""
        files = await self.files(tenant_id, skill)
        return (_bundle_digest(files), files) if files is not None else None

    async def _pinned_documents(self, store: GraphSkillStore, pin: SkillPin) -> AsyncGenerator[tuple[dict, bool], None]:
        """Each stored document ``pin`` may name, in `pinned_content`'s order, and whether the pin names its content
        (matched on the document's manifest) rather than only its version (a legacy pin). Metadata only."""
        versions = await store.content_versions(pin.name)
        for version in (None, *versions):
            if legacy_skill_pin_digest(pin.name, version) == pin.bundle_digest:
                doc = await store.content_document(pin.name, version)
                if doc is not None:
                    yield doc, False
                return
        # Concrete versions only: a document is read once and both matched and served from that read, so an edit
        # in between cannot put other files under the matched digest.
        for version in versions:
            doc = await store.content_document(pin.name, version)
            if doc is None:
                continue
            try:
                manifest = store.document_manifest(doc)
            except (ValueError, SkillResourcesUnavailable):
                _logger.warning("skill %r version %r: unreadable file list, skipped for pin", pin.name, version)
                continue
            if manifest_digest(manifest) == pin.bundle_digest:
                yield doc, True

    async def pinned_files(self, tenant_id: str, pin: SkillPin) -> Mapping[str, bytes]:
        """`harness_core.skills.pinned_content`, with the version found from metadata, so only the files of the
        version the pin names are downloaded. The files are those of the very document whose manifest matched, and
        their digest is checked against the pin before they are returned. ``SkillBundleUnavailable`` when no stored
        content matches."""
        store = self._store(tenant_id)
        async with aclosing(self._pinned_documents(store, pin)) as documents:
            async for doc, by_content in documents:
                try:
                    files = await store.document_file_bytes(doc)
                except SkillResourcesUnavailable as exc:
                    # The file path is in the error; its content never is.
                    _logger.warning("skill %r: pinned files unreadable (%s)", pin.name, error_text(exc))
                    raise SkillFilesUnreadable(f"The files of skill {pin.name!r} can't be read right now") from exc
                if not by_content or _bundle_digest(files) == pin.bundle_digest:
                    return files
                _logger.warning("skill %r: stored files do not match the manifest that named pin %s", pin.name, pin.bundle_digest)
        raise SkillBundleUnavailable(f"No content of skill {pin.name!r} matches its pin")

    async def pinned_head(self, tenant_id: str, pin: SkillPin) -> PinnedSkillHead:
        """SKILL.md and the file paths of the content ``pin`` names, from metadata: no file is downloaded.
        ``SkillBundleUnavailable`` when no stored content matches."""
        store = self._store(tenant_id)
        async with aclosing(self._pinned_documents(store, pin)) as documents:
            async for doc, _ in documents:
                paths = tuple(p for p in store.document_manifest(doc) if p != SKILL_ENTRYPOINT)
                return PinnedSkillHead((doc.get("content") or "").encode("utf-8"), paths)
        raise SkillBundleUnavailable(f"No content of skill {pin.name!r} matches its pin")


class SkillWithdrawn(SkillBundleUnavailable):
    """The skill was deleted, disabled or is no longer offered to the run since admission."""

    reason = "skill_withdrawn"


class SkillCheck(Protocol):
    """Whether a run may use a skill's pinned content (ADR-SEC-01): raises ``SkillUntrusted`` when it may not.

    ``files`` is the whole bundle, or SKILL.md alone for content whose SKILL.md does not name it imported: whether
    content is first party is read from SKILL.md only (``skill_source``), and first-party content needs nothing else.
    """

    async def check(self, org_id: str, name: str, digest: str, files: Mapping[str, bytes]) -> None: ...

    async def check_by_digest(self, org_id: str, name: str, digest: str) -> bool:
        """``check`` of an imported skill from its digest alone; False when that cannot decide."""
        ...


class FirstPartyOnly:
    """The check without a review store: first-party content passes, an imported skill never does (fail closed)."""

    async def check(self, org_id: str, name: str, digest: str, files: Mapping[str, bytes]) -> None:
        from app.harness.supply_chain.skills import (
            IMPORTED,
            SkillUntrusted,
            skill_source,
        )

        if skill_source(files) == IMPORTED:
            raise SkillUntrusted(f"Skill {name!r} is not approved for use", code="artefact_unapproved")

    async def check_by_digest(self, org_id: str, name: str, digest: str) -> bool:
        return False


class PinnedSkills:
    """The one reader of a run's pinned skills, for the loop and every engine (FB-11): the content admission pinned,
    from the skill's history whatever it became since, while the skill is still in force for the run and trusted
    (an imported skill: signed or approved at that content, ADR-SEC-01).

    ``SkillWithdrawn`` once it is not in force; ``SkillUntrusted`` when it is not trusted; ``SkillBundleUnavailable``
    when no stored content matches the pin.
    """

    def __init__(
        self,
        graph: IGraphDBProvider,
        org_id: str,
        agent_key: str | None,
        *,
        viewers: Iterable[str | None] = (),
        trust: SkillCheck | None = None,
    ) -> None:
        self._graph = graph
        self._org_id = org_id
        self._agent_key = agent_key
        # The run's person, by each id they are stamped under: their own skills are offered to it (FIX-SKILLS).
        self._viewers = tuple(viewers)
        self._trust = trust or FirstPartyOnly()
        # A digest names immutable content, so each pinned skill's files (and SKILL.md) are read once per run.
        self._read: dict[tuple[str, str], Mapping[str, bytes]] = {}
        self._heads: dict[tuple[str, str], PinnedSkillHead] = {}

    async def _in_force(self, name: str) -> None:
        store = GraphSkillStore(self._graph, self._org_id, SKILL_READER_IDENTITY)
        if not await store.in_force(name, self._agent_key, self._viewers):
            raise SkillWithdrawn(f"Skill {name!r} is no longer available to this run")

    async def _files(self, name: str, digest: str) -> Mapping[str, bytes]:
        files = self._read.get((name, digest))
        if files is None:
            files = await GraphSkillSource(self._graph).pinned_files(self._org_id, SkillPin(name, digest))
            self._read[(name, digest)] = files
        return files

    async def files(self, name: str, digest: str) -> Mapping[str, bytes]:
        await self._in_force(name)
        files = await self._files(name, digest)
        await self._trust.check(self._org_id, name, digest, files)
        return files

    async def head(self, name: str, digest: str) -> PinnedSkillHead:
        """What `files` admits, without downloading the files where it can: SKILL.md and the file paths come from
        metadata. An imported skill's files are still read, since its trust check looks at every one of them."""
        from app.harness.supply_chain.skills import IMPORTED, skill_source

        await self._in_force(name)
        key = (name, digest)
        files = self._read.get(key)
        head = _head_of(files) if files is not None else self._heads.get(key)
        if head is None:
            head = await GraphSkillSource(self._graph).pinned_head(self._org_id, SkillPin(name, digest))
            self._heads[key] = head
        entry = {SKILL_ENTRYPOINT: head.skill_md}
        if files is None and skill_source(entry) == IMPORTED:
            files = await self._files(name, digest)
            head = _head_of(files)  # what the check below sees is what is returned
        await self._trust.check(self._org_id, name, digest, files if files is not None else entry)
        return head


__all__ = [
    "SKILL_READER_IDENTITY",
    "FirstPartyOnly",
    "GraphSkillSource",
    "PinnedSkillHead",
    "PinnedSkills",
    "SkillCheck",
    "SkillFilesUnreadable",
    "SkillWithdrawn",
    "manifest_digest",
]
