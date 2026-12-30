"""Shared fixtures for all unit tests."""

import importlib.abc
import importlib.machinery
import importlib.util
import ipaddress
import logging
import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import settings
from hypothesis.database import DirectoryBasedExampleDatabase

from tests.hang_dump import pytest_exception_interact  # noqa: F401  (a hook: pytest finds it by name)
from tests.query_text_log import install as _install_query_text_log
from tests.xdist_scopes import pytest_xdist_make_scheduler  # noqa: F401  (a hook: pytest finds it by name)

_install_query_text_log()
os.environ.setdefault("SECRET_KEY", "78aa78e734a5383b62cd145ce0e7037fa5496d3b899200385dd1cc44b2f70421")
# LiteLLM fetches its model price map from GitHub when imported unless told to use the copy it ships (H9).
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
# tiktoken downloads an encoding into $TMPDIR/data-gym-cache unless TIKTOKEN_CACHE_DIR holds it. LiteLLM ships
# cl100k_base and o200k_base there but newer releases point tiktoken at them only when its token counter is first
# imported, so on a fresh install every test that counted tokens before that dialled out (H9).
os.environ.setdefault(
    "TIKTOKEN_CACHE_DIR",
    os.path.join(os.path.dirname(importlib.util.find_spec("litellm").origin), "litellm_core_utils", "tokenizers"),
)
# Opik reports its own errors to Sentry; it skips that only when pytest is already imported, which a child process
# a test spawns has not.
os.environ["OPIK_SENTRY_ENABLE"] = "false"
# The agent harness's server setting is on by default (ADR-OPS-06 as amended 2026-11-20); set here too so the suite does
# not depend on the default. A test of the switch, its default or the opt-out sets or deletes it for its own duration.
os.environ.setdefault("AGENT_HARNESS_WORKER_ENABLED", "true")
# The security profile (ADR-OPS-07): unset reads compatibility. Most of this suite was written for the hardened
# defaults, so the process runs as a hardened install; a test of the compatibility profile deletes it for its duration.
os.environ.setdefault("PIPESHUB_HARDENED", "true")

# The code sandbox and Docker proxy settings in a checkout's `.env` (a developer's
# local stack) must not reach the tests: their defaults are what the tests pin, and
# a test that needs a value sets it itself. The app loads `.env` at import with
# `load_dotenv()`, which only fills variables that are unset, so a blank value is not
# an option here (several of these read an empty string as a value); instead the
# loader drops these from what it adds. Values set in the shell that runs the tests
# (such as SANDBOX_TEST_IMAGE) are kept.
_DOTENV_DROPPED_PREFIXES = ("SANDBOX_", "DOCKER_PROXY_")


def _install_dotenv_filter() -> None:
    try:
        import dotenv
        import dotenv.main
    except ImportError:  # pragma: no cover - python-dotenv is a dependency
        return
    real = dotenv.main.load_dotenv
    if getattr(real, "_drops_sandbox_settings", False):
        return

    def load_dotenv(*args: object, **kwargs: object) -> bool:
        before = {key for key in os.environ if key.startswith(_DOTENV_DROPPED_PREFIXES)}
        loaded = real(*args, **kwargs)
        for key in [k for k in os.environ if k.startswith(_DOTENV_DROPPED_PREFIXES) and k not in before]:
            del os.environ[key]
        return loaded

    load_dotenv._drops_sandbox_settings = True  # type: ignore[attr-defined]
    dotenv.load_dotenv = load_dotenv
    dotenv.main.load_dotenv = load_dotenv


_install_dotenv_filter()

# The suite exercises the real metrics backend whatever the edition default. Set before the first app import below:
# the logger loads app.plugins.telemetry.backend, which picks the backend once, at import.
os.environ.setdefault("TELEMETRY_COLLECTION_FLAG", "true")

# Importing this configures the root logger (INFO, a stderr handler), as it does in every service. Imported
# here so a narrow selection logs like the full run, whichever test module would have imported it first (FLK3).
import app.utils.logger  # noqa: F401, E402
from app.utils.process_hardening import disable_vendor_telemetry  # noqa: E402 - after the .env filter above
from tests.support.no_network import NetworkGuard  # noqa: E402 - after the .env filter above
from tests.support.opt_in_lanes import OPT_IN_LANES  # noqa: E402 - after the .env filter above
from tests.support.stress_marker import skip_stress_tests  # noqa: E402 - after the .env filter above

# Loaded before any test module is collected, so module-level sys.modules edits are checked too. Registered only here:
# importing it directly as well would import it before pytest can rewrite its asserts.
pytest_plugins = ("tests.support.sys_modules_guard", "tests.support.search_route_guard")
# Before the optional-package probes below load onnxruntime, whose uploader is native and bypasses NetworkGuard.
disable_vendor_telemetry()

# The application announces platform events; the telemetry plug-in turns them into metrics. Listening for the whole
# session, as a running service does, lets a test read the metric an action produced. Subscribed here once: the
# service entry modules a test imports load the plug-ins too, and find these handlers already listening.
from app import platform_events as _platform_events  # noqa: E402 - after the flag above, which the plug-in reads at import
from app.plugins.telemetry import listeners as _telemetry_listeners  # noqa: E402
from app.plugins.telemetry.flag import set_collection_consent  # noqa: E402

_telemetry_listeners.subscribe(_platform_events.on)

# Tests never send traces to a real Opik account. Blank values (not removed ones) also stop a
# later `load_dotenv()` from filling them in from a checkout's `.env`, and the empty config file
# keeps the SDK from reading a developer's `~/.opik.config`.
for _opik_var in ("OPIK_API_KEY", "OPIK_WORKSPACE", "OPIK_URL_OVERRIDE", "OPIK_PROJECT_NAME"):
    os.environ[_opik_var] = ""
os.environ["OPIK_TRACK_DISABLE"] = "true"
_EMPTY_OPIK_CONFIG = os.path.join(tempfile.gettempdir(), f"pipeshub-tests-empty-opik-{getattr(os, "getuid", os.getpid)()}.config")
with open(_EMPTY_OPIK_CONFIG, "w", encoding="utf-8") as _opik_config:
    _opik_config.write("[opik]\n")
os.environ["OPIK_CONFIG_PATH"] = _EMPTY_OPIK_CONFIG

# Installed at import, before the optional-package probes below import anything that might dial.
_network_guard = NetworkGuard.from_env()
if _network_guard is not None:
    _network_guard.install()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_stress_tests(config, items)
    expression = config.getoption("markexpr") or ""
    closed = [lane for lane in OPT_IN_LANES if lane not in expression]
    if not closed:
        return
    kept, deselected = [], []
    for item in items:
        (deselected if any(item.get_closest_marker(lane) for lane in closed) else kept).append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = kept


def pytest_configure(config: pytest.Config) -> None:
    if _network_guard is not None:
        _network_guard.register(config)
    if config.pluginmanager.hasplugin("timeout"):
        from tests.support.timeout_backstop import FixtureDeadline, TimeoutBackstop

        config.pluginmanager.register(TimeoutBackstop(), "pxh-timeout-backstop")
        config.pluginmanager.register(FixtureDeadline(), "pxh-fixture-deadline")
    _own_sandbox_objects()


def _own_sandbox_objects() -> None:
    """SBXLEAK: the sandboxes, networks and volumes a broker makes in this run carry this process's and this run's
    labels, and are removed when the session ends or the process does (``tests/support/sandbox_reaper.py``)."""
    from tests.support import docker_session, sandbox_reaper

    _ = sandbox_reaper.start_owner()
    try:
        sandbox_reaper.label_broker_objects()
    except ImportError:
        return
    docker_session.at_exit(sandbox_reaper.finalize)
    if sandbox_reaper.owns_run():
        sandbox_reaper.install_sigterm()
        sandbox_reaper.sweep_dead_runs_in_background()

# TEST-STRATEGY §2: PRs replay the same examples; the nightly lane (`--hypothesis-profile=nightly`) searches
# wider and keeps what it found, uploaded when it fails. A test that pins `max_examples` opts out of both.
settings.register_profile("ci", derandomize=True, max_examples=200, deadline=None, database=None, print_blob=True)
settings.register_profile(
    "nightly",
    max_examples=5_000,
    deadline=None,
    database=DirectoryBasedExampleDatabase(".hypothesis/examples"),
    print_blob=True,
)
settings.load_profile("ci")


# Switches a test world pins for its scope (``world.deployment()``). ``monkeypatch.setenv`` inside a
# ``patch.dict(os.environ)`` scope puts back the patched value once the patch has undone itself, and every later test
# of the process then runs with that deployment. A module may hold such a world for all its tests (a module-scoped
# fixture), so the check is at the module's edges: what the module found is what it must leave.
_DEPLOYMENT_SWITCHES = ("PIPESHUB_ENABLE_SKILLS", "PIPESHUB_ENABLE_CODE_EXECUTION", "MCP_TOOL_APPROVALS",
                        "REFRESH_INTENT_WRITE")


@pytest.fixture(autouse=True, scope="module")
def _no_deployment_switch_left_behind(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fails the module that left a deployment switch changed, after putting back what it found so the tests after it
    do not inherit it. Module-scoped and first of the autouse fixtures, so it is torn down after every fixture of the
    module, monkeypatch's included."""
    found = {name: os.environ.get(name) for name in _DEPLOYMENT_SWITCHES}
    yield
    left = {name: os.environ.get(name) for name in _DEPLOYMENT_SWITCHES if os.environ.get(name) != found[name]}
    for name in left:
        value = found[name]
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    if left:
        pytest.fail(f"{request.node.nodeid} left {left} in the environment for the modules after it", pytrace=False)


@pytest.fixture(autouse=True)
def _no_pinned_profile_epoch() -> Iterator[None]:
    """The deployment-profile epoch is pinned once per process and database (``app.core.db.uow._boot_epoch``): a test that started a database on
    one epoch would otherwise refuse every database a later test in the worker starts on another."""
    yield
    module = sys.modules.get("app.core.db.uow")
    if module is not None:
        module._boot_epoch.clear()


@pytest.fixture(autouse=True)
def _custom_sources_were_listed_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A push is refused until start-up has listed the custom sources (``credentials.sources_listed``), and no test
    goes through start-up. One that is about that check sets the flag itself. Only when the module is loaded."""
    credentials = sys.modules.get("app.connectors.sources.custom_source.credentials")
    if credentials is not None:
        monkeypatch.setattr(credentials, "sources_listed", True)


@pytest.fixture(autouse=True)
def _telemetry_consent_on() -> None:
    # A test whose stored config switches Data Collection off would leave it off for later tests.
    set_collection_consent(True)


@pytest.fixture(autouse=True)
def _no_app_types_learned() -> Iterator[None]:
    """The app types the link rule reads (``learn_app_types``) are process-wide: one a test learned must not decide a
    later test's links. Loaded only when the test module imported the models."""
    module = sys.modules.get("app.models.entities")
    if module is not None:
        module.forget_app_types()
    yield
    module = sys.modules.get("app.models.entities")
    if module is not None:
        module.forget_app_types()


@pytest.fixture(autouse=True)
def _fresh_lane_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    # The lane maps producers share are process-wide. One a test left behind
    # made every later stale-recovery pass run lane upkeep against a Redis
    # that is not there, seconds per pass.
    from app.services.messaging.lanes import assignment

    monkeypatch.setattr(assignment, "_shared", {})


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # The forced exit below must report the run's own outcome.
    session.config._exitcode = int(exitstatus)
    # Last, so xdist's workers are down before the run's own process removes what any of them left (SBXLEAK).
    from tests.support import sandbox_reaper

    sandbox_reaper.finalize()


def pytest_unconfigure(config):
    """Force-exit the process when running under xdist to prevent hangs
    caused by unawaited async coroutines keeping worker threads alive."""
    if os.environ.get("PYTEST_XDIST_WORKER") or getattr(config.option, "numprocesses", None):
        from tests.support import docker_session

        # os._exit skips atexit: what a test process registered to remove at exit is removed here (SBXLEAK).
        docker_session.run_exit_handlers()
        # os._exit skips the interpreter's own flush, which dropped the summary.
        sys.stdout.flush()
        sys.stderr.flush()
        # A run that never reached sessionfinish did not pass.
        os._exit(getattr(config, "_exitcode", pytest.ExitCode.INTERNAL_ERROR))

# ---------------------------------------------------------------------------
# Auto-mock optional third-party modules that may not be installed in the
# test environment.  This runs at *import time* — before any test module or
# application code is collected — so that ``from arango import ArangoClient``
# and similar top-level imports succeed even when the package isn't present.
# ---------------------------------------------------------------------------

# Track the EXACT dotted names that should be mocked. Any submodule of an
# explicitly-mocked name is also covered, but the mock is NEVER extended up
# to a broader root. That is critical: ``azure.storage.fileshare`` being
# unavailable must not cause real ``azure.identity`` imports to be
# intercepted by the mock layer.
_MOCK_PACKAGE_NAMES: set = set()


class _MockFinder(importlib.abc.MetaPathFinder):
    """A meta-path finder that intercepts imports for mocked packages and
    auto-creates mock modules for any submodule access."""

    def _matches(self, fullname: str) -> bool:
        for name in _MOCK_PACKAGE_NAMES:
            if fullname == name or fullname.startswith(name + "."):
                return True
        return False

    def find_spec(self, fullname, path, target=None):
        if not self._matches(fullname):
            return None
        # Ensure mock is installed in sys.modules
        self.load_module(fullname)
        return importlib.machinery.ModuleSpec(fullname, self, is_package=True)

    def create_module(self, spec):
        return sys.modules.get(spec.name)

    def exec_module(self, module):
        pass

    def find_module(self, fullname, path=None):
        if self._matches(fullname):
            return self
        return None

    def load_module(self, fullname):
        if fullname in sys.modules:
            return sys.modules[fullname]
        mod = MagicMock()
        mod.__path__ = []
        mod.__name__ = fullname
        mod.__spec__ = importlib.machinery.ModuleSpec(fullname, self)
        mod.__file__ = None
        mod.__loader__ = self
        mod.__package__ = fullname
        sys.modules[fullname] = mod
        return mod


_mock_finder = _MockFinder()
sys.meta_path.insert(0, _mock_finder)


def _ensure_module(name: str) -> None:
    """Insert a MagicMock into sys.modules for *name* if it is not importable."""
    if name in sys.modules:
        return
    try:
        __import__(name)
    except (
        ImportError,
        ModuleNotFoundError,
        RuntimeError,
        OSError,
        AttributeError,
        TypeError,
    ):
        # Remove any partially-loaded submodules to avoid stale state
        to_remove = [k for k in sys.modules if k == name or k.startswith(name + ".")]
        for k in to_remove:
            del sys.modules[k]
        # Register this exact dotted name (and, to make ``import X.Y`` work,
        # every parent package that was not already importable) so the
        # meta-path finder can intercept subsequent imports. We intentionally
        # do NOT hoist up to the root because doing so would make the finder
        # intercept unrelated sibling subpackages (e.g. mocking
        # ``azure.storage.fileshare`` must not mask real ``azure.identity``).
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            dotted = ".".join(parts[:i])
            try:
                __import__(dotted)
            except Exception:  # pragma: no cover - defensive
                _MOCK_PACKAGE_NAMES.add(dotted)
                _mock_finder.load_module(dotted)


# Only mock packages that may genuinely be absent in the test environment.
# Do NOT mock packages that are installed — it breaks their real behavior.
_OPTIONAL_PACKAGES = [
    "arango",
    "torch",
    "safetensors",
    "dropbox",
    "google.cloud",
    "google.cloud.storage",
    "azure.storage.fileshare",
    "sentence_transformers",
    # LangChain*: declared in pyproject — must not be MagicMock stubs or
    # isinstance(..., ChatOpenAI) and PydanticOutputParser break in unit tests.
    "litellm",
    "qdrant_client",
    "fastembed",
    "etcd3",
    "docling",
    "docling_core",
    "chardet",
    "talon",
    "crawl4ai",
    "cv2",
    "spacy",
    "openpyxl",
    "pdfplumber",
    "celery",
    "aiokafka",
    "github",
    "kiota_abstractions",
    "kiota_authentication_azure",
    "kiota_http",
    "msgraph",
    "msgraph_core",
    "slack_sdk",
    "selectolax",
    "trafilatura",
]

# docling_parse embeds a native C extension (pdf_parsers) that terminates the
# process with STATUS_ENTRYPOINT_NOT_FOUND on some Windows builds.  Python's
# exception system cannot intercept a fatal OS-level exit, so _ensure_module()
# would crash rather than mock.  Register the entire docling_parse namespace as
# a mock *before* _ensure_module("docling") runs, so the MockFinder intercepts
# every ``from docling_parse.xxx import ...`` before the native DLL is touched.
_MOCK_PACKAGE_NAMES.add("docling_parse")
_mock_finder.load_module("docling_parse")

# talon imports cchardet, which has no Python 3.12 build and is excluded from installs
# ([tool.uv] in pyproject.toml). Production aliases it to chardet before importing talon
# (gmail/talon_utils.py); without the same alias here the talon probe below fails and
# every Gmail test silently runs against a MagicMock talon.
try:
    import cchardet  # noqa: F401
except ImportError:
    try:
        import chardet as _chardet
    except ImportError:
        _chardet = None
    if _chardet is not None:
        sys.modules["cchardet"] = _chardet

for _pkg in _OPTIONAL_PACKAGES:
    _ensure_module(_pkg)

# ``docling`` may be installed as an incomplete stub/namespace (importable root
# but missing datamodel/document_converter). Force-mock the submodules production
# code needs so connector/query unit tests can import without a full docling install.
try:
    __import__("docling.datamodel.document")
    __import__("docling.document_converter")
except Exception:
    for _dotted in (
        "docling",
        "docling.datamodel",
        "docling.datamodel.document",
        "docling.document_converter",
    ):
        _MOCK_PACKAGE_NAMES.add(_dotted)
        for _k in [k for k in list(sys.modules) if k == _dotted or k.startswith(_dotted + ".")]:
            del sys.modules[_k]
        _mock_finder.load_module(_dotted)


# ---------------------------------------------------------------------------
# Inject a minimal Document stub into the mocked langchain_core.documents so
# that production code calling Document(page_content=..., metadata=...) and
# tests using isinstance(c, Document) / c.page_content both work correctly
# even when langchain_core is not installed.
# ---------------------------------------------------------------------------

class _DocumentStub:
    """Minimal langchain_core Document stub for tests."""

    def __init__(self, page_content: str = "", metadata=None, **kwargs):
        self.page_content = page_content
        self.metadata = metadata if metadata is not None else {}

    def __repr__(self) -> str:
        return f"Document(page_content={self.page_content!r})"


def _inject_document_stub() -> None:
    import types

    # When langchain_core is installed, use the real documents module so
    # transitive imports (e.g. langchain_aws -> BaseDocumentCompressor) work.
    try:
        import langchain_core  # noqa: F401
        return
    except ImportError:
        pass

    for mod_name in ("langchain_core.documents", "langchain_core.documents.base"):
        if mod_name not in sys.modules:
            mod = types.ModuleType(mod_name)
            mod.__path__ = []  # type: ignore[attr-defined]
            sys.modules[mod_name] = mod
        sys.modules[mod_name].Document = _DocumentStub  # type: ignore[attr-defined]


_inject_document_stub()


@pytest.fixture(autouse=True)
def _toolset_registry_kept() -> Iterator[None]:
    """Every test gets the process-wide ToolsetRegistry back as it found it (instance and toolsets): tests that
    replace, clear or fill it otherwise decide what every later test in that xdist worker sees (H5: ET-3 read 5 fake
    toolsets, NE-1 read none). Not imported before the test: it was empty, and is left empty (same instance, which
    modules imported during the test may hold)."""
    module = sys.modules.get("app.agents.registry.toolset_registry")
    if module is None:
        yield
        module = sys.modules.get("app.agents.registry.toolset_registry")
        instance = None if module is None else module.ToolsetRegistry._instance
        if instance is not None and getattr(instance, "_initialized", False):
            instance._toolsets = {}
        return
    from tests.support.toolset_registry import toolset_registry_restored

    with toolset_registry_restored():
        yield


@pytest.fixture(autouse=True)
def _opik_client_ended() -> Iterator[None]:
    """An Opik client a test built is ended after it: its threads otherwise dial Opik Cloud for the rest of the
    worker, and a later test that records connects saw them (H8: test_model_egress)."""
    from tests.support.opik_client import opik_global_client_ended

    with opik_global_client_ended():
        yield


@pytest.fixture(autouse=True)
def _vrid_lease_binding_is_per_test() -> Iterator[None]:
    """The lease manager that guards virtual records is a class attribute (``VectorStore.vrid_leases``), set by the service's
    start-up. A test that runs that start-up (test_indexing_main) left it bound, and every later test in the process then
    guarded a virtual record on a lease store that was not there: the guard reported its records busy, and deletes kept them."""
    module = sys.modules.get("app.modules.transformers.vectorstore")
    before = None if module is None else module.VectorStore.vrid_leases
    yield
    module = sys.modules.get("app.modules.transformers.vectorstore")
    if module is not None:
        module.VectorStore.vrid_leases = before


@pytest.fixture(autouse=True)
def _membership_sync_publisher_binding_is_per_test() -> Iterator[None]:
    """The publisher of a deferred membership sync is a class attribute too, set by the same start-up: left bound, a later test
    whose resync times out would publish on an earlier test's producer."""
    module = sys.modules.get("app.modules.transformers.vectorstore")
    before = None if module is None else module.VectorStore.membership_sync_publisher
    yield
    module = sys.modules.get("app.modules.transformers.vectorstore")
    if module is not None:
        module.VectorStore.membership_sync_publisher = before


@pytest.fixture(autouse=True)
def _membership_seq_is_per_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The membership token store is chosen by the deployment's Redis mode, and the refused mark's graph is registered by the vector store
    that is built. A test gets an in-memory store and no registered graph, so no test dials a Redis that is not there and none sees
    another's mark."""
    from app.services.vector_db import membership_seq
    from tests.support.membership_seq import InMemoryMembershipSeq

    store = InMemoryMembershipSeq()
    monkeypatch.setattr(membership_seq, "membership_seq", lambda: store)
    monkeypatch.setattr(membership_seq._wiring, "graph", None)
    monkeypatch.setattr(membership_seq._wiring, "config_service", None)
    monkeypatch.setattr(membership_seq._wiring, "no_writer_logged", False)
    yield


@pytest.fixture(autouse=True)
def _scope_generation_is_per_test() -> Iterator[None]:
    """The scope generation a service resolves at start is process-wide (``scope_fields._resolved``). A test that runs a
    service's start-up with a stubbed configuration leaves it unavailable (-2), and every later test in that xdist worker
    then judges no stamp current (test_structural_writers failed after test_query_main)."""
    module = sys.modules.get("app.services.permissions.scope_fields")
    before = None if module is None else module._resolved["generation"]
    yield
    module = sys.modules.get("app.services.permissions.scope_fields")
    if module is not None:
        module._resolved["generation"] = before


def _clear_gone_state() -> None:
    stats = sys.modules.get("app.services.graph_db.postgres.connector_stats")
    if stats is not None:
        stats._tidied.clear()
    status = sys.modules.get("app.services.graph_db.postgres.record_status")
    if status is not None:
        status._whole.clear()
    gone = sys.modules.get("app.services.graph_db.postgres.kg.gone")
    if gone is not None:
        gone._cursor.clear()
        gone._due.clear()
        gone._fast.clear()


@pytest.fixture(autouse=True)
def _gone_cleanup_state_is_per_test() -> Iterator[None]:
    """The connector stats keep the orgs they have tidied, record_status those read whole, and kg.gone each org's sweep cursor and pace, per process: one test must not decide
    whether a later one, reusing an org against fresh storage, tidies or sweeps."""
    _clear_gone_state()
    yield
    _clear_gone_state()


@pytest.fixture(autouse=True)
def _provider_pauses_are_per_test() -> Iterator[None]:
    """A 429 pauses its provider key for the whole process, and lost entity points are asked for once in ten minutes: a
    later test must meet neither."""
    yield
    for name, reset in (
        ("app.services.llm_gateway.throttle_pause", "forget_pauses"), ("app.modules.indexing.entity_index_repair", "forget_marks"),
    ):
        module = sys.modules.get(name)
        if module is not None:
            getattr(module, reset)()


@pytest.fixture(autouse=True)
def _indexing_gate_is_per_test() -> Iterator[None]:
    """The AI-mode gate a service installs at start is process-wide (``app.modules.pipeline.ai_mode``). One a test left
    behind, over a stubbed configuration, would make every later indexing test in the worker refuse its model steps."""
    yield
    module = sys.modules.get("app.modules.pipeline.ai_mode")
    if module is not None:
        module.reset_indexing_gate()


@pytest.fixture(autouse=True)
def _sse_shutdown_state_is_per_test() -> Iterator[None]:
    """sse_starlette ends every SSE stream in the process once a uvicorn server it watched saw an exit
    (``AppStatus.should_exit``, a process-wide flag nothing resets). A test that stops a server must not end a
    later test's MCP streams: they came back cut ("ASGI callable returned without completing response")."""
    yield
    sse = sys.modules.get("sse_starlette.sse")
    if sse is not None:
        sse.AppStatus.should_exit = False


@pytest.fixture(autouse=True)
def _tracemalloc_stops_with_its_test() -> Iterator[None]:
    """A test that measures memory and times out between ``tracemalloc.start()`` and ``stop()`` would leave tracing on for every
    later test of its worker, which runs them several times slower (two byte-budget tests then ran past the job's limit)."""
    import tracemalloc

    was_tracing = tracemalloc.is_tracing()
    yield
    if not was_tracing and tracemalloc.is_tracing():
        tracemalloc.stop()


@pytest.fixture(autouse=True)
def _reset_default_backpressure_coordinator():
    """ParsingClient/DoclingClient default to a process-wide
    BackpressureCoordinator singleton when the caller doesn't pass one
    explicitly (see app.services.messaging.backpressure) — without a reset,
    a 429 signalled in one test's client would leak a pause into unrelated
    tests constructed later in the same worker process."""
    from app.services.messaging.backpressure import set_default_backpressure_coordinator
    set_default_backpressure_coordinator(None)
    yield
    set_default_backpressure_coordinator(None)


@pytest.fixture(autouse=True)
def _fresh_process_retry_budget() -> Iterator[None]:
    """The retry budget (``spend_guard.retry_policy``) is one per process and shared by the LLM and embeddings gateways;
    a test that fails many calls on purpose must not leave the next one with no retries to spend."""
    from app.services.spend_guard.retry_policy import (
        RETRY_BUDGET_CAPACITY,
        process_retry_budget,
    )

    process_retry_budget().refund(RETRY_BUDGET_CAPACITY)
    yield


@pytest.fixture(autouse=True)
def _reset_narrow_access_memo() -> Iterator[None]:
    """Search remembers, per process, scopes its container filter could not
    serve. A scope marked in one test must not route another test's search."""
    retrieval = sys.modules.get("app.modules.retrieval.retrieval_service")
    if retrieval is not None:
        retrieval.narrow_access_memo.clear()
    yield
    retrieval = sys.modules.get("app.modules.retrieval.retrieval_service")
    if retrieval is not None:
        retrieval.narrow_access_memo.clear()


@pytest.fixture(autouse=True)
def _reset_reply_ends() -> Iterator[None]:
    """The transports remember, per process, which model endpoints say why a reply ended. What one test's fake server
    taught must not make another test's reply, which says nothing about its end, read as cut off."""
    reply_end = sys.modules.get("harness_core.models.transports.reply_end")
    if reply_end is not None:
        reply_end.REPLY_ENDS.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_code_repo_cache() -> Iterator[None]:
    """The code-graph routes remember, per process, connectors' repos and who may read them. One test's
    entries must not resolve a repo in another."""
    module = sys.modules.get("app.agents.actions.code_graph.repo_cache")
    if module is not None:
        module.CACHE.reset()
    yield
    module = sys.modules.get("app.agents.actions.code_graph.repo_cache")
    if module is not None:
        module.CACHE.reset()


@pytest.fixture(autouse=True)
def _reset_log_once() -> Iterator[None]:
    """``log_once`` remembers, per process, when each key last logged. A line throttled in one
    test must not be silenced, or its flag left unset, in another."""
    logging_fields = sys.modules.get("app.utils.logging_fields")
    if logging_fields is not None:
        logging_fields._log_once_last.clear()
    yield


@pytest.fixture(autouse=True)
def _no_loop_lag_monitor_left_registered() -> Iterator[None]:
    """A started ``LoopLagMonitor`` registers for its loop's thread; one a test never stopped must not answer
    ``loop_held_seconds`` in the next test on that thread."""
    yield
    loop_lag_monitor = sys.modules.get("app.utils.loop_lag_monitor")
    if loop_lag_monitor is not None:
        with loop_lag_monitor._monitors_lock:
            loop_lag_monitor._monitors.clear()


@pytest.fixture(autouse=True)
def _no_dns_for_model_endpoints(monkeypatch):
    """A model health check looks its endpoint's name up before calling it; unit tests must
    not reach a resolver, so every name resolves to a public address. Tests of the lookup
    set their own answers."""
    aimodels = sys.modules.get("app.utils.aimodels")
    if aimodels is not None:
        monkeypatch.setattr(aimodels, "_resolved_addresses", lambda host: [ipaddress.ip_address("93.184.216.34")])


@pytest.fixture
def flow_guard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The durable loop with the flow guard off (UX1). For rigs that compare it with today's loop or replay
    recordings made without the guard: the guard is a deliberate difference (an external write after a read
    waits for a person), tested on its own in test_ux1_flow_default.py and the SEC1/SEC2 flow tests."""
    monkeypatch.setenv("HARNESS_FLOW_GUARD", "false")


# MG-15: every model built through ``app/utils/llm.py`` asks the placement verdicts first. The unit and eval trees
# test something else, so they run where no placement rule refuses a call; the other trees bring their own.
_PUBLISHED_PLACEMENT_TREES = frozenset({"unit", "evals"})
_TESTS_DIR = Path(__file__).resolve().parent


@pytest.fixture(autouse=True)
def _published_placement_in_unit_and_eval_trees(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A module that tests placement itself sets ``PLACEMENT_UNDER_TEST = True`` and gives its own document."""
    try:
        tree = request.path.resolve().relative_to(_TESTS_DIR).parts[0]
    except ValueError:
        return
    if tree in _PUBLISHED_PLACEMENT_TREES and not getattr(request.module, "PLACEMENT_UNDER_TEST", False):
        from tests.support.model_placement import no_placement_pin

        no_placement_pin(monkeypatch)


@pytest.fixture(autouse=True)
def _followups_off(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Suggested next questions (UX5) are one more model call after every answered top-level run; scripted models,
    the parity rigs and the replay corpora script none, so tests run without them unless marked ``followups``
    (test_ux5_followups.py and the assembler's wiring test)."""
    if request.node.get_closest_marker("followups") is not None:
        return
    # By import path: a test that imports the assembler only inside its body (a durable run first in its worker)
    # must still see the switch off.
    monkeypatch.setattr("app.harness.assembly.assembler.FOLLOWUP_SUGGESTIONS", False)


@pytest.fixture(autouse=True)
def _memory_extraction_off(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lasting facts a person says in passing (ADR-MEM-02) are one more model call after an answered top-level run
    that may write user memories; scripted models script none, so tests run without it unless marked
    ``memory_extraction``."""
    if request.node.get_closest_marker("memory_extraction") is not None:
        return
    monkeypatch.setattr("app.harness.assembly.assembler.MEMORY_EXTRACTION", False)


# The harness switch as the code reads it, kept before the session-wide patch below.
_REAL_HARNESS_ENABLED: list[Callable[[], bool]] = []


@pytest.fixture(scope="session", autouse=True)
def _mcp_hub_default_off() -> Iterator[None]:
    """D-MCP-1 turned the MCP hub on for harness runs wherever the harness is. Tests written before it say "hub off"
    by leaving ``MCP_HUB`` unset, harness assembly tests included, so an unset flag stays off here unless a test is
    marked ``mcp_hub_default`` (``test_dmcp1_baseline.py``, ``test_dmcp1_surface.py``); a test that sets ``MCP_HUB``
    gets what it set. No environment is changed, so no process a test starts sees a different harness switch.

    Session-wide, so a module- or class-scoped fixture that drives a run before any test's own fixtures (the
    long-task rig's) sees the same default as the tests do."""
    from app.harness.mcp_hub import settings as hub_settings

    _REAL_HARNESS_ENABLED.append(hub_settings.harness_enabled)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hub_settings, "harness_enabled", lambda: False)
        yield


@pytest.fixture(autouse=True)
def _mcp_hub_real_default(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A test marked ``mcp_hub_default`` reads the code's real harness switch."""
    if request.node.get_closest_marker("mcp_hub_default") is None:
        return
    monkeypatch.setattr("app.harness.mcp_hub.settings.harness_enabled", _REAL_HARNESS_ENABLED[0])


@pytest.fixture
def logger():
    """Provide a silent logger for tests."""
    log = logging.getLogger("test")
    previous_level = log.level
    log.setLevel(logging.CRITICAL)
    yield log
    # "test" is the parent of every test.* logger, so a level left behind here
    # silences them in every later test, and caplog then sees nothing.
    log.setLevel(previous_level)


@pytest.fixture(autouse=True)
def _search_route_is_the_shipped_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SEARCH_CONTAINER_FILTER`` is read once at import, from the shell that started pytest. Every test starts on the
    shipped record-scoped route whatever that shell exported, so a developer with the switch on sees the same results as
    CI; ``container_filter_on`` (requested after this runs) turns the container route on."""
    pin_shipped_search_route(monkeypatch)


def pin_shipped_search_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patches the constant when retrieval is imported; otherwise unsets the variable, so a test that imports it later
    (in its body or a fixture, in a narrow selection) still reads the record-scoped route."""
    module = sys.modules.get("app.modules.retrieval.retrieval_service")
    if module is not None:
        monkeypatch.setattr(module, "SEARCH_CONTAINER_FILTER", False)
    else:
        monkeypatch.delenv("SEARCH_CONTAINER_FILTER", raising=False)


@pytest.fixture
def container_filter_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Searches may take the container filter, as with ``SEARCH_CONTAINER_FILTER=on``: what the tests of that
    path describe. It is off by default, and read once at import, so the module constant is patched."""
    import app.modules.retrieval.retrieval_service as retrieval_service

    monkeypatch.setattr(retrieval_service, "SEARCH_CONTAINER_FILTER", True)


@pytest.fixture
def container_filter_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Searches keep the record-scoped path, the shipped default, whatever the environment says: for a test whose world
    writes the membership arrays (so a store would serve containers) but means the record-id route."""
    import app.modules.retrieval.retrieval_service as retrieval_service

    monkeypatch.setattr(retrieval_service, "SEARCH_CONTAINER_FILTER", False)


@pytest.fixture
def mock_graph_provider():
    """Mock IGraphDBProvider with common async methods."""
    from app.services.graph_db.interface.graph_db_provider import (
        AccessCheck,
        AccessibleContainers,
    )

    provider = AsyncMock()
    provider.get_accessible_virtual_record_ids = AsyncMock(return_value={})

    async def _copies(user_id, org_id, filters=None, time_range=None, *, exclude_app_ids=frozenset(), **typed) -> dict:
        # Every enumerated vrid has one record here: what a test stubs on the one-record map. A test of shared
        # virtual record ids stubs this itself.
        found = await provider.get_accessible_virtual_record_ids(
            user_id=user_id, org_id=org_id, filters=filters, time_range=time_range,
            raise_on_error=True, exclude_app_ids=exclude_app_ids, **typed,
        )
        return {v: (r,) for v, r in found.items()}

    provider.get_accessible_virtual_record_copies = AsyncMock(side_effect=_copies)
    provider.get_user_by_user_id = AsyncMock(return_value={"email": "test@example.com"})
    provider.get_records_by_record_ids = AsyncMock(return_value=[])
    provider.get_document = AsyncMock(return_value={})
    # Stubbed explicitly rather than left to AsyncMock's auto-children: those
    # return a MagicMock, whose `fallback_reason` is truthy and whose sets are
    # empty, so the container path would take an arbitrary branch instead of an
    # obviously-unstubbed one. A test that wants containers overrides these.
    provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(fallback_reason="not stubbed in this test")
    )
    # Admits every node it is asked about; a test of a denial stubs it.
    provider.check_access = AsyncMock(
        side_effect=lambda _user_key, _org_id, *, node_ids=(), **_kwargs: AccessCheck(node_ids=frozenset(node_ids)),
    )
    return provider


@pytest.fixture
def mock_vector_db_service():
    """Mock IVectorDBService."""
    from unittest.mock import MagicMock as _MagicMock
    service = AsyncMock()
    service.filter_collection = AsyncMock(return_value=_MagicMock())
    service.query_nearest_points = AsyncMock(return_value=[])
    # get_capabilities and get_service_name are synchronous in the interface
    try:
        from app.services.vector_db.models import VectorDBCapabilities
        caps = VectorDBCapabilities(
            supports_sparse_vectors=False,
            supports_server_side_text_search=False,
        )
    except Exception:
        caps = _MagicMock()
        caps.supports_sparse_vectors = False
        caps.supports_server_side_text_search = False
    service.get_capabilities = _MagicMock(return_value=caps)
    service.get_service_name = _MagicMock(return_value="mock")
    service.transient_search_error = _MagicMock(return_value=None)
    from tests.support.write_batch import with_write_path_defaults

    return with_write_path_defaults(service)


@pytest.fixture
def mock_config_service():
    """Mock ConfigurationService."""
    service = AsyncMock()
    service.get_config = AsyncMock(return_value={
        "llm": [{"provider": "openai", "isDefault": True, "configuration": {"model": "gpt-4"}}],
        "embedding": [{"provider": "openai", "isDefault": True, "configuration": {"model": "text-embedding-3-small"}}],
    })
    return service


@pytest.fixture
def mock_blob_store():
    """Mock BlobStorage."""
    return MagicMock()


@pytest.fixture
def hard_delete_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The trash (``ENABLE_SOFT_DELETE``) is on by default; a module of hard-delete tests opts back into the old
    default with ``pytestmark = pytest.mark.usefixtures("hard_delete_by_default")``. A test that turns the flag on
    in its own settings still gets the trash."""
    from app.services.featureflag.config.config import CONFIG
    from app.services.featureflag.platform_settings import PLATFORM_FLAG_DEFAULTS

    monkeypatch.setitem(PLATFORM_FLAG_DEFAULTS, CONFIG.ENABLE_SOFT_DELETE, False)


@pytest.fixture(autouse=True)
def skill_blobs() -> Iterator[object]:
    """Skill files live in blob storage (`resource_blobs.py`); a test keeps them in memory. Ask for this fixture to
    look at what was stored."""
    from app.agents.agent_loop.skills.resource_blobs import (
        configure_skill_resource_blobs,
    )
    from tests.support.skill_blobs import InMemorySkillResourceBlobs

    blobs = InMemorySkillResourceBlobs()
    configure_skill_resource_blobs(blobs)
    yield blobs
    configure_skill_resource_blobs(None)
    # The shipped pack files, indexed once per process (`bundled_files`): a test that set or built the index must not
    # hand it to the next one.
    import app.agents.agent_loop.skills.bundled_files as bundled

    bundled._index = None  # pyright: ignore[reportPrivateUsage]
