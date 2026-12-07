"""Every place the application sends text or images to an embedding model is listed in ``CALL_SITES``, with what it does about
the provider's rate limit. A new call that is not listed fails here."""

from __future__ import annotations

import ast
import functools
from pathlib import Path

import pytest

from app.services.llm_gateway import embed_call_sites as sites

APP = Path(__file__).resolve().parents[4] / "app"
METHODS = frozenset({"aembed_documents", "aembed_query", "embed_documents", "embed_query", "embed_images", "embed_image", "aembed_images"})


def scan(root: Path, relative_to: Path) -> list[tuple[str, int, str, str]]:
    """``(site, line, method, receiver)`` for every use of an embeddings method under ``root``; the site is
    ``<path>::<qualified function>``."""
    found: list[tuple[str, int, str, str]] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(relative_to).as_posix()
        if rel in sites.IMPLEMENTATION_FILES or rel.startswith(sites.IMPLEMENTATION_PREFIXES):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not any(name in text for name in METHODS):  # most files: no need to parse
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        def walk(node: ast.AST, stack: list[str], rel: str = rel) -> None:
            for child in ast.iter_child_nodes(node):
                inner = stack
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    inner = [*stack, child.name]
                if isinstance(child, ast.Attribute) and child.attr in METHODS:
                    found.append((f"{rel}::{'.'.join(stack)}", child.lineno, child.attr, ast.unparse(child.value)))
                walk(child, inner)

        walk(tree, [])
    return found


def found_calls(root: Path, relative_to: Path) -> dict[str, list[int]]:
    """``{"<path>::<qualified function>": [line, ...]}`` for every use of an embeddings method under ``root``."""
    calls: dict[str, list[int]] = {}
    for site, line, _method, _receiver in scan(root, relative_to):
        calls.setdefault(site, []).append(line)
    return calls


@functools.cache
def app_scan() -> list[tuple[str, int, str, str]]:
    return scan(APP, APP)


def app_calls() -> dict[str, list[int]]:
    calls: dict[str, list[int]] = {}
    for site, line, _method, _receiver in app_scan():
        calls.setdefault(site, []).append(line)
    return calls


@pytest.mark.timeout(300)
def test_every_embedding_call_site_in_the_app_is_listed() -> None:
    found = app_calls()
    unlisted = sorted(set(found) - set(sites.CALL_SITES))
    assert not unlisted, f"embedding calls with no entry in CALL_SITES (admit, debit or exempt?): {unlisted}"


@pytest.mark.timeout(300)
def test_no_listed_site_is_stale() -> None:
    found = app_calls()
    stale = sorted(set(sites.CALL_SITES) - set(found))
    assert not stale, f"CALL_SITES entries that no longer match a call: {stale}"


def test_an_unlisted_call_in_a_fixture_tree_is_found(tmp_path: Path) -> None:
    (tmp_path / "feature.py").write_text(
        "class Thing:\n    async def run(self, embedder, texts):\n        return await embedder.aembed_documents(texts)\n"
    )
    found = found_calls(tmp_path, tmp_path)
    assert found == {"feature.py::Thing.run": [3]}
    assert set(found) - set(sites.CALL_SITES)  # the check in the first test would fail on it


def test_only_the_indexing_record_path_admits() -> None:
    admitting = sorted(k for k, s in sites.CALL_SITES.items() if s.kind == sites.ADMIT)
    assert admitting == [
        "modules/transformers/embed_admission.py::embed_images_admitted",
        "modules/transformers/vectorstore.py::VectorStore._embed_documents_with_retry",
        "modules/transformers/vectorstore.py::VectorStore._process_image_embeddings",
    ]


def test_entity_writes_are_debited_as_index_load_and_entity_queries_as_query_load() -> None:
    write = sites.CALL_SITES["modules/transformers/entity_vectorstore.py::EntityVectorStore._embed"]
    query = sites.CALL_SITES["modules/transformers/entity_vectorstore.py::EntityVectorStore._query_vectors"]
    assert (write.kind, write.debit_kind) == (sites.DEBIT, "index")
    assert (query.kind, query.debit_kind) == (sites.DEBIT, "query")


def test_a_debit_site_names_its_load_and_every_site_has_a_reason() -> None:
    for name, site in sites.CALL_SITES.items():
        assert site.reason.strip(), name
        assert (site.debit_kind is not None) == (site.kind == sites.DEBIT), name


def test_an_exempt_site_without_a_reason_is_refused() -> None:
    with pytest.raises(ValueError, match="needs a reason"):
        sites.exempt("  ")


@pytest.mark.timeout(300)
def test_every_debit_site_is_charged_the_kind_it_is_listed_with() -> None:
    """The wrapper charges a call by the method it makes (``DEBIT_KIND_BY_METHOD``). The table must say the same for every DEBIT
    site, or it describes behaviour the code does not have. A sparse (in-process) receiver is not a provider call and is left out."""
    methods: dict[str, set[str]] = {}
    for site, _line, method, receiver in app_scan():
        if "sparse" not in receiver:
            methods.setdefault(site, set()).add(method)
    wrong: list[str] = []
    for name, site in sites.CALL_SITES.items():
        if site.kind != sites.DEBIT:
            continue
        kinds = {sites.DEBIT_KIND_BY_METHOD.get(m) for m in methods.get(name, set())}
        if kinds != {site.debit_kind}:
            wrong.append(f"{name}: listed {site.debit_kind}, calls {sorted(methods.get(name, set()))}")
    assert not wrong, wrong


def test_the_kind_a_site_is_listed_with_is_the_kind_the_wrapper_charges() -> None:
    """Drive each method of the wrapper and read what it charged: the mapping the table is checked against is the behaviour."""
    from tests.unit.services.llm_gateway.embed_rate_support import WireEmbeddings, World

    world = World(WireEmbeddings())
    world.wrapper.embed_documents(["a"])
    world.wrapper.embed_query("q")
    assert [d[0] for d in world.bucket.debits] == [
        sites.DEBIT_KIND_BY_METHOD["embed_documents"], sites.DEBIT_KIND_BY_METHOD["embed_query"],
    ]


def test_a_site_that_calls_no_wrapped_client_is_not_listed_as_debit() -> None:
    """The image providers build their own SDK clients, which the wrapper does not wrap: a DEBIT entry there would claim a charge
    that never happens."""
    site = sites.CALL_SITES["api/routes/health.py::_probe_image_embedding"]
    assert site.kind == sites.EXEMPT
