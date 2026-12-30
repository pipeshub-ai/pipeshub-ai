"""logscan on lines from the stack's real formatters and real process deaths.

`fixtures/log_corpus` holds what the app's own logger (text, coloured and JSON), uvicorn's formatters,
`sys.excepthook` / `traceback.print_exc`, a winston text formatter with the printf body of the Node logger, and the
stderr of real `node` crashes print. Lines go through `LogFollower.feed` (docker timestamp parse, boundary
dedupe) and `LogScanner`, exactly as `lt soak run` feeds them.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lt import logscan  # noqa: E402
from lt.soak import LogFollower, RealClock  # noqa: E402

CORPUS = Path(__file__).parent / "fixtures" / "log_corpus"
T0 = 1_800_000_000
INFO = "2026-12-12 10:00:00,000 - svc - INFO - [a.py:1] - tick"


def stamp(t: float) -> str:
    sec = int(t)
    ns = int(round((t - sec) * 1e9))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(sec)) + f".{ns:09d}Z"


class Feeder:
    """One container: a LogFollower over a fresh table."""

    def __init__(self) -> None:
        self.table = logscan.ClassTable()
        self.scanner = logscan.LogScanner("svc", self.table)
        self.f = LogFollower(None, "c", self.scanner, threading.Event(), 0.0, RealClock(), lambda r: None)
        self.t = float(T0)

    def write(self, stream: str, text: str, at: float | None = None) -> None:
        """One write(): each line gets its own docker timestamp, 3 us apart (the json-file copier)."""
        if at is not None:
            self.t = T0 + at
        for line in text.rstrip("\n").split("\n"):
            self.t += 3e-6
            self.f.feed(stream, f"{stamp(self.t)} {line}")

    def result(self) -> dict:
        self.scanner.flush()
        d = self.table.to_dict()
        events: dict = {}
        for c in d["classes"].values():
            key = f"{c['key']['level']}/{c['kind']}"
            events[key] = events.get(key, 0) + c["count"]
        return {
            "events": events,
            "classes": len(d["classes"]),
            "unparsed": d["unparsed"].get("svc", 0),
            "lines": d["lines"].get("svc", 0),
            "keys": [c["key"] for c in d["classes"].values()],
        }


def corpus(name: str) -> list:
    return json.loads((CORPUS / f"corpus_{name}.json").read_text())


def case(mode: str, name: str) -> dict:
    return next(r for r in corpus(mode) if r["case"] == name)


EXPECT = {
    "info": {},
    "info_multiline": {},
    "warning": {"WARNING/header": 1},
    "error_fields": {"ERROR/header": 1},
    "critical": {"CRITICAL/header": 1},
    "warning_exc_info": {"WARNING/header": 1},
    "warning_process_pool": {"WARNING/header": 1},
    "exception_raise_from": {"ERROR/header": 1},
    "exception_during_handling": {"ERROR/header": 1},
    "error_multiline_exc": {"ERROR/header": 1},
    "same_msg_KeyError": {"ERROR/header": 1},
    "same_msg_TimeoutError": {"ERROR/header": 1},
    "uv_info": {},
    "uv_access_500": {},
    "uv_warning": {"WARNING/header": 1},
    "uv_asgi_exception": {"ERROR/header": 1},
    "uncaught": {"ERROR/bare": 1},
    "print_exc": {"ERROR/bare": 1},
    "uncaught_exception_group": {"ERROR/bare": 1},
    "node_info": {},
    "node_warn": {"WARNING/header": 1},
    "node_error_meta": {"ERROR/header": 1},
    "node_error_stack": {"ERROR/header": 1},
    "node_info_meta": {},
}
MODES = ("text", "color", "json", "uvicorn", "uvicorn_color", "excepthook", "node")
RECORDS = [(m, r["case"]) for m in MODES for r in corpus(m)]


@pytest.mark.parametrize(("mode", "name"), RECORDS)
def test_real_formatter_corpus(mode: str, name: str) -> None:
    rec = case(mode, name)
    fd = Feeder()
    fd.write(rec["stream"], rec["text"])
    res = fd.result()
    assert res["events"] == EXPECT[name], res
    assert res["unparsed"] == 0, res
    if name == "error_fields":
        assert (
            res["keys"][0]["error_class"] == "rate_limited"
        )  # the quoted `error_class=internal` in `note` is not read


@pytest.mark.parametrize("mode", ["text", "color", "json"])
def test_the_same_message_with_two_exception_types_is_two_classes(mode: str) -> None:
    fd = Feeder()
    for rec in corpus(mode):
        if rec["case"].startswith("same_msg_"):
            fd.write(rec["stream"], rec["text"])
    res = fd.result()
    assert res["events"] == {"ERROR/header": 2} and res["classes"] == 2 and res["unparsed"] == 0
    assert sorted(k["error_type"] for k in res["keys"]) == ["KeyError", "TimeoutError"]
    assert all(k["frame"] for k in res["keys"])  # JSON mode keeps the innermost frame from `stack` too


@pytest.mark.parametrize("name", ["uncaught", "rejection", "rejection2", "oom"])
def test_real_node_crash_output_is_one_error_event(name: str) -> None:
    fd = Feeder()
    fd.write("stderr", (CORPUS / f"node_{name}.err").read_text())
    res = fd.result()
    assert res["events"] == {"ERROR/bare": 1}, res
    if name != "oom":
        assert res["keys"][0]["error_type"] in ("Error", "UnhandledPromiseRejection")


DEATHS = {
    "bash macOS Killed": "bashkill.sh: line 2: 91332 Killed: 9               python3 -c 'import os; os.kill(os.getpid(), 9)'",
    "bash Linux Killed": "/app/process_monitor.sh: line 239:   123 Killed                  ( exec python -m app.embedding_main )",
    "bash Linux segfault": "/app/process_monitor.sh: line 281:   456 Segmentation fault      (core dumped) ( exec python -m app.indexing_main )",
    "CPython faulthandler": 'Fatal Python error: Segmentation fault\n\nCurrent thread 0x00007f (most recent call first):\n  File "/app/x.py", line 3 in <module>',
    "dash and sh print a bare word": "Killed",
}


@pytest.mark.parametrize("name", sorted(DEATHS))
def test_real_death_messages(name: str) -> None:
    fd = Feeder()
    fd.write("stderr", DEATHS[name])
    assert fd.result()["events"] == {"ERROR/bare": 1}


@pytest.mark.parametrize("label", ["WARNING+exc_info", "ERROR+traceback", "bare traceback"])
@pytest.mark.parametrize(
    "fatal",
    [
        "Killed",
        "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory",
        "Segmentation fault (core dumped)",
        "/app/process_monitor.sh: line 239: 123 Killed ( exec python -m app.x )",
        "Fatal Python error: Aborted",
        "Node.js v22.1.0",
    ],
)
def test_a_crash_after_an_open_block_is_its_own_event(label: str, fatal: str) -> None:
    """A death line that follows any traceback block, minutes later, is never absorbed into the block."""
    first, stream = {
        "WARNING+exc_info": (case("text", "warning_exc_info")["text"], "stdout"),
        "ERROR+traceback": (case("text", "exception_raise_from")["text"], "stdout"),
        "bare traceback": (case("excepthook", "uncaught")["text"], "stderr"),
    }[label]
    fd = Feeder()
    fd.write(stream, first, at=0)
    fd.write(stream, fatal, at=600)
    expected = {
        "WARNING+exc_info": {"WARNING/header": 1, "ERROR/bare": 1},
        "ERROR+traceback": {"ERROR/header": 1, "ERROR/bare": 1},
        "bare traceback": {"ERROR/bare": 2},
    }[label]
    assert fd.result()["events"] == expected


def test_a_crash_directly_after_a_traceback_with_no_exception_line() -> None:
    fd = Feeder()
    fd.write("stdout", 'Traceback (most recent call last):\n  File "/app/a.py", line 1, in f\nKilled')
    res = fd.result()
    assert res["events"] == {"ERROR/bare": 2} or res["events"] == {"ERROR/bare": 1}
    assert any(k["name"] == "fatal" for k in res["keys"])


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_info_then_a_traceback_an_hour_later_is_bare(stream: str) -> None:
    fd = Feeder()
    fd.write(stream, INFO, at=0)
    fd.write(stream, case("excepthook", "uncaught")["text"], at=3600)
    assert fd.result()["events"] == {"ERROR/bare": 1} and fd.result()["unparsed"] == 0


def test_a_handled_warning_and_a_print_exc_on_the_other_stream() -> None:
    """Spec: an stderr block with no stderr header is a bare ERROR, whatever stdout logged."""
    fd = Feeder()
    fd.write("stdout", case("text", "warning")["text"], at=0)
    fd.write("stderr", case("excepthook", "print_exc")["text"], at=0)
    assert fd.result()["events"] == {"WARNING/header": 1, "ERROR/bare": 1}


def test_a_late_traceback_is_bare_by_design() -> None:
    """The 1 s attachment window: a traceback 1.5 s after its header is not one write (see soak_thresholds.json)."""
    fd = Feeder()
    lines = case("text", "warning_exc_info")["text"].rstrip("\n").split("\n")
    fd.write("stdout", lines[0], at=0)
    fd.write("stdout", "\n".join(lines[1:]), at=1.5)
    assert fd.result()["events"] == {"WARNING/header": 1, "ERROR/bare": 1}


def test_a_multi_line_info_message_that_quotes_death_words() -> None:
    """Spec: a line that is exactly `Killed` is a death line wherever it appears."""
    fd = Feeder()
    fd.write("stdout", "2026-12-12 10:00:00,000 - svc - INFO - [a.py:1] - child output:\nKilled\nAborted")
    assert fd.result()["events"] == {"ERROR/bare": 2}


@pytest.mark.parametrize("suffix", [" ", "\r", "\t"])
def test_a_json_error_with_trailing_whitespace_is_a_header(suffix: str) -> None:
    fd = Feeder()
    fd.write("stdout", INFO)
    fd.f.feed("stdout", f"{stamp(T0 + 5)} " + json.dumps({"level": "error", "logger": "x", "message": "boom"}) + suffix)
    assert fd.result()["events"] == {"ERROR/header": 1}


def test_unindented_unknown_lines_after_info_are_unparsed() -> None:
    """A continuation is indented, a frame, a metadata/stack body or written in the same moment. Lines in an
    unknown format that arrive later are counted, so the 2 % format-drift check can see them."""
    fd = Feeder()
    fd.write("stdout", INFO, at=0)
    for i in range(100):
        fd.write("stdout", f"ERROR [worker-{i}] pool exhausted, dropping job {i}", at=1 + i)
    res = fd.result()
    assert res["unparsed"] == 100 and res["lines"] == 101 and res["events"] == {}


def test_same_moment_unknown_lines_are_capped() -> None:
    fd = Feeder()
    fd.write("stdout", INFO, at=0)
    fd.write("stdout", "\n".join(f"plain line {i}" for i in range(100)), at=0)
    res = fd.result()
    assert res["unparsed"] == 100 - logscan.MAX_CONTINUATION


def test_json_stack_gives_error_type_and_frame() -> None:
    fd = Feeder()
    for rec in corpus("json"):
        if rec["case"] == "same_msg_KeyError":
            fd.write(rec["stream"], rec["text"])
    key = fd.result()["keys"][0]
    assert key["error_type"] == "KeyError" and key["frame"].endswith(":<module>")


def test_docker_client_messages_are_not_container_lines() -> None:
    fd = Feeder()
    fd.f.feed("stderr", "error from daemon: read unix /var/run/docker.sock: use of closed network connection")
    res = fd.result()
    assert res["lines"] == 0 and res["unparsed"] == 0 and fd.f.client_lines == 1


def test_nanosecond_timestamps_are_not_deduped() -> None:
    a = logscan.parse_docker_line("2027-01-15T08:00:00.000000100Z x")[0]
    b = logscan.parse_docker_line("2027-01-15T08:00:00.000000200Z y")[0]
    assert a != b and isinstance(a, int)
    fd = Feeder()
    base = "2027-01-15T08:00:00.000000"
    fd.f.feed("stdout", f"{base}100Z 2026-12-12 10:00:00,000 - svc - ERROR - [a.py:1] - first")
    fd.f.feed("stdout", f"{base}200Z Traceback (most recent call last):")
    fd.f.feed("stdout", f'{base}300Z   File "/app/a.py", line 1, in f')
    fd.f.feed("stdout", f"{base}400Z KeyError: 'x'")
    assert fd.result()["lines"] == 4


def test_a_reattach_drops_only_exact_repeats_at_the_boundary() -> None:
    fd = Feeder()
    t = "2027-01-15T08:00:00.000000100Z"
    line = "2026-12-12 10:00:00,000 - svc - ERROR - [a.py:1] - boom"
    fd.f.feed("stdout", f"{t} {line}")
    fd.f.feed("stdout", f"{t} {line}")  # a genuine second identical line in the same nanosecond
    assert fd.f._since_arg() == "1799999999.000000100".replace("1799999999", str(calendar_ts("2027-01-15T08:00:00")))
    fd.f.feed("stdout", f"{t} {line}")  # `--since` is inclusive: both come back
    fd.f.feed("stdout", f"{t} {line}")
    fd.f.feed("stdout", f"{t} {line}")  # a third: new
    fd.f.feed("stdout", f"{t[:-5]}200Z {line}")  # a later line is kept
    fd.result()
    assert sum(c["count"] for c in fd.table.classes.values()) == 2 + 1 + 1


def calendar_ts(s: str) -> int:
    import calendar

    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%S"))


@pytest.mark.parametrize(
    "line",
    [
        "/app/process_monitor.sh: line 239:   123 Terminated              ( exec python -m app.x )",
        "Terminated",  # what sh and dash print for the same thing
    ],
)
def test_bash_terminated_is_recognised_and_not_an_error(line: str) -> None:
    fd = Feeder()
    fd.write("stderr", line)
    res = fd.result()
    assert res["events"] == {} and res["unparsed"] == 0 and res["lines"] == 1
