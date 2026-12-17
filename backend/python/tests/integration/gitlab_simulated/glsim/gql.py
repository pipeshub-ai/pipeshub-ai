"""GitLab GraphQL: the repository tree walk and the work-item reads of the deleted-item check.

The tree query was validated against the schema introspected from gitlab.com when
``specs/connector_tree_query.graphql`` was saved; that schema is not kept here. The work-item
queries (``specs/work_item_{rows,page,count}_{issues,merge_requests}.graphql``) are validated
against ``specs/work_item_schema_subset.graphql``, written from GitLab's reference (see
``validate_work_item_queries``). This module answers only those exact queries: any other query
is a gap and fails the test, so a changed query is noticed and validated again.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from graphql import build_schema, parse, validate

from tests.integration.gitlab_simulated.glsim.model import (
    Project,
    User,
    World,
    git_blob_sha,
    parse_iso,
)

_SPECS = Path(__file__).resolve().parent.parent / "specs"
_QUERY = _SPECS / "connector_tree_query.graphql"
_SUBTREE_QUERY = _SPECS / "connector_subtree_query.graphql"
_SCHEMA_SUBSET = _SPECS / "work_item_schema_subset.graphql"
_SHAPES = ("rows", "page", "page_min100", "page_min10", "page_min1", "count")
_PAGE_SIZE = {"page": 100, "page_min100": 100, "page_min10": 10, "page_min1": 1}
_KINDS = ("issues", "merge_requests")
_PAGE = 100


def _normal(query: str) -> str:
    return re.sub(r"\s+", " ", query).strip()


def escape_path(path: str) -> str:
    """A repository path as GitLab writes it into ``webPath``/``webUrl`` (Rails ``escape_path``): the RFC 3986
    path characters stay, everything else is percent-encoded as UTF-8 (see SOURCES.md)."""
    return quote(path, safe="/-._~!$&'()*+,;=:@")


# What gitlab.com answers for a ref it cannot resolve (live): one node with no entries, as for an empty tree.
_EMPTY_TREE = {"nodes": [{"trees": {"nodes": []}, "blobs": {"nodes": []}}],
               "pageInfo": {"endCursor": None, "hasNextPage": False}}


def spell(path: str, *, blob: bool, own_latin1: bool = False) -> str:
    """How GitLab's GraphQL spells a path whose name is not valid UTF-8 (the model keeps such a byte as a surrogate escape).

    Recorded on gitlab.com: a file name's bytes are re-encoded as Latin-1 (``latin1-\\351.py`` is listed as ``latin1-\u00e9.py``) and a folder
    name loses the invalid byte (``caf\\351/x.py`` is listed as ``caf/x.py``, with the folder's own tree id). ``own_latin1``: a folder's own
    entry at the top of the tree is spelled Latin-1 (``wn\\351`` is ``wn\u00e9``) while its children's paths use the dropped spelling (``wn/s``)."""
    parts = path.split("/")
    out = []
    for n, part in enumerate(parts):
        raw = part.encode("utf-8", "surrogateescape")
        try:
            out.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            last = n == len(parts) - 1
            out.append(raw.decode("latin-1") if last and (blob or (own_latin1 and len(parts) == 1)) else raw.decode("utf-8", "ignore"))
    return "/".join(out)


def _entries_of(tree: dict[str, bytes]) -> list[tuple[str, str]]:
    dirs = sorted({"/".join(path.split("/")[:k]) for path in tree for k in range(1, path.count("/") + 1)})
    return sorted([(d, "tree") for d in dirs] + [(f, "blob") for f in tree])


def _tree_sha(gl: World, p: Project, commit: str, path: str) -> str:
    """The id of the folder: git's own when the project is mirrored in a real repository, else a stand-in."""
    if gl.git_mirror is not None:
        return gl.git_mirror.tree_sha(p, commit, path)
    return git_blob_sha(path.encode("utf-8", "surrogateescape"))


def _tree_node(gl: World, p: Project, ref: str, commit: str, tree: dict[str, bytes], path: str, kind: str) -> dict[str, Any]:
    shown = spell(path, blob=kind == "blob", own_latin1=gl.behaviour.graphql_folder_entry_latin1)
    web = f"/{p.path_with_namespace}/-/{kind}/{ref}/{escape_path(shown)}"
    ident = git_blob_sha(tree[path]) if kind == "blob" else _tree_sha(gl, p, commit, path)
    return {"name": shown.rsplit("/", 1)[-1], "path": shown, "sha": ident, "type": kind, "webPath": web,
            "webUrl": f"{gl.base_url}{web}"}


def _cursor_end(chunk: list[tuple[str, str]]) -> str | None:
    return base64.b64encode(chunk[-1][0].encode("utf-8", "surrogateescape")).decode() if chunk else None


def _after(entries: list[tuple[str, str]], after: str) -> int:
    if not after:
        return 0
    last = base64.b64decode(after.encode()).decode("utf-8", "surrogateescape")
    return next((n + 1 for n, (path, _) in enumerate(entries) if path == last), len(entries))


def _tree_page(gl: World, p: Project, ref: str, after: str, *, under: str | None = None, recursive: bool = False) -> dict[str, Any]:
    branch = p.default_branch if ref in ("HEAD", "") else ref
    sha = p.branches.get(branch) or (ref if ref in p.commits else None)
    if sha is None or gl.behaviour.graphql_empty_tree:
        return json.loads(json.dumps(_EMPTY_TREE))
    tree = p.commits[sha].tree
    entries = _entries_of(tree)
    if under is not None:
        # the entries directly under one folder (``under`` = "" is the root); a folder named by its spelling only is not found
        if recursive:
            entries = [(path, k) for path, k in entries if not under or path.startswith(under + "/")]
        else:
            entries = [(path, k) for path, k in entries if path.rpartition("/")[0] == under]
    start = _after(entries, after)
    size = gl.behaviour.graphql_tree_page_size
    chunk = entries[start:start + size]
    nodes = [_tree_node(gl, p, ref, sha, tree, x, k) for x, k in chunk]
    if under is not None:
        for n in nodes:
            n.pop("webPath")
            n.pop("webUrl")
    return {"nodes": [{"trees": {"nodes": [n for n, (_, k) in zip(nodes, chunk, strict=True) if k == "tree"]},
                       "blobs": {"nodes": [n for n, (_, k) in zip(nodes, chunk, strict=True) if k == "blob"]}}],
            "pageInfo": {"endCursor": _cursor_end(chunk), "hasNextPage": start + size < len(entries)}}


def work_item_query_file(shape: str, kind: str) -> Path:
    return _SPECS / f"work_item_{shape}_{kind}.graphql"


def validate_query_text(text: str) -> list[str]:
    """The problems of a query against the schema subset (empty: valid)."""
    return [e.message for e in validate(build_schema(_SCHEMA_SUBSET.read_text()), parse(text))]


def validate_work_item_queries() -> dict[str, list[str]]:
    """Each served work-item query's problems against the schema subset (empty lists: valid)."""
    return {work_item_query_file(s, k).name: validate_query_text(work_item_query_file(s, k).read_text())
            for s in _SHAPES for k in _KINDS}


def _work_item_queries() -> dict[str, tuple[str, str]]:
    return {_normal(work_item_query_file(s, k).read_text()): (s, k) for s in _SHAPES for k in _KINDS}


def _in_window(items: list[Any], v: dict[str, Any]) -> list[Any]:
    for var, attr, ge in (("createdAfter", "created_at", True), ("createdBefore", "created_at", False),
                          ("updatedAfter", "updated_at", True), ("updatedBefore", "updated_at", False)):
        if v.get(var):
            bound = parse_iso(v[var])
            items = [x for x in items if (getattr(x, attr) >= bound - 1e-6 if ge else getattr(x, attr) <= bound + 1e-6)]
    return items


def _cursor(item: Any) -> str:  # noqa: ANN401
    return base64.urlsafe_b64encode(json.dumps({"k": item.created_at, "id": item.id}).encode()).decode()


def _work_items(gl: World, me: User, p: Project, kind: str) -> list[Any] | None:
    """What ``me`` can read of the project's issues or merge requests; ``None`` where GitLab's answer is not modelled."""
    if kind == "issues":
        if not p.issues_enabled:
            gl.gaps.append("GraphQL issues of a project with the issues feature off: GitLab's answer is not modelled")
            return None
        return [i for i in p.issues.values() if gl.can_read_issue(me, i)]
    if not gl.can_read_code(me, p) or not p.merge_requests_enabled:
        gl.gaps.append("GraphQL merge requests of a project without merge request or code access: GitLab's answer is not modelled")
        return None
    return [m for m in p.mrs.values() if gl.can_read_mr(me, m)]


def _seconds(t: float) -> str:
    """GitLab's GraphQL ``Time`` carries whole seconds (``2014-08-07T16:24:05Z``), where REST carries milliseconds."""
    return datetime.fromtimestamp(int(t), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _node(item: Any, minimal: bool = False) -> dict[str, Any]:  # noqa: ANN401
    node = {"iid": str(item.iid), "createdAt": _seconds(item.created_at), "updatedAt": _seconds(item.updated_at)}
    if minimal:
        return node
    return {**node, "userNotesCount": sum(1 for n in item.notes if not n.system), "author": {"state": item.author.state}}


def _work_item_answer(gl: World, me: User, shape: str, kind: str, v: dict[str, Any]) -> Any:  # noqa: ANN401
    """``projects(ids:)`` answers the projects ``me`` can read among those named; none named or readable gives ``[]``."""
    nodes: list[Any] = []
    for gid in v.get("ids") or []:
        match = re.fullmatch(r"gid://gitlab/Project/(\d+)", str(gid))
        p = gl.projects.get(int(match.group(1))) if match else None
        if p is None or p.deleted or not gl.can_read_project(me, p):
            continue
        items = _work_items(gl, me, p, kind)
        field = "issues" if kind == "issues" else "mergeRequests"
        if items is None:
            nodes.append({field: None})
        elif shape == "rows":
            wanted = {str(x) for x in v.get("iids") or []}
            rows = sorted((i for i in items if str(i.iid) in wanted), key=lambda i: i.iid)[:_PAGE]
            nodes.append({field: {"nodes": [_node(i) for i in rows]}})
        elif shape == "count":
            nodes.append({field: {"count": len(_in_window(items, v))}})
        else:
            ordered = sorted(_in_window(items, v), key=lambda i: (i.created_at, i.id))
            if v.get("after"):
                last = json.loads(base64.urlsafe_b64decode(str(v["after"]).encode()).decode())
                ordered = [i for i in ordered if (i.created_at, i.id) > (last["k"], last["id"])]
            size = _PAGE_SIZE[shape]
            chunk = ordered[:size]
            nodes.append({field: {"pageInfo": {"endCursor": _cursor(chunk[-1]) if chunk else None,
                                               "hasNextPage": len(ordered) > size},
                                  "nodes": [_node(i, minimal=shape.startswith("page_min")) for i in chunk]}})
    return {"data": {"projects": {"nodes": nodes}}}


def execute(gl: World, render: Any, me: User, body: bytes) -> Any:  # noqa: ANN401
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        return {"errors": [{"message": "Invalid JSON"}]}
    served = _work_item_queries().get(_normal(req.get("query") or ""))
    if served is not None:
        return _work_item_answer(gl, me, served[0], served[1], req.get("variables") or {})
    if _normal(req.get("query") or "") == _normal(_SUBTREE_QUERY.read_text()):
        v = req.get("variables") or {}
        p = gl.project_by_ref(v.get("fullPath") or "")
        if p is None or not gl.can_read_project(me, p):
            return {"data": {"project": None}}
        repo = None
        if gl.can_read_code(me, p):
            repo = {"paginatedTree": _tree_page(gl, p, v.get("branch") or "HEAD", v.get("afterCursor") or "", under=v.get("path") or "",
                                                  recursive=bool(v.get("recursive")))}
        return {"data": {"project": {"repository": repo}}}
    if _normal(req.get("query") or "") != _normal(_QUERY.read_text()):
        gl.gaps.append("GraphQL: the connector sends a query other than the ones validated against GitLab's "
                       "schema (specs/connector_tree_query.graphql, specs/work_item_*.graphql); validate the new one and update the file")
        return {"errors": [{"message": "unvalidated query"}]}
    v = req.get("variables") or {}
    p = gl.project_by_ref(v.get("fullPath") or "")
    if p is None or not gl.can_read_project(me, p):
        return {"data": {"project": None}}
    repo = None
    if gl.can_read_code(me, p):
        repo = {"rootRef": p.default_branch if p.head() else None,
                "paginatedTree": _tree_page(gl, p, v.get("branch") or "HEAD", v.get("afterCursor") or "")}
    return {"data": {"project": {"name": p.name, "repository": repo}}}
