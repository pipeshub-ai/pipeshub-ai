"""Dropbox's error text can quote a member's email (docs/logging.md, "Personal data"), so no Dropbox log line carries a
caught exception's text or a traceback, whose messages repeat it."""

import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.ee.permission_sync.dropbox_team import DropboxPermissionsMixin

APP = Path(__file__).resolve().parents[4] / "app"
DROPBOX_MODULES = [
    APP / "ee" / "permission_sync" / "dropbox_team.py",
    *sorted((APP / "connectors" / "sources" / "dropbox").glob("*.py")),
    *sorted((APP / "connectors" / "sources" / "dropbox_individual").glob("*.py")),
]
LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}
# Exceptions whose message this code builds itself, without the provider's text.
OWN_MESSAGES = {"GroupAccessRemovalError"}


def _leaks(path: Path) -> list[str]:
    found: list[str] = []

    def visit(node: ast.AST, caught: frozenset[str]) -> None:
        if isinstance(node, ast.ExceptHandler) and node.name:
            kinds = {ast.unparse(t) for t in (node.type.elts if isinstance(node.type, ast.Tuple) else [node.type])} \
                if node.type is not None else set()
            if not kinds <= OWN_MESSAGES:
                caught = caught | {node.name}
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LEVELS \
                and "logger" in ast.unparse(node.func.value):
            where = f"{path.name}:{node.lineno}"
            if node.func.attr == "exception" or any(k.arg == "exc_info" for k in node.keywords):
                found.append(f"{where} logs a traceback")
            # What is printed: a replacement field of the message, or a %-style argument after it.
            printed = [p.value for a in node.args for p in ast.walk(a) if isinstance(p, ast.FormattedValue)]
            printed += node.args[1:]
            for shown in printed:
                value = shown
                if isinstance(shown, ast.Call) and isinstance(shown.func, ast.Name) and shown.func.id in ("str", "repr"):
                    value = shown.args[0] if shown.args else None
                if isinstance(value, ast.Name) and value.id in caught:
                    found.append(f"{where} logs the text of {value.id}")
        for child in ast.iter_child_nodes(node):
            visit(child, caught)

    visit(ast.parse(path.read_text()), frozenset())
    return found


@pytest.mark.parametrize("path", DROPBOX_MODULES, ids=lambda p: p.name)
def test_no_dropbox_log_line_carries_an_errors_text_or_a_traceback(path: Path) -> None:
    assert _leaks(path) == []


def test_the_check_finds_a_leak_and_passes_the_type_name() -> None:
    def scanned(body: str) -> list[str]:
        sample = MagicMock(read_text=lambda: f"def f(self):\n    try:\n        pass\n    except Exception as e:\n        {body}\n")
        sample.name = "x.py"
        return _leaks(sample)

    assert scanned("self.logger.error(f'failed: {e}', exc_info=True)") == ["x.py:5 logs a traceback", "x.py:5 logs the text of e"]
    assert scanned("self.logger.warning('failed: %s', str(e))") == ["x.py:5 logs the text of e"]
    assert scanned("self.logger.error(f'failed: {type(e).__name__}')") == []


@pytest.mark.asyncio
async def test_a_failed_member_read_logs_the_errors_type_not_its_text(caplog: pytest.LogCaptureFixture) -> None:
    connector = type("Connector", (DropboxPermissionsMixin,), {})()
    connector.connector_id = "connector-1"
    connector.logger = logging.getLogger("dropbox-log-privacy")
    connector.data_entities_processor = MagicMock(skips_permission_writes=AsyncMock(return_value=False))
    connector.data_source = MagicMock()
    connector.data_source.sharing_list_file_members = AsyncMock(
        side_effect=RuntimeError("member ann@example.com is not in the team")
    )

    with caplog.at_level(logging.DEBUG, logger="dropbox-log-privacy"):
        await connector._convert_dropbox_permissions_to_permissions("id:1", is_file=True, team_member_id="dbmid:a")

    assert caplog.records, "the failure is logged"
    assert all("ann@example.com" not in (r.getMessage() + (r.exc_text or "")) for r in caplog.records)
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)
