"""A repository file is indexed as its own lines, and a copy built the old way is rebuilt, never reused.

The records of an existing repository were indexed before this route: they carry **no** stored parser label (the identity is
written only while ``RECORD_PARSER_IDENTITY_WRITE`` is on, and it is off by default). So nothing here starts from a stored label.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.events.dedup import DuplicateMatch
from app.modules.pipeline import parser_identity as pi
from tests.support.parser_identity_world import T0, World

#: Every repository connector with the record type its files really have: a pushed repository files them as FILE, the git hosts
#: as CODE_FILE (github_teams/repos.py, gitlab/repos.py).
CONNECTORS = [
    ("LOCAL REPOSITORY", "FILE"), ("GITHUB", "CODE_FILE"), ("GITHUB TEAMS", "CODE_FILE"), ("GITLAB", "CODE_FILE"),
    ("GITLAB PERSONAL", "CODE_FILE"),
]
FLAGS = ["false", "true"]
TWIN_VRID = "vr-twin"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("USE_PARSING_SERVICE", raising=False)
    pi.end_run_identity()


def _repo_world(connector: str, record_type: str, *, mime: str = "application/json", ext: str = "json", name: str = "a.json") -> World:
    return World(
        node={"connectorName": connector, "recordType": record_type, "origin": "CONNECTOR", "mimeType": mime, "recordName": name},
        file_doc={"_key": "rec-1", "extension": ext},
    )


def _event(world: World, connector: str, *, mime: str = "application/json", ext: str = "json", name: str = "a.json", **extra: Any) -> dict:  # noqa: ANN401
    return world.event(mime=mime, ext=ext, name=name, connectorName=connector, **extra)


@pytest.mark.asyncio
@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
async def test_flag_on_an_unlabelled_old_copy_is_rebuilt_once_then_skipped(
    monkeypatch: pytest.MonkeyPatch, connector: str, record_type: str,
) -> None:
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
    world = _repo_world(connector, record_type)
    assert pi.IDENTITY_FIELD not in world.state, "an existing record carries no label"

    await world.run(_event(world, connector))
    assert world.parses == 1, "the old rendering was kept"
    world.processor.process_plain_text_document.assert_called_once()
    assert world.state[pi.IDENTITY_FIELD] == "inproc:source_text_packed@1"  # a JSON file's lines are packed

    if record_type == "FILE":  # a CODE_FILE is never skipped on same bytes, with or without a label
        await world.run(_event(world, connector))
        assert world.parses == 1, "the rebuilt copy is skipped on the next same-bytes update"


@pytest.mark.asyncio
@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
async def test_flag_off_no_identity_field_is_written_and_same_bytes_updates_skip_as_before(
    monkeypatch: pytest.MonkeyPatch, connector: str, record_type: str,
) -> None:
    """A process on the previous release's strict record schema refuses a document with an identity field: none is written."""
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "false")
    world = _repo_world(connector, record_type)
    world.state["secretsRedacted"] = 0  # scanned already: a copy never scanned is rebuilt once (test_update_coalescing.py)
    if record_type == "FILE":
        for _ in range(2):
            await world.run(_event(world, connector))
        assert world.parses == 0, "no rebuild loop on every sync"
    # A run that does parse (a re-index) leaves no identity field either.
    await world.run(_event(world, connector, event_type="reindexRecord", forceReindex=True))
    assert world.parses == 1
    world.processor.process_plain_text_document.assert_called_once()
    assert not [k for k in pi.IDENTITY_FIELDS if k in world.state]
    assert not [call for call in world.graph.update_node.await_args_list if any(k in call.args[2] for k in pi.IDENTITY_FIELDS)]


def test_flag_off_the_identity_builder_writes_nothing_for_any_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "false")
    assert pi.indexed_parser_fields("inproc:source_text@1", pi.SOURCE_PARSED, at=5, vrid="v") == {}
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
    assert pi.indexed_parser_fields("inproc:source_text@1", pi.SOURCE_PARSED, at=5, vrid="v")[pi.IDENTITY_FIELD]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
async def test_a_document_connectors_copy_is_not_rebuilt_and_gets_no_label_when_the_flag_is_off(
    monkeypatch: pytest.MonkeyPatch, flag: str,
) -> None:
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    world = World(node={"connectorName": "DRIVE", "origin": "CONNECTOR"})
    await world.run(world.event(connectorName="DRIVE"))
    assert world.parses == 0
    assert (pi.IDENTITY_FIELD in world.state) is (flag == "true")


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
async def test_a_reindex_event_runs_in_full_as_the_lines(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    world = _repo_world("GITLAB", "CODE_FILE")
    await world.run(_event(world, "GITLAB", event_type="reindexRecord", forceReindex=True))
    assert world.parses == 1
    world.processor.process_plain_text_document.assert_called_once()


def _twin(identity: str | None, *, record_type: str = "FILE") -> dict[str, Any]:
    twin: dict[str, Any] = {
        "_key": "rec-9", "recordType": record_type, "orgId": "org-1", "mimeType": "application/json", "recordName": "b.json",
        "connectorName": "GITHUB", "indexingStatus": "COMPLETED", "hasIndexedCopy": True, "virtualRecordId": TWIN_VRID,
        "lastIndexTimestamp": T0 + 7, "contentRev": "rev-twin", "extractionStatus": "COMPLETED", "summaryDocumentId": "sum",
    }
    if identity:
        twin.update({
            pi.IDENTITY_FIELD: identity, pi.IDENTITY_AT_FIELD: T0 + 7, pi.IDENTITY_VRID_FIELD: TWIN_VRID,
            pi.IDENTITY_SOURCE_FIELD: pi.SOURCE_PARSED,
        })
    return twin


#: (organisation, id) of the finished copies these tests take as given: each is of the content its record names.
FINISHED_COPIES = {(twin["orgId"], twin["virtualRecordId"]) for twin in (_twin(None),)}


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize(("identity", "shares"), [
    (None, False),                       # a copy nobody labelled is the old rendering (and, flag off, none is ever labelled)
    ("inproc:json@1", False),            # built by the structured reader
    ("inproc:txt@1", False),
    ("inproc:source_text@1", False),     # its lines, but a sentence point each: not the packed copy a JSON file now has
    ("inproc:source_text_packed@1", True),  # built as the file's packed lines (a label written while the flag was on)
])
async def test_a_repository_file_takes_only_a_twin_copy_built_as_its_lines(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, flag: str, identity: str | None, shares: bool,
) -> None:
    if shares:  # the others end before the stored copy is asked about
        request.getfixturevalue("finished_copies_are_of_the_content")
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    world = _repo_world("GITHUB", "FILE")
    world.state.update({"contentRev": "older", "virtualRecordId": TWIN_VRID})
    real = world.graph.get_document.side_effect

    async def get(key: str, collection: str, **kw: object) -> dict[str, Any] | None:
        if collection == "files" and key == "rec-9":
            return {"_key": "rec-9", "extension": "json"}
        return await real(key, collection, **kw)

    world.graph.get_document = AsyncMock(side_effect=get)
    assert await world.ep._twin_shares_parser(world.state, _twin(identity)) is shares
    # A match through the real attach path agrees.
    ep = world.ep
    ep.mark_record_status = AsyncMock()
    ep._copy_twin_edges = AsyncMock()
    ep._clear_pending = AsyncMock()
    ep.sync_vector_membership = AsyncMock()
    ep._sync_entities_for_attached_copy = AsyncMock()
    ep._vrid_has_stored_content = AsyncMock(return_value=True)
    ep._vrid_has_points_in = AsyncMock(return_value=True)
    ep.update_record_fields = AsyncMock(side_effect=lambda doc, fields, **_k: world.state.update(fields) or True)
    decision = await ep._reuse_finished_duplicate(
        world.state, DuplicateMatch(record=_twin(identity), same_collection=True, is_processed=True),
    )
    assert decision.skip_indexing is shares


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize(("mine", "theirs", "shares"), [
    (("text/plain", "txt", "config.txt"), ("application/yaml", "yaml", "config.yaml"), False),  # packed lines are not prose lines
    (("application/yaml", "yaml", "config.yaml"), ("text/plain", "txt", "config.txt"), False),
    (("text/plain", "txt", "config.txt"), ("text/html", "html", "index.html"), True),           # both a sentence point per line
    (("application/yaml", "yaml", "config.yaml"), ("application/json", "json", "b.json"), True),  # both packed
])
async def test_a_repository_twin_is_shared_only_when_its_lines_were_embedded_the_same_way(
    monkeypatch: pytest.MonkeyPatch, flag: str, mine: tuple[str, str, str], theirs: tuple[str, str, str], shares: bool,
) -> None:
    """A YAML file's copy is packed by line; a byte-identical .txt taking it would get packed points instead of a point per line."""
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    mime, ext, name = mine
    world = _repo_world("GITHUB", "FILE", mime=mime, ext=ext, name=name)
    twin_mime, twin_ext, twin_name = theirs
    # The label the twin's own run wrote (while the flag was on).
    label = pi.parser_identity(twin_mime, twin_ext, twin_name, "FILE", pipeline=pi.PIPELINE_IN_PROCESS, connector_name="GITHUB")
    twin = {**_twin(label), "mimeType": twin_mime, "recordName": twin_name}
    real = world.graph.get_document.side_effect

    async def get(key: str, collection: str, **kw: object) -> dict[str, Any] | None:
        if collection == "files" and key == "rec-9":
            return {"_key": "rec-9", "extension": twin_ext}
        return await real(key, collection, **kw)

    world.graph.get_document = AsyncMock(side_effect=get)
    assert await world.ep._twin_shares_parser(world.state, twin) is shares


@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
def test_a_queued_txt_twin_is_not_promoted_with_a_packed_yaml_copy(
    monkeypatch: pytest.MonkeyPatch, connector: str, record_type: str,
) -> None:
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
    label = pi.parser_identity("application/yaml", "yaml", "config.yaml", record_type, pipeline=pi.PIPELINE_IN_PROCESS,
                               connector_name=connector)
    source = {**_twin(label), "connectorName": connector, "recordType": record_type, "recordName": "config.yaml"}
    queued = {"connectorName": connector, "recordType": record_type, "mimeType": "text/plain", "recordName": "config.txt"}
    assert pi.promotion_fields(source, queued, {"extension": "txt"}, at=T0 + 9, vrid=TWIN_VRID) is None
    same = {**queued, "mimeType": "application/json", "recordName": "b.json"}
    assert pi.promotion_fields(source, same, {"extension": "json"}, at=T0 + 9, vrid=TWIN_VRID)


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
async def test_another_connectors_json_twin_is_shared_as_before(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    world = World(node={"connectorName": "DRIVE", "origin": "CONNECTOR"})
    assert await world.ep._twin_shares_parser(world.state, {**_twin(None), "connectorName": "DRIVE", "mimeType": "text/plain",
                                                           "recordName": "a.txt"}) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("identity", "shares"), [("inproc:source_text@1", False), ("inproc:json@1", True), (None, False)])  # an unlabelled repository twin is judged by its type
async def test_another_connectors_file_never_takes_a_repository_copy_built_as_lines_with_identity_writes_off(
    monkeypatch: pytest.MonkeyPatch, identity: str | None, shares: bool,
) -> None:
    """A Drive file with the same bytes as a repository file keeps its own reader: the lines copy is not its copy."""
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "false")
    world = World(node={"connectorName": "DRIVE", "origin": "CONNECTOR"})
    twin = {**_twin(identity), "mimeType": "application/json"}
    assert await world.ep._twin_shares_parser(world.state, twin) is shares


# ------------------------------------------------------------------------------------------------ the label of a run


@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
@pytest.mark.parametrize(("mime", "ext", "name", "label"), [
    ("application/json", "json", "a.json", "source_text_packed@1"), ("application/yaml", "yaml", "a.yaml", "source_text_packed@1"),
    ("text/plain", "css", "globals.css", "source_text_packed@1"),
    ("text/html", "html", "a.html", "source_text@1"), ("text/plain", "txt", "notes.txt", "source_text@1"),
])
def test_every_repository_connector_labels_its_text_and_data_files_source_text(
    connector: str, record_type: str, mime: str, ext: str, name: str, label: str,
) -> None:
    for service in (False, True):
        assert pi.parser_key(mime, ext, name, record_type, service=service, connector_name=connector) == label
        assert not pi.is_source_text_key(pi.parser_key(mime, ext, name, record_type, service=service, connector_name="DRIVE"))


@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
@pytest.mark.parametrize(("mime", "ext", "name"), [
    ("text/markdown", "md", "README.md"), ("text/csv", "csv", "t.csv"), ("text/x-python", "py", "a.py"),
    ("text/x-c++src", "cc", "a.cc"),
])
def test_documents_and_code_with_a_grammar_keep_their_labels(connector: str, record_type: str, mime: str, ext: str, name: str) -> None:
    assert not pi.is_source_text_key(pi.parser_key(mime, ext, name, record_type, service=False, connector_name=connector))


def test_a_revision_bump_of_the_lines_route_changes_no_other_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(pi.PARSER_ROUTE_REV, "source_text", 2)
    assert pi.parser_key("text/plain", "txt", "a.txt", "FILE", service=False, connector_name="GITHUB") == "source_text@2"
    assert pi.parser_key("application/json", "json", "a.json", "FILE", service=False, connector_name="GITHUB") == "source_text_packed@1"
    monkeypatch.setitem(pi.PARSER_ROUTE_REV, "source_text_packed", 3)
    assert pi.parser_key("application/json", "json", "a.json", "FILE", service=False, connector_name="GITHUB") == "source_text_packed@3"
    assert pi.parser_key("application/json", "json", "a.json", "FILE", service=False, connector_name="DRIVE") == "json@1"
    assert pi.parser_key("text/plain", "txt", "a.txt", "FILE", service=False, connector_name="DRIVE") == "txt@1"


@pytest.mark.parametrize(("mime", "ext", "name", "record_type"), [
    ("application/pdf", "pdf", "a.pdf", "FILE"), ("application/pdf", "pdf", "a.pdf", "CODE_FILE"),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx", "a.docx", "FILE"),
    ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx", "a.xlsx", "CODE_FILE"),
    ("image/png", "png", "a.png", "FILE"), ("image/png", "png", "a.png", "CODE_FILE"),
])
def test_binary_readers_keep_their_own_keys_in_a_repository(mime: str, ext: str, name: str, record_type: str) -> None:
    for connector in ("LOCAL REPOSITORY", "GITHUB", "GITLAB"):
        for service in (False, True):
            assert not pi.is_source_text_key(pi.parser_key(mime, ext, name, record_type, service=service, connector_name=connector))


@pytest.mark.parametrize("record_type", ["FILE", "CODE_FILE"])
@pytest.mark.parametrize("mime", ["text/plain", "text/markdown"])
def test_a_dot_markdown_file_keeps_the_markdown_reader(record_type: str, mime: str) -> None:
    for connector in ("LOCAL REPOSITORY", "GITHUB"):
        key = pi.parser_key(mime, "markdown", "README.markdown", record_type, service=False, connector_name=connector)
        assert not pi.is_source_text_key(key)


@pytest.mark.parametrize("connector", ["GITHUB", "GITLAB", "LOCAL REPOSITORY"])
@pytest.mark.parametrize("name", ["package-lock.json", "yarn.lock", "app.min.js", "events.ndjson", "events.jsonl"])
def test_a_file_skipped_by_name_is_not_labelled_as_read_by_the_lines_reader(connector: str, name: str) -> None:
    ext = name.rsplit(".", 1)[-1]
    for record_type in ("FILE", "CODE_FILE"):
        assert not pi.is_source_text_key(pi.parser_key("text/plain", ext, name, record_type, service=False, connector_name=connector))


@pytest.mark.parametrize("ext", ["log", "cfg"])
@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
def test_a_repository_log_or_cfg_is_labelled_as_read_by_the_lines_reader(connector: str, record_type: str, ext: str) -> None:
    for service in (False, True):
        assert pi.parser_key("text/plain", ext, f"build.{ext}", record_type, service=service, connector_name=connector) == "source_text@1"
    assert pi.parser_key("text/plain", ext, f"build.{ext}", "FILE", service=False, connector_name="DRIVE") != "source_text@1"


@pytest.mark.parametrize(("connector", "record_type"), CONNECTORS)
@pytest.mark.parametrize("name", ["a.py", "a.js", "a.json", "a.txt", "a.yaml", "a.idl", "a.log", "a.md", "a.csv", "a.pdf", "a.png",
                                  "package-lock.json", "Cargo.lock", "events.ndjson", "app.min.js"])
@pytest.mark.parametrize("mime", ["text/plain", "application/json", "text/html", "text/markdown"])
def test_the_label_is_source_text_exactly_when_the_lines_reader_runs(connector: str, record_type: str, name: str, mime: str) -> None:
    """Every label names the reader that ran: the events path and the label rule answer the same question."""
    from app.config import file_types
    from app.events.events import EventProcessor
    from app.modules.parsers.code_parser.routing import name_skip

    ext = name.rsplit(".", 1)[-1]
    code_ext = file_types.code_extension(ext, None, name)
    as_code = pi.reads_as_code_file(record_type, mime, code_ext, name)
    dispatch = file_types.legacy_route(mime, ext, code_ext=code_ext, reads_as_code_file=as_code,
                                       is_code_file_record=record_type == "CODE_FILE")
    route = dispatch.route if dispatch else None
    lines_reader_runs = EventProcessor._reads_as_lines(connector, route, name, code_ext, ext, {}, b"x\n", record_type) and name_skip(name) is None
    label = pi.parser_key(mime, ext, name, record_type, service=False, connector_name=connector)
    assert pi.is_source_text_key(label) is lines_reader_runs, (route, label)
    if lines_reader_runs:
        assert label == pi.source_text_key(name), (route, label)  # packed JSON, YAML and CSS carry their own label


@pytest.mark.parametrize("connector", ["GITHUB", "GITLAB", "LOCAL REPOSITORY"])
@pytest.mark.parametrize("name", ["package-lock.json", "yarn.lock", "events.ndjson", "app.min.js"])
def test_a_repository_file_skipped_by_name_carries_no_reader_label(connector: str, name: str) -> None:
    ext = name.rsplit(".", 1)[-1]
    for record_type in ("FILE", "CODE_FILE"):
        for service in (False, True):
            assert pi.parser_key("application/json", ext, name, record_type, service=service, connector_name=connector) is None
    assert pi.parser_key("application/json", "json", "package-lock.json", "FILE", service=False, connector_name="DRIVE") == "json@1"


def test_the_grammar_rule_does_not_depend_on_which_languages_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    """A language the registry knows without a grammar (a build file, an interface definition) is lines, whether or not
    ``detect_language`` calls it a language; a source file with a tree-sitter grammar is code."""
    from app.events.events import EventProcessor
    from app.modules.parsers.code_parser import lang_config
    from app.modules.parsers.code_parser.routing import has_grammar

    monkeypatch.setattr(lang_config, "detect_language", lambda name: "claimed-language" if "." in (name or "") else None)
    for connector, record_type, route in [("LOCAL REPOSITORY", "FILE", __import__("app.config.file_types", fromlist=["Route"]).Route.TXT)]:
        for name in ("BUILD.gn", "a.idl", "a.mojom", "a.mm", "a.webidl", "a.pdl"):
            ext = name.rsplit(".", 1)[-1]
            assert not has_grammar(name, ext), name
            assert EventProcessor._reads_as_lines(connector, route, name, ext, ext, {}, b"x\n"), name
            assert pi.parser_key("text/plain", ext, name, record_type, service=False, connector_name=connector) == "source_text@1", name
        for name in ("a.py", "a.cc", "a.ts", "a.go", "a.rs", "a.java"):
            ext = name.rsplit(".", 1)[-1]
            assert has_grammar(name, ext), name
            assert not EventProcessor._reads_as_lines(connector, route, name, ext, ext, {}, b"x\n"), name
            assert pi.parser_key("text/plain", ext, name, record_type, service=False, connector_name=connector) != "source_text@1", name


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize(("mine", "theirs"), [("GITHUB", "GITLAB"), ("GITLAB", "GITHUB"), ("LOCAL REPOSITORY", "GITHUB"), ("GITHUB", "LOCAL REPOSITORY")])
@pytest.mark.parametrize(("name", "ext"), [("a.py", "py"), ("a.cc", "cc"), ("a.ts", "ts")])
async def test_same_bytes_code_files_of_two_repository_connectors_still_share_a_copy_with_identity_writes_off(
    monkeypatch: pytest.MonkeyPatch, service: str, mine: str, theirs: str, name: str, ext: str,
) -> None:
    """A code file has no graph parser key by design, so an unlabelled code twin is no reason to index the file again."""
    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "false")
    monkeypatch.setenv("USE_PARSING_SERVICE", service)
    record_type = "FILE" if mine == "LOCAL REPOSITORY" else "CODE_FILE"
    world = _repo_world(mine, record_type, mime="text/plain", ext=ext, name=name)
    twin = {**_twin(None, record_type="FILE" if theirs == "LOCAL REPOSITORY" else "CODE_FILE"),
            "connectorName": theirs, "mimeType": "text/plain", "recordName": name}
    assert await world.ep._twin_shares_parser(world.state, twin) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize("content", [
    b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123\n",
    b"// Code generated by protoc. DO NOT EDIT.\n" + b"{}\n" * 3,
    b"\x00\x01\x02binary\n",
], ids=["lfs-pointer", "generated-header", "binary"])
async def test_a_same_bytes_update_of_a_repository_file_the_lines_route_refuses_is_not_kept_as_indexed(
    monkeypatch: pytest.MonkeyPatch, flag: str, content: bytes,
) -> None:
    """A copy labelled as the file's lines whose bytes the lines route would now refuse is not skipped as unchanged: the update
    reaches the route's own skip, so the label never claims a reader that cannot run."""
    from app.modules.pipeline.fingerprint import content_revision

    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    world = _repo_world("LOCAL REPOSITORY", "FILE", mime="text/plain", ext="txt", name="a.txt")
    world.state["contentRev"] = content_revision(content)
    world.identified("inproc:source_text@1")
    skipped: list[str] = []

    async def skip(*args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        skipped.append(args[0])
        for _ in ():
            yield _

    world.processor._skip_code_file = skip
    await world.run(_event(world, "LOCAL REPOSITORY", mime="text/plain", ext="txt", name="a.txt", buffer=content))
    assert skipped == ["a.txt"], "the same-bytes gate kept a copy the lines route refuses"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize("event_type", ["newRecord", "updateRecord"])
@pytest.mark.parametrize("content", [
    b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123\n",
    b"// Code generated by protoc. DO NOT EDIT.\n" + b"{}\n" * 3,
], ids=["lfs-pointer", "generated-header"])
async def test_a_refused_repository_file_is_refused_before_a_finished_twin_can_be_attached(
    monkeypatch: pytest.MonkeyPatch, flag: str, event_type: str, content: bytes,
) -> None:
    """The md5 dedup attaches a finished twin labelled as the file's lines: a file the lines route refuses must reach its skip first."""
    from app.events.dedup import DedupDecision

    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", flag)
    world = _repo_world("LOCAL REPOSITORY", "FILE", mime="text/plain", ext="txt", name="a.txt")
    world.state.update({"contentRev": "older", "indexingStatus": "NOT_STARTED" if event_type == "newRecord" else "COMPLETED"})
    world.ep._check_duplicate_by_md5 = AsyncMock(return_value=DedupDecision(virtual_record_id=TWIN_VRID, skip_indexing=True))
    skipped: list[str] = []

    async def skip(*args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        skipped.append(args[0])
        for _ in ():
            yield _

    world.processor._skip_code_file = skip
    await world.run(_event(world, "LOCAL REPOSITORY", mime="text/plain", ext="txt", name="a.txt", buffer=content, event_type=event_type))
    assert skipped == ["a.txt"], "the file was attached to a twin instead of being refused"
    world.ep._check_duplicate_by_md5.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_pre_dedup_refusal_judges_the_bytes_the_lines_route_will_judge_after_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A code repository's file is redacted of its credentials before the lines route judges it, so a file over the size limit only
    by its credentials is not refused, and reaches the dedup like any other."""
    from app.events.dedup import DedupDecision
    from app.modules.parsers.code_parser import engine

    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 200)
    key = b"-----BEGIN RSA PRIVATE KEY-----\\n" + b"A" * 300 + b"\\n-----END RSA PRIVATE KEY-----"
    content = b'{"k": "' + key + b'"}\n'
    assert len(content) > 200
    world = _repo_world("GITHUB", "CODE_FILE")
    world.state.update({"contentRev": "older", "indexingStatus": "NOT_STARTED"})
    world.ep._check_duplicate_by_md5 = AsyncMock(return_value=DedupDecision(virtual_record_id=TWIN_VRID, skip_indexing=True))
    skipped: list[str] = []

    async def skip(*args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        skipped.append(args[0])
        for _ in ():
            yield _

    world.processor._skip_code_file = skip
    await world.run(_event(world, "GITHUB", buffer=content, event_type="newRecord"))
    assert skipped == [], "judged before its credentials were redacted, so refused for a size it does not have"
    world.ep._check_duplicate_by_md5.assert_awaited()
