"""A fake GitHub repository with a real commit graph: refs, annotated tags, a fork-only commit, and compare by ancestry.

Answers the data-source calls the pin code makes. ``compare`` statuses are computed from the parent graph the way GitHub
defines them (``compare/{base}...{head}``: ``ahead`` when base is an ancestor of head), so a test that gets the direction
wrong fails. ``commits/{sha}`` answers for every commit the object store holds, including a fork's: exactly what the live
spike showed GitHub does.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock


def _ok(data: Any) -> MagicMock:  # noqa: ANN401
    res = MagicMock()
    res.success, res.data, res.error, res.status_code = True, data, None, 200
    return res


def _missing(what: str = "Not Found", status: int = 404) -> MagicMock:
    res = MagicMock()
    res.success, res.data, res.error, res.status_code, res.retry_after_seconds = False, None, what, status, None
    return res


class FakeGitRepo:
    def __init__(self) -> None:
        self.parents: dict[str, list[str]] = {}
        self.refs: dict[str, tuple[str, str]] = {}  # "heads/main" -> ("commit", sha) | ("tag", tag_object_sha)
        self.tag_objects: dict[str, tuple[str, str]] = {}  # tag object sha -> (type, sha)
        self.calls: list[tuple[str, tuple]] = []

    def commit(self, sha: str, *parents: str) -> str:
        self.parents[sha] = list(parents)
        return sha

    def ancestors(self, sha: str) -> set[str]:
        seen: set[str] = set()
        todo = [sha]
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(self.parents.get(node, []))
        return seen

    # --- data-source calls ----------------------------------------------------------------------------------------
    async def get_commit(self, owner: str, repo: str, sha: str) -> MagicMock:
        self.calls.append(("get_commit", (sha,)))
        # Live: GitHub answers 422 "No commit found for SHA" for an unknown id.
        return _ok(SimpleNamespace(sha=sha)) if sha in self.parents else _missing("No commit found for SHA", 422)

    async def get_git_ref(self, owner: str, repo: str, ref: str) -> MagicMock:
        self.calls.append(("get_git_ref", (ref,)))
        if ref not in self.refs:
            return _missing()
        kind, sha = self.refs[ref]
        return _ok(SimpleNamespace(ref=f"refs/{ref}", object=SimpleNamespace(type=kind, sha=sha)))

    async def get_git_tag(self, owner: str, repo: str, sha: str) -> MagicMock:
        self.calls.append(("get_git_tag", (sha,)))
        if sha not in self.tag_objects:
            return _missing()
        kind, target = self.tag_objects[sha]
        return _ok(SimpleNamespace(object=SimpleNamespace(type=kind, sha=target)))

    async def compare_status(self, owner: str, repo: str, base: str, head: str) -> MagicMock:
        self.calls.append(("compare_status", (base, head)))
        if base not in self.parents or head not in self.parents:
            return _missing()
        if base == head:
            status = "identical"
        elif base in self.ancestors(head):
            status = "ahead"
        elif head in self.ancestors(base):
            status = "behind"
        else:
            status = "diverged"
        return _ok(SimpleNamespace(status=status))

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.calls if n == name)

    def wire(self, connector: MagicMock) -> None:
        """Route the connector's data source and ``runtime.ds_call`` to this repository."""
        for name in ("get_commit", "get_git_ref", "get_git_tag", "compare_status"):
            setattr(connector.data_source, name, getattr(self, name))

        async def ds_call(method: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return await method(*args, **kwargs)

        connector.runtime.ds_call = ds_call
