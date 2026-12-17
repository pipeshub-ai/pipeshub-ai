"""NODE_OPTIONS preloads (auto-instrumentation hooks) must not reach the Playwright driver."""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.utils import playwright_env
from app.utils.playwright_env import clean_driver_env, strip_preloads

OTEL = "--require /otel-auto-instrumentation-nodejs/autoinstrumentation.js"


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (OTEL, ""),
        (f"{OTEL} --max-old-space-size=2048", "--max-old-space-size=2048"),
        (f"--max-old-space-size=2048 {OTEL}", "--max-old-space-size=2048"),
        ("--require=/hook.js --no-warnings", "--no-warnings"),
        ("-r /hook.js --import /esm.mjs --loader=/l.mjs", ""),
        ("--experimental_loader=/h.mjs --experimental_loader /h2.mjs --no-warnings", "--no-warnings"),
        ("--max_old_space_size=300", "--max_old_space_size=300"),
        ('--experimental-loader "/dir with space/l.mjs" --trace-warnings', "--trace-warnings"),
        ('--require "/dir with space/hook.js" --stack-size=900', "--stack-size=900"),
        ("--max-old-space-size=2048", "--max-old-space-size=2048"),
        ("", ""),
    ],
)
def test_strip_preloads(given: str, expected: str) -> None:
    assert strip_preloads(given) == expected


def test_clean_driver_env_drops_empty_key_keeps_rest_and_input() -> None:
    env = {"NODE_OPTIONS": OTEL, "PATH": "/bin"}
    assert clean_driver_env(env) == {"PATH": "/bin"}
    assert env["NODE_OPTIONS"] == OTEL  # input untouched
    assert clean_driver_env({"NODE_OPTIONS": f"{OTEL} --no-warnings"}) == {"NODE_OPTIONS": "--no-warnings"}
    assert clean_driver_env({"PATH": "/bin"}) == {"PATH": "/bin"}


def test_installed_hook_cleans_what_playwright_would_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("playwright")
    monkeypatch.setattr(playwright_env, "_installed", False)
    from playwright._impl import _transport

    monkeypatch.setattr(_transport, "get_driver_env", lambda: {"NODE_OPTIONS": OTEL, "K": "v"})
    playwright_env.install_clean_driver_env()
    assert _transport.get_driver_env() == {"K": "v"}
    playwright_env.install_clean_driver_env()  # idempotent: no double wrap
    assert _transport.get_driver_env() == {"K": "v"}


def _blocking_hook_file(tmp_path: Path) -> str:
    hook = tmp_path / "hook.js"
    hook.write_text("Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 3600000);\n")
    return f"--require {hook}"


def _driver_node_version(env: dict, timeout: int) -> subprocess.CompletedProcess:
    from playwright._impl._driver import compute_driver_executable

    node, _cli = compute_driver_executable()
    return subprocess.run([node, "-p", "'node-ran'"], env=env, capture_output=True, text=True, timeout=timeout)


def test_bundled_node_hangs_on_blocking_preload_unless_env_is_cleaned(tmp_path: Path) -> None:
    """No browser needed: the driver is Playwright's own node, and it runs whatever NODE_OPTIONS preloads."""
    pytest.importorskip("playwright")
    import os

    env = {**os.environ, "NODE_OPTIONS": _blocking_hook_file(tmp_path)}
    with pytest.raises(subprocess.TimeoutExpired):
        _driver_node_version(env, 5)
    done = _driver_node_version(clean_driver_env(env), 20)
    assert done.returncode == 0 and "node-ran" in done.stdout


# --- driver start (no browser): the whole wrapper, end to end, for playwright and patchright --------

BACKEND = str(Path(__file__).resolve().parents[3])

_DRIVER_PROBE = textwrap.dedent(
    """
    import importlib, os, sys
    package, mode = sys.argv[1], sys.argv[2]
    before = os.environ.get("NODE_OPTIONS")
    if mode == "fixed":
        from app.utils.playwright_env import install_clean_driver_env
        install_clean_driver_env()
    sync_playwright = importlib.import_module(f"{package}.sync_api").sync_playwright
    p = sync_playwright().start()   # starts the Node driver only
    print("DRIVER-STARTED", flush=True)
    p.stop()
    assert os.environ.get("NODE_OPTIONS") == before, "os.environ mutated"
    """
)


def _run_group(argv: list[str], env: dict, timeout: float) -> subprocess.CompletedProcess:
    """Run in its own session and, on timeout, kill the whole group: a blocked Node driver is a grandchild."""
    import os
    import signal

    def kill_group() -> None:
        # Once the group has no live member, macOS answers EPERM where Linux answers ESRCH.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    proc = subprocess.Popen(
        argv, env=env, cwd=BACKEND, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group()
        proc.communicate()
        raise
    finally:
        kill_group()
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _driver_run(package: str, mode: str, node_options: str, timeout: float) -> subprocess.CompletedProcess:
    import os

    return _run_group(
        [sys.executable, "-W", "ignore", "-c", _DRIVER_PROBE, package, mode],
        {**os.environ, "NODE_OPTIONS": node_options}, timeout,
    )


@pytest.mark.parametrize("package", ["playwright", "patchright"])
def test_driver_start_hangs_on_blocking_preload_and_completes_with_the_fix(package: str, tmp_path: Path) -> None:
    pytest.importorskip(package)
    options = _blocking_hook_file(tmp_path)
    with pytest.raises(subprocess.TimeoutExpired):
        _driver_run(package, "plain", options, 12)
    fixed = _driver_run(package, "fixed", options, 60)
    assert fixed.returncode == 0, fixed.stderr[-500:]
    assert "DRIVER-STARTED" in fixed.stdout


@pytest.mark.parametrize("package", ["playwright", "patchright"])
def test_driver_start_still_asks_the_hook_point_for_its_env(package: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails loudly if the library renames get_driver_env or builds the driver env some other way."""
    pytest.importorskip(package)
    import importlib

    transport = importlib.import_module(f"{package}._impl._transport")
    seen: list[int] = []
    real = transport.get_driver_env

    def spy() -> dict:
        seen.append(1)
        return real()

    monkeypatch.setattr(transport, "get_driver_env", spy)
    with importlib.import_module(f"{package}.sync_api").sync_playwright():
        pass
    assert seen, f"{package} no longer builds its driver env via _transport.get_driver_env; the NODE_OPTIONS fix is a no-op"


def test_failed_install_does_not_stack_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("playwright")
    import importlib

    from playwright._impl import _transport

    monkeypatch.setattr(playwright_env, "_installed", False)
    monkeypatch.setattr(_transport, "get_driver_env", lambda: {})
    real_import = importlib.import_module

    def failing(name: str, *a, **k):
        if name.startswith("patchright"):
            raise RuntimeError("broken patchright")
        return real_import(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", failing)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            playwright_env.install_clean_driver_env()
    assert _transport.get_driver_env.__closure__ is not None
    inner = _transport.get_driver_env.__closure__[0].cell_contents
    assert not getattr(inner, "_cleans_node_options", False)  # one wrapper deep, over the original


def test_run_group_survives_a_group_that_is_already_gone() -> None:
    done = _run_group([sys.executable, "-c", "print('x')"], {}, 20)
    assert done.returncode == 0 and done.stdout.strip() == "x"


# --- call sites: removing install_clean_driver_env() from any of them must fail a test ----------

def test_sandbox_installs_before_starting_the_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    pytest.importorskip("playwright")
    import playwright.async_api as api

    from app.agent_loop_lib.sandbox.browser_sandbox import PlaywrightBrowserSandbox

    order: list[str] = []

    class _Page: ...

    class _Browser:
        async def new_page(self):
            return _Page()

    class _Pw:
        chromium = type("C", (), {"launch": staticmethod(lambda **k: _launch())})()

    async def _launch():
        order.append("launch")
        return _Browser()

    class _Ctx:
        async def start(self):
            order.append("start")
            return _Pw()

    monkeypatch.setattr(api, "async_playwright", lambda: _Ctx())
    monkeypatch.setattr(playwright_env, "install_clean_driver_env", lambda: order.append("install"))
    asyncio.run(PlaywrightBrowserSandbox()._ensure_page())
    assert order == ["install", "start", "launch"]


def test_crawler_launch_installs_before_starting_the_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.connectors.sources.web import crawl4ai_fetcher as mod

    order: list[str] = []

    class _Crawler:
        def __init__(self, crawler_strategy=None) -> None: ...

        async def start(self) -> None:
            order.append("start")

    monkeypatch.setattr(mod, "AsyncPlaywrightCrawlerStrategy", MagicMock())
    monkeypatch.setattr(mod, "AsyncWebCrawler", _Crawler)
    monkeypatch.setattr(mod, "install_clean_driver_env", lambda: order.append("install"))
    fetcher = SimpleNamespace(_browser_configs={False: object()})
    asyncio.run(mod.Crawl4AIFetcher._launch_crawler(fetcher, browser_like=False))
    assert order == ["install", "start"]


# --- real Chromium --------------------------------------------------------------------------------

_PROBE = textwrap.dedent(
    """
    import sys
    from playwright.sync_api import sync_playwright
    if sys.argv[1] == "fixed":
        from app.utils.playwright_env import install_clean_driver_env
        install_clean_driver_env()
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--no-sandbox"])
        pg = b.new_page()
        pg.set_content("<title>ok</title>")
        print("TITLE", pg.title(), flush=True)
        b.close()
    """
)


@pytest.mark.browser
@pytest.mark.timeout(150)
def test_chromium_launch_completes_with_fix_and_hangs_without(tmp_path: Path) -> None:
    import os

    options = _blocking_hook_file(tmp_path)
    env = {**os.environ, "NODE_OPTIONS": options}
    argv = lambda mode: [sys.executable, "-W", "ignore", "-c", _PROBE, mode]  # noqa: E731
    fixed = _run_group(argv("fixed"), env, 90)
    if "Executable doesn't exist" in fixed.stderr:
        pytest.skip("no Chromium installed (python -m playwright install chromium)")
    assert fixed.returncode == 0, fixed.stderr[-500:]
    assert "TITLE ok" in fixed.stdout
    with pytest.raises(subprocess.TimeoutExpired):
        _run_group(argv("plain"), env, 15)
