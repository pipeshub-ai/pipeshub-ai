"""Reads container logs into event classes, without keeping the lines.

Input is `docker logs --timestamps`, stdout and stderr as separate streams: each
line is `(docker_time, text)`. The container's own timestamps are never read, so
zone-less Python local time and Node's UTC need no reconciling.

What a line can be, after ANSI is stripped:
  * a **header**: Python text, JSON (`LOG_FORMAT=json`), Node text, a
    `process_monitor.sh` line, uvicorn's `ERROR:` prefix, or `[ERROR]`;
  * a **block line**: part of `Traceback (most recent call last):` through its
    exception line and whatever follows until the next header;
  * a **continuation** of the header before it (a second message line, Node's
    `metadata:` / `stack:` body);
  * a **fatal line** (`Killed`, `Segmentation fault`, ...), its own ERROR event;
  * **unparsed**: anything else, counted per service with exemplars.

A traceback attaches to the header before it only when no other header sits
between them and its first docker timestamp is within `ATTACH_WINDOW_S` of the
header's (a record and its traceback are one write). Otherwise it is a `bare`
ERROR event. A header that arrives before a block's exception line ends it; the
rest of that interleaved block is `unparsed`, not a new event.

Per class only counts per minute and the first and last few exemplars are kept:
raw INFO/DEBUG lines are never stored.
"""

from __future__ import annotations

import calendar
import json
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

ATTACH_WINDOW_S = 1.0
EXEMPLARS = 3
UNPARSED_EXEMPLARS = 5
MAX_EVENT_LINES = 40
MAX_LINE_CHARS = 400
CLASS_CAP_PER_GROUP = 500
CLASS_CAP_TOTAL = 5000

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LEVEL_ALIAS = {"WARN": "WARNING", "FATAL": "CRITICAL"}
_ORDER = {name: i for i, name in enumerate(LEVELS)}

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TEXT_HEADER = re.compile(
    r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d[,.]\d+Z?) - (\S+) - (DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL) - (.*)$"
)
TEXT_REST = re.compile(r"^(?:\[req:[^\]]*\] )?(?:\[[^\]\s]*:\d+\])?\s*-\s(.*)$")
PM_HEADER = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] (?:(WARNING|ERROR|CRITICAL|FATAL): )?(.*)$")
UVICORN_HEADER = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL):\s+(.*)$")
BRACKET_HEADER = re.compile(r"^\[(DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL|FATAL)\]\s*(.*)$")
# Words a dying process or its shell prints. Anchored to the whole line: a message that merely quotes them
# ("Aborted by user" in an INFO line) is not a death. bash and CPython never print a bare `Killed`: bash
# prefixes `<script>: line N: PID`, CPython prints `Fatal Python error:`, and Node ends a crash with its version.
FATAL_LINE = re.compile(
    r"^(Killed|Segmentation fault.*|FATAL ERROR:.*|Aborted( \(core dumped\))?|panic:.*|Fatal Python error:.*"
    r"|Node\.js v\d+\.\d+.*|.*: line \d+: +\d+ +(Killed|Segmentation fault|Aborted|Bus error|Illegal instruction)\b.*)$"
)
# bash's note that a child ended on SIGTERM: an ordinary stop, recognised so it is not counted as unknown
TERMINATED_LINE = re.compile(r"^(Terminated|.*: line \d+: +\d+ +Terminated\b.*)$")
MEMORY_ERROR_LINE = re.compile(r"^MemoryError\b.*$")
NODE_EXC = re.compile(r"^\[?([\w.]*(?:Error|Exception|Rejection))\b")
TB_START = "Traceback (most recent call last):"
TB_RE = re.compile(r"^(\s*[+|\-]*\s*)(Exception Group )?Traceback \(most recent call last\):\s*$")
GROUP_EXC = re.compile(r"^[\s|+\-]*([A-Za-z_][\w.]*(?:Group|Error|Exception))\b[^\n]*$")
LEVELISH = re.compile(r"^(ERROR|WARN(?:ING)?|CRITICAL|FATAL|INFO|DEBUG)\b[\s:\[]")
MAX_CONTINUATION = 20
CONNECTORS = (
    "The above exception was the direct cause of the following exception:",
    "During handling of the above exception, another exception occurred:",
)
FRAME = re.compile(r'^\s+File "([^"]+)", line \d+, in (.+)$')
EXC_TYPE = re.compile(r"^([A-Za-z_][\w.]*)(?::|$)")

_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX = re.compile(r"\b(?:0x[0-9a-fA-F]+|[0-9a-fA-F]{8,})\b")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'')
_PATH = re.compile(r"(?:/[\w.\-@]+){2,}/?")
_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")


def normalise(text: str) -> str:
    """Replace what varies between occurrences of one message."""
    text = _QUOTED.sub("<q>", text)
    text = _UUID.sub("<uuid>", text)
    text = _HEX.sub("<hex>", text)
    text = _PATH.sub("<path>", text)
    return _NUM.sub("<n>", text)


def parse_fields(text: str) -> dict:
    """`key=value` pairs after ` | `. A value is bare, or a JSON string, which may
    itself contain `key=value` text that must not be read as a field."""
    out: dict = {}
    decoder = json.JSONDecoder()
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] == " ":
            i += 1
        j = i
        while j < n and text[j] not in "= ":
            j += 1
        if j >= n or text[j] != "=":
            i = text.find(" ", j) + 1 or n
            continue
        key = text[i:j]
        j += 1
        if j < n and text[j] == '"':
            try:
                value, end = decoder.raw_decode(text, j)
            except ValueError:
                end = text.find(" ", j)
                end = n if end < 0 else end
                value = text[j:end]
            j = end
        else:
            end = text.find(" ", j)
            end = n if end < 0 else end
            value, j = text[j:end], end
        out.setdefault(key, str(value))
        i = j
    return out


def parse_docker_line(raw: str) -> Optional[tuple]:
    """`2026-12-12T10:00:00.123456789Z text` -> (epoch nanoseconds as an int, text), or None.

    Nanoseconds stay an integer: a float epoch cannot tell lines 100 ns apart.
    """
    if len(raw) < 21 or raw[4] != "-" or raw[10] != "T":
        return None
    space = raw.find(" ")
    stamp = raw[:space] if space > 0 else raw
    text = raw[space + 1 :] if space > 0 else ""
    try:
        base = calendar.timegm(
            (
                int(stamp[0:4]),
                int(stamp[5:7]),
                int(stamp[8:10]),
                int(stamp[11:13]),
                int(stamp[14:16]),
                int(stamp[17:19]),
            )
        )
        frac = stamp[20:-1] if stamp.endswith("Z") and len(stamp) > 20 else ""
        if frac and not frac.isdigit():
            return None
        return base * 1_000_000_000 + int((frac + "000000000")[:9] or 0), text
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Allow rules
# --------------------------------------------------------------------------

KEY_FIELDS = ("service", "level", "name", "error_class", "error_type", "frame", "message")


@dataclass
class AllowRule:
    """Allows known classes. Binds to the structured class key, never to the raw
    line, so allowing one event cannot hide a new bug that shares its words."""

    match: dict
    reason: str
    max_classes: int = 3
    _compiled: dict = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not self.reason or not self.reason.strip():
            raise ValueError("an AllowRule needs a reason")
        if not self.match:
            raise ValueError("an AllowRule needs at least one field to match")
        for key, value in self.match.items():
            if key not in KEY_FIELDS:
                raise ValueError(f"unknown match field {key!r}; use one of {KEY_FIELDS}")
            if isinstance(value, str) and value.startswith("re:"):
                self._compiled[key] = re.compile(value[3:])

    def matches(self, key: dict) -> bool:
        for name, want in self.match.items():
            have = key.get(name, "")
            pattern = self._compiled.get(name)
            if pattern is not None:
                if not pattern.fullmatch(have):
                    return False
            elif have != want:
                return False
        return True


# --------------------------------------------------------------------------
# The class table
# --------------------------------------------------------------------------


def class_id(key: dict) -> str:
    """One id per distinct key: JSON of the fields, so a `|` inside a field cannot make two keys one."""
    return json.dumps([key[f] for f in KEY_FIELDS], separators=(",", ":"))


class ClassTable:
    """Counts of event classes, capped per (service, level, event) and overall.
    Thread-safe: one table is shared by every container's scanners."""

    def __init__(self, per_group: int = CLASS_CAP_PER_GROUP, total: int = CLASS_CAP_TOTAL) -> None:
        self.per_group = per_group
        self.total = total
        self.classes: dict = {}
        self._group_size: dict = {}
        self.overflow: dict = {}  # "service|level" -> count
        self.levels: dict = {}  # service -> level -> count (every header)
        self.lines: dict = {}
        self.unparsed: dict = {}
        self.unparsed_examples: dict = {}
        self._lock = threading.Lock()

    def count_level(self, service: str, level: str) -> None:
        with self._lock:
            per = self.levels.setdefault(service, {})
            per[level] = per.get(level, 0) + 1

    def count_line(self, service: str) -> None:
        with self._lock:
            self.lines[service] = self.lines.get(service, 0) + 1

    def add_unparsed(self, service: str, text: str) -> None:
        with self._lock:
            self.unparsed[service] = self.unparsed.get(service, 0) + 1
            ex = self.unparsed_examples.setdefault(service, [])
            if len(ex) < UNPARSED_EXEMPLARS:
                ex.append(text[:MAX_LINE_CHARS])

    def add(self, key: dict, ts: float, kind: str, stream: str, raw: list) -> None:
        cid = class_id(key)
        minute = int(ts // 60)
        with self._lock:
            self.levels.setdefault(key["service"], {})
            self.levels[key["service"]][key["level"]] = self.levels[key["service"]].get(key["level"], 0) + 1
            cls = self.classes.get(cid)
            if cls is None:
                group = (key["service"], key["level"], key["name"])
                if len(self.classes) >= self.total or self._group_size.get(group, 0) >= self.per_group:
                    ov = f"{key['service']}|{key['level']}"
                    self.overflow[ov] = self.overflow.get(ov, 0) + 1
                    return
                self._group_size[group] = self._group_size.get(group, 0) + 1
                cls = self.classes[cid] = {
                    "key": dict(key),
                    "kind": kind,
                    "stream": stream,
                    "count": 0,
                    "minutes": {},
                    "first": [],
                    "last": deque(maxlen=EXEMPLARS),
                }
            cls["count"] += 1
            cls["minutes"][minute] = cls["minutes"].get(minute, 0) + 1
            text = "\n".join(x[:MAX_LINE_CHARS] for x in raw[:MAX_EVENT_LINES])
            if len(cls["first"]) < EXEMPLARS:
                cls["first"].append(text)
            else:
                cls["last"].append(text)

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "classes": {cid: {**c, "last": list(c["last"])} for cid, c in self.classes.items()},
                "overflow": dict(self.overflow),
                "levels": {s: dict(v) for s, v in self.levels.items()},
                "lines": dict(self.lines),
                "unparsed": dict(self.unparsed),
                "unparsed_examples": {s: list(v) for s, v in self.unparsed_examples.items()},
            }

    @classmethod
    def from_dict(cls, data: dict) -> "ClassTable":
        table = cls()
        table.classes = {
            cid: {**c, "last": deque(c.get("last", []), maxlen=EXEMPLARS)} for cid, c in data.get("classes", {}).items()
        }
        table.overflow = dict(data.get("overflow", {}))
        table.levels = {s: dict(v) for s, v in data.get("levels", {}).items()}
        table.lines = dict(data.get("lines", {}))
        table.unparsed = dict(data.get("unparsed", {}))
        table.unparsed_examples = {s: list(v) for s, v in data.get("unparsed_examples", {}).items()}
        return table


@dataclass
class RuleReport:
    unknown: list  # class ids at ERROR or above that no rule allows
    warn_classes: int
    allowed: int
    per_rule: list  # [{reason, match, hits, classes, unused, too_broad}]


def evaluate(table: ClassTable, rules: list) -> RuleReport:
    stats = [{"reason": r.reason, "match": r.match, "hits": 0, "classes": 0} for r in rules]
    unknown, warn, allowed = [], 0, 0
    for cid, cls in table.classes.items():
        key = cls["key"]
        hit = False
        for rule, st in zip(rules, stats, strict=True):
            if rule.matches(key):
                st["hits"] += cls["count"]
                st["classes"] += 1
                hit = True
        if hit:
            allowed += 1
        elif key["level"] in ("ERROR", "CRITICAL"):
            unknown.append(cid)
        elif key["level"] == "WARNING":
            warn += 1
    for rule, st in zip(rules, stats, strict=True):
        st["unused"] = st["hits"] == 0
        st["too_broad"] = st["classes"] > rule.max_classes
    return RuleReport(unknown, warn, allowed, stats)


# --------------------------------------------------------------------------
# The scanner
# --------------------------------------------------------------------------


def _from_stack(stack) -> Optional[dict]:
    """A JSON record's `stack` text -> its exception line and frames, as the text format would print them."""
    if not isinstance(stack, str) or TB_START not in stack:
        return None
    lines = [ln for ln in stack.splitlines() if ln.strip()]
    frames = [(m.group(1), m.group(2)) for m in (FRAME.match(ln) for ln in lines) if m]
    exc = ""
    for ln in reversed(lines):
        if ln[0] not in " \t" and ln not in CONNECTORS and not ln.startswith(TB_START):
            exc = ln
            break
    return {"exc_line": exc, "frames": frames}


@dataclass
class _Pending:
    level: str
    ts: float
    logger: str
    message: str
    raw: list
    kind: str = "header"
    has_block: bool = False
    group: bool = False
    cont: int = 0
    frames: list = field(default_factory=list)
    exc_line: str = ""


class _StreamState:
    def __init__(self) -> None:
        self.pending: Optional[_Pending] = None
        self.in_block = False
        self.block_complete = False
        self.orphan = False
        self.after_connector = False
        self.last_exc = ""


class LogScanner:
    """One per service. `feed` is called from one thread per stream."""

    def __init__(
        self, service: str, table: ClassTable, *, classified: bool = True, attach_window_s: float = ATTACH_WINDOW_S
    ) -> None:
        self.service = service
        self.table = table
        self.classified = classified
        self.attach_window_s = attach_window_s
        self._streams: dict = {}

    # -- header recognition ------------------------------------------------

    @staticmethod
    def header(line: str):
        """(level, logger, message, extra) when `line` is a header, else None. `extra` carries what a JSON
        record's `stack` field says (exception line, frames), which text records print on following lines."""
        c = line[:1]
        if c == "2":
            m = TEXT_HEADER.match(line)
            if m:
                rest = TEXT_REST.match(m.group(4))
                level = m.group(3)
                return _LEVEL_ALIAS.get(level, level), m.group(2), rest.group(1) if rest else m.group(4), None
            return None
        if c == "{":
            line = line.rstrip()
            if not line.endswith("}"):
                return None
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                return None
            if isinstance(obj, dict) and isinstance(obj.get("level"), str):
                level = obj["level"].upper()
                level = _LEVEL_ALIAS.get(level, level)
                if level in _ORDER and ("message" in obj or "msg" in obj):
                    msg = str(obj.get("message", obj.get("msg", "")))
                    skip = ("timestamp", "level", "logger", "message", "filename", "line", "request_id", "stack")
                    tail = " ".join(f"{k}={json.dumps(str(v))}" for k, v in obj.items() if k not in skip)
                    extra = _from_stack(obj.get("stack"))
                    return (
                        level,
                        str(obj.get("logger", obj.get("service", ""))),
                        msg + (" | " + tail if tail else ""),
                        extra,
                    )
            return None
        if c == "[":
            m = PM_HEADER.match(line)
            if m:
                level = m.group(2) or "INFO"
                return _LEVEL_ALIAS.get(level, level), "process_monitor", m.group(3), None
            m = BRACKET_HEADER.match(line)
            if m:
                return _LEVEL_ALIAS.get(m.group(1), m.group(1)), "", m.group(2), None
            return None
        if c in "DIWEC":
            m = UVICORN_HEADER.match(line)
            if m:
                return m.group(1), "uvicorn", m.group(2), None
        return None

    # -- feeding -------------------------------------------------------------

    def feed(self, stream: str, ts: float, line: str) -> None:
        table = self.table
        table.count_line(self.service)
        if "\x1b" in line:
            line = ANSI.sub("", line)
        if not self.classified:
            table.add_unparsed(self.service, line)
            return
        st = self._streams.get(stream)
        if st is None:
            st = self._streams[stream] = _StreamState()
        head = self.header(line)
        if head is not None:
            interrupted = st.in_block and not st.block_complete
            self._finalize(st, stream)
            st.in_block = False
            st.orphan = interrupted
            level, logger, message, extra = head
            p = _Pending(level, ts, logger, message, [line] if _ORDER[level] >= 2 else [])
            if extra:
                p.exc_line, p.frames, p.has_block = extra["exc_line"], extra["frames"], True
            st.pending = p
            return
        if not line.strip():
            return
        tb = TB_RE.match(line)
        if tb and st.in_block and st.after_connector:
            st.after_connector = False  # the second half of a chained traceback
            if len(st.pending.raw) < MAX_EVENT_LINES:
                st.pending.raw.append(line)
            return
        if tb:
            p = st.pending
            group = bool(tb.group(2)) or bool(tb.group(1).strip())
            if (
                p is not None
                and p.kind == "header"
                and not p.has_block
                and not st.orphan
                and abs(ts - p.ts) <= self.attach_window_s
            ):
                p.has_block = True
                p.group = group
                p.raw.append(line)
            else:
                self._finalize(st, stream)
                st.pending = _Pending("ERROR", ts, "", "", [line], kind="bare", has_block=True, group=group)
                st.orphan = False
            st.in_block, st.block_complete = True, False
            return
        if st.in_block:
            p = st.pending
            expecting = not st.block_complete
            if line in CONNECTORS:
                st.block_complete, st.after_connector = False, True
                self._add(p, line)
                return
            if line == '"""':  # the close of a process pool's `_RemoteTraceback` text, which is part of the block
                self._add(p, line)
                return
            indented = line[0] in " \t|+"
            if expecting and not indented and not FATAL_LINE.match(line):
                p.exc_line = line  # the exception line: the first unindented line after the frames
                st.block_complete = True
                self._add(p, line)
                return
            if indented and (expecting or p.group):
                m = FRAME.match(line)
                if m:
                    p.frames.append((m.group(1), m.group(2)))
                elif p.group and not p.exc_line:
                    g = GROUP_EXC.match(line)
                    if g:
                        p.exc_line = line.strip(" |+-")
                        st.block_complete = True
                self._add(p, line)
                return
            if indented:
                self._add(p, line)
                return
            # An unindented line the block's grammar does not allow ends it; the line is read as itself.
            st.in_block = False
        if FATAL_LINE.match(line) or MEMORY_ERROR_LINE.match(line):
            self._finalize(st, stream)
            p = _Pending("ERROR", ts, "", line, [line], kind="bare")
            if line.startswith("Node.js v") and st.last_exc:
                p.message = st.last_exc
                p.exc_line = st.last_exc
            st.pending = p
            st.orphan = False
            st.last_exc = ""
            return
        if TERMINATED_LINE.match(line):
            table.count_level(self.service, "INFO")
            return
        m = NODE_EXC.match(line)
        if m:
            st.last_exc = line
        p = st.pending
        if p is not None and not st.orphan and self._continues(p, ts, line):
            if len(p.raw) < MAX_EVENT_LINES and _ORDER[p.level] >= 2:
                p.raw.append(line)
            return
        table.add_unparsed(self.service, line)

    def _continues(self, p: _Pending, ts: float, line: str) -> bool:
        """Is this unindented line part of the header's own multi-line message? Indented lines, Node's
        `metadata:` / `stack:` bodies, and lines written in the same moment as the header (a record is one
        write) are; a line that looks like a log line of another format, or arrives later, is not."""
        if line[0] in " \t" or line.startswith(("metadata:", "stack:")) or line in ("}", "]", "},", "],"):
            return True
        if p.cont < MAX_CONTINUATION and ts - p.ts < self.attach_window_s and not LEVELISH.match(line):
            p.cont += 1
            return True
        return False

    @staticmethod
    def _add(p: _Pending, line: str) -> None:
        if len(p.raw) < MAX_EVENT_LINES:
            p.raw.append(line)

    def flush(self) -> None:
        for name, st in self._streams.items():
            self._finalize(st, name)

    # -- turning a pending record into a class ---------------------------------

    def _finalize(self, st: _StreamState, stream: str) -> None:
        p, st.pending = st.pending, None
        if p is None:
            return
        if _ORDER[p.level] < 2:
            self.table.count_level(self.service, p.level)
            return
        key = self._key(p)
        self.table.add(key, p.ts, p.kind, stream, p.raw)

    def _key(self, p: _Pending) -> dict:
        message, _, tail = p.message.partition(" | ")
        fields = parse_fields(tail) if tail else {}
        error_type = fields.get("error_type", "")
        frame = ""
        if p.frames:
            app = [f for f in p.frames if "/site-packages/" not in f[0] and "/lib/python" not in f[0]]
            path, func = (app or p.frames)[-1]
            frame = f"{path.rsplit('/', 1)[-1]}:{func}"
        if p.exc_line:
            m = EXC_TYPE.match(p.exc_line)
            if m and not error_type:
                error_type = m.group(1)
        if p.kind == "bare" and p.has_block:
            name = "bare_traceback"
            message = p.exc_line
            error_class = ""
        elif p.kind == "bare":
            name = "fatal"
            head = p.message.split(":")[0].split()
            error_class, error_type = "", head[0] if head else ""
            message = p.message
        else:
            name = message if message and " " not in message.strip() else (p.logger or message)
            error_class = fields.get("error_class", "")
        return {
            "service": self.service,
            "level": p.level,
            "name": name,
            "error_class": error_class,
            "error_type": error_type,
            "frame": frame,
            "message": normalise(message)[:200],
        }
