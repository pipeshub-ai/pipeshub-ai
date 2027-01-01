#!/usr/bin/env python3
"""Upload Claude Code sessions to PipesHub. Standard library only, Python 3.9 or newer.

``hook``    called by Claude Code: note the session in the queue, start the uploader, return at once
``upload``  the uploader: one at a time, detached from Claude Code
``import``  queue every session already on this computer
``status`` / ``pause`` / ``resume``

Each upload is the whole session, trimmed and with secrets removed. The server leaves what it already has alone, so a
repeat costs little and a crash loses nothing: the note stays in the queue until the server has answered.

A session the server refuses for good leaves the queue for ``refused/``, and is sent again once a day, when it got smaller,
after ``import``, and after an update of the plugin or a change of the address or token. While the token lacks its scope or
the server has this turned off, the queue waits, and the smallest session in it is sent once an hour to ask.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from redact import redact_text  # noqa: E402

KEPT_TYPES = {"user", "assistant", "ai-title", "custom-title", "pr-link"}
KEPT_FIELDS = (
    "type", "uuid", "timestamp", "cwd", "gitBranch", "isMeta", "isCompactSummary", "aiTitle", "customTitle", "prUrl",
)
#: What these return is the person's files, which the server would not index.
CONTENT_READERS = {"Read", "Grep", "Glob", "LS", "NotebookRead"}
#: The same through a shell: a command that starts with one of these prints a file.
FILE_PRINTERS = {
    "cat", "head", "tail", "less", "more", "bat", "batcat", "nl", "tac", "sed", "awk", "grep", "egrep", "fgrep", "rg", "xxd", "strings",
    "get-content", "gc", "type", "select-string",
}
#: Words before the command itself, with the options of each that take a value: ``sudo -u root cat x``.
SHELL_PREFIXES = {
    "sudo": ("CDghpRrtTUu", {"--user", "--group", "--host", "--prompt", "--chdir", "--chroot", "--close-from", "--other-user", "--role", "--type"}),
    "env": ("uC", {"--unset", "--chdir"}), "nice": ("n", {"--adjustment"}), "time": ("fo", {"--format", "--output"}),
    "timeout": ("sk", {"--signal", "--kill-after"}), "exec": ("a", set()),
    **{word: ("", set()) for word in ("command", "nohup", "do", "then", "else", "if", "while", "!", "{")},
}
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2[ \t]*$", re.DOTALL | re.MULTILINE)
DOCUMENT_SUFFIXES = {".md", ".mdx", ".html", ".htm", ".csv", ".txt"}
SECRET_KEY = re.compile(r"(?i)passw|secret|token|api_?key|credential|authorization")

SETTLE_S = int(os.environ.get("PIPESHUB_SESSIONS_SETTLE_SECONDS") or 60)
#: The PipesHub API takes a JSON body of up to 10 MB.
MAX_BODY = 9_000_000
STRING_LIMITS = (100_000, 20_000, 4_000, 1_000)
MAX_FILE = 300_000
MAX_FILES = 50
LOCK_STALE_S = 1800
ATTEMPTS = 5
#: How long a final refusal counts. The server does not say when an admin raised a limit, so one try a day finds out.
REFUSAL_S = 24 * 3600
#: The same for a missing scope or the feature being off, asked with the smallest session, which is a few kilobytes.
STOPPED_S = 3600
#: Answers to one session that may differ next time; every other 4xx is about the session itself.
PASSING = {407, 408, 409, 425, 429}
TOO_LARGE = "too large for this PipesHub. An admin can raise the limit in Workspace > Labs."
TOO_LARGE_ELSEWHERE = "too large for this PipesHub, or for a proxy in front of it. Ask an admin to raise the upload limit."
TOO_LARGE_HERE = "too large to upload, even with its long texts cut."
RETRY_HINT = "tried again once a day, and when you run /pipeshub-sessions:import"
STOPPED_HINT = "tried again once an hour, and when you run /pipeshub-sessions:import"
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,63}")


class Stop(Exception):
    """Nothing can be uploaded until the person changes something: a wrong token, or the server has this turned off.

    ``final``: PipesHub said which of these it is, and asking at every start of Claude Code would not change it.
    """

    def __init__(self, why: str, *, final: bool = False) -> None:
        super().__init__(why)
        self.final = final


class Refused(Exception):
    """This session will not be taken as it is; the others may be.

    ``judged``: the sessions service itself said so, which it does only with the scope there and the feature on.
    """

    def __init__(self, why: str, *, judged: bool = False) -> None:
        super().__init__(why)
        self.judged = judged


# ---- local state --------------------------------------------------------------------------------


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def plugin_version() -> str:
    return str(read_json(Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json").get("version") or "")


def refusal(why: str, to: str) -> dict:
    return {"error": why, "to": to, "version": plugin_version(), "at": time.time()}


def still_refused(entry: dict, to: str, counts_for: int = REFUSAL_S) -> bool:
    return entry.get("to") == to and entry.get("version") == plugin_version() and 0 <= time.time() - entry["at"] < counts_for


def refusals(data: Path, session: str) -> dict:
    """What was refused of a session: its file or a subagent's, by name."""
    parts = read_json(data / "refused" / f"{session}.json").get("parts")
    return parts if isinstance(parts, dict) else {}


def keep_refusals(data: Path, note: dict, parts: dict) -> None:
    file = data / "refused" / Path(note["transcript"]).with_suffix(".json").name
    if parts:
        write_json(file, {"transcript": note["transcript"], "cwd": note.get("cwd") or "", "parts": parts})
    else:
        with contextlib.suppress(FileNotFoundError):
            file.unlink()


def included(cwd: str, projects: str) -> bool:
    here = os.path.realpath(cwd)
    for entry in (p.strip() for p in projects.split(",")):
        if entry == "*":
            return True
        if entry:
            root = os.path.realpath(os.path.expanduser(entry))
            if here == root or here.startswith(root.rstrip(os.sep) + os.sep):
                return True
    return False


def opened_in(transcript: Path) -> str:
    """The folder the session was opened in. The hook's own ``cwd`` follows Claude's ``cd``, out of or into a chosen project."""
    with transcript.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            with contextlib.suppress(ValueError):
                record = json.loads(line)
                if isinstance(record, dict) and record.get("type") in KEPT_TYPES and record.get("cwd"):
                    return str(record["cwd"])
    return ""


def enqueue(data: Path, transcript: Path, cwd: str, *, wait: bool = True) -> bool:
    if not SESSION_ID.fullmatch(transcript.stem):
        return False
    write_json(data / "queue" / f"{transcript.stem}.json", {
        "transcript": str(transcript), "cwd": cwd, "at": time.time() if wait else 0,
    })
    return True


# ---- what is sent -------------------------------------------------------------------------------


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    return f"{text[:head]}\n… [{len(text) - limit} characters left out] …\n{text[-(limit - head):]}"


def clean(value, limit: int, key: str = ""):  # noqa: ANN001, ANN201
    """Secrets out first, then the cut: a cut through a secret would leave a half no rule knows."""
    if isinstance(value, str):
        return "«REDACTED»" if key and SECRET_KEY.search(key) else clip(redact_text(value), limit)
    if isinstance(value, list):
        return [clean(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: clean(v, limit, k) for k, v in value.items()}
    return value


def _command_itself(words: list[str]) -> list[str]:
    """The words from the command's name on, without ``VAR=x``, ``sudo -u root``, ``timeout 5`` and the like."""
    while words:
        name = re.split(r"[/\\]", words[0])[-1]
        if re.match(r"\w+=", words[0]):
            words = words[1:]
            continue
        if name not in SHELL_PREFIXES:
            break
        letters, long_options = SHELL_PREFIXES[name]
        words = words[1:]
        while words and words[0].startswith("-"):
            option, words = words[0], words[1:]
            if name == "command" and option in ("-v", "-V"):
                return []  # says where a command is, and runs nothing
            if option == "--":
                break
            # In ``-nu root`` the value is the next word, in ``-uroot`` it is the rest of this one.
            takes_value = next((i for i, c in enumerate(option) if i and c in letters), None)
            if option in long_options or (not option.startswith("--") and takes_value == len(option) - 1):
                words = words[1:]
        if name == "timeout":
            words = words[1:]
    return words


def _prints_a_file(words: list[str]) -> bool:
    """Whether one simple command (no pipe, no ``&&``) shows a file's text."""
    words = _command_itself(words)
    if not words or re.split(r"[/\\]", words[0])[-1].lower() not in FILE_PRINTERS:
        return False
    if words[0] == "sed" and any(w.startswith(("-i", "--in-place")) for w in words):
        return False
    # Into a file, or from a here-document: neither shows a file. ``2>`` only moves the errors.
    return not any(w.startswith("<<") or (w.startswith(">") and words[i - 1] != "2") for i, w in enumerate(words))


def shows_a_file(command: str) -> bool:
    """Whether a shell command's output holds the contents of a file, as far as its text tells.

    Only what starts a pipeline counts: ``npm test | tail`` shows test output. A file read by a script, or on another
    machine (``ssh``, ``docker exec``), is not recognised.
    """
    command = re.sub(r"^\s*#.*$", "", HEREDOC.sub(r"<<\2 \3", command), flags=re.MULTILINE).replace("\\\n", " ")
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        tokens = list(lexer)
    except ValueError:  # an unclosed quote: judged by the first word of each piece
        return any(_prints_a_file(piece.split()) for piece in re.split(r"[\n;&|(]+", command))
    words: list[str] = []
    piped = False
    for token in [*tokens, ";"]:
        if set(token) <= set("();|&\n"):
            if not piped and _prints_a_file(words):
                return True
            # ``$(cat x)`` feeds another command, so it is passed over like the right side of a pipe.
            piped = token == "|" or token == "|&" or (token == "(" and bool(words) and words[-1].endswith("$"))
            words = []
        else:
            words.append(token)
    return False


class Transcript:
    """The lines of a session file that the server reads, without thinking, images, system prompts or file contents."""

    def __init__(self, path: Path) -> None:
        self.records: list[dict] = []
        self.cwd = ""
        self.documents: list[str] = []
        hidden: dict[str, bool] = {}  # call id: whether its error may be sent
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if not line.endswith("\n"):
                    break  # Claude Code is still writing it; the next upload has it
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("type") in KEPT_TYPES:
                    self._keep(record, hidden)

    def _keep(self, record: dict, hidden: dict[str, bool]) -> None:
        kept = {k: record[k] for k in KEPT_FIELDS if record.get(k)}
        self.cwd = self.cwd or str(record.get("cwd") or "")
        message = record.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                content = [b for b in (self._block(b, hidden) for b in content if isinstance(b, dict)) if b]
            kept["message"] = {"model": message.get("model"), "content": content}
        self.records.append(kept)

    def _block(self, block: dict, hidden: dict[str, bool]) -> dict | None:
        kind = block.get("type")
        if kind == "text":
            return {"type": "text", "text": block.get("text")}
        if kind == "tool_use":
            name, args = str(block.get("name")), block.get("input")
            args = args if isinstance(args, dict) else {}
            if name in CONTENT_READERS:
                hidden[str(block.get("id"))] = True
            elif name in ("Bash", "PowerShell") and shows_a_file(str(args.get("command") or "")):
                hidden[str(block.get("id"))] = False  # a failed command may have printed the file first
            self._note_documents(name, args)
            return {"type": "tool_use", "id": block.get("id"), "name": name, "input": args}
        if kind == "tool_result":
            failed = block.get("is_error") is True
            content = block.get("content")
            error_kept = hidden.get(str(block.get("tool_use_id")))
            if error_kept is not None and not (failed and error_kept):
                content = ""
            elif isinstance(content, list):
                content = [{"type": "text", "text": b.get("text")} for b in content if isinstance(b, dict) and b.get("type") == "text"]
            return {"type": "tool_result", "tool_use_id": block.get("tool_use_id"), "is_error": failed, "content": content}
        return None

    def _note_documents(self, name: str, args: dict) -> None:
        paths = []
        if name == "Write" or name == "Artifact" or name.endswith("__publish_files"):
            paths.append(args.get("file_path"))
            files = args.get("files")
            paths += [f.get("path") for f in files if isinstance(f, dict)] if isinstance(files, list) else []
        for path in paths:
            if isinstance(path, str) and Path(path).suffix.lower() in DOCUMENT_SUFFIXES and path not in self.documents:
                self.documents.append(path)

    def files(self) -> list[dict]:
        out = []
        for name in self.documents[-MAX_FILES:]:
            path = Path(name)
            with contextlib.suppress(OSError, UnicodeDecodeError):
                if path.is_absolute() and path.is_file() and path.stat().st_size <= MAX_FILE:
                    out.append({"path": name, "content": redact_text(path.read_text(encoding="utf-8"))})
        return out


def repository(cwd: str) -> str:
    try:
        url = subprocess.run(
            ["git", "-C", cwd, "config", "--get", "remote.origin.url"], capture_output=True, text=True, timeout=5, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return re.sub(r"^(\w+://)[^/@]*@", r"\1", url)[:500]


def build_body(path: Path, cwd: str, agent: tuple[str, str] | None = None) -> bytes | None:
    transcript = Transcript(path)
    if not any("message" in r for r in transcript.records):
        return None
    cwd = transcript.cwd or cwd
    upload = {"project": os.path.basename(cwd.rstrip("/\\"))[:300], "repo": repository(cwd)}
    if agent:
        upload.update(agentId=agent[0], agentName=redact_text(agent[1])[:300])
    files = transcript.files()
    for limit in STRING_LIMITS:
        lines = "\n".join(json.dumps(clean(r, limit), ensure_ascii=False) for r in transcript.records)
        for attached in ([files, []] if files else [[]]):
            body = json.dumps({**upload, "transcript": lines, "files": attached}, ensure_ascii=False).encode("utf-8", "replace")
            if len(body) <= MAX_BODY:
                return body
    raise Refused(TOO_LARGE_HERE)


def session_parts(path: Path) -> list[tuple[Path, tuple[str, str] | None]]:
    """The session's file, then each subagent's."""
    parts: list[tuple[Path, tuple[str, str] | None]] = [(path, None)]
    for sub in sorted((path.with_suffix("") / "subagents").glob("agent-*.jsonl")):
        agent_id = sub.stem[len("agent-"):]
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", agent_id):
            meta = read_json(sub.with_name(f"{sub.stem}.meta.json"))
            parts.append((sub, (agent_id, str(meta.get("description") or meta.get("agentType") or "subagent"))))
    return parts


# ---- the uploader -------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):  # noqa: ANN002, ANN201
        return None  # a redirect would carry the token to another address


def problem_of(answer: urllib.error.HTTPError) -> dict | None:
    """PipesHub's own account of a refusal, or None when something else answered, such as a proxy."""
    with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
        error = json.loads(answer.read(100_000)).get("error")
        return error if isinstance(error, dict) else None
    return None


#: The refusals of every session that a person can do something about, by how PipesHub's message starts: they have no reason code.
STOPS = {
    (403, "Insufficient scope"): "the token may not upload: set one with the kb:upload scope",
    (403, "This connected app is limited to some of your sources"): "the token is limited to some sources: set one without that limit",
    (404, "Coding session search is not turned on"): "coding session search is not turned on for this PipesHub: an admin can do that in Workspace > Labs",
}


def stop_for(answer: urllib.error.HTTPError) -> Stop:
    """What a 401, 403, 404 or 424 means for the whole queue. One that is not known is tried again at the next start."""
    if answer.code == 401:
        return Stop("PipesHub did not accept the token")
    if answer.code == 424:
        return Stop("PipesHub is not fully set up yet")
    problem = problem_of(answer) or {}
    for (code, start), why in STOPS.items():
        if answer.code == code and str(problem.get("message") or "").startswith(start):
            return Stop(why, final=True)
    reason = str(problem.get("reasonCode") or "")
    known = f", {reason}" if re.fullmatch(r"[A-Za-z_]{1,64}", reason) else ""
    return Stop(f"the upload was refused (answer {answer.code}{known}), by PipesHub or by something in front of it")


def put(url: str, token: str, body: bytes) -> dict:
    opener = urllib.request.build_opener(_NoRedirect)
    for attempt in range(ATTEMPTS):
        request = urllib.request.Request(url, data=body, method="PUT", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "pipeshub-sessions",
        })
        try:
            with opener.open(request, timeout=200) as answer:
                return json.loads(answer.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 424):
                raise stop_for(e) from None
            if 400 <= e.code < 500 and e.code not in PASSING:
                reason = (problem_of(e) or {}).get("reasonCode")
                judged = bool(reason) and reason != "body_too_large"  # that one is the gateway's, before it looks at the token
                if e.code == 413:
                    raise Refused(TOO_LARGE if reason == "SESSION_TOO_LARGE" else TOO_LARGE_ELSEWHERE, judged=judged) from None
                if reason != "CLIENT_DISCONNECTED":
                    raise Refused(
                        f"not accepted by this PipesHub (answer {e.code}). An update of the plugin or of PipesHub may help.", judged=judged,
                    ) from None
            if e.code not in (408, 429, 500, 502, 503, 504) or attempt == ATTEMPTS - 1:
                raise ValueError(f"PipesHub answered {e.code}") from None
            wait = e.headers.get("Retry-After") or ""
            time.sleep(min(60, int(wait) if wait.isdigit() else 2 ** attempt))
        except (urllib.error.URLError, OSError, ValueError):
            if attempt == ATTEMPTS - 1:
                raise ValueError("PipesHub could not be reached") from None
            time.sleep(2 ** attempt)
    raise ValueError("PipesHub could not be reached")


def receiver(server: str, token: str) -> str:
    """Another server, or another person's token, has none of what was sent before, and may take what was refused."""
    return hashlib.sha256(f"{server}\n{token}".encode()).hexdigest()[:16]


def size_to_send(data: Path, note: dict, to: str) -> int:
    """The size of the file that would be sent first for this session, or 0."""
    path = Path(note["transcript"])
    sent = read_json(data / "sent" / f"{path.stem}.json")
    with contextlib.suppress(OSError):
        for part, _ in session_parts(path):
            stat = part.stat()
            if sent.get("to") != to or sent.get(part.name) != [stat.st_size, stat.st_mtime_ns]:
                return stat.st_size
    return 0


def upload_session(data: Path, note: dict, server: str, token: str) -> bool:
    """Send what is new of a session. Whether the server took or judged anything."""
    path = Path(note["transcript"])
    took = False
    if not path.is_file():
        keep_refusals(data, note, {})
        return took
    sent_file = data / "sent" / f"{path.stem}.json"
    sent = read_json(sent_file)
    to = receiver(server, token)
    if sent.get("to") != to:
        sent = {"to": to}
    parts = session_parts(path)
    names = {part.name for part, _ in parts}
    refused = {name: entry for name, entry in refusals(data, path.stem).items() if name in names}
    for part, agent in parts:
        stat = part.stat()
        mark = [stat.st_size, stat.st_mtime_ns]
        if sent.get(part.name) == mark:
            continue
        before = refused.get(part.name)
        size = MAX_BODY + 1  # of a body that could not be made: any other is smaller
        try:
            body = build_body(part, note.get("cwd") or "", agent)
            if body is not None:
                size = len(body)
                # A session grows with every turn, so only a smaller body is worth another try.
                if before and still_refused(before, to) and size >= before["size"]:
                    if agent is None:
                        return took
                    continue
                answer = put(f"{server}/api/v1/coding-sessions/{path.stem}", token, body)
                took = True
                if answer.get("deleted") and agent is None:
                    keep_refusals(data, note, {})
                    return took  # deleted in PipesHub: its subagents are not sent either
        except Refused as e:
            took = took or e.judged
            entry = {**refusal(str(e), to), "size": size}
            if agent is None:  # its subagents alone would look like the whole session
                keep_refusals(data, note, {part.name: entry})
                return took
            refused[part.name] = entry
            keep_refusals(data, note, refused)
            continue
        sent[part.name] = mark
        write_json(sent_file, sent)
        refused.pop(part.name, None)
        keep_refusals(data, note, refused)
    keep_refusals(data, note, refused)
    return took


@contextlib.contextmanager
def only_one(data: Path):  # noqa: ANN201
    lock = data / "upload.lock"
    data.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
            lock.unlink()
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        yield None
        return
    try:
        yield lock
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


def drain(data: Path, server: str, token: str, projects: str, lock: Path) -> None:
    to = receiver(server, token)
    last = read_json(data / "last_error.json")
    asking = "to" in last  # whether the scope is there, or the feature on, by now
    if asking and still_refused(last, to, STOPPED_S):
        return
    for path in (data / "refused").glob("*.json"):
        note = read_json(path)
        due = not all(still_refused(entry, to) for entry in refusals(data, path.stem).values())
        if due and note.get("transcript") and not (data / "queue" / path.name).exists():
            enqueue(data, Path(note["transcript"]), note["cwd"], wait=False)
    failed: set[str] = set()
    while not (data / "paused").exists():
        notes = [(p, n) for p in sorted((data / "queue").glob("*.json")) if p.name not in failed and (n := read_json(p)).get("transcript")]
        if not notes:
            return
        os.utime(lock)
        path, note = min(notes, key=lambda item: item[1].get("at") or 0)
        settled = [item for item in notes if (item[1].get("at") or 0) + SETTLE_S <= time.time()]
        if asking and settled:
            path, note = min(settled, key=lambda item: size_to_send(data, item[1], to))
        # Each turn renews the note, so a session is sent once it has been quiet for a while, not after every reply.
        if not included(str(note.get("cwd") or ""), projects):
            path.unlink()  # the person took this project out after the session was queued
            keep_refusals(data, note, {})
            continue
        quiet_in = float(note.get("at") or 0) + SETTLE_S - time.time()
        if quiet_in > 0:
            time.sleep(min(quiet_in, 30))
            continue
        try:
            if upload_session(data, note, server, token):
                asking = False
        except Stop as e:
            write_json(data / "last_error.json", refusal(str(e), to) if e.final else {"error": str(e), "at": time.time()})
            return
        except (ValueError, OSError) as e:
            failed.add(path.name)  # stays queued: the next session start tries again
            write_json(data / "last_error.json", {"error": str(e) if isinstance(e, ValueError) else type(e).__name__, "at": time.time()})
            continue
        if read_json(path) == note:  # else the session went on while it was sent
            path.unlink()
        if not asking:
            with contextlib.suppress(OSError):
                (data / "last_error.json").unlink()


def upload(data: Path, server: str, token: str, projects: str) -> None:
    with only_one(data) as lock:
        if lock is not None:
            drain(data, server, token, projects, lock)


def address_problem(server: str) -> str:
    """Why nothing may be sent to this address, or ""."""
    try:
        url = urllib.parse.urlsplit(server)
        host = url.hostname or ""
    except ValueError:
        return "the PipesHub address is not valid"
    if not host or url.scheme not in ("https", "http"):
        return "the PipesHub address or token is not set"
    if url.scheme == "https" or host == "localhost":
        return ""
    with contextlib.suppress(ValueError):
        if ipaddress.ip_address(host).is_loopback:
            return ""
    return "the PipesHub address must start with https:// (http:// is only for a PipesHub on this computer)"


# ---- commands -----------------------------------------------------------------------------------


def start_uploader() -> None:
    detached = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "upload"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True, **detached,
    )


def hook(data: Path) -> None:
    event = json.load(sys.stdin)
    if (data / "paused").exists():
        return
    projects = os.environ.get("CLAUDE_PLUGIN_OPTION_PROJECTS", "")
    transcript = event.get("transcript_path")
    if event.get("hook_event_name") != "SessionStart" and transcript:
        cwd = opened_in(Path(transcript))
        if cwd and included(cwd, projects):
            enqueue(data, Path(transcript), cwd)
    if any(any((data / folder).glob("*.json")) for folder in ("queue", "refused")):
        start_uploader()


def import_all(data: Path, projects: str) -> int:
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    count = 0
    for path in sorted(root.glob("*/*.jsonl")):
        with contextlib.suppress(OSError):
            cwd = opened_in(path)
            if cwd and included(cwd, projects) and enqueue(data, path, cwd, wait=False):
                keep_refusals(data, {"transcript": str(path)}, {})  # the person asks for another try
                count += 1
    last = read_json(data / "last_error.json")
    if count and "to" in last:
        write_json(data / "last_error.json", {**last, "at": 0})  # asks again now, still with the smallest session
    return count


def status(data: Path) -> str:
    waiting = len(list((data / "queue").glob("*.json")))
    lines = [f"Uploaded sessions: {len(list((data / 'sent').glob('*.json')))}", f"Waiting: {waiting}"]
    if (data / "paused").exists():
        lines.append("Paused: nothing is uploaded until you resume")
    last = read_json(data / "last_error.json")
    if last.get("error"):
        lines.append(f"Last problem: {last['error']}" + (f" ({STOPPED_HINT})" if "to" in last else ""))
    refused: dict[str, list[str]] = {}
    for path in sorted((data / "refused").glob("*.json")):
        for name, entry in refusals(data, path.stem).items():
            refused.setdefault(entry["error"], []).append(path.stem if name == f"{path.stem}.jsonl" else f"a subagent of {path.stem}")
    for why, which in refused.items():
        more = f" and {len(which) - 3} more" if len(which) > 3 else ""
        lines.append(f"Not uploaded: {', '.join(which[:3])}{more}: {why}")
    if refused:
        lines.append(f"What was not uploaded is {RETRY_HINT}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["hook", "upload", "import", "status", "pause", "resume"])
    parser.add_argument("--data", default=os.environ.get("CLAUDE_PLUGIN_DATA"))
    parser.add_argument("--projects", default="")
    args = parser.parse_args()
    if not args.data:
        parser.error("--data is required outside a hook")
    data = Path(args.data)
    if args.command == "hook":
        with contextlib.suppress(Exception):  # a problem here must never show up in someone's session
            hook(data)
    elif args.command == "upload":
        server = os.environ.get("CLAUDE_PLUGIN_OPTION_SERVER_URL", "").strip().rstrip("/")
        token = os.environ.get("CLAUDE_PLUGIN_OPTION_API_TOKEN", "").strip()
        problem = address_problem(server) if token else "the PipesHub address or token is not set"
        if problem:
            write_json(data / "last_error.json", {"error": problem, "at": time.time()})
        else:
            upload(data, server, token, os.environ.get("CLAUDE_PLUGIN_OPTION_PROJECTS", ""))
    elif args.command == "import":
        if not args.projects.strip():
            print("No projects are chosen, so nothing was queued. Set them with: claude plugin configure pipeshub-sessions")
        else:
            print(f"Queued {import_all(data, args.projects)} sessions")
    elif args.command == "status":
        print(status(data))
    elif args.command == "pause":
        data.mkdir(parents=True, exist_ok=True)
        (data / "paused").touch()
        print("Paused")
    else:
        with contextlib.suppress(FileNotFoundError):
            (data / "paused").unlink()
        print("Resumed")


if __name__ == "__main__":
    main()
