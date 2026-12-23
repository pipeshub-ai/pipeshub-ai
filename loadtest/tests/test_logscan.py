"""logscan: what a container's log lines become.

Every fixture is a line the stack's own formatters print (docs/logging.md), with
docker's timestamp separate. Expectations are exact event lists.
"""

from __future__ import annotations

import calendar
import sys
import tracemalloc
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lt import logscan  # noqa: E402
from lt.logscan import AllowRule, ClassTable, LogScanner  # noqa: E402

T0 = 1_800_000_000.0
PY = "2026-12-12 10:00:00,123 - connector_service - {lvl} - [sync.py:42] - {msg}"
NODE = "2026-12-12 10:00:00,123 - node_api - {lvl} - [a.ts:3] - {msg}"


def scan(lines, *, service="app", classified=True):
    """lines: (stream, seconds_after_T0, text). Returns (table, scanner)."""
    table = ClassTable()
    sc = LogScanner(service, table, classified=classified)
    for stream, dt, text in lines:
        sc.feed(stream, T0 + dt, text)
    sc.flush()
    return table, sc


def events(table):
    """Sorted (level, name, error_class, error_type, kind, count)."""
    return sorted(
        (c["key"]["level"], c["key"]["name"], c["key"]["error_class"], c["key"]["error_type"], c["kind"], c["count"])
        for c in table.classes.values()
    )


def test_exact_events_per_format() -> None:
    red = "\x1b[31m"
    off = "\x1b[0m"
    lines = [
        ("stdout", 0, PY.format(lvl="INFO", msg="sync_run.start | connector_id=c1")),
        ("stdout", 1, PY.format(lvl="ERROR", msg="sync_run.end | connector_id=c1 error_class=internal")),
        # whole-line colour, as the Python formatter prints on a terminal
        ("stdout", 2, red + PY.format(lvl="ERROR", msg="coloured failure") + off),
        (
            "stdout",
            3,
            '{"timestamp":"2026-12-12T10:00:00.1Z","level":"critical","logger":"query","message":"db.down","error_class":"unavailable"}',
        ),
        # Node: colour only around the level, then a metadata and a stack block
        ("stdout", 4, NODE.format(lvl=red + "ERROR" + off, msg="Request failed")),
        ("stdout", 4, "metadata: {"),
        ("stdout", 4, '  "route": "/api/v1/x"'),
        ("stdout", 4, "}"),
        ("stdout", 4, "stack: Error: boom"),
        ("stdout", 4, "    at handler (/app/dist/x.js:1:1)"),
        ("stderr", 5, "ERROR:    Exception in ASGI application"),
        ("stdout", 6, "[ERROR] legacy failure"),
        ("stdout", 7, "[2026-12-12 10:00:00] WARNING: parsing (PID: 12) is not running!"),
    ]
    table, _ = scan(lines)
    assert [(lv, nm, n) for lv, nm, _, _, _, n in events(table)] == [
        ("CRITICAL", "db.down", 1),
        ("ERROR", "connector_service", 1),  # coloured free text, named by its logger
        ("ERROR", "legacy failure", 1),
        ("ERROR", "node_api", 1),
        ("ERROR", "sync_run.end", 1),
        ("ERROR", "uvicorn", 1),
        ("WARNING", "process_monitor", 1),
    ]
    assert table.levels["app"]["INFO"] == 1
    assert table.unparsed == {}


def test_a_coloured_line_is_not_missed_when_only_one_format_strips_ansi() -> None:
    """Stripping colour for Node alone would lose the Python formatter's coloured ERROR."""
    line = "\x1b[31m" + PY.format(lvl="ERROR", msg="boom") + "\x1b[0m"
    assert LogScanner.header(logscan.ANSI.sub("", line)) is not None
    assert LogScanner.header(line) is None  # the raw line is not a header: stripping is what finds it
    table, _ = scan([("stdout", 0, line)])
    assert len(table.classes) == 1


def test_bare_fatals_are_events() -> None:
    lines = [
        ("stderr", 0, PY.format(lvl="INFO", msg="worker.ready")),
        ("stderr", 30, "Traceback (most recent call last):"),
        ("stderr", 30, '  File "/app/python/app/modules/x.py", line 9, in run'),
        ("stderr", 30, "MemoryError"),
        ("stdout", 40, "Killed"),
        ("stdout", 50, "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory"),
        ("stdout", 60, "Segmentation fault (core dumped)"),
    ]
    table, _ = scan(lines)
    got = sorted(
        (c["key"]["name"], c["key"]["error_type"], c["kind"], c["key"]["level"]) for c in table.classes.values()
    )
    assert got == [
        ("bare_traceback", "MemoryError", "bare", "ERROR"),
        ("fatal", "FATAL", "bare", "ERROR"),
        ("fatal", "Killed", "bare", "ERROR"),
        ("fatal", "Segmentation", "bare", "ERROR"),
    ]


def test_the_reviewers_four_snippets_have_exact_counts() -> None:
    tb = [
        "Traceback (most recent call last):",
        '  File "/app/python/app/a.py", line 3, in f',
        "    raise ValueError('x')",
        "ValueError: x",
    ]
    # a. WARNING with exc_info stays one WARNING event
    t, _ = scan([("stdout", 0, PY.format(lvl="WARNING", msg="retrying")), *[("stdout", 0, x) for x in tb]])
    assert [(c["key"]["level"], c["key"]["error_type"], c["key"]["frame"]) for c in t.classes.values()] == [
        ("WARNING", "ValueError", "a.py:f")
    ]
    # b. a chained traceback is one event, nothing unparsed
    chain = tb + [
        "",
        "The above exception was the direct cause of the following exception:",
        "",
        *tb[:2],
        "RuntimeError: outer",
    ]
    t, _ = scan([("stdout", 0, PY.format(lvl="ERROR", msg="job.failed")), *[("stdout", 0, x) for x in chain]])
    assert len(t.classes) == 1 and t.unparsed == {}
    assert next(iter(t.classes.values()))["key"]["error_type"] == "RuntimeError"
    # c. fatal words inside an INFO line are not events
    t, _ = scan([("stdout", 0, PY.format(lvl="INFO", msg='job.cancelled | note="Aborted by user"'))])
    assert t.classes == {}
    # d. Kafka's own INFO line
    t, _ = scan(
        [("stdout", 0, "[2026-12-12 10:00:00,123] INFO Aborted transaction 7 (kafka.coordinator.transaction.X)")]
    )
    assert t.classes == {}


def test_interleaved_blocks() -> None:
    """A header in the middle of a block ends it; the rest of that block is
    unparsed, never a second event. Streams are independent."""
    lines = [
        ("stdout", 0, PY.format(lvl="ERROR", msg="a.failed")),
        ("stdout", 0, "Traceback (most recent call last):"),
        ("stdout", 0, '  File "/app/python/app/a.py", line 3, in f'),
        ("stdout", 0, PY.format(lvl="ERROR", msg="b.failed")),  # another process's line lands mid-block
        ("stdout", 0, '  File "/app/python/app/a.py", line 4, in g'),
        ("stdout", 0, "ValueError: x"),
        ("stderr", 0, PY.format(lvl="ERROR", msg="c.failed")),
    ]
    t, _ = scan(lines)
    names = sorted(c["key"]["name"] for c in t.classes.values())
    assert names == ["a.failed", "b.failed", "c.failed"]
    assert t.unparsed == {"app": 2}
    assert all(c["key"]["error_type"] == "" for c in t.classes.values())


def test_attachment_needs_the_same_moment() -> None:
    tb = ["Traceback (most recent call last):", '  File "/app/python/app/a.py", line 3, in f', "KeyError: 'k'"]
    # e. JSON-mode uvicorn stderr: an INFO header, a traceback an hour later
    info = '{"timestamp":"2026-12-12T10:00:00.1Z","level":"info","logger":"uvicorn","message":"started"}'
    t, _ = scan([("stderr", 1, info), *[("stderr", 3600, x) for x in tb]])
    assert [(c["key"]["name"], c["key"]["error_type"], c["kind"]) for c in t.classes.values()] == [
        ("bare_traceback", "KeyError", "bare")
    ]
    # f. the same on stdout
    t, _ = scan([("stdout", 1, PY.format(lvl="INFO", msg="x")), *[("stdout", 3600, x) for x in tb]])
    assert [c["kind"] for c in t.classes.values()] == ["bare"]
    # g. an ERROR header with a two-line message, then its traceback in the same write
    t, _ = scan(
        [
            ("stdout", 5, PY.format(lvl="ERROR", msg="job.failed")),
            ("stdout", 5, "second line of the message"),
            *[("stdout", 5.2, x) for x in tb],
        ]
    )
    assert [(c["key"]["name"], c["key"]["error_type"], c["kind"]) for c in t.classes.values()] == [
        ("job.failed", "KeyError", "header")
    ]
    assert t.unparsed == {}


def test_class_key() -> None:
    def err(msg, dt=0):
        return ("stdout", dt, PY.format(lvl="ERROR", msg=msg))

    # same event and class, a different error_type -> two classes
    t, _ = scan(
        [
            err("http.request.end | error_class=internal error_type=KeyError"),
            err("http.request.end | error_class=internal error_type=RecursionError"),
        ]
    )
    assert len(t.classes) == 2
    # lines that differ only in uuid, hex, number or path -> one class
    t, _ = scan(
        [
            err("fetch failed 12 for 3f2b8c1e-0000-4000-8000-123456789abc at /srv/a/b.txt"),
            err("fetch failed 99 for 00000000-1111-4222-8333-444455556666 at /srv/c/d.txt"),
        ]
    )
    assert len(t.classes) == 1
    # a quoted error_class inside another field must not be read
    t, _ = scan([err('http.request.end | note="x error_class=internal y" error_class=rate_limited')])
    assert next(iter(t.classes.values()))["key"]["error_class"] == "rate_limited"


def test_class_cap() -> None:
    table = ClassTable()
    sc = LogScanner("app", table)
    for i in range(10_000):
        sc.feed(
            "stdout",
            T0,
            PY.format(
                lvl="ERROR",
                msg=f"free text number word{chr(97 + i % 26)}{chr(97 + (i // 26) % 26)}{chr(97 + (i // 676) % 26)}x",
            ),
        )
    sc.flush()
    assert len(table.classes) <= logscan.CLASS_CAP_TOTAL
    assert table.overflow  # something was counted past the cap, so the report cannot say pass


def test_allow_rules() -> None:
    t, _ = scan(
        [
            ("stdout", 0, PY.format(lvl="ERROR", msg="http.request.end | error_class=rate_limited")),
            ("stdout", 1, PY.format(lvl="ERROR", msg="http.request.end | error_class=internal")),
            ("stdout", 2, PY.format(lvl="WARNING", msg="slow")),
        ]
    )
    rule = AllowRule({"name": "http.request.end", "error_class": "rate_limited"}, "upstream throttles in the soak")
    rep = logscan.evaluate(t, [rule, AllowRule({"name": "never.logged"}, "stale")])
    assert len(rep.unknown) == 1 and t.classes[rep.unknown[0]]["key"]["error_class"] == "internal"
    assert rep.warn_classes == 1
    assert [r["unused"] for r in rep.per_rule] == [False, True]
    broad = AllowRule({"level": "re:ERROR|WARNING"}, "too wide", max_classes=1)
    assert logscan.evaluate(t, [broad]).per_rule[0]["too_broad"] is True
    with pytest.raises(ValueError):
        AllowRule({"name": "x"}, "  ")


def test_unparsed_is_counted() -> None:
    mongo = '{"t":{"$date":"2026-12-12T10:00:00Z"},"s":"E","c":"STORAGE","msg":"bad"}'
    t, _ = scan([("stdout", i, mongo) for i in range(8)], service="mongodb", classified=False)
    assert t.unparsed == {"mongodb": 8} and len(t.unparsed_examples["mongodb"]) == logscan.UNPARSED_EXEMPLARS
    assert t.classes == {}
    # a classified service with plain text and no header before it: unparsed too
    t, _ = scan([("stdout", 0, "free floating text")])
    assert t.unparsed == {"app": 1}


def test_docker_timestamp_prefix() -> None:
    assert logscan.parse_docker_line("2026-12-12T10:00:00.500000000Z hello") == (
        calendar.timegm((2026, 12, 12, 10, 0, 0)) * 1_000_000_000 + 500_000_000,
        "hello",
    )
    assert logscan.parse_docker_line("no timestamp here") is None


def test_ten_million_lines_stay_bounded() -> None:
    table = ClassTable()
    sc = LogScanner("app", table)
    info = PY.format(lvl="INFO", msg="http.request.end | status=200 duration_ms=3")
    err = PY.format(lvl="ERROR", msg="x.failed | error_class=internal")
    tracemalloc.start()
    for i in range(10_000_000):
        # a distinct string per line: a scanner that kept raw lines would hold 10 M of them
        sc.feed("stdout", T0 + i * 0.001, err if i % 100_000 == 0 else f"{info} n={i}")
    sc.flush()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 200 * 1024 * 1024
    assert table.lines["app"] == 10_000_000
    assert table.levels["app"]["INFO"] == 10_000_000 - 100
    assert next(iter(table.classes.values()))["count"] == 100


def test_the_attach_window_is_the_configured_one() -> None:
    """`logs.attach_window_s` in soak_thresholds.json is what the scanner uses, not a constant."""
    tb = ["Traceback (most recent call last):", '  File "/app/python/app/a.py", line 3, in f', "KeyError: 'k'"]

    def run(window: float):
        table = ClassTable()
        sc = LogScanner("app", table, attach_window_s=window)
        sc.feed("stdout", T0, PY.format(lvl="WARNING", msg="slow.path"))
        for x in tb:
            sc.feed("stdout", T0 + 1.5, x)
        sc.flush()
        return sorted((c["key"]["level"], c["kind"]) for c in table.classes.values())

    assert run(1.0) == [("ERROR", "bare"), ("WARNING", "header")]
    assert run(2.0) == [("WARNING", "header")]
    from lt import soak_report

    assert soak_report.load_thresholds()["logs"]["attach_window_s"] == logscan.ATTACH_WINDOW_S


def test_streams_are_independent() -> None:
    """A stdout header and an stderr traceback in the same moment are two things: the traceback belongs to no
    header on its own stream, so it is a bare event and the header keeps no exception type."""
    tb = ["Traceback (most recent call last):", '  File "/app/python/app/a.py", line 3, in f', "KeyError: 'k'"]
    lines = [("stdout", 0, PY.format(lvl="ERROR", msg="job.failed"))] + [("stderr", 0.1, x) for x in tb]
    t, _ = scan(lines)
    got = sorted((c["key"]["name"], c["key"]["error_type"], c["kind"]) for c in t.classes.values())
    assert got == [("bare_traceback", "KeyError", "bare"), ("job.failed", "", "header")]


def test_class_ids_keep_field_boundaries() -> None:
    a = {
        "service": "s",
        "level": "ERROR",
        "name": "n",
        "error_class": "timeout",
        "error_type": "",
        "frame": "",
        "message": "sync|retry",
    }
    b = {**a, "error_class": "retry|timeout", "message": "sync"}
    assert logscan.class_id(a) != logscan.class_id(b)


def test_deep_json_and_empty_shell_prefix_do_not_stop_the_reader() -> None:
    deep = "{" + '"level":"error","message":"x","a":' + "[" * 5000 + "]" * 5000 + "}"
    table, scanner = scan([("stdout", 0, deep), ("stderr", 1, ": line 5: 42 Killed")])
    assert any(c["key"]["name"] == "fatal" for c in table.classes.values())
