"""A language that starts to parse re-indexes the repos holding its files as text, per connector's record typing.

GitHub and GitLab file every repository file as CODE_FILE; the Local Repository connector (and the folder walk it runs)
files a source file it has no parser for as FILE, in the folder's own group. The records here are built the way each
connector builds them, so a field-name or typing drift fails here.
"""
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes
from app.connectors.sources.local_folder import connector as folder_connector
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_folder.connector import FolderConnector
from app.connectors.sources.local_repo.connector import LocalRepoConnector
from app.migrations import code_graph_backfill
from app.migrations.code_graph_backfill import (
    _decoded_asked,
    _merged_asked,
    find_stale_repos,
    run_code_graph_backfill,
)
from app.models.entities import CodeFileRecord, FileRecord
from app.modules.code_graph import version
from app.modules.code_graph.version import PARSER_VERSION
from app.modules.parsers.code_parser.lang_config import (
    config_for_extension,
    config_for_language,
    detect_language,
)
from tests.support.config_double import bridge_cas
from tests.support.log_capture import logged_line

pytestmark = pytest.mark.asyncio

_NEW = "2099.01.01"
# Two languages a release adds (sql and bash), stood in here: a config claiming the extensions, and the
# language's own version moved.
_NEW_LANGUAGES = {"sql": frozenset({"sql"}), "bash": frozenset({"sh", "bash"})}
# Rows are the ones stored before the release that added these configs: the walk then filed such a file as text.
_TEXT_BEFORE = frozenset().union(*_NEW_LANGUAGES.values())


def _detect_before(name: str) -> str | None:
    return None if name.rpartition(".")[2].lower() in _TEXT_BEFORE else detect_language(name)


def _config_before(ext: str):  # noqa: ANN202 - a LanguageConfig or None
    return None if (ext or "").lower().lstrip(".") in _TEXT_BEFORE else config_for_extension(ext)


@pytest.fixture(autouse=True)
def _backfill_on(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_BACKFILL", "true")


@pytest.fixture
def new_languages(monkeypatch) -> None:
    for language in _NEW_LANGUAGES:
        monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, language, _NEW)
    monkeypatch.setattr(code_graph_backfill, "config_for_language", lambda language: (
        SimpleNamespace(extensions=_NEW_LANGUAGES[language]) if language in _NEW_LANGUAGES
        else config_for_language(language)))


# The Local Repository instance as the registry writes it: ``type`` is the name the connector class was registered
# under (connector_registry.py instance_document), not its records' connectorName ("LOCAL REPOSITORY").
_LOCAL_APP = {"_key": "c-local", "orgId": "org", "type": LocalRepoConnector._connector_metadata["name"]}


class _Store:
    """Records, blocks and connector instances, filtered as every store filters them; records paged by key."""

    def __init__(self, records: list[dict], blocks: list[dict], apps: list[dict] | None = None) -> None:
        self.records, self.blocks, self.queries = records, blocks, []
        self.apps = [_LOCAL_APP] if apps is None else apps
        self.fail_on: dict | None = None
        self.block_counts: list[dict] = []
        self.record_reads: list[dict] = []

    async def get_org_apps(self, org_id, *, active_only, app_type, raise_on_error) -> list[dict]:
        assert raise_on_error and not active_only
        # Every store compares the app doc's `type` exactly (Arango `app.type ==`, Neo4j `app.type =`, PG `doc->>'type' =`).
        return [a for a in self.apps if a["orgId"] == org_id and a["type"] == app_type]

    async def get_documents_paginated(self, *, collection, limit, sort_field, after_key, raise_on_error, filters,
                                      return_fields) -> list[dict]:
        assert collection == "records" and sort_field == "_key" and raise_on_error
        self.queries.append(filters)
        if self.fail_on is not None and self.fail_on.items() <= filters.items():
            raise RuntimeError("store down")
        rows = sorted((r for r in self.records if all(r.get(k) == v for k, v in filters.items())),
                      key=lambda r: r["_key"])
        rows = [r for r in rows if after_key is None or r["_key"] > after_key][:limit]
        return [{k: r.get(k) for k in return_fields} for r in rows]

    def _blocks(self, filters: dict, in_filters: dict | None = None) -> list[dict]:
        return [b for b in self.blocks if all(b.get(k) == v for k, v in filters.items())
                and all(b.get(k) in vs for k, vs in (in_filters or {}).items())]

    async def count_nodes_by_filters(self, collection, filters, in_filters=None) -> int:
        assert collection == "blocks"
        self.block_counts.append({**filters, **(in_filters or {})})
        return len(self._blocks(filters, in_filters))

    async def get_nodes_by_filters(self, collection, filters, return_fields, *, raise_on_error) -> list[dict]:
        assert collection == "blocks" and raise_on_error
        self.record_reads.append(filters)
        return [{k: b.get(k) for k in return_fields} for b in self._blocks(filters)]


def _stored(record, group: str, status: str = "COMPLETED") -> dict:
    """The record row the data processor writes: its group resolved from the connector's external group."""
    return {**record.to_arango_base_record(), "recordGroupId": group, "indexingStatus": status}


def _repo_file(name: str, group: str, connector: str) -> dict:
    """A GitHub or GitLab repository file: always CODE_FILE, ``language`` from the name (github_teams/repos.py,
    gitlab/repos.py)."""
    return _stored(CodeFileRecord(
        id=f"{connector}:{group}:{name}", org_id="org", record_name=name.rsplit("/", 1)[-1],
        record_type="CODE_FILE", external_record_id=f"{group}/{name}", version=0, origin="CONNECTOR",
        connector_name=connector, connector_id=f"c-{connector}", external_record_group_id=group, file_path=name,
        extension=name.rsplit(".", 1)[-1], language=_detect_before(name)), group)


def _attachment(name: str, group: str, connector: str) -> dict:
    """A FILE record of a connector that files repository code as CODE_FILE: an issue attachment, a drive file."""
    return _stored(FileRecord(
        id=f"{connector}:{group}:{name}", org_id="org", record_name=name, record_type="FILE",
        external_record_id=f"{group}/att/{name}", version=0, origin="CONNECTOR", connector_name=connector,
        connector_id=f"c-{connector}", external_record_group_id=group, is_file=True,
        extension=name.rsplit(".", 1)[-1]), group)


def _walked(cls: type, rels: list[str], repos: tuple[str, ...] = ()) -> list[dict]:
    """Records as the folder walk makes them (`FolderConnector._file_record`), stored in their own group."""
    c = cls.__new__(cls)
    c.data_entities_processor = SimpleNamespace(org_id="org")
    c.connector_id, c.connector_name, c.web_base, c._repos = "c-local", cls.CONNECTOR, "", repos
    # The path rule only: the Local Repository's own rule reads the file's head from disk.
    c._may_index_code = lambda entry, name: FolderConnector._may_index_code(c, entry, name)
    out = []
    with patch.object(folder_connector, "detect_language", _detect_before), \
            patch.object(folder_connector, "config_for_extension", _config_before):
        for rel in rels:
            rec = c._file_record(scan.Entry(rel, 10, 0), "sha", False)
            out.append({**_stored(rec, rec.external_record_group_id), "_key": rel})
    return out


def _blocks(group: str, language: str, n: int = 2) -> list[dict]:
    own = version.parser_version_for(language)
    return [{"orgId": "org", "recordGroupId": group, "language": language, "parserVersion": own}] * n


def _parsed(record: dict, language: str, n: int = 1) -> list[dict]:
    """*n* blocks of *language* projected from *record* (`block_projection`: recordId is the record's key)."""
    return [{**_blocks(record["recordGroupId"], language, 1)[0], "recordId": record["_key"]}] * n


async def _stale(store: _Store, **kwargs) -> list[str]:
    return [s.record_group_id for s in await find_stale_repos(store, "org", **kwargs)]


@pytest.mark.parametrize("connector", [Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value,
                                       Connectors.GITLAB.value, Connectors.GITLAB_PERSONAL.value])
async def test_github_and_gitlab_select_a_repo_whose_new_language_files_were_read_as_text(new_languages,
                                                                                          connector) -> None:
    records = [
        _repo_file("app/main.py", "texty", connector), _repo_file("db/schema.sql", "texty", connector),
        _repo_file("app/main.py", "converted", connector), _repo_file("db/schema.sql", "converted", connector),
        _repo_file("app/main.py", "plain", connector), _repo_file("docs/notes.txt", "plain", connector),
        # A .sql attachment is no repository code, even in a repo's group.
        _repo_file("app/main.py", "attached", connector), _attachment("dump.sql", "attached", connector),
    ]
    assert {r["recordType"] for r in records[:6]} == {"CODE_FILE"}
    blocks = [*_blocks("texty", "python"), *_blocks("converted", "python"), *_parsed(records[3], "sql"),
              *_blocks("plain", "python"), *_blocks("attached", "python")]
    store = _Store(records, blocks, apps=[])
    assert await _stale(store) == ["texty"]
    assert [q for q in store.queries if q["recordType"] == "FILE"] == [], "no Local Repository instance to read"


async def test_the_local_repository_files_text_as_file_records_and_they_are_selected(new_languages) -> None:
    records = _walked(LocalRepoConnector, ["app/main.py", "db/schema.sql", "README.md"])
    assert [(r["recordName"], r["recordType"], r["recordGroupId"]) for r in records] == [
        ("main.py", "CODE_FILE", "folder:c-local"), ("schema.sql", "FILE", "folder:c-local"),
        ("README.md", "FILE", "folder:c-local")]
    store = _Store(records, _blocks("folder:c-local", "python"))
    assert await _stale(store) == ["folder:c-local"]
    assert [q for q in store.queries if q["recordType"] == "FILE"] == [
        {"orgId": "org", "recordType": "FILE", "connectorId": "c-local"}]
    store.blocks += _parsed(records[1], "sql")
    assert await _stale(store) == [], "converted: the next start asks nothing"


async def test_a_repo_with_files_of_two_new_languages_is_listed_once_until_both_converted(new_languages) -> None:
    records = _walked(LocalRepoConnector, ["main.py", "db/INIT.SQL", "run.sh"])
    store = _Store(records, _blocks("folder:c-local", "python"))
    assert await _stale(store) == ["folder:c-local"]
    store.blocks += _parsed(records[2], "bash")
    assert await _stale(store) == ["folder:c-local"], "its SQL file (an upper-case name) is still text"
    store.blocks += _parsed(records[1], "sql")
    assert await _stale(store) == []


async def test_the_local_folder_files_a_repos_text_in_the_folders_group(new_languages) -> None:
    """A git repository inside the folder: its code is filed under the repository's group, its text files under the
    folder's, and their blocks land in the record's own group, so that is the group selected and re-indexed."""
    records = _walked(FolderConnector, ["app/main.py", "app/run.sh", "app/README.md"], repos=("app",))
    assert [(r["recordType"], r["recordGroupId"]) for r in records] == [
        ("CODE_FILE", "folder:c-local:app-code-repository"), ("FILE", "folder:c-local"), ("FILE", "folder:c-local")]
    store = _Store(records, _blocks("folder:c-local:app-code-repository", "python"))
    assert await _stale(store) == ["folder:c-local"]
    assert await _stale(store, include_unbuilt=False) == ["folder:c-local"], "a language bump's own run selects it"


async def test_documents_folders_and_unindexed_files_select_nothing(new_languages) -> None:
    records = _walked(LocalRepoConnector, ["app/main.py", "README.md", "notes.txt"])
    folder = {**records[1], "_key": "db.sql", "recordName": "db.sql", "mimeType": MimeTypes.FOLDER.value}
    off = {**_walked(LocalRepoConnector, ["db/schema.sql"])[0], "indexingStatus": "AUTO_INDEX_OFF"}
    store = _Store([*records, folder, off], _blocks("folder:c-local", "python"))
    assert await _stale(store) == []


@pytest.mark.parametrize("connector", [Connectors.LOCAL_FS.value, Connectors.DROPBOX.value,
                                       Connectors.GOOGLE_DRIVE.value])
async def test_a_file_connector_that_is_no_repository_is_never_selected(new_languages, connector) -> None:
    store = _Store([_attachment("schema.sql", "drive", connector), _attachment("run.sh", "drive", connector)], [])
    assert await _stale(store) == []


async def test_only_a_language_whose_own_version_moved_selects(monkeypatch) -> None:
    """Without the bump the files stay text (nothing parses them): no repo is asked. With another language bumped,
    only that language's extensions count."""
    records = [_repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/schema.sql", "repo", "GITHUB"),
               *_walked(LocalRepoConnector, ["main.py", "run.sh"])]
    blocks = [*_blocks("repo", "python"), *_blocks("folder:c-local", "python")]
    for language in _NEW_LANGUAGES:   # as before their release
        monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, language, PARSER_VERSION)
    assert await _stale(_Store(records, blocks)) == []
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", _NEW)
    assert await _stale(_Store(records, blocks)) == []
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2001.01.01")
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "bash", PARSER_VERSION)
    monkeypatch.setattr(code_graph_backfill, "config_for_language", lambda language: (
        SimpleNamespace(extensions=_NEW_LANGUAGES[language]) if language in _NEW_LANGUAGES
        else config_for_language(language)))
    assert await _stale(_Store(records, blocks)) == [], "a version equal to the global one is not a move"
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "bash", _NEW)
    assert await _stale(_Store(records, blocks)) == ["folder:c-local"], "bash moved; sql did not"


async def test_a_repo_already_stale_is_listed_once(new_languages) -> None:
    records = [_repo_file("main.py", "repo", "GITHUB"), _repo_file("schema.sql", "repo", "GITHUB")]
    stale = await find_stale_repos(_Store(records, [{"orgId": "org", "recordGroupId": "repo", "language": "python",
                                                     "parserVersion": "2000.1.1"}]), "org")
    assert [(s.record_group_id, s.blocks, s.current_blocks) for s in stale] == [("repo", 1, 0)]


async def test_a_store_error_reading_file_records_propagates(new_languages) -> None:
    """An outage is not an absence: the run must not finish and set its flag as if no repo held text files."""
    store = _Store(_walked(LocalRepoConnector, ["main.py", "schema.sql"]), [])
    store.fail_on = {"recordType": "FILE"}
    with pytest.raises(RuntimeError):
        await find_stale_repos(store, "org")


async def test_file_records_are_paged_past_the_first_page(new_languages, monkeypatch) -> None:
    monkeypatch.setattr(code_graph_backfill, "_PAGE", 2)
    records = _walked(LocalRepoConnector, ["a.md", "b.md", "c.md", "d.md", "z.sql"])
    assert await _stale(_Store(records, [])) == ["folder:c-local"]


def _run_doubles() -> tuple[MagicMock, MagicMock]:
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    config.set_config = AsyncMock(return_value=True)
    bridge_cas(config)
    return kafka, config


async def test_the_switch_decides_whether_text_repos_are_reindexed(new_languages, monkeypatch) -> None:
    store = _Store(_walked(LocalRepoConnector, ["main.py", "schema.sql"]), _blocks("folder:c-local", "python"))
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    kafka, config = _run_doubles()
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 1
    topic, event = kafka.publish_event.await_args.args
    assert event["eventType"] == "localrepository.reindex"
    assert event["payload"]["recordGroupId"] == "folder:c-local" and event["payload"]["depth"] == -1

    monkeypatch.delenv("CODE_GRAPH_BACKFILL")
    kafka, config = _run_doubles()
    store.queries.clear()
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 0
    kafka.publish_event.assert_not_awaited()
    assert store.queries == []


async def test_the_log_line_says_why_a_repo_is_reindexed(new_languages, caplog: pytest.LogCaptureFixture) -> None:
    """A repo picked for its text files has every block current, so "N of N blocks" read as nothing stale."""
    stale_block = {"orgId": "org", "recordGroupId": "aged", "language": "python", "parserVersion": "2000.01.01"}
    store = _Store([*_walked(LocalRepoConnector, ["main.py", "schema.sql"]), _repo_file("app/main.py", "aged", "GITHUB")],
                   [*_blocks("folder:c-local", "python"), stale_block, *_blocks("aged", "python")])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    kafka, config = _run_doubles()
    logger = logging.getLogger("test.code_graph_backfill")
    with caplog.at_level(logging.INFO, logger=logger.name):
        assert await run_code_graph_backfill(config, store, kafka, logger, pause_seconds=0) == 2
    target = code_graph_backfill.backfill_version()
    logged_line(caplog.records, logging.INFO, f"re-indexing aged (1 of 3 blocks stale, at {target})")
    logged_line(caplog.records, logging.INFO, f"re-indexing folder:c-local (a sql file was read as text, at {target})")


async def test_a_partly_converted_repo_stays_selected_until_every_file_is_converted(new_languages) -> None:
    """A file that changed (and parsed) before the backfill ran must not hide the repo's other text files of the
    language (review F1). One block is enough to mark its own file converted."""
    records = [_repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/a.sql", "repo", "GITHUB"),
               _repo_file("db/b.sql", "repo", "GITHUB"), _repo_file("db/c.sql", "repo", "GITHUB")]
    store = _Store(records, [*_blocks("repo", "python"), *_parsed(records[1], "sql")])
    assert await _stale(store) == ["repo"], "b.sql and c.sql are still text"
    store.blocks += _parsed(records[2], "sql", 3)
    assert await _stale(store) == ["repo"], "c.sql is still text"
    store.blocks += _parsed(records[3], "sql")
    store.record_reads.clear()
    assert await _stale(store) == [], "every file converted"
    assert len(store.record_reads) == 3, "one read per file of the language, no more"


async def test_one_block_of_the_language_converts_its_file(new_languages) -> None:
    records = [_repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/a.sql", "repo", "GITHUB")]
    assert await _stale(_Store(records, [*_blocks("repo", "python"), *_parsed(records[1], "sql")])) == []


async def test_a_repo_without_any_block_of_the_language_reads_no_record(new_languages) -> None:
    records = [_repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/a.sql", "repo", "GITHUB")]
    store = _Store(records, _blocks("repo", "python"))
    assert await _stale(store) == ["repo"]
    assert store.record_reads == []


async def test_a_folder_group_of_file_records_ages_with_its_languages_version(new_languages) -> None:
    """Converted FILE records keep their blocks in the folder's group, which holds no CODE_FILE: a later bump of the
    language must still select it (review F5)."""
    records = _walked(FolderConnector, ["app/main.py", "app/run.sh"], repos=("app",))
    old = [{**b, "parserVersion": PARSER_VERSION} for b in _parsed(records[1], "bash")]
    store = _Store(records, [*_blocks("folder:c-local:app-code-repository", "python"), *old])
    assert await _stale(store, include_unbuilt=False) == ["folder:c-local"]
    store.blocks[-1] = _parsed(records[1], "bash")[0]
    assert await _stale(store, include_unbuilt=False) == []


async def test_block_counts_per_group_do_not_grow_with_the_bumped_languages(new_languages, monkeypatch) -> None:
    """Every language S2-S6 adds is a bump: the version counts run once per distinct version (review F2)."""
    records = [_repo_file("app/main.py", "repo", "GITHUB")]
    store = _Store(records, _blocks("repo", "python"))
    await _stale(store)
    before = len(store.block_counts)
    # Only languages without a version of their own: moving one off its own version (go's) drops a distinct one.
    for language in ("lua", "swift", "scala", "php", "csharp", "rust", "go"):
        if language not in version.LANGUAGE_PARSER_VERSIONS:
            monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, language, _NEW)
    store.block_counts.clear()
    assert await _stale(store) == []
    assert len(store.block_counts) == before == 4 + len({own for _, own in code_graph_backfill._bumped_languages()})


async def test_a_repo_asked_at_a_languages_version_is_not_asked_again_for_it(new_languages, monkeypatch) -> None:
    """A file a re-index leaves as text (too many definitions, a timeout) stays text: the next language release must
    not re-index its whole repo again for it (review F4). A new version of the language looks again."""
    records = [*_walked(LocalRepoConnector, ["main.py", "big.sql"]),
               _repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/a.sql", "repo", "GITHUB")]
    store = _Store(records, [*_blocks("folder:c-local", "python"), *_blocks("repo", "python")])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    kafka, config = _run_doubles()
    saved: dict[str, object] = {}

    async def set_config(key, value, **_) -> bool:
        saved[key] = value
        return True

    config.get_config = AsyncMock(side_effect=lambda key, **_: saved.get(key))
    config.set_config = AsyncMock(side_effect=set_config)
    bridge_cas(config)
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 2
    assert _asked(saved) == {f"sql.{_NEW}": {"folder:c-local", "repo"}}

    # The re-index converted repo's file; big.sql stayed text. Another language's release: neither is asked for sql.
    store.blocks += _parsed(records[3], "sql")
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", _NEW)
    kafka.publish_event.reset_mock()
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 0
    assert f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{code_graph_backfill.backfill_version()}" in saved

    # sql's own version moves: its text file is looked at again (and repo's sql blocks are now old).
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "sql", "2099.02.02")
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 2
    assert _asked(saved) == {"sql.2099.02.02": {"folder:c-local", "repo"}}, "the outgrown version is dropped"


async def test_an_unreadable_asked_list_skips_the_org(new_languages) -> None:
    store = _Store(_walked(LocalRepoConnector, ["main.py", "schema.sql"]), _blocks("folder:c-local", "python"))
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    kafka, config = _run_doubles()

    async def get_config(key, **_) -> object:
        if key.startswith(code_graph_backfill.ASKED_PREFIX):
            raise ConnectionError("etcd down")
        return {}

    config.get_config = AsyncMock(side_effect=get_config)
    config.update_config = AsyncMock()
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 0
    kafka.publish_event.assert_not_awaited()
    config.update_config.assert_not_awaited(), "no flag set, and no list saved over the unread one"


async def test_a_group_of_text_files_only_is_no_unbuilt_repo(new_languages) -> None:
    """A folder group of FILE records with no block is asked by the text rule only: once asked at the language's
    version it is not asked again, even on a run that covers unbuilt repos."""
    records = _walked(FolderConnector, ["app/main.py", "app/big.sql"], repos=("app",))
    store = _Store(records, _blocks("folder:c-local:app-code-repository", "python"))
    assert await _stale(store, asked={f"sql.{_NEW}": {"folder:c-local"}}) == []
    assert await _stale(store, asked={f"sql.{_NEW}": {"other"}}) == ["folder:c-local"]


def _asked(saved: dict, org: str = "org") -> dict[str, set[str]]:
    return _decoded_asked(saved.get(f"{code_graph_backfill.ASKED_PREFIX}{org}"))


def _config(saved: dict, fail_prefix: str | None = None) -> MagicMock:
    config = MagicMock()

    async def get_config(key, **_) -> object:
        return saved.get(key)

    async def set_config(key, value, **_) -> bool:
        if fail_prefix and key.startswith(fail_prefix):
            raise RuntimeError("etcdserver: request is too large")
        saved[key] = value
        return True

    config.get_config = AsyncMock(side_effect=get_config)
    config.set_config = AsyncMock(side_effect=set_config)
    bridge_cas(config)
    return config


def _kafka() -> MagicMock:
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    return kafka


async def test_R1_the_file_pass_finds_the_local_repository_instance_as_the_registry_stores_it(new_languages) -> None:
    """Review G1: the FILE pass asked for app type "LOCAL REPOSITORY", which no app document has."""
    records = _walked(LocalRepoConnector, ["main.py", "db/schema.sql"])
    assert records[0]["connectorName"] == "LOCAL REPOSITORY" != _LOCAL_APP["type"] == "Local Repository"
    assert await _stale(_Store(records, _blocks("folder:c-local", "python"))) == ["folder:c-local"]


async def test_R2_a_failing_org_keeps_another_orgs_asked_list(new_languages) -> None:
    """Review G3: org-b keeps failing, so every start runs again; org-a's never-converting repo is asked once."""
    records = [{**r, "orgId": "org-a"} for r in (_repo_file("app/main.py", "repo", "GITHUB"),
                                                 _repo_file("db/big.sql", "repo", "GITHUB"))]
    store = _Store(records, [{**b, "orgId": "org-a"} for b in _blocks("repo", "python")], apps=[])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org-a"}, {"_key": "org-b"}])
    store.fail_on = {"orgId": "org-b"}
    saved: dict = {}
    kafka, config = _kafka(), _config(saved)
    for _start in range(3):
        await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0)
    assert kafka.publish_event.await_count == 1
    assert _asked(saved, "org-a") == {f"sql.{_NEW}": {"repo"}} and _asked(saved, "org-b") == {}
    assert f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{code_graph_backfill.backfill_version()}" not in saved


async def test_R3_a_failed_save_of_the_asked_list_does_not_reask_at_every_start(new_languages) -> None:
    """Review G2: a list that cannot be saved is not fatal; the flag is still set, so the repo is asked once."""
    store = _Store([_repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/big.sql", "repo", "GITHUB")],
                   _blocks("repo", "python"), apps=[])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    saved: dict = {}
    kafka, config = _kafka(), _config(saved, fail_prefix=code_graph_backfill.ASKED_PREFIX)
    for _start in range(3):
        await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0)
    assert kafka.publish_event.await_count == 1
    assert saved[f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{code_graph_backfill.backfill_version()}"]["done"]


async def test_R3_the_asked_list_of_10000_repos_x_4_languages_fits_one_key() -> None:
    """Review G2: one org, one connector, 10,000 repos (36-char keys) each holding 4 bumped languages."""
    groups = {f"{i:08d}-0000-4000-8000-000000000000" for i in range(10_000)}
    tags = [f"lang{n}.2099.01.01" for n in range(4)]
    value = _merged_asked(None, dict.fromkeys(tags, groups), dict.fromkeys(tags, groups))
    assert len(json.dumps(value).encode()) < 1024 * 1024 < 1.5 * 1024 * 1024
    assert _decoded_asked(value) == dict.fromkeys(tags, groups)
    # 40,000 repos: capped under the limit, not refused by the store.
    more = {f"{i:08d}-0000-4000-8000-000000000000" for i in range(40_000)}
    capped = _merged_asked(value, dict.fromkeys(tags, more), dict.fromkeys(tags, more))
    assert len(json.dumps(capped).encode()) <= code_graph_backfill._ASKED_MAX_BYTES < 1.5 * 1024 * 1024
    assert 20_000 <= len(capped["groups"]) < 40_000


async def test_R3_the_asked_list_drops_deleted_repos_and_outgrown_versions() -> None:
    stored = _merged_asked(None, {"sql.1": {"kept", "deleted"}, "bash.1": {"kept"}},
                           {"sql.1": {"kept", "deleted"}, "bash.1": {"kept"}})
    assert _merged_asked(stored, {}, {"sql.1": {"kept"}, "bash.2": {"kept"}}) == {"tags": ["bash.2", "sql.1"],
                                                                                   "groups": {"kept": 2}}
    assert _merged_asked(stored, {}, {"sql.1": {"kept", "deleted"}, "bash.1": {"kept"}}) is code_graph_backfill.NO_CHANGE
    assert _merged_asked(None, {}, {"sql.1": {"kept"}}) is code_graph_backfill.NO_CHANGE, "nothing to store: no write"


async def test_R3_a_deleted_connectors_groups_leave_the_asked_list(new_languages) -> None:
    store = _Store([*_walked(LocalRepoConnector, ["main.py", "big.sql"]), _repo_file("app/main.py", "repo", "GITHUB"),
                    _repo_file("db/a.sql", "repo", "GITHUB")],
                   [*_blocks("folder:c-local", "python"), *_blocks("repo", "python")])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    saved: dict = {}
    config = _config(saved)
    assert await run_code_graph_backfill(config, store, _kafka(), MagicMock(), pause_seconds=0) == 2
    assert _asked(saved) == {f"sql.{_NEW}": {"folder:c-local", "repo"}}
    store.records, store.apps = [r for r in store.records if r["connectorId"] != "c-local"], []
    saved.pop(f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{code_graph_backfill.backfill_version()}")
    assert await run_code_graph_backfill(config, store, _kafka(), MagicMock(), pause_seconds=0) == 0
    assert _asked(saved) == {f"sql.{_NEW}": {"repo"}}


async def test_R3_a_group_re_indexing_keeps_its_asked_marker(new_languages) -> None:
    """A group whose files are queued or indexing when the scan runs still holds them: its marker stays, and the
    pending files select nothing."""
    store = _Store([_repo_file("app/main.py", "repo", "GITHUB"), _repo_file("db/a.sql", "repo", "GITHUB")],
                   _blocks("repo", "python"), apps=[])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    saved: dict = {}
    config = _config(saved)
    assert await run_code_graph_backfill(config, store, _kafka(), MagicMock(), pause_seconds=0) == 1
    for status in ("NOT_STARTED", "IN_PROGRESS"):
        store.records = [{**r, "indexingStatus": status} for r in store.records]
        saved.pop(f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{code_graph_backfill.backfill_version()}")
        assert await run_code_graph_backfill(config, store, _kafka(), MagicMock(), pause_seconds=0) == 0
        assert _asked(saved) == {f"sql.{_NEW}": {"repo"}}, status


async def test_R4_a_done_flag_reads_and_asks_nothing(new_languages) -> None:
    """Kills Q15 (the done-flag early return removed): the repo is version-stale, not unbuilt."""
    store = _Store([_repo_file("app/main.py", "repo", "GITHUB")],
                   [{"orgId": "org", "recordGroupId": "repo", "language": "python", "parserVersion": "2000.1.1"}])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    saved = {f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{code_graph_backfill.backfill_version()}": {"done": True},
             f"{code_graph_backfill.MIGRATION_FLAG_PREFIX}{PARSER_VERSION}": {"done": True}}
    kafka = _kafka()
    assert await run_code_graph_backfill(_config(saved), store, kafka, MagicMock(), pause_seconds=0) == 0
    kafka.publish_event.assert_not_awaited()
    assert store.queries == []


async def test_R5_a_later_run_keeps_the_groups_an_earlier_run_asked(new_languages, monkeypatch) -> None:
    """Kills Q05 (the merge drops the stored list)."""
    store = _Store([_repo_file("app/main.py", "a", "GITHUB"), _repo_file("db/big.sql", "a", "GITHUB")],
                   _blocks("a", "python"), apps=[])
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    saved: dict = {}
    kafka, config = _kafka(), _config(saved)
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 1
    store.records += [_repo_file("app/main.py", "b", "GITHUB"), _repo_file("db/x.sql", "b", "GITHUB")]
    store.blocks += _blocks("b", "python")
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", _NEW)
    assert await run_code_graph_backfill(config, store, kafka, MagicMock(), pause_seconds=0) == 1
    assert _asked(saved)[f"sql.{_NEW}"] == {"a", "b"}


async def test_R6_asked_for_one_language_still_selected_for_another(new_languages) -> None:
    """Kills Q12 (continue -> break) and, with the save, Q04 (only the first language tagged)."""
    store = _Store([_repo_file("app/main.py", "g", "GITHUB"), _repo_file("db/x.sql", "g", "GITHUB"),
                    _repo_file("run.sh", "g", "GITHUB")], _blocks("g", "python"), apps=[])
    assert await _stale(store, asked={f"bash.{_NEW}": {"g"}}) == ["g"], "its .sql is still text"
    store.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    saved: dict = {}
    await run_code_graph_backfill(_config(saved), store, _kafka(), MagicMock(), pause_seconds=0)
    assert _asked(saved) == {f"bash.{_NEW}": {"g"}, f"sql.{_NEW}": {"g"}}
