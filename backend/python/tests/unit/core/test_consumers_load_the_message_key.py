"""Every process that consumes broker messages loads the key it checks their signatures with (docs/org-context.md, "Key").

With ``ENVELOPE_SIGN`` on, a consumer without the key rejects each message as ``no_key`` and drops it for good, and only its
log says so: the process looks healthy.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import app.harness.assembly.services as services_module
import app.model_gateway_main as gateway_main
import app.modules.indexing.replay_set as replay_set
from app.core import envelope
from app.core.org_context import for_org

APP_DIR = Path(__file__).resolve().parents[3] / "app"


def _module(path: Path, root: Path) -> str:
    return ".".join((root.name, *path.relative_to(root).with_suffix("").parts))


def _is_started_as_a_process(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'" for node in tree.body)


def _called(tree: ast.AST) -> set[str]:
    return {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(tree) if isinstance(node, ast.Call)
    }


def _called_from(tree: ast.AST, modules: set[str]) -> set[str]:
    """The functions of ``modules`` that ``tree`` imports and calls, by their own names."""
    called = _called(tree)
    return {
        alias.name
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module in modules
        for alias in node.names if (alias.asname or alias.name) in called
    }


def consuming_processes(root: Path) -> dict[str, bool]:
    """Every process under ``root`` that starts a consumer, itself or through a helper it calls: does it load the key?"""
    texts = {path: path.read_text(encoding="utf-8") for path in root.rglob("*.py")}
    creating = {_module(path, root) for path, text in texts.items() if "create_consumer" in text}
    # Only what can matter is parsed: a module that names create_consumer, or a main that imports one that does.
    trees = {
        name: ast.parse(text) for path, text in texts.items()
        if (name := _module(path, root)) in creating or ("__main__" in text and any(m in text for m in creating))
    }
    processes = {name for name, tree in trees.items() if _is_started_as_a_process(tree)}
    consuming = {name for name, tree in trees.items() if "create_consumer" in _called(tree)}
    # A module that only launches another process's main is judged there.
    helpers = consuming - processes
    return {
        name: "configure_from_config" in _called_from(trees[name], {f"{root.name}.core.envelope"})
        for name in processes if name in consuming or _called_from(trees[name], helpers)
    }


def test_every_process_that_consumes_messages_loads_the_key() -> None:
    found = consuming_processes(APP_DIR)
    assert {
        "app.connectors_main", "app.indexing_main", "app.query_main", "app.harness_main", "app.model_gateway_main",
    } <= found.keys(), "the scan no longer sees the processes it is for"
    assert [name for name, loads in found.items() if not loads] == [], (
        "call `await configure_from_config(config_service)` (app.core.envelope) before the consumer starts"
    )


@pytest.mark.parametrize(("start", "loads"), [
    ("MessagingFactory.create_consumer()", False),
    ("start_titles()", False),
    ("MessagingFactory.create_consumer(); configure_envelope(config)", True),
])
def test_the_scan_sees_a_process_that_forgets_it(tmp_path: Path, start: str, loads: bool) -> None:
    root = tmp_path / "app"
    root.mkdir()
    (root / "titles.py").write_text("def start_titles():\n    MessagingFactory.create_consumer()\n")
    (root / "worker_main.py").write_text(
        "from app.core.envelope import configure_from_config as configure_envelope\n"
        "from app.titles import start_titles\n"
        f"def main():\n    {start}\n"
        "if __name__ == '__main__':\n    main()\n")
    (root / "launcher.py").write_text("from app.worker_main import main\nif __name__ == '__main__':\n    main()\n")
    assert consuming_processes(root) == {"app.worker_main": loads}


class SharedSecret:
    """The configuration service, as every service reads the secret the key is derived from."""

    async def get_config(self, *_: object, **__: object) -> dict[str, str]:
        return {"scopedJwtSecret": "a-secret-every-service-shares"}

    async def close(self) -> None:
        return None


async def signed_elsewhere(monkeypatch: pytest.MonkeyPatch, topic: str, message: dict[str, object], org_id: str) -> dict:
    """``message`` as another service signs it; this process is then left without the key, as a new one starts."""
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    monkeypatch.setattr(envelope, "_keys", None)
    monkeypatch.setattr(envelope, "_sign_key", None)
    await envelope.configure_from_config(SharedSecret())
    with for_org(org_id, job="test"):
        signed = envelope.sign_message(topic, message)
    envelope.configure(None)
    return signed


async def test_the_model_gateway_can_open_a_signed_policy_change_once_it_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    change = await signed_elsewhere(
        monkeypatch, "control-plane-events", {"eventType": "cp.changed", "payload": {"orgId": "o1"}}, "o1")
    opened: list[str | None] = []

    class Services:
        def config_service(self) -> SharedSecret:
            return SharedSecret()

        def logger(self) -> object:
            return object()

        def shutdown_resources(self) -> None:
            return None

    async def nothing(*_: object, **__: object) -> None:
        return None

    async def serve(*_: object, **__: object) -> None:
        opened.append((await envelope.open_configured("control-plane-events", change)).ctx.org_id)
        raise InterruptedError

    monkeypatch.setattr(services_module, "HarnessServices", Services)
    monkeypatch.setattr(replay_set, "check_main_redis_eviction_policy", nothing)
    monkeypatch.setattr(gateway_main, "preload_in_background", lambda: None)
    monkeypatch.setattr(gateway_main, "create_gateway", serve)
    with pytest.raises(InterruptedError):
        await gateway_main.run_gateway(port=1)
    assert opened == ["o1"]
