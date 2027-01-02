"""A session as the records PipesHub stores: a summary, the conversation in parts, and one record per artifact."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .redact import redact_text

if TYPE_CHECKING:
    from .transcript import Artifact, Session, Turn

TURNS_PER_PART = 10
#: A part also ends here, so one long turn after another does not make a record nobody can cite precisely.
PART_CHARS = 60_000
#: How much of one text counts towards that. The plugin cuts long texts harder as a session grows, to 1,000 characters at the
#: least: counting more would move the ends of parts already stored, and leave the old ones behind.
COUNTED_CHARS = 1_000
BLOCK_CHARS = 8_000
#: A record's version is the time of its last message times this, plus a revision for a change without a new message.
REVISIONS = 1_000
MAX_VERSION = 2**53 - REVISIONS  # what the push takes, for a transcript with a time far in the future
MAX_LISTED = 200

_UNSAFE_NAME = re.compile(r"[<>%\x00-\x1f\x7f]")
FOLDER_TITLE_CHARS = 80  # a subagent without a name is titled by its whole prompt
NAME_CHARS = 230  # leaves room under the 255 limit for what makes a name unique


@dataclass(frozen=True)
class Document:
    external_id: str
    envelope: dict[str, Any]


@dataclass(frozen=True)
class Origin:
    """What the client says about the session beside the transcript."""

    session_id: str
    project: str = ""
    repo: str = ""
    agent_id: str | None = None
    agent_name: str = ""

    @property
    def prefix(self) -> str:
        base = f"claude-code:{self.session_id}"
        return f"{base}:agent-{self.agent_id}" if self.agent_id else base


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d") if ms else "unknown date"


def _name(title: str, tail: str = "", default: str = "Session") -> str:
    """A name without what the push refuses in one. The tail survives the cut."""
    clean = " ".join(_UNSAFE_NAME.sub(" ", title).split()) or default
    return clean[: NAME_CHARS - len(tail)].rstrip() + tail


@dataclass(frozen=True)
class Place:
    """Where the documents go: the session's folder, or a subagent's folder inside it."""

    session_id: str
    agent_id: str | None
    folder: str
    session_folder: str  # for a subagent that arrives before its session, whose title is not known yet
    at: int  # the last message's time: an older upload must not bring an older title back


def place(s: Session, origin: Origin) -> Place:
    day = f" · {_day(s.started)}"
    # A slash reads as a path, and "." and ".." are refused as folder names.
    title = ((origin.agent_name or s.title) if origin.agent_id else s.title).replace("/", "-").replace("\\", "-").strip(". ")
    if len(title) > FOLDER_TITLE_CHARS:
        title = title[:FOLDER_TITLE_CHARS].rsplit(" ", 1)[0].rstrip(" .,:;-(") + "…"
    folder = _name(title, default="Subagent") if origin.agent_id else _name(title, day)
    return Place(origin.session_id, origin.agent_id, folder, f"Session{day}", s.ended)


def _pieces(text: str) -> list[str]:
    """Blocks small enough to cite, cut at a line end where there is one."""
    out = []
    while len(text) > BLOCK_CHARS:
        cut = text.rfind("\n", BLOCK_CHARS // 2, BLOCK_CHARS)
        cut = cut if cut > 0 else BLOCK_CHARS
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return [*out, text] if text.strip() else out


class _Blocks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, text: str, sub_type: str = "paragraph", fmt: str = "markdown") -> None:
        for piece in _pieces(text.replace("\x00", "")):
            # A lone surrogate from a cut escape cannot be stored as UTF-8.
            data = piece.encode("utf-8", "replace").decode("utf-8")
            self.items.append({"index": len(self.items), "type": "text", "sub_type": sub_type, "format": fmt, "data": data})


def _context(s: Session, origin: Origin) -> str:
    facts = [
        ("Claude Code session", s.title), ("Subagent", origin.agent_name), ("Project", origin.project), ("Repository", origin.repo),
        ("Branch", redact_text(s.branch)), ("Date", _day(s.started)),
    ]
    return "\n".join(f"{k}: {v}" for k, v in facts if v)


def _document(origin: Origin, tail: str, name: str, at: int, blocks: _Blocks) -> Document:
    external_id = f"{origin.prefix}:{tail}"
    return Document(external_id, {
        "recordName": name, "mimeType": "application/blocks", "externalRecordId": external_id, "version": min(at * REVISIONS, MAX_VERSION),
        "blocksFormat": 1, **({"sourceLastModifiedTimestamp": at} if at else {}), "blocks": {"blocks": blocks.items},
    })


def split_turns(turns: list[Turn]) -> list[list[Turn]]:
    """Fixed groups counted from the start: a new turn changes only the last group, so only that one is indexed again."""
    parts: list[list[Turn]] = []
    size = 0
    for turn in turns:
        # A diff of two cut texts can have any length, so each edit counts the same.
        length = min(len(turn.prompt), COUNTED_CHARS) + sum(COUNTED_CHARS if k == "edit" else min(len(t), COUNTED_CHARS) for k, t in turn.parts)
        if not parts or len(parts[-1]) >= TURNS_PER_PART or size >= PART_CHARS:
            parts.append([])
            size = 0
        parts[-1].append(turn)
        size += length
    return parts


def _conversation(s: Session, origin: Origin, number: int, turns: list[Turn]) -> Document:
    blocks = _Blocks()
    # No title here: it changes while a session runs, and that would index every part again.
    facts = [("Project", origin.project), ("Repository", origin.repo), ("Date", _day(turns[0].at)), ("Subagent", origin.agent_name)]
    blocks.add("Claude Code session\n" + "\n".join(f"{k}: {v}" for k, v in facts if v))
    for turn in turns:
        if turn.prompt:
            blocks.add(f"{'Task' if origin.agent_id else 'User'}: {turn.prompt}")
        for kind, text in turn.parts:
            if kind in ("edit", "command"):
                blocks.add(text, "code", "code")
            else:
                blocks.add(f"Claude: {text}" if kind == "answer" else text)
    at = max(t.last_at for t in turns)
    return _document(origin, f"part-{number:04d}", f"Part {number:02d}", at, blocks)


def _summary(s: Session, origin: Origin) -> Document:
    blocks = _Blocks()
    blocks.add(s.title, "heading")
    blocks.add(_context(s, origin) + (f"\nModels: {', '.join(map(redact_text, s.models))}" if s.models else ""))
    prompts = [t.prompt for t in s.turns if t.prompt]
    if prompts:
        blocks.add("What was asked:\n" + "\n".join(f"- {' '.join(p.split())[:300]}" for p in prompts[:MAX_LISTED]))
    last = next((text for t in reversed(s.turns) for kind, text in reversed(t.parts) if kind == "answer"), "")
    if last:
        blocks.add("How it ended:\n" + last[:BLOCK_CHARS // 2])
    for heading, values in (
        ("Files changed", s.files), ("Pull requests", s.pull_requests),
        ("Artifacts", [f"{a.title}{' - ' + a.url if a.url else ''}" for a in s.artifacts.values()]),
    ):
        if values:
            more = f"\n- and {len(values) - MAX_LISTED} more" if len(values) > MAX_LISTED else ""
            blocks.add(f"{heading}:\n" + "\n".join(f"- {redact_text(v)}" for v in values[:MAX_LISTED]) + more)
    return _document(origin, "summary", _name(origin.agent_name or s.title, " - summary"), s.ended, blocks)


_KIND_NAMES = {"page": "Artifact", "plan": "Plan", "file": "File"}


def _artifact(s: Session, origin: Origin, a: Artifact) -> Document:
    blocks = _Blocks()
    kind = _KIND_NAMES[a.kind]
    blocks.add(a.title, "heading")
    link = f"\nLink: {redact_text(a.url)}" if a.url else ""
    path = f"\nFile: {redact_text(a.path)}" if a.path else ""
    blocks.add(f"{kind} made in a Claude Code session\n{_context(s, origin)}{link}{path}")
    blocks.add(a.text)
    return _document(origin, f"artifact:{a.key}", _name(a.title, default=kind), a.at or s.ended, blocks)


def render(s: Session, origin: Origin) -> list[Document]:
    """The session's documents, the summary first. A session with no turns has none."""
    if not any(t.prompt or t.parts for t in s.turns):
        return []
    return [
        _summary(s, origin),
        *(_conversation(s, origin, n, turns) for n, turns in enumerate(split_turns(s.turns), 1)),
        *(_artifact(s, origin, a) for a in s.artifacts.values()),
    ]
