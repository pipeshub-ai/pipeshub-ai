"""Dropbox's error text can quote a member's email (docs/logging.md, "Personal data"), so nothing the Dropbox connectors
log, or record as a skipped part of a sync (which reaches the sync's final error and the owner's notice), carries an
error's text or an email. Unexpected errors keep their frames through ``log_unexpected``, which omits the text."""

import ast
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.dropbox.errors import error_kind, log_unexpected
from app.connectors.sources.dropbox.sync_health import (
    DropboxAuthFailed,
    DropboxSyncIncomplete,
    SyncHealth,
)
from app.ee.permission_sync.dropbox_team import DropboxPermissionsMixin
from tests.support.log_capture import assert_not_logged

APP = Path(__file__).resolve().parents[4] / "app"
DROPBOX_MODULES = [
    APP / "ee" / "permission_sync" / "dropbox_team.py",
    *sorted((APP / "connectors" / "sources" / "dropbox").glob("*.py")),
    *sorted((APP / "connectors" / "sources" / "dropbox_individual").glob("*.py")),
]
LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}
# Exceptions whose message this code builds itself, without the provider's text.
OWN_MESSAGES = {"GroupAccessRemovalError"}
# Provider objects that print their people (an event's actor and participants: emails and names) when printed whole.
WHOLE_OBJECTS = {"event", "details", "actor", "participant", "participants"}
# Calls whose result names an error's kind, type or presence, never its text. ``to_stream_error`` writes its own
# message, and passes on only the text of errors this code authored for users.
REDUCERS = {"error_kind", "type", "isinstance", "len", "bool", "to_stream_error"}
EMAIL = "ann@example.com"


def _sink(call: ast.Call) -> tuple[str, list[ast.expr]] | None:
    """What a call prints, when it is somewhere text leaves the connector: a log line, a skipped part, a cut listing."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    owner = ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""
    if name in LEVELS and "logger" in owner:
        return "log", list(call.args)
    if name == "log_unexpected":
        return "log_unexpected", list(call.args[1:2])
    if name == "skipped" and "_health" in owner:
        return "skipped", list(call.args)
    if name == "_owe_file":
        return "skipped", list(call.args[1:])
    if name == "append" and owner.endswith("relisted"):
        return "relisted", list(call.args)
    if name == "cut":
        return "cut", list(call.args)
    return None


def _printed(args: list[ast.expr]) -> list[ast.expr]:
    """The values printed by ``args``: f-string fields, and every argument that is not itself a string."""
    out: list[ast.expr] = []
    for arg in args:
        if isinstance(arg, ast.JoinedStr):
            out += [v.value for v in arg.values if isinstance(v, ast.FormattedValue)]
        elif not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            out.append(arg)
    return out


def _unwrap(value: ast.expr) -> ast.expr:
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in ("str", "repr") and value.args:
        return value.args[0]
    return value


def _parts(value: ast.expr) -> Iterator[ast.AST]:
    """Every node inside ``value``, except under calls that reduce an error to its kind or its type."""
    stack: list[ast.AST] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in REDUCERS:
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _leak(value: ast.expr, texts: frozenset[str]) -> str | None:
    """Why printing ``value`` would let an error's text or an email out, if it would."""
    whole = _unwrap(value)
    name = whole.attr if isinstance(whole, ast.Attribute) else whole.id if isinstance(whole, ast.Name) else ""
    if name in WHOLE_OBJECTS:
        return f"prints {ast.unparse(whole)} whole, with its members' emails and names"
    for part in _parts(value):
        text = ast.unparse(part)
        if isinstance(part, ast.Name) and part.id in texts:
            return f"prints the text of {part.id}"
        if isinstance(part, ast.Attribute) and part.attr == "error":
            return f"prints {text}, a response's error text"
        if isinstance(part, (ast.Name, ast.Attribute)) and "email" in text.lower():
            return f"prints {text}, an email"
    return None


def _assigned_text(func: ast.AST) -> set[str]:
    """Names a function assigns from a response's error, or from another such name."""
    names: set[str] = set()
    assigns = [n for n in ast.walk(func) if isinstance(n, ast.Assign)]
    while True:
        carried = [
            a for a in assigns
            if any((isinstance(p, ast.Attribute) and p.attr == "error") or (isinstance(p, ast.Name) and p.id in names)
                   for p in _parts(a.value))
        ]
        found = {t.id for a in carried for t in a.targets if isinstance(t, ast.Name)}
        if found <= names:
            return names
        names |= found


def _leaks(path: Path) -> list[str]:
    found: list[str] = []

    def check(where: str, kind: str, args: list[ast.expr], caught: frozenset[str]) -> None:
        # A skipped part's error argument has its own rule below.
        for value in _printed(args[:1] if kind == "skipped" else args):
            why = _leak(value, caught)
            if why:
                found.append(f"{where} {kind} {why}")
        if kind == "skipped" and len(args) > 1:
            error = args[1]
            plain = isinstance(error, ast.Constant) or (
                isinstance(error, ast.Call) and isinstance(error.func, ast.Name) and error.func.id == "error_kind"
            )
            if isinstance(error, ast.JoinedStr):
                check(where, "skipped error", [error], caught)
            elif not plain:
                found.append(f"{where} skipped is handed {ast.unparse(error)}, not error_kind(...)")

    def visit(node: ast.AST, caught: frozenset[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            caught = caught | _assigned_text(node)
        if isinstance(node, ast.ExceptHandler) and node.name:
            kinds = {ast.unparse(t) for t in (node.type.elts if isinstance(node.type, ast.Tuple) else [node.type])} \
                if node.type is not None else set()
            if not kinds <= OWN_MESSAGES:
                caught = caught | {node.name}
        if isinstance(node, ast.Call):
            where = f"{path.name}:{node.lineno}"
            sink = _sink(node)
            if sink is not None:
                kind, args = sink
                if kind == "log" and (node.func.attr == "exception" or any(k.arg == "exc_info" for k in node.keywords)):
                    found.append(f"{where} logs a traceback, whose messages carry the error's text")
                check(where, kind, args, caught)
        if isinstance(node, ast.Raise) and node.exc is not None:
            # The whole raised expression, so a reducer such as ``to_stream_error(e)`` is honoured; a bare name is a re-raise.
            raised = [node.exc] if isinstance(node.exc, ast.Call) else []
            check(f"{path.name}:{node.lineno}", "raise", raised, caught)
        for child in ast.iter_child_nodes(node):
            visit(child, caught)

    visit(ast.parse(path.read_text()), frozenset())
    return found


def _scanned(body: str) -> list[str]:
    source = f"def f(self, response, user):\n    try:\n        pass\n    except Exception as e:\n        {body}\n"
    sample = MagicMock(read_text=lambda: source)
    sample.name = "x.py"
    return _leaks(sample)


@pytest.mark.parametrize("path", DROPBOX_MODULES, ids=lambda p: p.name)
def test_nothing_dropbox_prints_carries_an_errors_text_or_an_email(path: Path) -> None:
    assert _leaks(path) == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("self.logger.error(f'failed: {e}', exc_info=True)", ["traceback", "text of e"]),
        ("self.logger.warning('failed: %s', str(e))", ["text of e"]),
        ("self.logger.error(f'failed: {response.error}')", ["response.error"]),
        ("self._health.skipped(f'files of {user.email}', e)", ["user.email", "handed e"]),
        ("self._health.skipped('group list', response.error)", ["handed response.error"]),
        ("self._health.skipped('group list', f'{response.error}')", ["response.error"]),
        ("self._health.skipped('group list', f'failed {error_kind(response.error)}')", []),
        ("self._owe_file(record, file_id, response.error)", ["handed response.error"]),
        ("self._owe_file(record, file_id, error_kind(response.error))", []),
        ("raise RuntimeError(f'could not read: {response.error}')", ["response.error"]),
        ("self.logger.warning(f'failed: {response.error if response else \"none\"}')", ["response.error"]),
        ("detail = response.error or 'unknown'\n        self.logger.error('failed: %s', detail)", ["text of detail"]),
        ("detail = response.error or 'unknown'\n        raise ValueError(f'failed: {detail}')", ["text of detail"]),
        ("self.logger.error(f'failed: {error_kind(response.error) if response else \"none\"}')", []),
        ("self.logger.debug(f'Processing event: {event}')", ["event whole"]),
        ("self.logger.debug('details: %s', str(event.details))", ["event.details whole"]),
        ("self.logger.debug(f'Processing event: {event.event_type._tag}')", []),
        ("self.logger.error(f'failed: {type(e).__name__}')", []),
        ("self._health.skipped(f'files of {user.source_user_id}', error_kind(e))", []),
    ],
)
def test_the_check_finds_each_kind_of_leak(body: str, expected: list[str]) -> None:
    found = _scanned(body)
    assert len(found) == len(expected), found
    assert all(any(e in f for f in found) for e in expected), found


@pytest.mark.asyncio
async def test_a_failed_member_read_logs_the_errors_kind_not_its_text(caplog: pytest.LogCaptureFixture) -> None:
    connector = type("Connector", (DropboxPermissionsMixin,), {})()
    connector.connector_id = "connector-1"
    connector.logger = logging.getLogger("dropbox-log-privacy")
    connector.data_entities_processor = MagicMock(skips_permission_writes=AsyncMock(return_value=False))
    connector.data_source = MagicMock()
    # The data source answers a failed call with the SDK's text, as DropboxResponse(success=False, error=str(exc)).
    connector.data_source.sharing_list_file_members = AsyncMock(
        return_value=MagicMock(success=False, error=f"ApiError('r', MemberError('not_found:{EMAIL}'))")
    )

    with caplog.at_level(logging.DEBUG, logger="dropbox-log-privacy"):
        await connector._convert_dropbox_permissions_to_permissions("id:1", is_file=True, team_member_id="dbmid:a")

    assert_not_logged(caplog.records, EMAIL)
    assert any("not_found" in r.getMessage() for r in caplog.records)


def test_a_skipped_part_and_a_refused_sign_in_reach_the_sync_error_without_the_text() -> None:
    health = SyncHealth()
    health.skipped("files of Dropbox member dbmid:a", RuntimeError(f"no member {EMAIL}"))
    health.skipped("group list", error_kind(f"ApiError('r', GroupsListError('not_found:{EMAIL}'))"))
    with pytest.raises(DropboxSyncIncomplete) as incomplete:
        health.raise_if_incomplete()
    assert EMAIL not in str(incomplete.value)
    assert "RuntimeError" in str(incomplete.value)

    refused = SyncHealth()
    refused.auth_failed(f"AuthError('invalid_access_token', '{EMAIL}')")
    with pytest.raises(DropboxAuthFailed) as failed:
        refused.raise_if_incomplete()
    assert EMAIL not in str(failed.value)
    assert "auth_error" in str(failed.value)


def test_an_unexpected_error_keeps_its_frames_but_not_its_text(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("dropbox-log-privacy-frames")
    try:
        raise ValueError(f"member {EMAIL} not found")
    except ValueError as e:
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            log_unexpected(logger, "Sync of Dropbox member dbmid:a failed", e)

    assert_not_logged(caplog.records, EMAIL)
    record = caplog.records[-1]
    assert record.exc_text, "the stack frames are kept"
    assert "test_dropbox_log_privacy.py" in record.exc_text
    assert record.pathname.endswith("test_dropbox_log_privacy.py"), "the line names the caller, not the helper"


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (f"RateLimitError(reason=too_many_requests, retry_after=5, member={EMAIL})", "rate_limited"),
        ("ApiError('r', RateLimitError('too_many_write_operations'))", "rate_limited"),
        (f"ApiError('r', SharingFileAccessError('access_denied', '{EMAIL}'))", "access_denied"),
        (f"ApiError('r', LookupError('not_found:{EMAIL}'))", "not_found"),
        ("ApiError('r', SharedFolderAccessError('invalid_id', None))", "not_found"),
        ("ApiError('r', SharingFileAccessError('invalid_file', None))", "not_found"),
        ("ApiError('r', SharingFileAccessError('no_permission', None))", "access_denied"),
        (f"something new about {EMAIL}", "dropbox_error"),
        (ValueError(f"member {EMAIL}"), "ValueError"),
        (None, "unknown"),
    ],
)
def test_an_errors_kind_tells_throttling_and_refusal_apart_without_its_text(error: object, kind: str) -> None:
    assert error_kind(error) == kind
