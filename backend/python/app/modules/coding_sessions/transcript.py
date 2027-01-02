"""Claude Code's session file, read into turns.

The format is internal to Claude Code and changes between versions, so everything here is read defensively: a line that
is not JSON, a record type or a content block this module does not know is skipped, never an error.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app.modules.parsers.code_parser.secret_scan import _KeyBlock

from .redact import redact_text

if TYPE_CHECKING:
    from collections.abc import Iterable

MAX_PROMPT = 20_000
MAX_ANSWER = 40_000
MAX_DIFF = 6_000
MAX_COMMAND = 2_000
MAX_OUTPUT = 600
MAX_ERROR = 1_500
MAX_ARTIFACT = 400_000
#: How much of a page is parsed. Markup is longer than its text, so this is well above MAX_ARTIFACT.
MAX_MARKUP = 2_000_000
#: The text of a cut page that has no whole line: without one, the page's older text would stay as if it were the last.
NO_WHOLE_LINE = "(This page is too long to be read, so its text is left out.)"
#: The branch is repeated in every artifact's record.
MAX_BRANCH = 300
#: How far into a page or an output a title or an address is looked for, which bounds those searches.
TITLE_WITHIN = 20_000

_HARNESS_TAGS = (
    "system-reminder", "local-command-stdout", "local-command-stderr", "local-command-caveat", "command-message", "task-notification",
)
_ARTIFACT_URL = re.compile(r"https://claude\.ai/(?:code/)?artifact/[A-Za-z0-9_-]+")
_WHOLE_TAG = re.compile(r"""<(?:"[^"]*"|'[^']*'|[^'">]+)*+>""")
_PR_PATH =re.compile(r"/(?:pull|merge_requests)/\d+$")
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_PUBLISH = re.compile(r"(?:^Artifact$|artifacts?__(?:publish_version|publish_files|create_from_type)$|Claude_Docs__(?:create|batch)$)")


def clip(text: str, limit: int) -> str:
    """The head and tail of ``text``: an error is usually at the end of an output, its cause at the start."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    return f"{text[:head]}\n… [{len(text) - limit} characters left out] …\n{text[-(limit - head):]}"


def strip_harness_tags(text: str) -> str:
    """Drop what Claude Code itself put into a message. A scan, not a lazy regex, which is quadratic on unclosed tags."""
    for tag in _HARNESS_TAGS:
        opening, closing = f"<{tag}>", f"</{tag}>"
        out, at = [], 0
        while (start := text.find(opening, at)) >= 0 and (end := text.find(closing, start)) >= 0:
            out.append(text[at:start])
            at = end + len(closing)
        text = "".join(out) + text[at:]
    return text


def between(text: str, opening: str, closing: str) -> str:
    start = text.find(opening)
    end = text.find(closing, start) if start >= 0 else -1
    return text[start + len(opening):end].strip() if end >= 0 else ""


def page_title(html: str) -> str:
    head = html[:TITLE_WITHIN]
    start = head.lower().find("<title")
    if start < 0:
        return ""
    return html_text(between(head[start:], ">", "</"))


def pull_request_urls(output: str) -> list[str]:
    return [w for w in output[-TITLE_WITHIN:].split() if w.startswith("https://") and _PR_PATH.search(w)]


def safe_url(url: object) -> str | None:
    if not isinstance(url, str) or len(url) > 2000:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    return url if parts.scheme in ("http", "https") and host else None


def short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:16]


@dataclass
class Turn:
    """One prompt and everything Claude did until the next one."""

    prompt: str
    at: int
    parts: list[tuple[str, str]] = field(default_factory=list)  # (kind, text); kind: answer | edit | command | step
    last_at: int = 0


@dataclass
class Artifact:
    key: str
    kind: str  # page | plan | file
    title: str
    at: int
    url: str | None = None
    path: str | None = None
    text: str = ""


@dataclass
class Session:
    turns: list[Turn] = field(default_factory=list)
    artifacts: dict[str, Artifact] = field(default_factory=dict)
    title: str = ""
    cwd: str = ""
    branch: str = ""
    models: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    pull_requests: list[str] = field(default_factory=list)
    started: int = 0
    ended: int = 0


class _Text(HTMLParser):
    _HIDDEN = frozenset({"script", "style", "template", "noscript", "svg"})
    _BREAKS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        self.hidden += tag in self._HIDDEN
        if tag in self._BREAKS:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN and self.hidden:
            self.hidden -= 1
        if tag in ("td", "th"):
            self.out.append(" | ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.out.append(data)


def _without_cut_line(text: str) -> str:
    """The text of a cut page without a line that may go on past the cut, and without the lines a backslash joins to it:
    the redaction that follows knows a quoted value of several words by its closing quote, so a part of one would pass.
    Done on the text, not the markup: a line can run across inline tags."""
    lines = text.splitlines(keepends=True)
    if lines and lines[-1].splitlines()[0] == lines[-1]:
        lines.pop()
    while lines and (not lines[-1].strip() or lines[-1].rstrip().endswith("\\")):
        lines.pop()
    return "".join(lines)


def _without_open_key_block(text: str) -> str:
    """The text of a cut page without a private key whose END line was cut off: the redaction takes out whole blocks only.

    It ends a block at the next END line, so the open one is the first to begin after the last END line."""
    closed = 0
    for end in _KeyBlock._END.finditer(text):
        closed = end.end()
    begin = _KeyBlock._BEGIN.search(text, closed)
    return text[:begin.start()].rstrip() if begin else text


def html_text(html: str) -> str:
    cut = len(html) > MAX_MARKUP
    if cut:
        html = html[:MAX_MARKUP]
        tag = html.rfind("<")
        if tag >= 0 and not _WHOLE_TAG.match(html, tag):
            html = html[:tag]
    parser = _Text()
    parser.feed(html)
    if not cut:
        parser.close()  # not on a cut page: it would turn markup the cut went through into text
    text = "".join(parser.out)
    if cut:
        text = _without_cut_line(text)
    lines = (" ".join(line.split()) for line in text.splitlines())
    text = "\n".join(line for line in lines if line)
    # Looked for in the text the redaction gets: a marker's spaces may be other characters before this.
    return (_without_open_key_block(text) or NO_WHOLE_LINE) if cut else text


def _millis(value: object) -> int:
    if not isinstance(value, str):
        return 0
    try:
        return max(0, int(datetime.fromisoformat(value).timestamp() * 1000))
    except (ValueError, OverflowError):
        return 0


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(_str(b.get("text")) for b in content if isinstance(b, dict) and b.get("type") == "text")


def _prompt_text(raw: str) -> str:
    """What the person typed: slash commands as typed, without what the harness wrapped around it."""
    text = clip(strip_harness_tags(raw), MAX_PROMPT * 2)
    if text.lstrip().startswith("<command-"):
        name, args = (between(text, f"<{tag}>", f"</{tag}>") for tag in ("command-name", "command-args"))
        return f"{name} {args}".strip()
    return text.strip()


def _diff(name: str, args: dict[str, Any]) -> str:
    if name == "Write":
        return "+ " + clip(_str(args.get("content")), MAX_DIFF).replace("\n", "\n+ ")
    edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
    out = []
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        old, new = _str(edit.get("old_string")), _str(edit.get("new_string") or edit.get("new_source"))
        if old:
            out.append("- " + clip(old, MAX_DIFF // 2).replace("\n", "\n- "))
        if new:
            out.append("+ " + clip(new, MAX_DIFF // 2).replace("\n", "\n+ "))
    return clip("\n".join(out), MAX_DIFF)


def is_plan_path(path: str) -> bool:
    return "/.claude/plans/" in path.replace("\\", "/")


class _Reader:
    def __init__(self) -> None:
        self.s = Session()
        self.calls: dict[str, tuple[str, dict[str, Any], int]] = {}
        self.seen: set[str] = set()
        # What the session's lists and plans hold: looking through those for each new entry is quadratic.
        self.noted: set[tuple[str, str]] = set()
        self.plans: set[str] = set()
        self.ai_title = self.custom_title = ""

    def note(self, name: str, values: list[str], value: str) -> None:
        """Add ``value`` to the session's list called ``name``, once."""
        if (name, value) not in self.noted:
            self.noted.add((name, value))
            values.append(value)

    def turn(self, at: int) -> Turn:
        if not self.s.turns:
            self.s.turns.append(Turn(prompt="", at=at, last_at=at))
        return self.s.turns[-1]

    def add(self, kind: str, text: str, at: int) -> None:
        if text.strip():
            turn = self.turn(at)
            turn.parts.append((kind, redact_text(text)))
            turn.last_at = max(turn.last_at, at)

    def line(self, record: dict[str, Any]) -> None:
        kind = record.get("type")
        if kind == "ai-title":
            self.ai_title = _str(record.get("aiTitle")) or self.ai_title
        elif kind == "custom-title":
            self.custom_title = _str(record.get("customTitle")) or self.custom_title
        elif kind == "pr-link":
            self.pull_request(record.get("prUrl"))
        elif kind in ("user", "assistant"):
            self.message(kind, record)

    def message(self, kind: str, record: dict[str, Any]) -> None:
        message = record.get("message")
        if not isinstance(message, dict):
            return
        uid = _str(record.get("uuid"))
        if uid:
            if uid in self.seen:
                return
            self.seen.add(uid)
        at = _millis(record.get("timestamp")) or self.s.ended
        self.s.started = self.s.started or at
        self.s.ended = max(self.s.ended, at)
        # The first directory is the project the session was opened in; a later `cd` is not a new project.
        self.s.cwd = self.s.cwd or _str(record.get("cwd"))
        branch = _str(record.get("gitBranch"))[:MAX_BRANCH]
        self.s.branch = branch if branch and branch != "HEAD" else self.s.branch
        if kind == "assistant":
            self.assistant(message, at)
        else:
            self.user(record, message.get("content"), at)

    def user(self, record: dict[str, Any], content: object, at: int) -> None:
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                self.result(block, at)
        if record.get("isMeta") or record.get("isCompactSummary"):
            return
        prompt = _prompt_text(_content_text(content))
        if prompt:
            self.s.turns.append(Turn(prompt=redact_text(clip(prompt, MAX_PROMPT)), at=at, last_at=at))

    def assistant(self, message: dict[str, Any], at: int) -> None:
        model = _str(message.get("model"))
        if model and not model.startswith("<"):
            self.note("models", self.s.models, model)
        content = message.get("content")
        if isinstance(content, str):
            self.add("answer", clip(content, MAX_ANSWER), at)
            return
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                self.add("answer", clip(_str(block.get("text")), MAX_ANSWER), at)
            elif block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                self.tool(_str(block.get("id")), _str(block.get("name")), block["input"], at)

    def tool(self, call_id: str, name: str, args: dict[str, Any], at: int) -> None:
        self.calls[call_id] = (name, args, at)
        if name in _EDIT_TOOLS:
            path = _str(args.get("file_path") or args.get("notebook_path"))
            if path:
                self.note("files", self.s.files, path)
            self.add("edit", f"{name} {path}\n{_diff(name, args)}", at)
            if name == "Write" and is_plan_path(path):
                self.plan(_str(args.get("content")), at, path)
        elif name == "ExitPlanMode":
            self.plan(_str(args.get("plan")), at)
        elif name in ("Agent", "Task"):
            self.add("step", f"Started a subagent: {_str(args.get('description'))}\n{clip(_str(args.get('prompt')), MAX_COMMAND)}", at)
        elif name in ("WebSearch", "WebFetch"):
            self.add("step", f"{name}: {_str(args.get('query') or args.get('url'))}", at)

    def result(self, block: dict[str, Any], at: int) -> None:
        # A call has one result. Taken out, so that repeated results cannot each read the call's whole input again.
        call = self.calls.pop(_str(block.get("tool_use_id")), None)
        if call is None:
            return
        name, args, _ = call
        failed = block.get("is_error") is True
        # Redacted before it is cut, so a cut through a secret cannot leave half of it.
        output = redact_text(strip_harness_tags(_content_text(block.get("content")))).strip()
        if name in ("Bash", "PowerShell"):
            command = _str(args.get("command"))
            what = _str(args.get("description"))
            tail = clip(output, MAX_ERROR if failed else MAX_OUTPUT)
            self.add("command", f"{'# ' + what + chr(10) if what else ''}$ {clip(command, MAX_COMMAND)}\n{'Failed: ' if failed else ''}{tail}", at)
            if re.search(r"\b(?:gh pr|glab mr) create\b", command) and not failed:
                for url in pull_request_urls(output):
                    self.pull_request(url)
        elif _PUBLISH.search(name) and not failed:
            self.published(args, output, at)
        elif failed:
            self.add("step", f"{name} failed: {clip(output, MAX_ERROR)}", at)

    def pull_request(self, url: object) -> None:
        url = safe_url(url)
        if url:
            self.note("pull_requests", self.s.pull_requests, url)

    def plan(self, text: str, at: int, path: str | None = None) -> None:
        if not text.strip():
            return
        heading = next((line.lstrip("# ").strip() for line in text.splitlines() if line.strip()), "Plan")
        text = redact_text(text)[:MAX_ARTIFACT]
        # Claude writes the plan file, then presents the same text: one plan, not two.
        if text not in self.plans:
            key = short_hash("plan:" + (path or heading))
            replaced = self.s.artifacts.get(key)
            if replaced is not None:
                self.plans.discard(replaced.text)
            self.plans.add(text)
            self.s.artifacts[key] = Artifact(key, "plan", redact_text(heading)[:150], at, path=path, text=text)

    def published(self, args: dict[str, Any], output: str, at: int) -> None:
        url = next(iter(_ARTIFACT_URL.findall(output)), None) or next(iter(_ARTIFACT_URL.findall(json.dumps(args))), None)
        html = _str(args.get("content"))
        path = _str(args.get("file_path"))
        files = args.get("files")
        if not path and isinstance(files, list):
            named = [f for f in files if isinstance(f, dict) and _str(f.get("path"))]
            page = next((f for f in named if f.get("as") == "index.html"), named[0] if named else {})
            path = _str(page.get("path"))
        title = _str(args.get("title"))
        title = title or page_title(html)
        create = (args.get("container") or {}).get("create") if isinstance(args.get("container"), dict) else None
        if isinstance(create, dict):
            title = title or _str(create.get("name"))
            doc = create.get("doc")
            html = html or (_str(doc.get("markdown")) if isinstance(doc, dict) else "")
        if not (url or path or html):
            return
        key = short_hash("page:" + (url or path or title))
        old = self.s.artifacts.get(key)
        text = redact_text(html_text(html) if "<" in html else html)[:MAX_ARTIFACT]
        self.s.artifacts[key] = Artifact(
            key, "page", redact_text(title)[:150] or (old.title if old else "") or "Untitled artifact", at,
            url=url, path=path or (old.path if old else None), text=text or (old.text if old else ""),
        )


def read_session(lines: Iterable[str]) -> Session:
    reader = _Reader()
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            reader.line(record)
    session = reader.s
    first = next((t.prompt for t in session.turns if t.prompt), "")
    title = reader.custom_title or reader.ai_title or (first.splitlines()[0] if first else "") or "Untitled session"
    session.title = redact_text(" ".join(title.split()))[:150]
    return session


def attach_file(session: Session, path: str, content: str) -> None:
    """The final version of a file Claude created or published, sent beside the transcript."""
    is_html = path.lower().endswith((".html", ".htm"))
    text = redact_text(html_text(content) if is_html else content)[:MAX_ARTIFACT]
    found = [a for a in session.artifacts.values() if a.path == path]
    for artifact in found:
        artifact.text = text or artifact.text
        if artifact.title == "Untitled artifact" and is_html:
            artifact.title = redact_text(page_title(content))[:150] or artifact.title
    if not found and text.strip():
        key = short_hash("file:" + path)
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        session.artifacts[key] = Artifact(key, "plan" if is_plan_path(path) else "file", name[:150], session.ended, path=path, text=text)
