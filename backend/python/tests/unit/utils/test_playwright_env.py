"""NODE_OPTIONS preloads (auto-instrumentation hooks) must not reach the Playwright driver."""

import importlib
import subprocess
import sys
import textwrap
from collections.abc import Iterator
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
        ('--require "" /tmp/hook.js --no-warnings', "--no-warnings"),
        ('--title=sample\ttitle --no-warnings', '--title=sample\ttitle --no-warnings'),
        ('--require /h.js --title=a\tb', '--title=a\tb'),
        ('--require "/tmp/a b\\\nc.js" --no-warnings', "--no-warnings"),
        ('"--require" /tmp/hook.js --no-warnings', "--no-warnings"),
        ('"--require=/tmp/hook.js" --no-warnings', "--no-warnings"),
        ('"-r" "/dir with space/hook.js" --stack-size=900', "--stack-size=900"),
        ('--"import" /esm.mjs "--max-old-space-size=300"', '"--max-old-space-size=300"'),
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


@pytest.mark.parametrize("engine", ["playwright", "patchright"])
def test_installed_hook_cleans_what_the_engine_would_pass(engine: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip(engine)
    transport = playwright_env.driver_transport_module(engine)
    monkeypatch.setattr(transport, "get_driver_env", lambda: {"NODE_OPTIONS": OTEL, "K": "v"})  # restored on teardown
    playwright_env.install_clean_driver_env(engine)
    assert transport.get_driver_env() == {"K": "v"}
    wrapper = transport.get_driver_env
    playwright_env.install_clean_driver_env(engine)  # idempotent: no double wrap
    assert transport.get_driver_env is wrapper


def test_unknown_engine_is_refused() -> None:
    with pytest.raises(ValueError):
        playwright_env.install_clean_driver_env("selenium")


def test_one_engine_with_a_broken_hook_does_not_stop_the_other(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("playwright")
    pytest.importorskip("patchright")
    broken = playwright_env.driver_transport_module("patchright")
    fine = playwright_env.driver_transport_module("playwright")

    monkeypatch.delattr(broken, "get_driver_env")  # a patchright release without the hook point
    monkeypatch.setattr(fine, "get_driver_env", lambda: {"NODE_OPTIONS": OTEL})
    playwright_env.install_clean_driver_env("playwright")  # a playwright-only caller still starts
    assert fine.get_driver_env() == {}
    with pytest.raises(AttributeError):  # and the broken engine fails loudly for its own callers
        playwright_env.install_clean_driver_env("patchright")


def _blocking_hook_file(tmp_path: Path) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    hook = tmp_path / "hook.js"
    hook.write_text("Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 3600000);\n")
    return f'--require "{hook}"'  # quoted: the directory may contain a space


def test_blocking_hook_in_a_directory_with_a_space_still_blocks_and_is_stripped(tmp_path: Path) -> None:
    """The helper must quote the path, or node reads only the first fragment and fails instead of blocking."""
    pytest.importorskip("playwright")
    import os

    env = {**os.environ, "NODE_OPTIONS": _blocking_hook_file(tmp_path / "dir with space")}
    with pytest.raises(subprocess.TimeoutExpired):
        _driver_node_version(env, 5)
    done = _driver_node_version(clean_driver_env(env), 20)
    assert done.returncode == 0 and "node-ran" in done.stdout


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
        install_clean_driver_env(package)
    sync_playwright = importlib.import_module(f"{package}.sync_api").sync_playwright
    p = sync_playwright().start()   # starts the Node driver only
    print("DRIVER-STARTED", flush=True)
    p.stop()
    assert os.environ.get("NODE_OPTIONS") == before, "os.environ mutated"
    """
)


def _run_group(argv: list[str], env: dict, timeout: float) -> subprocess.CompletedProcess:
    """Run in its own session and, on timeout, kill the whole group: a blocked Node driver is a grandchild."""
    import contextlib
    import os
    import signal

    def kill_group() -> None:
        # Once the group has no live member, macOS answers EPERM where Linux answers ESRCH.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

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

    transport = playwright_env.driver_transport_module(package)
    seen: list[int] = []
    real = transport.get_driver_env

    def spy() -> dict:
        seen.append(1)
        return real()

    monkeypatch.setattr(transport, "get_driver_env", spy)
    monkeypatch.delenv("NODE_OPTIONS", raising=False)  # this driver start runs in-process; a blocking preload would hang it
    with importlib.import_module(f"{package}.sync_api").sync_playwright():
        pass
    assert seen, f"{package} no longer builds its driver env via {transport.__name__}.get_driver_env; the NODE_OPTIONS fix is a no-op"


@pytest.fixture
def fake_engine_modules() -> Iterator[None]:
    """Forget the fake engine packages a test imports, so a rerun in the same process starts from a clean import."""
    before = set(sys.modules)
    yield
    for name in [n for n in sys.modules if n not in before and n.split(".", 1)[0].startswith("fakeengine")]:
        del sys.modules[name]
    importlib.invalidate_caches()


@pytest.mark.usefixtures("fake_engine_modules")
@pytest.mark.parametrize("layout", ["transport", "_transport"])
def test_install_wraps_the_module_that_exists_in_either_layout(layout: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Playwright >=1.65 has _impl/transport.py, older releases _impl/_transport.py; both must be hooked."""
    name = f"fakeengine_{layout.strip('_')}_{'u' if layout.startswith('_') else 'p'}"
    pkg = tmp_path / name
    (pkg / "_impl").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "_impl" / "__init__.py").write_text("")
    (pkg / "_impl" / f"{layout}.py").write_text("def get_driver_env():\n    return {'NODE_OPTIONS': '--require /x.js --no-warnings'}\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(playwright_env, "_ENGINES", (name,))
    playwright_env.install_clean_driver_env(name)
    mod = __import__(f"{name}._impl.{layout}", fromlist=["x"])
    assert mod.get_driver_env() == {"NODE_OPTIONS": "--no-warnings"}
    playwright_env.install_clean_driver_env(name)  # idempotent
    assert mod.get_driver_env() == {"NODE_OPTIONS": "--no-warnings"}


@pytest.mark.usefixtures("fake_engine_modules")
def test_install_fails_loudly_when_no_transport_module_or_no_hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pkg = tmp_path / "fakeengine2"
    (pkg / "_impl").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "_impl" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(playwright_env, "_ENGINES", ("fakeengine2",))
    with pytest.raises(ImportError, match="none of"):
        playwright_env.install_clean_driver_env("fakeengine2")
    (pkg / "_impl" / "transport.py").write_text("x = 1\n")
    importlib.invalidate_caches()  # the finder cached _impl before the file existed; same-mtime dirs would hide it
    with pytest.raises(AttributeError):
        playwright_env.install_clean_driver_env("fakeengine2")


@pytest.mark.parametrize("package", ["playwright", "patchright"])
def test_real_installed_engine_is_hooked(package: str) -> None:
    pytest.importorskip(package)
    transport = playwright_env.driver_transport_module(package)
    assert transport.__name__.rsplit(".", 1)[1] in ("transport", "_transport")
    assert callable(transport.get_driver_env)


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
        async def new_page(self) -> _Page:
            return _Page()

    class _Pw:
        chromium = type("C", (), {"launch": staticmethod(lambda **k: _launch())})()

    async def _launch() -> _Browser:
        order.append("launch")
        return _Browser()

    class _Ctx:
        async def start(self) -> _Pw:
            order.append("start")
            return _Pw()

    monkeypatch.setattr(api, "async_playwright", lambda: _Ctx())
    monkeypatch.setattr(playwright_env, "install_clean_driver_env", lambda engine: order.append(f"install:{engine}"))
    asyncio.run(PlaywrightBrowserSandbox()._ensure_page())
    assert order == ["install:playwright", "start", "launch"]


@pytest.mark.parametrize(("browser_like", "engine"), [(False, "playwright"), (True, "patchright")])
def test_crawler_launch_installs_before_starting_the_browser(
    browser_like: bool, engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    monkeypatch.setattr(mod, "UndetectedAdapter", MagicMock())
    monkeypatch.setattr(mod, "install_clean_driver_env", lambda engine: order.append(f"install:{engine}"))
    fetcher = SimpleNamespace(_browser_configs={browser_like: object()})
    asyncio.run(mod.Crawl4AIFetcher._launch_crawler(fetcher, browser_like=browser_like))
    assert order == [f"install:{engine}", "start"]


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
