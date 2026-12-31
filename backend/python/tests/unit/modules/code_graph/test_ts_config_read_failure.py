"""A stored blob that cannot be read (store outage, decode error) is not a blob that is not there.

A tsconfig, the two record-to-blob id lookups and the Go module vote. The reads go through the real
``BlobCodeFactsSource``; only the store under it raises. Every build path: in process full (slices) and incremental,
bounded (partitioned) full and incremental. The edges a readable input placed must survive the build that could not read
it, the files it decides are owed (the build reports partial), and a normal absence stays an absence.
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.storage_exceptions import StoredRecordTooLargeError
from app.modules.artifacts.reader import LegacyRecordArtifactReader
from app.modules.code_graph import bounded_build
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.edge_builder import (
    EdgeBuildAbortedError,
    EdgeBuildResult,
    _load_ts_configs,
    build_code_graph_edges,
)
from app.modules.code_graph.facts_source import BlobCodeFactsSource, RecordFacts
from app.modules.transformers.blob_storage import (
    BlobStorage,
    DocumentRetiredError,
    StorageDocumentNotFoundError,
)
from tests.support.log_capture import assert_not_logged, failure_line

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project
from .test_ts_config_paths import WEB, _import_targets, _parse, _repo

MIB = 1 << 20


class _Headroom:
    def available(self) -> int:
        return 4096 * MIB


def _blob_source(graph, failing: set[str]) -> BlobCodeFactsSource:
    """The production facts source over the graph's blobs; reading a record in *failing* raises, as a store outage does."""
    ids = MagicMock()
    ids.get_virtual_record_ids_for_record_ids = AsyncMock(side_effect=lambda rids, **_: {r: r for r in rids if r in graph.blobs})
    blob = MagicMock()
    blob.get_document_ids_by_virtual_record_ids = AsyncMock(side_effect=lambda vids, **_: {v: {"record_doc_id": v} for v in vids})

    async def fetch(virtual_id, org_id, lookup_result=None) -> dict | None:
        if virtual_id in failing:
            raise ConnectionError("blob store unavailable")
        return graph.blobs.get(virtual_id)

    blob.get_record_from_storage = AsyncMock(side_effect=fetch)
    return BlobCodeFactsSource(blob, ids, MagicMock())


async def _build(graph, monkeypatch, *, bounded: bool, touched, source) -> EdgeBuildResult:
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    return await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=touched, deleted_names=set(),
        facts_source=source, state=None, budget=BuildBudget(source=_Headroom()), directory=None)


@pytest.fixture(autouse=True)
def _scratch(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_SCRATCH_DIR", str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("touched", [None, {"main"}], ids=["full", "incremental"])
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_an_unreadable_tsconfig_keeps_the_alias_edges_it_placed(monkeypatch, bounded, touched) -> None:
    graph = await _repo({"cfg": WEB})
    await _build(graph, monkeypatch, bounded=bounded, touched=None, source=_blob_source(graph, set()))
    assert _import_targets(graph) == {"web/lib/http.ts"}, "the readable config placed the alias"

    result = await _build(graph, monkeypatch, bounded=bounded, touched=touched, source=_blob_source(graph, {"cfg"}))

    # On main the config reads as absent: main.ts falls back to the root alias rule and the cleanup removes the right edge.
    assert _import_targets(graph) == {"web/lib/http.ts"}, "an outage was taken for a repo without the tsconfig"
    assert "main" in result.skipped_files, "the files under the unread config are owed, so the build reports partial"


@pytest.mark.asyncio
async def test_a_config_with_no_blob_is_still_absent(monkeypatch) -> None:
    """No blob (the JSON never parsed at indexing) stays what it is today: unread, default rules, nothing owed."""
    graph = await _repo({"cfg": ("web/tsconfig.json", b'{"compilerOptions": {,,}')})
    result = await _build(graph, monkeypatch, bounded=False, touched=None, source=_blob_source(graph, set()))
    assert _import_targets(graph) == {"web/src/lib/http.ts"}
    assert result.ts_configs_unread == 1 and result.skipped_files == []


def _rid(graph, path: str) -> str:
    return next(r for r, p in graph.code_files.items() if p == path)


async def _plain(graph, source, touched=None) -> EdgeBuildResult:
    return await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                        facts_source=source, touched_record_ids=touched)


POLY = {
    "tsconfig.json": None,
    "web/src/main.ts": 'import { http } from "@/lib/http";\nexport function main() { return http(); }\n',
    "web/lib/http.ts": "export function http() { return 1; }\n",
    **{f"py/m{i}.py": f"from py.base import f\n\ndef g{i}():\n    return f()\n" for i in range(5)},
    "py/base.py": "def f():\n    return 1\n",
    "py/__init__.py": "",
}


@pytest.mark.asyncio
async def test_a_root_tsconfig_read_failure_holds_only_the_js_ts_files() -> None:
    """The tsconfig decides only JS/TS resolution: the Python files under it build as usual."""
    graph = FakeGraphProvider()
    await project(graph, POLY)
    cfg = _rid(graph, "tsconfig.json")
    graph.blobs[cfg] = _parse(b'{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./web/*"]}}}')
    await _plain(graph, _blob_source(graph, set()))
    before = edge_rows(graph)
    result = await _plain(graph, _blob_source(graph, {cfg}))
    py = {r for r, p in graph.code_files.items() if p.startswith("py/")}
    assert _rid(graph, "web/src/main.ts") in result.skipped_files
    assert not (py & set(result.skipped_files)), "python files held by a tsconfig"
    assert edge_rows(graph) == before


@pytest.mark.asyncio
async def test_a_root_tsconfig_read_failure_in_a_ts_only_repo_aborts_and_writes_nothing() -> None:
    """Every file is held: past the unreadable-facts threshold the build aborts (retried later), the edges stay."""
    graph = FakeGraphProvider()
    await project(graph, {"tsconfig.json": None, "lib/http.ts": "export function http() { return 1; }\n",
                          **{f"src/m{i}.ts": f'import {{ http }} from "@/lib/http";\nexport function m{i}() {{ return http(); }}\n'
                             for i in range(5)}})
    cfg = _rid(graph, "tsconfig.json")
    graph.blobs[cfg] = _parse(b'{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./*"]}}}')
    await _plain(graph, _blob_source(graph, set()))
    before = edge_rows(graph)
    assert before
    with pytest.raises(EdgeBuildAbortedError):
        await _plain(graph, _blob_source(graph, {cfg}))
    assert edge_rows(graph) == before


@pytest.mark.asyncio
async def test_an_unreadable_extended_base_holds_the_folder_extending_it() -> None:
    base = ("web/tsconfig.base.json", b'{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./*"]}}}')
    child = ("web/tsconfig.json", b'{"extends": "./tsconfig.base.json"}')
    graph = await _repo({"base": base, "cfg": child})
    await _plain(graph, _blob_source(graph, set()))
    assert _import_targets(graph) == {"web/lib/http.ts"}
    result = await _plain(graph, _blob_source(graph, {"base"}))
    assert _import_targets(graph) == {"web/lib/http.ts"}
    assert "main" in result.skipped_files


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_an_edited_base_whose_extending_config_is_unreadable_owes_the_held_files(monkeypatch, bounded) -> None:
    """The unread child hides that it extends the edited base: its files are still selected, so they are owed and retried."""
    base = ("configs/tsconfig.base.json", b'{"compilerOptions": {"baseUrl": "../web", "paths": {"@/*": ["./*"]}}}')
    child = ("web/tsconfig.json", b'{"extends": "../configs/tsconfig.base.json"}')
    graph = await _repo({"base": base, "cfg": child})
    await _build(graph, monkeypatch, bounded=bounded, touched=None, source=_blob_source(graph, set()))
    result = await _build(graph, monkeypatch, bounded=bounded, touched={"base"}, source=_blob_source(graph, {"cfg"}))
    assert "main" in result.skipped_files, "a file under the unread config was left out of the selection"


@pytest.mark.asyncio
async def test_a_nested_config_failure_holds_only_its_folder() -> None:
    graph = await _repo({"cfg": ("web/src/tsconfig.json", b'{"compilerOptions": {"paths": {"@/*": ["./*"]}}}')})
    await _plain(graph, _blob_source(graph, set()))
    result = await _plain(graph, _blob_source(graph, {"cfg"}))
    assert set(result.skipped_files) == {"main", "h-src"}


@pytest.mark.asyncio
async def test_a_readable_build_after_the_failure_settles_nothing_owed() -> None:
    graph = await _repo({"cfg": WEB})
    await _plain(graph, _blob_source(graph, set()))
    await _plain(graph, _blob_source(graph, {"cfg"}))
    result = await _plain(graph, _blob_source(graph, set()), touched={"main"})
    assert result.skipped_files == [] and _import_targets(graph) == {"web/lib/http.ts"}


GO = {
    "go.mod": None,
    "pkg/util/u.go": "package util\n\nfunc U() int { return 1 }\n",
    **{f"cmd/z{i}/main.go": 'package main\n\nimport "example.com/app/pkg/util"\n\nfunc main() { util.U() }\n' for i in range(3)},
    "web/a.ts": "export function a() { return 1; }\n",
    "web/b.ts": 'import { a } from "./a";\nexport function b() { return a(); }\n',
}


@pytest.mark.asyncio
@pytest.mark.parametrize("touched", [None, "cmd/z1/main.go"], ids=["full", "incremental"])
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_go_file_unreadable_through_the_retries_holds_the_go_files(monkeypatch, bounded, touched) -> None:
    """The Go files keep their edges and are owed; the rest of the repo builds."""
    graph = FakeGraphProvider()
    await project(graph, GO)
    await _build(graph, monkeypatch, bounded=bounded, touched=None, source=_blob_source(graph, set()))
    before = edge_rows(graph)
    go = {r for r, p in graph.code_files.items() if p.endswith(".go")}
    result = await _build(graph, monkeypatch, bounded=bounded, touched=touched and {_rid(graph, touched)},
                          source=_blob_source(graph, {_rid(graph, "cmd/z0/main.go")}))
    assert edge_rows(graph) == before
    # A full build owes every Go file; an incremental one the Go files it re-resolves.
    assert (go if touched is None else {_rid(graph, touched)}) <= set(result.skipped_files)
    assert _rid(graph, "web/b.ts") not in result.skipped_files


@pytest.mark.asyncio
async def test_a_go_file_failing_once_is_retried_and_votes() -> None:
    graph = FakeGraphProvider()
    await project(graph, GO)
    await _plain(graph, _blob_source(graph, set()))
    before = edge_rows(graph)
    bad = _rid(graph, "cmd/z0/main.go")
    source = _blob_source(graph, set())
    fetch = source._blob_storage.get_record_from_storage.side_effect
    calls = {"n": 0}

    async def once(vid, org, lookup_result=None) -> dict | None:
        if vid == bad and calls["n"] == 0:
            calls["n"] += 1
            raise ConnectionError("blip")
        return await fetch(vid, org, lookup_result)

    source._blob_storage.get_record_from_storage.side_effect = once
    result = await _plain(graph, source)
    assert edge_rows(graph) == before and result.skipped_files == []


def _store_source(fetch, *, ids_down: bool = False, maps_down: bool = False) -> BlobCodeFactsSource:
    """A source over fakes that answer an outage as the three stores do: dropped ids without ``raise_on_error``, raised with it."""
    async def ids(rids, *, raise_on_error=False) -> dict:
        if ids_down:
            if raise_on_error:
                raise ConnectionError("graph down")
            return {}
        return {r: r for r in rids if r != "deleted"}

    async def maps(vids, *, raise_on_error=False) -> dict:
        if maps_down:
            if raise_on_error:
                raise ConnectionError("graph down")
            return {}
        return {v: ({} if v == "new" else {"record_doc_id": v}) for v in vids}

    graph = MagicMock()
    graph.get_virtual_record_ids_for_record_ids = AsyncMock(side_effect=ids)
    blob = MagicMock()
    blob.get_document_ids_by_virtual_record_ids = AsyncMock(side_effect=maps)
    blob.get_record_from_storage = AsyncMock(side_effect=fetch)
    return BlobCodeFactsSource(blob, graph, MagicMock())


async def _stored(vid, org, lookup_result=None) -> dict | None:
    # Without a mapping entry the store looks the id up itself; during an outage that finds nothing.
    return {"block_containers": {"blocks": []}} if lookup_result else None


@pytest.mark.asyncio
@pytest.mark.parametrize("down", ["ids_down", "maps_down"])
async def test_a_failed_id_lookup_batch_is_read_failed_not_absent(down: str) -> None:
    out = await _store_source(_stored, **{down: True}).load(ORG_ID, {"a", "b"})
    assert set(out) == {"a", "b"} and all(f.read_failed and not f.recognised for f in out.values())


@pytest.mark.asyncio
async def test_normal_absences_stay_absent() -> None:
    """Deleted record (no virtual id), blob not yet written (empty mapping), no stored record, 404 / retired document."""
    async def fetch(vid, org, lookup_result=None) -> dict | None:
        if vid == "gone":
            raise StorageDocumentNotFoundError("404")
        if vid == "retired":
            raise DocumentRetiredError("404")
        if vid == "none":
            return None
        return await _stored(vid, org, lookup_result)

    out = await _store_source(fetch).load(ORG_ID, {"deleted", "new", "none", "gone", "retired", "ok"})
    assert set(out) == {"ok"} and not out["ok"].read_failed


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError("down"), StoredRecordTooLargeError("big"), ValueError("bad zstd")])
async def test_a_read_that_raises_is_read_failed(error: Exception) -> None:
    async def fetch(vid, org, lookup_result=None) -> dict | None:
        raise error

    out = await _store_source(fetch).load(ORG_ID, {"a"})
    assert out["a"].read_failed and not out["a"].recognised


GO_ONLY = {
    "go.mod": None,
    "pkg/util/u.go": "package util\n\nfunc U() int { return 1 }\n",
    **{f"cmd/z{i}/main.go": 'package main\n\nimport "example.com/app/pkg/util"\n\nfunc main() { util.U() }\n' for i in range(6)},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_one_unreadable_go_file_does_not_stop_a_go_only_repo(monkeypatch, caplog, bounded) -> None:
    """The Go files held only for the vote are no sign the store is down: no abort, the Go edges stay, the files are owed,
    and the hold is one summary line, not one line per file."""
    graph = FakeGraphProvider()
    await project(graph, GO_ONLY)
    await _build(graph, monkeypatch, bounded=bounded, touched=None, source=_blob_source(graph, set()))
    before = edge_rows(graph)
    go = {r for r, p in graph.code_files.items() if p.endswith(".go")}
    with caplog.at_level(logging.WARNING):
        for _ in range(2):  # a permanent miss: the same on every retry
            result = await _build(graph, monkeypatch, bounded=bounded, touched=None,
                                  source=_blob_source(graph, {_rid(graph, "cmd/z0/main.go")}))
            assert set(result.skipped_files) == go
    assert edge_rows(graph) == before
    assert_not_logged(caplog.records, "No usable stored facts")


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_go_repo_whose_store_is_down_still_aborts(monkeypatch, bounded) -> None:
    graph = FakeGraphProvider()
    await project(graph, GO_ONLY)
    await _build(graph, monkeypatch, bounded=bounded, touched=None, source=_blob_source(graph, set()))
    before = edge_rows(graph)
    with pytest.raises(EdgeBuildAbortedError):
        await _build(graph, monkeypatch, bounded=bounded, touched=None, source=_blob_source(graph, set(graph.code_files)))
    assert edge_rows(graph) == before


@pytest.mark.asyncio
async def test_a_failed_config_holds_its_js_ts_and_unknown_language_files_only() -> None:
    """Only JS/TS resolution reads a tsconfig; a file of no known family is held too (it may be resolved as JS)."""
    source = MagicMock()
    source.load = AsyncMock(return_value={"cfg": RecordFacts(recognised=False, read_failed=True)})
    paths = {"cfg": "tsconfig.json", "ts": "src/a.ts", "vue": "src/b.vue", "py": "src/c.py", "go": "src/d.go"}
    _, held = await _load_ts_configs(source, ORG_ID, paths)
    assert held == {"cfg", "ts", "vue"}


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self):  # noqa: ANN204
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def read(self) -> bytes:
        return b"<Error><Code>NoSuchKey</Code></Error>"


def _real_reader(vendor: str, *, relookup_down: bool = False) -> BlobStorage:
    """The real reader over a live document row: local storage answers a missing file with the gateway's 404, a cloud vendor
    signs a URL whose GET answers 404 (the object is gone under the row)."""
    bs = BlobStorage(logger=MagicMock(), config_service=AsyncMock(), graph_provider=AsyncMock())
    bs._get_auth_and_config = AsyncMock(return_value=({}, "http://node", vendor))
    bs._cached_signed_url = AsyncMock(return_value=None)
    bs._store_signed_url = AsyncMock()
    mapped = {"record_doc_id": "doc-1", "fileSizeBytes": 10}
    bs.get_document_id_by_virtual_record_id = AsyncMock(
        side_effect=ConnectionError("graph down") if relookup_down else None, return_value=mapped)
    bs.get_document_ids_by_virtual_record_ids = AsyncMock(side_effect=lambda vids, **_: dict.fromkeys(vids, mapped))

    async def envelope(session, url, headers, vrid, decode=None) -> dict:
        if vendor == "local":
            raise StorageDocumentNotFoundError("Failed to retrieve record from storage: status 404")
        return {"signedUrl": "https://bucket.example/record_vr.json?sig=secret"}

    bs._fetch_record_envelope = envelope
    return bs


async def _load_through(bs: BlobStorage, log: logging.Logger | MagicMock) -> dict[str, RecordFacts]:
    graph = MagicMock()
    graph.get_virtual_record_ids_for_record_ids = AsyncMock(side_effect=lambda rids, **_: {r: f"vr-{r}" for r in rids})
    session = MagicMock()
    session.get = MagicMock(return_value=_Resp(404))
    with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session), \
            patch("app.modules.code_graph.facts_source.record_artifact_reader", LegacyRecordArtifactReader):
        return await BlobCodeFactsSource(bs, graph, log).load(ORG_ID, {"a"})


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor", ["local", "s3", "azureBlob", "gcs"])
async def test_a_stored_object_gone_under_its_document_is_absent_on_every_vendor(vendor) -> None:
    assert await _load_through(_real_reader(vendor), MagicMock()) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor", ["s3", "azureBlob", "gcs"])
async def test_a_relookup_outage_after_an_object_404_is_read_failed(vendor, caplog) -> None:
    """The document may have been replaced: whether content exists is unknown. The failure line carries no error text."""
    log = logging.getLogger("code-facts-test")
    with caplog.at_level(logging.WARNING):
        out = await _load_through(_real_reader(vendor, relookup_down=True), log)
    assert out["a"].read_failed and not out["a"].recognised
    mine = [r for r in caplog.records if r.name == "code-facts-test"]
    failure_line(mine, "code_facts.read_failed", "unavailable", logging.WARNING, "sig=secret", "graph down")
    assert len(mine) == 1


_FAILED = RecordFacts(recognised=False, read_failed=True)


async def _held(paths: dict[str, str], loaded: dict[str, RecordFacts]) -> set[str]:
    source = MagicMock()
    source.load = AsyncMock(return_value=loaded)
    return (await _load_ts_configs(source, ORG_ID, paths))[1]


@pytest.mark.asyncio
async def test_a_failed_jsconfig_beside_a_readable_tsconfig_holds_nothing() -> None:
    """The folder resolves under its tsconfig; the jsconfig beside it is never read."""
    paths = {"ts": "tsconfig.json", "js": "jsconfig.json", "a": "src/a.ts"}
    assert await _held(paths, {"ts": RecordFacts(structured_fields={"compilerOptions.baseUrl": "."}), "js": _FAILED}) == set()


@pytest.mark.asyncio
async def test_a_failed_root_tsconfig_leaves_a_nested_config_subtree_alone() -> None:
    paths = {"root": "tsconfig.json", "web": "web/tsconfig.json", "a": "web/a.ts", "b": "src/b.ts"}
    assert await _held(paths, {"root": _FAILED, "web": RecordFacts(structured_fields={"compilerOptions.baseUrl": "."})}) \
        == {"root", "b"}


class _GoIndex:
    """The two fields the Go vote reads: block rows and their families."""

    def __init__(self, records: list[str]) -> None:
        self.rows = {f"b-{r}": MagicMock(record_id=r) for r in records}
        self.family_by_block = dict.fromkeys(self.rows, "go")


@pytest.mark.asyncio
async def test_a_go_file_failing_then_found_absent_is_not_held() -> None:
    from app.modules.code_graph.repo_globals import _go_specifiers

    source = MagicMock()
    first = [{"a": RecordFacts(), "b": _FAILED}]   # then every retry finds b absent
    source.load = AsyncMock(side_effect=lambda org, wanted: first.pop() if first else {})
    _, held, _ = await _go_specifiers(_GoIndex(["a", "b"]), ORG_ID, source)
    assert held == frozenset()


@pytest.mark.asyncio
async def test_only_go_files_with_usable_facts_are_exempt_from_the_abort_threshold() -> None:
    from app.modules.code_graph.repo_globals import _go_specifiers

    source = MagicMock()
    answers = {"ok": RecordFacts(), "bad": _FAILED, "old": RecordFacts(recognised=False)}   # "gone" is absent
    source.load = AsyncMock(side_effect=lambda org, wanted: {r: answers[r] for r in wanted if r in answers})
    _, held, exempt = await _go_specifiers(_GoIndex(["ok", "bad", "old", "gone"]), ORG_ID, source)
    assert held == {"ok", "bad", "old", "gone"}
    assert exempt == {"ok"}
