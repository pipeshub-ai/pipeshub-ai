"""db.query.failed / db.query.slow: one record per client call, no driver text, caller and location from the provider frame."""
from __future__ import annotations

import asyncio
import logging
import types
from typing import TYPE_CHECKING

import pytest

from app.utils import db_query_log as dql
from app.utils import error_class as EC
from app.utils.logger import TextFormatter, log_record_fields

from . import _db_query_log_client as fake

if TYPE_CHECKING:
    from collections.abc import Iterator

SECRET = "alice@example.com"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def capture() -> Iterator[tuple[logging.Logger, list[logging.LogRecord]]]:
    logger = logging.getLogger("test.db_query_log")
    handler = _Capture()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield logger, handler.records
    logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)
    logger.propagate = True


class DriverError(Exception):
    def __init__(self, cls: str, code: object = 1210, hide: bool = True) -> None:
        super().__init__(f"duplicate value {SECRET}")
        self.cls, self.code, self.hide = cls, code, hide


def _behaviour(exc: BaseException | None = None, result: str = "ok"):  # noqa: ANN202
    async def go() -> str:
        if exc is not None:
            raise exc
        return result
    return go


class _StatementClient:
    """A client whose method takes its statement as ``query``, as the graph clients do."""

    def __init__(self, logger: logging.Logger, behaviour) -> None:
        self.logger, self.behaviour = logger, behaviour

    @dql.query_logged("fakedb", "run", describe=fake.describe, skip=())
    async def run(self, query: str, parameters: dict | None = None) -> str:
        return await self.behaviour()


async def statement_caller(client: _StatementClient, query: str, parameters: dict | None) -> str:
    return await client.run(query, parameters)


async def provider_method(client: fake.FakeClient) -> str:
    return await client.run()  # the line the record points at


PROVIDER_LINE = provider_method.__code__.co_firstlineno + 1


async def provider_with_a_timeout(client: fake.FakeClient) -> str:
    return await asyncio.wait_for(client.run(), 5)  # asyncio.tasks.wait_for's frame sits between this line and the client


TIMEOUT_LINE = provider_with_a_timeout.__code__.co_firstlineno + 1


def _clock(monkeypatch: pytest.MonkeyPatch, *values: float) -> None:
    ticks = iter(values)
    monkeypatch.setattr(dql, "time", types.SimpleNamespace(perf_counter=lambda: next(ticks)))


class TestFailed:
    @pytest.mark.parametrize(("cls", "level"), [("conflict", logging.WARNING), ("internal", logging.ERROR),
                                                 ("misconfigured", logging.ERROR), ("bad_request", logging.WARNING)])
    def test_one_record_at_its_class_level(self, capture, cls: str, level: int) -> None:
        logger, records = capture
        exc = DriverError(cls)
        with pytest.raises(DriverError) as raised:
            asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(exc))))
        assert raised.value is exc and str(raised.value) == f"duplicate value {SECRET}"
        (record,) = records
        assert record.levelno == level and record.getMessage() == "db.query.failed"
        assert record.exc_info is None and record.exc_text is None
        fields = log_record_fields(record)
        assert fields["backend"] == "fakedb" and fields["op"] == "run" and fields["code"] == 1210
        assert fields["error_class"] == cls and fields["error_type"] == "DriverError" and fields["outcome"] == "failure"
        assert fields["caller"] == "test_db_query_log.provider_method" and isinstance(fields["duration_ms"], int)
        assert "error_message" not in fields
        assert SECRET not in TextFormatter().format(record)

    def test_location_is_the_provider_line(self, capture) -> None:
        logger, records = capture
        with pytest.raises(DriverError):
            asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(DriverError("conflict")))))
        (record,) = records
        assert record.filename == "test_db_query_log.py" and record.lineno == PROVIDER_LINE
        assert record.funcName == "provider_method"

    def test_stamps_the_exception_for_the_handler(self, capture) -> None:
        logger, records = capture
        exc = DriverError("conflict")
        with pytest.raises(DriverError):
            asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(exc))))
        assert EC.classify_error(exc) == "conflict"
        records.clear()
        EC.log_failure(logger, "sync_run.end", exc)  # the handler line: right class, no driver text
        (handler_line,) = records
        assert handler_line.levelno == logging.WARNING and getattr(handler_line, "error_message", None) is None

    def test_own_text_can_stay_visible(self, capture) -> None:
        logger, records = capture
        exc = DriverError("misconfigured", hide=False)
        with pytest.raises(DriverError):
            asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(exc))))
        records.clear()
        EC.log_failure(logger, "sync_run.end", exc)
        assert "duplicate value" in records[0].error_message

    def test_stamps_even_when_the_level_is_off(self, capture) -> None:
        logger, records = capture
        logger.setLevel(logging.CRITICAL)
        exc = DriverError("conflict")
        with pytest.raises(DriverError):
            asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(exc))))
        assert not records and EC.classify_error(exc) == "conflict"

    def test_nested_calls_write_one_record_and_keep_the_inner_class(self, capture) -> None:
        logger, records = capture
        exc = DriverError("conflict")
        with pytest.raises(DriverError):
            asyncio.run(fake.FakeClient(logger, _behaviour(exc)).outer())
        (record,) = records
        assert log_record_fields(record)["op"] == "run" and EC.classify_error(exc) == "conflict"

    def test_describe_that_raises_still_writes_internal(self, capture) -> None:
        logger, records = capture

        def broken(exc: Exception) -> tuple:
            raise TypeError("bug in describe")

        with pytest.raises(KeyError):
            asyncio.run(_raise_through(logger, broken))
        (record,) = records
        assert log_record_fields(record)["error_class"] == "internal"

    def test_cancellation_writes_nothing(self, capture) -> None:
        logger, records = capture
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(asyncio.CancelledError()))))
        assert records == []

    def test_no_caller_outside_the_client(self, capture) -> None:
        logger, records = capture
        exc = DriverError("conflict")
        dql.query_ended(logger, "fakedb", "run", 0.0, exc, describe=fake.describe, skip=("",))  # every frame is "client"
        (record,) = records
        assert log_record_fields(record)["caller"] == "unknown" and record.filename == "test_db_query_log.py"

    def test_caller_from_the_context_when_the_stack_has_none(self, capture) -> None:
        logger, records = capture
        import sys

        def origin() -> object:
            return sys._getframe()

        token = dql.CALLER_FRAME.set(origin())
        try:
            dql.query_ended(logger, "fakedb", "run", 0.0, DriverError("conflict"), describe=fake.describe, skip=("",))  # every frame is "client"
        finally:
            dql.CALLER_FRAME.reset(token)
        (record,) = records
        assert log_record_fields(record)["caller"].endswith(".origin") and record.funcName == "origin"


async def _raise_through(logger: logging.Logger, describe) -> None:
    @dql.query_logged("fakedb", "run", describe=describe, skip=())
    async def run(self: object) -> None:
        raise KeyError("k")

    await run(types.SimpleNamespace(logger=logger))


class TestSlow:
    def test_threshold_boundary(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        _clock(monkeypatch, 0.0, 0.499, 0.499)
        asyncio.run(provider_method(fake.FakeClient(logger, _behaviour())))
        assert records == []
        _clock(monkeypatch, 0.0, 0.5, 0.5)
        asyncio.run(provider_method(fake.FakeClient(logger, _behaviour())))
        (record,) = records
        fields = log_record_fields(record)
        assert record.levelno == logging.WARNING and record.getMessage() == "db.query.slow"
        assert fields["threshold_ms"] == 500 and fields["duration_ms"] == 500 and "error_class" not in fields
        assert fields["backend"] == "fakedb" and fields["db_system"] == "fakedb"
        assert fields["caller"] == "test_db_query_log.provider_method" and record.lineno == PROVIDER_LINE

    def test_a_slow_call_says_how_long_the_server_itself_took(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        """900 ms of which the server spent 2 was a wait for a pooled connection or the event loop, not a heavy statement."""
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")

        async def behaviour() -> str:
            # in another task, as bounded_read runs the client: its context is a copy, the holder is shared
            async def report_in_child() -> None:
                dql.note_server_ms(2)

            await asyncio.create_task(report_in_child())
            dql.note_server_ms(1)
            return "rows"
        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(provider_method(fake.FakeClient(logger, behaviour)))
        (record,) = records
        assert log_record_fields(record)["server_ms"] == 3 and log_record_fields(record)["duration_ms"] == 900

    def test_no_slow_call_is_told_of_where_the_caller_says_so(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        """Also not from a task begun there; a failure is, and so is a slow call after the block."""
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        _clock(monkeypatch, 0.0, 0.9, 0.9, 1.0, 1.9, 1.9, 2.0, 2.9, 3.0, 3.9, 3.9)

        async def calls() -> None:
            with dql.slow_queries_untold():
                await provider_method(fake.FakeClient(logger, _behaviour()))
                await asyncio.create_task(provider_method(fake.FakeClient(logger, _behaviour())))
                with pytest.raises(DriverError):
                    await provider_method(fake.FakeClient(logger, _behaviour(DriverError("conflict"))))
            assert [r.getMessage() for r in records] == ["db.query.failed"]
            # What failed and how is said, and not after how long.
            fields = log_record_fields(records[0])
            assert (fields["error_class"], fields["code"], "duration_ms" in fields) == ("conflict", 1210, False)
            await provider_method(fake.FakeClient(logger, _behaviour()))

        asyncio.run(calls())
        assert [r.getMessage() for r in records] == ["db.query.failed", "db.query.slow"]
        assert "duration_ms" in log_record_fields(records[1])

    def test_a_call_that_reported_no_server_time_has_no_server_ms(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(provider_method(fake.FakeClient(logger, _behaviour())))
        assert "server_ms" not in log_record_fields(records[0])

    def test_the_level_is_info_when_asked_for(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        monkeypatch.setenv("DB_SLOW_QUERY_LEVEL", "info")
        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(provider_method(fake.FakeClient(logger, _behaviour())))
        assert records[0].levelno == logging.INFO

    def test_a_slow_call_names_its_statement_without_a_value(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        """The template and its fingerprint, the facts of the run the server spent longest on, and no literal or bound value."""
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        heavy = f"MATCH (n:Record {{orgId: $org}})\n  WHERE n.owner = '{SECRET}' AND n.size > 1234567 AND n.kind IN ['a', 'b'] RETURN n"

        async def behaviour() -> str:
            dql.note_statement_facts(700, rows=42, database="neo4j", query_type="r", available_ms=650, absent=None)
            dql.note_server_ms(700)
            dql.note_statement_facts(1, rows=0)  # a retry's faster run does not replace the facts of the slow one
            dql.note_server_ms(1)
            return "rows"

        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(statement_caller(_StatementClient(logger, behaviour), heavy, {"org": SECRET}))
        fields = log_record_fields(records[0])
        assert fields["statement"] == "MATCH (n:Record {orgId: $org}) WHERE n.owner = ? AND n.size > ? AND n.kind IN [?..] RETURN n"
        assert fields["fingerprint"] == dql.statement_fingerprint(fields["statement"]) and len(fields["fingerprint"]) == 16
        assert (fields["rows"], fields["database"], fields["query_type"], fields["available_ms"]) == (42, "neo4j", "r", 650)
        assert fields["server_ms"] == 701 and "absent" not in fields and "parameters" not in fields
        assert SECRET not in TextFormatter().format(records[0]) and SECRET not in str(fields)

    def test_one_statement_has_one_fingerprint_whatever_its_values(self) -> None:
        one = dql.statement_template("MATCH (n) WHERE n.id IN ['a','b','c'] AND n.x = 10.5 RETURN n.p1, $p2 LIMIT 5")
        other = dql.statement_template("MATCH (n)   WHERE n.id IN [\"z\"]\nAND n.x = -3 RETURN n.p1, $p2 LIMIT 100")
        assert one == other == "MATCH (n) WHERE n.id IN [?..] AND n.x = ? RETURN n.p1, $p2 LIMIT ?"
        assert dql.statement_template("MATCH (n:`it's 1`) RETURN 'it\\'s'") == "MATCH (n:`it's 1`) RETURN ?"

    def test_comments_are_left_out_and_every_number_form_is_a_literal(self) -> None:
        """An apostrophe in a comment is not a quote: the literal after it must not survive, nor change the fingerprint."""
        commented = dql.statement_template(f"// the user's query\nMATCH (n) /* it's here */ WHERE n.url = 'http://x//y' RETURN '{SECRET}'")
        assert commented == "MATCH (n) WHERE n.url = ? RETURN ?"
        assert dql.statement_template("RETURN 0x1F + 0o17 + 1e3 + 1_000_000 + 0xFF_FF + 1_0.5 + n.p1, $p2") == "RETURN ? + ? + ? + ? + ? + ? + n.p1, $p2"
        # A name in backticks is the code's: a number or a quote in it is not a literal.
        assert dql.statement_template("MATCH (n:`batch 0x1F 'x' 7`) RETURN 7") == "MATCH (n:`batch 0x1F 'x' 7`) RETURN ?"
        assert dql.statement_template("RETURN 1e1_0,  1.5e1_0") == "RETURN ?, ?"
        # ... nor is its white space or a bracket in it the statement's: two names are two statements.
        assert dql.statement_template("MATCH (n:`a  b`)  RETURN n.`x[?]`,\t`t\tb`, [1, 2]") == "MATCH (n:`a  b`) RETURN n.`x[?]`, `t\tb`, [?..]"
        assert dql.statement_template("MATCH (n:`a  b`) RETURN 1") != dql.statement_template("MATCH (n:`a b`) RETURN 1")

    def test_a_malformed_statement_is_read_once(self) -> None:
        """A comment that never closes is one match to the end of the text, and no more than SCAN_CHARS are read: a rejected
        statement must not hold the event loop while its failure is logged."""
        unclosed = "/*x " * 50
        assert dql._TOKEN.match(unclosed).end() == len(unclosed), "one match to the end, not one scan from every /*"
        assert dql.statement_template("RETURN 1 " + unclosed * 4_000) == "RETURN ?"
        beyond = "RETURN 'a' " + " " * dql.SCAN_CHARS + "'never read'"
        assert dql.statement_template(beyond) == "RETURN ?"
        # A string still open where the reading stops (or never closed) is a string to its end: its start must not survive.
        assert dql.statement_template(f"RETURN '{SECRET}" + "x" * dql.SCAN_CHARS + "'") == "RETURN ?"
        assert dql.statement_template(f'RETURN 1, "{SECRET} \\') == "RETURN ?, ?"
        escaped = "'" + "\\'" * 50
        assert dql._TOKEN.match(escaped).end() == len(escaped), "an open string is one match too"

    def test_a_record_its_level_suppresses_reads_no_statement(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        logger.setLevel(logging.ERROR)
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        monkeypatch.setattr(dql, "statement_template", lambda text: pytest.fail("the template of a record that is not written"))
        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(statement_caller(_StatementClient(logger, _behaviour()), "RETURN 1", None))
        assert records == []

    def test_the_template_can_be_left_out_and_the_values_asked_for(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        monkeypatch.setenv("DB_SLOW_QUERY_STATEMENT", "off")
        monkeypatch.setenv("DB_SLOW_QUERY_PARAMETERS", "true")
        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(_StatementClient(logger, _behaviour()).run(query="RETURN $a", parameters={"a": "x" * 500, "n": 3}))
        fields = log_record_fields(records[0])
        assert "statement" not in fields and fields["fingerprint"] == dql.statement_fingerprint("RETURN $a")
        assert fields["parameters"] == '{"a": "' + "x" * dql.PARAMETER_CHARS + '", "n": 3}'

    def test_a_failed_call_names_the_statement_that_failed(self, capture) -> None:
        logger, records = capture
        with pytest.raises(DriverError):
            asyncio.run(statement_caller(
                _StatementClient(logger, _behaviour(DriverError("conflict"))), f"MATCH (n) WHERE n.email = '{SECRET}' DELETE n", None,
            ))
        fields = log_record_fields(records[0])
        assert records[0].getMessage() == "db.query.failed" and fields["statement"] == "MATCH (n) WHERE n.email = ? DELETE n"
        assert "rows" not in fields and SECRET not in str(fields)

    def test_a_method_without_a_statement_names_none(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "500")
        _clock(monkeypatch, 0.0, 0.9, 0.9)
        asyncio.run(provider_method(fake.FakeClient(logger, _behaviour())))
        assert "fingerprint" not in log_record_fields(records[0]) and "statement" not in log_record_fields(records[0])

    def test_off(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, records = capture
        monkeypatch.setenv("DB_SLOW_QUERY_MS", "0")
        _clock(monkeypatch, 0.0, 60.0)
        asyncio.run(provider_method(fake.FakeClient(logger, _behaviour())))
        assert records == []

    def test_fast_success_does_not_call_query_ended(self, capture, monkeypatch: pytest.MonkeyPatch) -> None:
        logger, _ = capture
        calls: list[object] = []
        monkeypatch.setattr(dql, "query_ended", lambda *a, **k: calls.append(a))
        assert asyncio.run(provider_method(fake.FakeClient(logger, _behaviour(result="rows")))) == "rows"
        assert calls == []


@pytest.mark.parametrize(("environ", "expected"), [
    ({}, 500), ({"DB_SLOW_QUERY_MS": "250"}, 250), ({"DB_SLOW_QUERY_MS": "0"}, 0),
    ({"DB_SLOW_QUERY_MS": "abc"}, 500), ({"DB_SLOW_QUERY_MS": "-5"}, 500), ({"DB_SLOW_QUERY_MS": ""}, 500),
])
def test_threshold(environ: dict[str, str], expected: int) -> None:
    assert dql._threshold(environ) == expected


class TestCallerThroughAsyncio:
    def test_wait_for_is_walked_through(self, capture) -> None:
        logger, records = capture
        with pytest.raises(DriverError):
            asyncio.run(provider_with_a_timeout(fake.FakeClient(logger, _behaviour(DriverError("conflict")))))
        (record,) = records
        assert log_record_fields(record)["caller"] == "test_db_query_log.provider_with_a_timeout"
        assert record.filename == "test_db_query_log.py" and record.lineno == TIMEOUT_LINE

    def test_the_loop_is_the_end_of_a_tasks_stack(self, capture) -> None:
        logger, records = capture

        async def main() -> None:
            # Run in a task of its own: past the task's coroutine is the loop (asyncio.events), not a caller.
            await asyncio.get_running_loop().create_task(fake.FakeClient(logger, _behaviour(DriverError("conflict"))).run())

        with pytest.raises(DriverError):
            asyncio.run(main())
        (record,) = records
        assert log_record_fields(record)["caller"] == "unknown"


def _origin_of_my_caller(skip: tuple[str, ...]) -> object:
    return dql.caller_origin(skip)


def test_caller_origin_is_the_callers_caller() -> None:
    def provider() -> object:
        return _origin_of_my_caller(("tests.unit.utils.no_such_module",))

    assert provider().f_code.co_name == "provider"


def test_caller_origin_falls_back_to_the_inherited_one() -> None:
    import sys

    inherited = sys._getframe()
    token = dql.CALLER_FRAME.set(inherited)
    try:
        assert _origin_of_my_caller(("",)) is inherited  # every frame skipped: the inherited origin
    finally:
        dql.CALLER_FRAME.reset(token)


_FORWARDING = """
def execute_query(skip):
    return _origin_of_my_caller(skip)

def provider(skip):
    return execute_query(skip)
"""


@pytest.mark.parametrize(("module", "named"), [
    ("app.services.graph_db.neo4j.fake_provider", "provider"),  # a graph provider's forwarder: named after its caller
    ("app.connectors.sources.fake.connector", "execute_query"),  # the same name elsewhere is a caller of its own
])
def test_a_forwarder_is_walked_through_only_in_a_graph_provider(module: str, named: str) -> None:
    scope: dict[str, object] = {"__name__": module, "_origin_of_my_caller": _origin_of_my_caller}
    exec(compile(_FORWARDING, f"<{module}>", "exec"), scope)  # frames whose module is ``module``
    assert scope["provider"](("tests.unit.utils.no_such_module",)).f_code.co_name == named


async def test_the_write_capture_wrapper_is_not_named_as_the_caller() -> None:
    # Every provider method is wrapped by the write capture, so its frame sits right above a forwarder's: naming it
    # would give each slow query and metric the wrapper's name instead of the method that asked.
    scope: dict[str, object] = {"__name__": "app.services.graph_db.capture.runtime"}
    exec(compile("async def captured(fn, *args):\n    return await fn(*args)\n", "<capture>", "exec"), scope)
    captured = scope["captured"]
    provider: dict[str, object] = {"__name__": "app.services.graph_db.arango.fake_provider",
                                   "_origin_of_my_caller": _origin_of_my_caller, "captured": captured}
    exec(compile(
        "async def execute_query(skip):\n    return _origin_of_my_caller(skip)\n"
        "async def get_people(skip):\n    return await captured(execute_query, skip)\n", "<provider>", "exec"), provider)
    assert (await provider["get_people"](("tests.unit.utils.no_such_module",))).f_code.co_name == "get_people"
