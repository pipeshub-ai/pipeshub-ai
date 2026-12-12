"""The Markdown document of one Taskade project: its tasks as a nested list, each followed by its note."""

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any


def project_markdown(title: str, tasks: Sequence[Mapping[str, Any]], notes: Mapping[str, str]) -> tuple[str, str]:
    """The project's Markdown, and its body without the title heading.

    The API lists the project title as the root task, so a single root whose text is the title is folded into the
    heading. A task whose parent is not listed is a root. Tasks that a parent cycle leaves unreachable from any root
    are kept as roots, so no task text is lost.
    """
    known = {str(task.get("id")) for task in tasks if task.get("id")}
    children: dict[str, list[Mapping[str, Any]]] = {}
    roots: list[Mapping[str, Any]] = []
    for task in tasks:
        task_id = str(task.get("id") or "")
        if not task_id:
            continue
        parent_id = str(task.get("parentId") or "")
        if not parent_id or parent_id == task_id or parent_id not in known:
            roots.append(task)
        else:
            children.setdefault(parent_id, []).append(task)

    lines: list[str] = []
    visited: set[str] = set()

    def write(task: Mapping[str, Any], depth: int) -> None:
        task_id = str(task.get("id"))
        if task_id in visited:
            return
        visited.add(task_id)
        indent = "  " * depth
        marker = "- [x] " if task.get("completed") else "- "
        lines.append(indent + marker + _indent_lines(str(task.get("text") or "").strip(), indent + "  "))
        note = notes.get(task_id)
        if note:
            lines.extend(["", indent + "  " + _indent_lines(note, indent + "  "), ""])
        for child in children.get(task_id, []):
            write(child, depth + 1)

    for root in roots:
        if len(roots) == 1 and str(root.get("text") or "").strip() == title:
            visited.add(str(root.get("id")))
            note = notes.get(str(root.get("id")))
            if note:
                lines.extend([note, ""])
            for child in children.get(str(root.get("id")), []):
                write(child, 0)
            continue
        write(root, 0)
    for task in tasks:
        if task.get("id"):
            write(task, 0)

    body = "\n".join(lines).strip("\n")
    body = body + "\n" if body else ""
    return f"# {title}\n\n{body}" if body else f"# {title}\n", body


def content_revision(body: str) -> str:
    """The revision of a project's content. It leaves the title out, so a rename alone is not indexed again."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _indent_lines(text: str, indent: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\n" + indent)
