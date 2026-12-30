"""``contracts/ai-mode/provider-targets.json`` against the code that builds the model clients.

The table says, per client builder and provider, which configuration field the client sends its requests to (or
null: a fixed vendor address, or no address an admin sets). A model may be declared local only through such a field,
so a row that names ``endpoint`` for a client that ignores it would let a cloud model pass as local. These checks read
each builder's source and derive the same table, so the two cannot drift; every registered provider must have a row,
and the Python and Node copies must be byte-identical to the source.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap
from typing import TYPE_CHECKING, Any

import pytest

import app.config.ai_models.providers  # noqa: F401 - registers every provider
import app.services.ai_models.decision.factory as decision_factory
import app.utils.aimodels as aimodels
from app.ai_mode.provider_targets import PROVIDER_TARGETS_PATH
from app.config.ai_models.registry import ai_model_registry
from app.config.ai_models.types import CAPABILITY_TO_MODEL_TYPE
from tests.cohesion.support import REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

SOURCE = REPO_ROOT / "contracts" / "ai-mode" / "provider-targets.json"
NODE_MODULE = REPO_ROOT / "backend" / "nodejs" / "apps" / "src" / "modules" / "ai_mode"
NODE_COPY = NODE_MODULE / "provider-targets.json"


def _table() -> dict[str, Any]:
    return json.loads(SOURCE.read_text(encoding="utf-8"))


def _reads_endpoint(node: ast.AST, endpoint_locals: frozenset[str] = frozenset()) -> bool:
    """Whether the code reads the ``endpoint`` configuration field (directly, through the decision helper, or through
    a local the function bound from it before its provider branches)."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Constant) and inner.value == "endpoint":
            return True
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and inner.func.id == "_endpoint":
            return True
        if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Load) and inner.id in endpoint_locals:
            return True
    return False


def _endpoint_locals(tree: ast.AST) -> frozenset[str]:
    """Locals a builder binds from the ``endpoint`` field, e.g. the Fireworks embeddings base URL resolved once before
    the provider branches and passed in its branch as ``base_url=fireworks_endpoint``."""
    return frozenset(
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and _reads_endpoint(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    )


# Names that mean a network client or an address. Builder code or a client class that names one is never "self".
NETWORK_MARKERS = frozenset({
    "aiohttp", "AsyncClient", "AsyncOpenAI", "base_url", "ClientSession", "endpoint", "genai", "grpc", "httpx",
    "OpenAI", "openai", "requests", "socket", "url", "urllib", "urlopen", "websocket", "websockets",
})
# The only modules a client class may import to count as running its model in process: a local inference runtime and
# standard-library helpers. Anything else (a vendor SDK, an HTTP library) makes the class not in process.
IN_PROCESS_IMPORTS = frozenset({"faster_whisper", "asyncio", "io"})
# PipesHub's own model server, at the deployment's address (`selfServers`), never an address from the entry.
SELF_SERVER_CLIENTS = frozenset({"get_embedding_server_embeddings"})
# Calls that only shape arguments.
ARGUMENT_HELPERS = frozenset({"bool", "int", "str"})


def _names(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for inner in ast.walk(node):
        if isinstance(inner, ast.Name):
            found.add(inner.id)
        elif isinstance(inner, ast.Attribute):
            found.add(inner.attr)
        elif isinstance(inner, ast.keyword) and inner.arg:
            found.add(inner.arg)
        elif isinstance(inner, ast.alias):
            found.update(inner.name.split("."))
        elif isinstance(inner, ast.ImportFrom) and inner.module:
            found.update(inner.module.split("."))
        elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
            found.add(inner.value)
    return found


def _imports(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for inner in ast.walk(node):
        if isinstance(inner, ast.Import):
            found.update(alias.name.split(".")[0] for alias in inner.names)
        elif isinstance(inner, ast.ImportFrom):
            found.add((inner.module or ".").split(".")[0] if inner.level == 0 else ".")
    return found


def _in_process_class(module: ModuleType, name: str) -> bool:
    """A class this module defines that imports only an in-process runtime and names no network client or address."""
    candidate = getattr(module, name, None)
    if not inspect.isclass(candidate) or candidate.__module__ != module.__name__:
        return False
    tree = ast.parse(textwrap.dedent(inspect.getsource(candidate)))
    return _names(tree).isdisjoint(NETWORK_MARKERS) and _imports(tree) <= IN_PROCESS_IMPORTS


def _target_of(code: ast.AST, module: ModuleType, endpoint_locals: frozenset[str] = frozenset()) -> str | None:
    """What the builder code sends requests to: ``endpoint``; ``self`` when every call it makes is PipesHub's own model
    server or a client class that runs in process, and it names no network client or address; otherwise None (a fixed
    vendor address, or code this derivation does not recognise)."""
    if _reads_endpoint(code, endpoint_locals):
        return "endpoint"
    if not _names(code).isdisjoint(NETWORK_MARKERS):
        return None
    calls = [n.func.id for n in ast.walk(code) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    kept = [name for name in calls if name not in ARGUMENT_HELPERS]
    if kept and all(name in SELF_SERVER_CLIENTS or _in_process_class(module, name) for name in kept):
        return "self"
    return None


def _from_branches(function: Callable[..., Any]) -> dict[str, str | None]:
    """``if provider == XProvider.Y.value:`` branches of a builder function: provider id -> its target."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    endpoint_locals = _endpoint_locals(tree)
    found: dict[str, str | None] = {}
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "provider"
        ):
            continue
        member = node.test.comparators[0]
        assert isinstance(member, ast.Attribute) and member.attr == "value", ast.dump(member)
        assert isinstance(member.value, ast.Attribute) and isinstance(member.value.value, ast.Name)
        provider_id = getattr(getattr(aimodels, member.value.value.id), member.value.attr).value
        found[provider_id] = _target_of(ast.Module(body=node.body, type_ignores=[]), aimodels, endpoint_locals)
    return found


def _from_registry(module: ModuleType, name: str) -> dict[str, str | None]:
    """A ``{provider: builder}`` dict of a module: provider id -> its target."""
    tree = ast.parse(inspect.getsource(module))
    for statement in tree.body:
        target = statement.target if isinstance(statement, ast.AnnAssign) else (
            statement.targets[0] if isinstance(statement, ast.Assign) else None
        )
        if not (isinstance(target, ast.Name) and target.id == name):
            continue
        assert isinstance(statement.value, ast.Dict)
        found: dict[str, str | None] = {}
        for key, value in zip(statement.value.keys, statement.value.values, strict=True):
            assert key is not None
            provider_id = eval(compile(ast.Expression(key), name, "eval"), vars(module))  # a constant key
            code: ast.AST = value
            if isinstance(value, ast.Name):
                code = ast.parse(textwrap.dedent(inspect.getsource(getattr(module, value.id))))
            elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                # A factory that returns the builder (`_openai_gateway(...)`): the factory's code is the builder's.
                code = ast.parse(textwrap.dedent(inspect.getsource(getattr(module, value.func.id))))
            found[provider_id] = _target_of(code, module)
        return found
    raise AssertionError(f"{module.__name__} has no {name}")


DERIVED: dict[str, Callable[[], dict[str, str | None]]] = {
    "chat": lambda: _from_branches(aimodels._get_generator_model_impl),
    "embedding": lambda: _from_branches(aimodels._get_embedding_model_impl),
    "imageGeneration": lambda: _from_registry(aimodels, "_IMAGE_BUILDERS"),
    "tts": lambda: _from_registry(aimodels, "_TTS_BUILDERS"),
    "stt": lambda: _from_registry(aimodels, "_STT_BUILDERS"),
    "decision": lambda: _from_registry(decision_factory, "_DECISION_BUILDERS"),
}


@pytest.mark.parametrize("copy", [PROVIDER_TARGETS_PATH, NODE_COPY], ids=["python", "node"])
def test_every_copy_is_byte_identical_to_the_source(copy) -> None:
    assert copy.is_file(), f"{copy.relative_to(REPO_ROOT)} is missing: copy contracts/ai-mode/provider-targets.json"
    assert copy.read_bytes() == SOURCE.read_bytes(), f"{copy.relative_to(REPO_ROOT)} differs from the source"


def test_node_imports_its_copy_so_it_ships_in_the_build() -> None:
    imports = [
        path.name
        for path in NODE_MODULE.glob("*.ts")
        if re.search(r"""from\s+['"]\./provider-targets\.json['"]""", path.read_text(encoding="utf-8"))
    ]
    assert imports, "no module under src/modules/ai_mode imports ./provider-targets.json"


def test_the_table_names_one_builder_per_derivation() -> None:
    assert set(_table()["builders"]) == set(DERIVED) == set(_table()["targets"])


@pytest.mark.parametrize("builder", sorted(DERIVED))
def test_each_row_is_what_the_client_builder_reads(builder: str) -> None:
    """A row naming ``endpoint`` for a client that ignores it would let a cloud model pass as local; a row naming
    null for a client that uses it only refuses a local model. Both are caught here."""
    assert _table()["targets"][builder] == DERIVED[builder](), (
        f"provider-targets.json `{builder}` differs from {_table()['builders'][builder]['source']}: re-derive the row "
        "from the client code, then copy the file to the Python and Node copies"
    )


def test_every_registered_provider_has_a_row_for_each_capability_it_offers() -> None:
    builders = _table()["builders"]
    builder_of = {t: name for name, spec in builders.items() for t in spec["modelTypes"]}
    missing = []
    for provider in ai_model_registry.list_providers():
        for capability in provider["capabilities"]:
            model_type = CAPABILITY_TO_MODEL_TYPE.get(capability)
            builder = builder_of.get(model_type or "")
            if builder is None or provider["providerId"] not in _table()["targets"][builder]:
                missing.append(f"{provider['providerId']}:{capability}")
    assert missing == [], f"registered providers with no row in provider-targets.json: {missing}"


def test_every_row_is_endpoint_self_or_null() -> None:
    for builder, rows in _table()["targets"].items():
        for provider, field in rows.items():
            assert field in (None, "endpoint", "self"), f"{builder}/{provider}: {field!r}"


def test_a_builder_whose_self_rows_call_pipeshubs_model_server_names_that_server() -> None:
    """The embedding server's address is the deployment's (EMBEDDING_SERVER_URL), read the same way by Python and
    Node, with the same default."""
    from app.config.constants.ai_models import DEFAULT_EMBEDDING_SERVER_URL
    from app.utils import embedding_server_client

    server = _table()["selfServers"]["embedding"]
    assert server == {"env": "EMBEDDING_SERVER_URL", "default": DEFAULT_EMBEDDING_SERVER_URL}
    reader = inspect.getsource(embedding_server_client._embedding_server_base_url)
    assert f'os.getenv("{server["env"]}", DEFAULT_EMBEDDING_SERVER_URL)' in reader
    node = (REPO_ROOT / "backend/nodejs/apps/src/modules/configuration_manager/controller/cm_controller.ts").read_text()
    assert f"process.env.{server['env']} || '{server['default']}'" in node
    assert set(_table()["selfServers"]) <= set(_table()["builders"])


@pytest.mark.parametrize(
    ("builder", "provider"),
    [("embedding", "default"), ("embedding", "huggingFace"), ("embedding", "sentenceTransformers"), ("stt", "whisper")],
)
def test_the_models_pipeshub_runs_itself_are_self(builder: str, provider: str) -> None:
    # Embedding: app/utils/aimodels.py _get_embedding_model_impl calls get_embedding_server_embeddings (PipesHub's own
    # embedding server, app/utils/embedding_server_client.py _embedding_server_base_url). STT whisper: _STT_BUILDERS
    # builds _WhisperLocalSTTAdapter, which runs faster-whisper in process.
    assert _table()["targets"][builder][provider] == "self"
    assert DERIVED[builder]()[provider] == "self"


@pytest.mark.parametrize("builder", ["tts", "stt"])
def test_gemini_speech_builders_pass_endpoint_to_their_adapters(builder: str) -> None:
    # app/utils/aimodels.py _TTS_BUILDERS / _STT_BUILDERS pass configuration.get("endpoint") to _GeminiTTSAdapter /
    # _GeminiSTTAdapter. Pinned so a change to either builder shows up here and in the table.
    assert _table()["targets"][builder]["gemini"] == "endpoint"
    assert DERIVED[builder]()["gemini"] == "endpoint"
    assert _table()["targets"]["chat"]["gemini"] is None
    assert _table()["targets"]["embedding"]["gemini"] is None


def test_a_local_bound_from_the_endpoint_counts_only_in_the_branch_that_passes_it() -> None:
    # The Fireworks embeddings shape: the base URL is resolved from `endpoint` once, before the branches.
    tree = ast.parse(textwrap.dedent('''
        def build(provider, configuration):
            hoisted = resolve(configuration.get("endpoint")) if provider == "a" else None
            if provider == "a":
                return Client(base_url=hoisted)
            if provider == "b":
                return Client(api_key=configuration["apiKey"])
    '''))
    hoisted = _endpoint_locals(tree)
    branches = [node for node in ast.walk(tree) if isinstance(node, ast.If)]
    assert hoisted == frozenset({"hoisted"})
    assert [_reads_endpoint(ast.Module(body=b.body, type_ignores=[]), hoisted) for b in branches] == [True, False]
