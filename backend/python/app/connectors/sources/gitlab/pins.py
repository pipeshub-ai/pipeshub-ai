"""Resolve a project's pin to the commit that is synced, and prove a pinned commit belongs to the project.

A pin is a tag, or a full commit id with the branch or tag of THIS project that must contain it (the default branch when none is
given). A commit id is never trusted on its own: a project in a fork network can hold commits that are only in a fork. The proof is
ancestry: the commit is the tip of the ref or the ref's merge base with it (``GET /repository/merge_base``). A commit that descends from
the tip (force-pushed away, or a fork's child) or diverges from it is refused.

The ref is resolved to its tip commit at run time and compared against that commit, never against the qualified name (unambiguous even if a
branch and a tag of one name appear later). The tip a proof was made against is remembered per project, so an unchanged tip costs
no second proof.

``PinError`` and ``Target`` are the types GitHub's resolver uses: a refused pin keeps the stored records and the checkpoint.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.registry.code_repo_entries import is_sha40, looks_abbreviated
from app.connectors.sources.github_teams.pins import PinError, Target

if TYPE_CHECKING:
    from app.connectors.core.registry.code_repo_entries import PinEntry

__all__ = ["PinError", "PinResolver", "Target"]

_NOT_FOUND = 404


def commit_id_of(commit: Any) -> str | None:  # noqa: ANN401 - a python-gitlab object or a REST dict
    """The id of a commit given as an object with ``id`` or a dict."""
    if commit is None:
        return None
    sha = commit.get("id") if isinstance(commit, dict) else getattr(commit, "id", None)
    return str(sha) if sha else None


def _tip_of(data: Any) -> str | None:  # noqa: ANN401 - a branch or a tag
    commit = data.get("commit") if isinstance(data, dict) else getattr(data, "commit", None)
    return commit_id_of(commit)


class PinResolver:
    def __init__(self, connector: Any) -> None:  # noqa: ANN401 - the connector is duck-typed (runtime, data_source)
        self.c = connector

    async def _call(self, method: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return await self.c.runtime.ds_call(method, **kwargs)

    async def tag_commit(self, project_id: int, project_path: str, tag: str) -> str | None:
        """The commit a tag names, or None when there is no such tag. Raises PinError on a failed read."""
        res = await self._call(self.c.data_source.get_tag, project_id=project_id, tag=tag)
        if not res.success or not res.data:
            if getattr(res, "status_code", None) == _NOT_FOUND:
                return None
            raise PinError(f"could not read tag {tag!r} of {project_path}: {getattr(res, 'error', None)}")
        sha = _tip_of(res.data)
        if not sha:
            raise PinError(f"tag {tag!r} of {project_path} does not lead to a commit")
        return sha

    async def ref_tip(self, project_id: int, project_path: str, qualified: str) -> str:
        """The commit a qualified ``refs/heads/x`` or ``refs/tags/x`` of this project points at."""
        if qualified.startswith("refs/tags/"):
            sha = await self.tag_commit(project_id, project_path, qualified[len("refs/tags/"):])
            if sha is None:
                raise PinError(f"{qualified} does not exist in {project_path}")
            return sha
        if not qualified.startswith("refs/heads/"):
            raise PinError(f"ref {qualified!r} is not a branch or tag of {project_path}")
        branch = qualified[len("refs/heads/"):]
        res = await self._call(self.c.data_source.get_branch, project_id=project_id, branch=branch)
        if not res.success or not res.data:
            if getattr(res, "status_code", None) == _NOT_FOUND:
                raise PinError(f"{qualified} does not exist in {project_path}")
            raise PinError(f"could not read {qualified} of {project_path}: {getattr(res, 'error', None)}")
        sha = _tip_of(res.data)
        if not sha:
            raise PinError(f"{qualified} of {project_path} has no commit")
        return sha

    async def _qualify(self, project_id: int, project_path: str, typed: str) -> str:
        """A stored ref is qualified; a typed one (before canonicalisation) is looked up under heads/ then tags/ and refused if both exist."""
        if typed.startswith("refs/"):
            return typed

        async def exists(res: Any, path: str) -> bool:  # noqa: ANN401
            if res.success and res.data:
                return True
            if getattr(res, "status_code", None) == _NOT_FOUND:
                return False  # only a 404 is absence: a rate limit or a server error says nothing about the ref
            raise PinError(f"could not read {path} of {project_path}: {getattr(res, 'error', None)}")

        in_heads = await exists(await self._call(self.c.data_source.get_branch, project_id=project_id, branch=typed), f"heads/{typed}")
        in_tags = await exists(await self._call(self.c.data_source.get_tag, project_id=project_id, tag=typed), f"tags/{typed}")
        if in_heads and in_tags:
            raise PinError(f"{typed!r} is both a branch and a tag of {project_path}; write refs/heads/{typed} or refs/tags/{typed}")
        if in_heads:
            return f"refs/heads/{typed}"
        if in_tags:
            return f"refs/tags/{typed}"
        raise PinError(f"{typed!r} is not a branch or tag of {project_path}")

    async def resolve(
        self, project_id: int, project_path: str, default_branch: str | None, entry: PinEntry, *,
        verified: dict[str, Any] | None = None,
    ) -> Target:
        """The pinned target of a project. ``verified`` is the last containment proof ``{sha, ref, tip}`` for it.

        A tag is resolved every run (one call). A commit id is proven against its ref's current tip every run (one call);
        the merge base is asked again only when the tip moved or no proof is remembered.
        """
        revision = entry.revision
        label = f"pin:{revision}"
        if is_sha40(revision):
            commit = await self._call(self.c.data_source.get_commit, project_id=project_id, sha=revision)
            if commit.success and commit.data:
                sha = commit_id_of(commit.data) or revision
                return await self._contained_commit(project_id, project_path, default_branch, entry, sha, label, verified)
            if getattr(commit, "status_code", None) != _NOT_FOUND:
                raise PinError(f"could not read commit {revision[:10]} of {project_path}: {getattr(commit, 'error', None)}")
            if entry.ref is not None:
                # ``<commit>~<ref>`` names a commit: a tag that happens to be named like it must never stand in for it (it would skip the ref).
                raise PinError(f"commit {revision[:10]} does not exist in {project_path}")
        tag_sha = await self.tag_commit(project_id, project_path, revision)
        if tag_sha is not None:
            return Target(label=label, sha=tag_sha, pinned=True)
        if is_sha40(revision):
            raise PinError(f"commit {revision[:10]} does not exist in {project_path}")
        hint = " Use the full 40-character commit id, not an abbreviation." if looks_abbreviated(revision) else ""
        raise PinError(f"{project_path} has no tag {revision!r}.{hint}")

    async def _contained_commit(
        self, project_id: int, project_path: str, default_branch: str | None, entry: PinEntry, sha: str, label: str,
        verified: dict[str, Any] | None,
    ) -> Target:
        typed = entry.ref or (f"refs/heads/{default_branch}" if default_branch else None)
        if not typed:
            raise PinError(f"{project_path} has no default branch to prove commit {sha[:10]} against; add `~<branch>` to the pin")
        ref = await self._qualify(project_id, project_path, typed)
        tip = await self.ref_tip(project_id, project_path, ref)
        proven = verified and verified.get("sha") == sha and verified.get("ref") == ref and verified.get("tip") == tip
        if not proven and sha != tip:
            res = await self._call(self.c.data_source.get_merge_base, project_id=project_id, ref_a=sha, ref_b=tip)
            if not res.success and getattr(res, "status_code", None) != _NOT_FOUND:
                # Not an answer about the commit: a rate limit or a server error says nothing of its ancestry, so it is not worded as one.
                raise PinError(
                    f"could not check whether commit {sha[:10]} is an ancestor of {ref} of {project_path} ({getattr(res, 'error', None)}); try again"
                )
            base = commit_id_of(res.data) if res.success else None
            if base != sha:
                raise PinError(
                    f"commit {sha[:10]} is not an ancestor of {ref} of {project_path}; add `~<branch>` to the pin "
                    "or pin a tag. Commits that exist only in a fork, or were force-pushed away, are not accepted."
                )
        return Target(label=label, sha=sha, pinned=True, ref_tip=tip, ref=ref)


class _Named:
    __slots__ = ("login",)

    def __init__(self, login: str) -> None:
        self.login = login


class _Project:
    """A project as the filter-entry canonicaliser reads it: the shape of a GitHub repository (``owner.login``, ``name``)."""

    def __init__(self, data: Any) -> None:  # noqa: ANN401 - a python-gitlab project
        self.id = int(data.id)
        self.full_name = str(data.path_with_namespace)
        namespace, _, name = self.full_name.rpartition("/")
        self.owner = _Named(namespace)
        self.name = name
        self.default_branch = getattr(data, "default_branch", None) or None


class EntryLookup:
    """What saving a pin or an include entry reads from GitLab: the project by path, and a branch or tag by name."""

    nested = True

    def __init__(self, connector: Any) -> None:  # noqa: ANN401
        self.c = connector

    async def get_repo(self, owner: str, name: str) -> Any:  # noqa: ANN401
        res = await self.c.runtime.ds_call(self.c.data_source.get_project, f"{owner}/{name}")
        if res.success and res.data is not None:
            res.data = _Project(res.data)
        return res

    async def get_git_ref(self, owner: str, name: str, path: str) -> Any:  # noqa: ANN401
        """``heads/<branch>`` or ``tags/<tag>`` of a project named by its path."""
        kind, _, ref = path.partition("/")
        project = f"{owner}/{name}"
        if kind == "tags":
            return await self.c.runtime.ds_call(self.c.data_source.get_tag, project_id=project, tag=ref)
        return await self.c.runtime.ds_call(self.c.data_source.get_branch, project_id=project, branch=ref)
