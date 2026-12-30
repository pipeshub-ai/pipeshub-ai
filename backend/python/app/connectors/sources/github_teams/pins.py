"""Resolve a repository's pin to the commit that is synced, and prove a pinned commit belongs to the repository.

A pin is a tag, or a full commit id with the branch or tag of THIS repository that must contain it. A commit id is
never trusted on its own: git protocol v2 serves any object the server holds, and GitHub keeps one object store per
fork network, so ``commits/{sha}``, a git fetch by sha and ``git/commits/{sha}`` all succeed for a commit that exists only
in a fork (verified live). The proof is ancestry: ``compare/{sha}...{tip}`` is ``ahead`` (the sha is an
ancestor of the tip) or ``identical``. ``behind`` (the sha descends from the tip: a force-pushed-away commit, or a fork's
child) and ``diverged`` are refused.

The ref is resolved to its tip sha at run time and compared against that sha, never against the qualified name
(unambiguous even if a branch and a tag of one name appear later; works the same on GitHub and the simulator).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.connectors.core.registry.code_repo_entries import is_sha40, looks_abbreviated

if TYPE_CHECKING:
    from app.connectors.core.registry.code_repo_entries import PinEntry

__all__ = ["PinError", "PinResolver", "Target"]

_ANCESTOR = ("ahead", "identical")


class PinError(Exception):
    """The pin cannot be used now. The repository keeps its records and its checkpoint; the message names the cause."""


@dataclass(frozen=True, slots=True)
class Target:
    """What one repository syncs this run: a ``label`` for the checkpoint (``main`` or ``pin:v1``) and the commit."""

    label: str
    sha: str
    pinned: bool = False
    ref_tip: str | None = None  # the tip the pin was proven against (sha pins), for the cheap re-check
    ref: str | None = None


class PinResolver:
    def __init__(self, connector: Any) -> None:  # noqa: ANN401 - the connector is duck-typed (runtime, data_source, logger)
        self.c = connector

    async def _call(self, method: Any, *args: Any) -> Any:  # noqa: ANN401
        return await self.c.runtime.ds_call(method, *args)

    async def tag_commit(self, owner: str, name: str, tag: str) -> str | None:
        """The commit a tag names (peeling annotated tags), or None when there is no such tag. Raises PinError on failure."""
        res = await self._call(self.c.data_source.get_git_ref, owner, name, f"tags/{tag}")
        if not res.success or not res.data:
            if getattr(res, "status_code", None) == 404:
                return None
            raise PinError(f"could not read tag {tag!r} of {owner}/{name}: {res.error}")
        return await self._peel(owner, name, res.data.object)

    async def _peel(self, owner: str, name: str, obj: Any) -> str:  # noqa: ANN401
        seen: set[str] = set()
        while True:
            kind, sha = getattr(obj, "type", None), getattr(obj, "sha", None)
            if not sha or sha in seen:
                raise PinError(f"a tag of {owner}/{name} does not lead to a commit")
            if kind == "commit":
                return str(sha)
            if kind != "tag":
                raise PinError(f"a ref of {owner}/{name} names a {kind}, not a commit")
            seen.add(str(sha))
            res = await self._call(self.c.data_source.get_git_tag, owner, name, sha)
            if not res.success or not res.data:
                raise PinError(f"could not read the tag object {str(sha)[:10]} of {owner}/{name}: {res.error}")
            obj = res.data.object

    async def ref_tip(self, owner: str, name: str, qualified: str) -> str:
        """The commit a qualified ``refs/heads/x`` or ``refs/tags/x`` of this repository points at."""
        if qualified.startswith("refs/heads/"):
            path = "heads/" + qualified[len("refs/heads/"):]
        elif qualified.startswith("refs/tags/"):
            path = "tags/" + qualified[len("refs/tags/"):]
        else:
            raise PinError(f"ref {qualified!r} is not a branch or tag of {owner}/{name}")
        res = await self._call(self.c.data_source.get_git_ref, owner, name, path)
        if not res.success or not res.data:
            if getattr(res, "status_code", None) == 404:
                raise PinError(f"{qualified} does not exist in {owner}/{name}")
            raise PinError(f"could not read {qualified} of {owner}/{name}: {res.error}")
        return await self._peel(owner, name, res.data.object)

    async def _qualify(self, owner: str, name: str, typed: str, default_branch: str | None) -> str:
        """A stored ref is qualified; a typed one (before canonicalisation) is looked up under heads/ then tags/ and refused if both exist."""
        if typed.startswith("refs/"):
            return typed
        async def exists(path: str) -> bool:
            res = await self._call(self.c.data_source.get_git_ref, owner, name, path)
            if res.success and res.data:
                return True
            if getattr(res, "status_code", None) == 404:
                return False  # only a 404 is absence: a rate limit or a server error says nothing about the ref
            raise PinError(f"could not read {path} of {owner}/{name}: {getattr(res, 'error', None)}")

        in_heads, in_tags = await exists(f"heads/{typed}"), await exists(f"tags/{typed}")
        if in_heads and in_tags:
            raise PinError(f"{typed!r} is both a branch and a tag of {owner}/{name}; write refs/heads/{typed} or refs/tags/{typed}")
        if in_heads:
            return f"refs/heads/{typed}"
        if in_tags:
            return f"refs/tags/{typed}"
        raise PinError(f"{typed!r} is not a branch or tag of {owner}/{name}")

    async def resolve(
        self, repo: Any, entry: PinEntry, *, verified: dict[str, Any] | None = None,  # noqa: ANN401
    ) -> Target:
        """The pinned target of ``repo``. ``verified`` is the last containment proof ``{sha, ref, tip}`` for this repository.

        A tag is resolved every run (one or two calls). A commit id is proven against its ref's current tip every run
        (one call); the compare is repeated only when the tip moved or no proof is remembered (the proof lives in a
        sync point the full-sync prep deletes, which only costs one compare).
        """
        owner, name = repo.owner.login, repo.name
        revision = entry.revision
        label = f"pin:{revision}"
        if is_sha40(revision):
            commit = await self._call(self.c.data_source.get_commit, owner, name, revision)
            if commit.success and commit.data:
                return await self._contained_commit(repo, entry, str(commit.data.sha), label, verified)
            # GitHub answers 422 ("No commit found for SHA") for an unknown id, 404 for a repository it cannot read (live spike).
            if getattr(commit, "status_code", None) not in (404, 422):
                raise PinError(f"could not read commit {revision[:10]} of {repo.full_name}: {commit.error}")
            if entry.ref is not None:
                # ``<commit>~<ref>`` names a commit: a tag that happens to be named like it must never stand in for it (it would skip the ref).
                raise PinError(f"commit {revision[:10]} does not exist in {repo.full_name}")
        tag_sha = await self.tag_commit(owner, name, revision)
        if tag_sha is not None:
            return Target(label=label, sha=tag_sha, pinned=True)
        if is_sha40(revision):
            raise PinError(f"commit {revision[:10]} does not exist in {repo.full_name}")
        hint = " Use the full 40-character commit id, not an abbreviation." if looks_abbreviated(revision) else ""
        raise PinError(f"{repo.full_name} has no tag {revision!r}.{hint}")

    async def _contained_commit(self, repo: Any, entry: PinEntry, sha: str, label: str, verified: dict[str, Any] | None) -> Target:  # noqa: ANN401
        owner, name = repo.owner.login, repo.name
        typed = entry.ref or (f"refs/heads/{repo.default_branch}" if repo.default_branch else None)
        if not typed:
            raise PinError(f"{repo.full_name} has no default branch to prove commit {sha[:10]} against; add `~<branch>` to the pin")
        ref = await self._qualify(owner, name, typed, repo.default_branch)
        tip = await self.ref_tip(owner, name, ref)
        proven = verified and verified.get("sha") == sha and verified.get("ref") == ref and verified.get("tip") == tip
        if not proven and sha != tip:
            res = await self._call(self.c.data_source.compare_status, owner, name, sha, tip)
            if not res.success:
                # Not an answer about the commit: a rate limit or a server error says nothing of its ancestry, so it is not worded as one.
                raise PinError(f"could not check whether commit {sha[:10]} is an ancestor of {ref} of {repo.full_name} ({res.error}); try again")
            status = getattr(res.data, "status", None) if res.data else None
            if status not in _ANCESTOR:
                why = f"compare says {status!r}"
                raise PinError(
                    f"commit {sha[:10]} is not an ancestor of {ref} of {repo.full_name} ({why}); add `~<branch>` to the pin "
                    "or pin a tag. Commits that exist only in a fork, or were force-pushed away, are not accepted."
                )
        return Target(label=label, sha=sha, pinned=True, ref_tip=tip, ref=ref)
