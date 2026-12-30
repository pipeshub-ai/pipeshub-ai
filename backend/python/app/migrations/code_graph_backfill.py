"""Re-index code repositories whose blocks predate the code graph or its current version (O-10).

A repo indexed before the code graph existed has code file records and no
blocks; one indexed under an older PARSER_VERSION has blocks that miss
what the current parser extracts. Either way its edges are built against a
partial or stale symbol table until every file changes. This asks the
repo's connector to re-index it -- the same event the "Reindex" action
sends -- and the build that follows the drain does the rest.

Off by default: it runs only with CODE_GRAPH_BACKFILL=true (and
CODE_GRAPH_ENABLED not false), since it re-indexes every such repo at once on
deploy. Then it runs once per PARSER_VERSION and set of language bumps (the
flag carries them; `backfill_version`), in the
connectors service's post-startup task, one repo at a time a few seconds apart
so an install with many repos does not flood indexing at once.

Without the flag an admin builds a repo's graph by re-indexing it: the
record-group reindex (POST /api/v1/record-groups/{id}/reindex, depth -1) sends
the event this module sends, or the connector reindex with statusFilters
["COMPLETED"] (without filters it re-indexes FAILED records only). Each code
file re-indexed is projected to blocks before it is marked COMPLETED, and the
edge build requested once the repo drains writes the edges.

A language that starts to parse (or whose own version is bumped) also selects
the repos holding its files that have no block of it yet: those files were
indexed as text. GitHub and GitLab file every repository file as CODE_FILE;
the Local Repository connector files source it has no parser for as FILE, so
its FILE records are read too (`_FILE_TYPED_REPO_CONNECTORS`). A repo is
selected while any one of those files has no block of the language; a repo
asked once at a language's version is not asked again for that language
(`ASKED_PREFIX`, one key per org), since what a re-index left as text stays text.
"""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, NamedTuple

from app.config.configuration_service import NO_CHANGE
from app.config.constants.arangodb import (
    CollectionNames,
    MimeTypes,
    ProgressStatus,
    RecordTypes,
)
from app.connectors.services.reindex_events import build_reindex_event
from app.connectors.sources.local_repo.store import LOCAL_REPO_CONNECTOR_NAME
from app.core.org_jobs import for_each_org
from app.modules.code_graph import enabled as code_graph_switch
from app.modules.code_graph.version import (
    LANGUAGE_PARSER_VERSIONS,
    PARSER_VERSION,
    parse_version,
)
from app.modules.parsers.code_parser.lang_config import config_for_language
from app.utils.env_utils import env_bool
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["ASKED_PREFIX", "MIGRATION_FLAG_PREFIX", "StaleRepo", "backfill_version", "find_stale_repos", "run_code_graph_backfill"]

MIGRATION_FLAG_PREFIX = "/migrations/code_graph_backfill/"
# Per org, the groups asked at each bumped language's version ("<language>.<own>"), across backfill keys. Outside the
# flag prefix, whose keys are completion flags (secret_key_registry legacyEncryptedPlain, recover's mark-done).
ASKED_PREFIX = "/migrations/code_graph_backfill_asked/"
# Under etcd's default 1.5 MiB request limit; about 20,000 groups at ~50 bytes each.
_ASKED_MAX_BYTES = 1024 * 1024
_PAGE = 2000
_PAUSE_SECONDS = 3.0
# Connectors that file a repository's text files as FILE records (local_folder/connector.py `_file_record`, which the
# Local Repository connector runs). A FILE record of any other connector is an attachment or a drive file, not repo code.
# Registry names: an app's `type` is the name it was registered under, not its records' connectorName.
_FILE_TYPED_REPO_CONNECTORS = (LOCAL_REPO_CONNECTOR_NAME,)


class StaleRepo(NamedTuple):
    org_id: str
    connector_id: str
    connector_name: str
    record_group_id: str
    blocks: int
    current_blocks: int
    # The bumped languages whose files the group holds: a re-index of the group re-reads all of them.
    languages: tuple[str, ...] = ()
    # Set when the group was picked for a file of this language that was read as text (its blocks are all current).
    text_language: str = ""


def _bumped_languages() -> list[tuple[str, str]]:
    """Languages whose own parser version is later than PARSER_VERSION, with that version."""
    return sorted((language, own) for language, own in LANGUAGE_PARSER_VERSIONS.items()
                  if parse_version(own) > parse_version(PARSER_VERSION))


def _text_to_code_extensions() -> dict[str, frozenset[str]]:
    """Each bumped language's extensions: a file of one may have been indexed as text before the language parsed."""
    return {language: cfg.extensions for language, _ in _bumped_languages() if (cfg := config_for_language(language))}


def _asked_tag(language: str, own: str) -> str:
    return f"{language}.{own}"


def _decoded_asked(value: object) -> dict[str, set[str]]:
    """An org's stored list, ``{"tags": [...], "groups": {group: bit mask over tags}}``, as tag -> groups."""
    tags = value.get("tags") if isinstance(value, dict) else None
    groups = value.get("groups") if isinstance(value, dict) else None
    if not (isinstance(tags, list) and isinstance(groups, dict)):
        return {}
    out: dict[str, set[str]] = {}
    for group, mask in groups.items():
        for bit, tag in enumerate(tags):
            if isinstance(mask, int) and mask >> bit & 1:
                out.setdefault(tag, set()).add(group)
    return out


def _merged_asked(current: object, asked_now: Mapping[str, set[str]], held: Mapping[str, set[str]]) -> object:
    """The stored list with this run's groups added, kept only where the group still holds the language's files at its
    current version (*held*, from this run's scan): a deleted repo or connector, or an outgrown version, drops out."""
    stored = _decoded_asked(current)
    tags = sorted(held)
    masks: dict[str, int] = {}
    for bit, tag in enumerate(tags):
        for group in (stored.get(tag, set()) | asked_now.get(tag, set())) & held[tag]:
            masks[group] = masks.get(group, 0) | 1 << bit
    kept: dict[str, int] = {}
    size = len(json.dumps(tags)) + 24  # '{"tags": <tags>, "groups": {}}'
    for group in sorted(masks):
        size += len(group) + len(str(masks[group])) + 6  # '"<group>": <mask>, '
        if size > _ASKED_MAX_BYTES:
            # shortcut: groups past the cap are asked again at the next language release; shard the key per connector
            # if an org outgrows it.
            break
        kept[group] = masks[group]
    value = {"tags": tags, "groups": kept}
    return NO_CHANGE if value == current or not (kept or current) else value


def _extension(name: object) -> str | None:
    base = name.rsplit("/", 1)[-1] if isinstance(name, str) else ""
    return base.rsplit(".", 1)[-1].lower() if "." in base else None


def backfill_version() -> str:
    """What the completion flag is for: a new language bump runs the backfill again; none keeps the old key."""
    return PARSER_VERSION + "".join(f"+{language}.{own}" for language, own in _bumped_languages())


async def _holds_text(graph_provider: IGraphDBProvider, scope: dict[str, str], language: str,
                      record_keys: list[str]) -> bool:
    """Whether one of the group's *record_keys* (files of *language*) has no block of it: it was indexed as text."""
    if not await graph_provider.count_nodes_by_filters(CollectionNames.BLOCKS.value, {**scope, "language": language}):
        return True
    # Partly converted (a file changed and parsed before this ran): look file by file, by the blocks' record index.
    for key in record_keys:
        if not await graph_provider.get_nodes_by_filters(
                CollectionNames.BLOCKS.value, {"recordId": key, "language": language}, return_fields=["_key"],
                raise_on_error=True):
            return True
    return False


async def find_stale_repos(graph_provider: IGraphDBProvider, org_id: str, *,
                           include_unbuilt: bool = True,
                           asked: Mapping[str, Collection[str]] | None = None,
                           held: dict[str, set[str]] | None = None) -> list[StaleRepo]:
    """The org's repos with an indexed code file and no blocks (unless *include_unbuilt* is False), or blocks of
    another version, or a file of a bumped language with no block of it (the file was read as text) unless the repo
    is in *asked* for that language's version. *held*, when given, is filled with the groups holding each bumped
    language's files (tag -> groups)."""
    bumped = _bumped_languages()
    own_of = dict(bumped)
    text_exts = _text_to_code_extensions()
    wanted = frozenset().union(*text_exts.values())
    groups: dict[str, tuple[str, str, str]] = {}
    code_groups: set[str] = set()
    group_files: dict[str, dict[str, list[str]]] = {}
    # Extensions of files queued or indexing: no selection evidence, but the group still holds them (*held*).
    pending_exts: dict[str, set[str]] = {}

    async def collect(filters: dict[str, Any], *, code: bool) -> None:
        after: str | None = None
        while True:
            page = await graph_provider.get_documents_paginated(
                collection=CollectionNames.RECORDS.value, limit=_PAGE, sort_field="_key",
                after_key=after, raise_on_error=True, filters=filters,
                return_fields=["_key", "orgId", "connectorId", "connectorName", "recordGroupId", "recordName",
                               "mimeType", "indexingStatus"],
            )
            for row in page or []:
                group = row.get("recordGroupId")
                if not (group and row.get("orgId") and row.get("connectorId")):
                    continue
                # Extension from the name, as the dispatch reads one (`file_types.code_extension`): the record
                # collection holds no `extension` (that is on files/codeFiles).
                ext = _extension(row.get("recordName"))
                if not code and (ext not in wanted or row.get("mimeType") == MimeTypes.FOLDER.value):
                    continue
                if row.get("indexingStatus") != ProgressStatus.COMPLETED.value:
                    if ext in wanted:
                        pending_exts.setdefault(group, set()).add(ext)
                    continue
                groups.setdefault(group, (row["orgId"], row["connectorId"], row.get("connectorName") or ""))
                if code:
                    code_groups.add(group)
                if ext in wanted:
                    group_files.setdefault(group, {}).setdefault(ext, []).append(row["_key"])
            if not page or len(page) < _PAGE:
                break
            after = page[-1].get("_key")

    # Every status is read: only completed files select a repo, but a re-indexing one keeps its asked marker.
    await collect({"orgId": org_id, "recordType": RecordTypes.CODE_FILE.value}, code=True)
    if wanted:
        for connector in _FILE_TYPED_REPO_CONNECTORS:
            # By connector id: on PostgreSQL a records read by connectorId takes the connector's index, not a second
            # walk of every record of the org.
            for app in await graph_provider.get_org_apps(org_id, active_only=False, app_type=connector,
                                                         raise_on_error=True) or []:
                await collect({"orgId": org_id, "recordType": RecordTypes.FILE.value, "connectorId": app["_key"]},
                              code=False)

    for group in (set(group_files) | set(pending_exts)) if held is not None else ():
        exts = group_files.get(group, {}).keys() | pending_exts.get(group, set())
        for language, lang_exts in text_exts.items():
            if lang_exts & exts:
                held.setdefault(_asked_tag(language, own_of[language]), set()).add(group)

    blocks_ = CollectionNames.BLOCKS.value
    stale: list[StaleRepo] = []
    for group, (group_org, connector_id, connector_name) in sorted(groups.items()):
        scope = {"orgId": group_org, "recordGroupId": group}
        files = group_files.get(group, {})
        languages = tuple(language for language, exts in sorted(text_exts.items()) if exts & files.keys())
        # A bumped language's blocks are current at its own version only, so a bump leaves other languages' repos
        # alone. The counts run in this order because indexing may re-stamp a block (PARSER_VERSION -> its
        # language's) between them: a moving block then counts as current at most once. `blocks` is counted before
        # and after, and the larger count is compared: a block added or deleted meanwhile can only make the repo
        # look stale (asked again, harmless), never hide a stale block. The bumped languages are counted together,
        # one count per distinct own version, so the counts do not grow with every language added.
        blocks_before = await graph_provider.count_nodes_by_filters(blocks_, scope)
        current = 0
        if bumped:
            current -= await graph_provider.count_nodes_by_filters(
                blocks_, {**scope, "parserVersion": PARSER_VERSION},
                in_filters={"language": [language for language, _ in bumped]})
            for own in sorted(set(own_of.values())):
                current += await graph_provider.count_nodes_by_filters(
                    blocks_, {**scope, "parserVersion": own},
                    in_filters={"language": [language for language, v in bumped if v == own]})
        current += await graph_provider.count_nodes_by_filters(blocks_, {**scope, "parserVersion": PARSER_VERSION})
        blocks = max(blocks_before, await graph_provider.count_nodes_by_filters(blocks_, scope))
        # A group of FILE records only (a local folder's text) is no unbuilt repo, but its converted blocks age too.
        if (blocks == 0 and include_unbuilt and group in code_groups) or current < blocks:
            stale.append(StaleRepo(group_org, connector_id, connector_name, group, blocks, current, languages))
            continue
        # Text to code.
        for language in languages:
            if group in (asked or {}).get(_asked_tag(language, own_of[language]), ()):
                continue
            keys = [key for ext in sorted(text_exts[language] & files.keys()) for key in files[ext]]
            if await _holds_text(graph_provider, scope, language, keys):
                stale.append(StaleRepo(group_org, connector_id, connector_name, group, blocks, current, languages,
                                       language))
                break
    return stale


async def run_code_graph_backfill(
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    kafka_service: Any,
    logger: Logger,
    *,
    pause_seconds: float = _PAUSE_SECONDS,
) -> int:
    """Ask each stale repo's connector to re-index it, then set this version's flag.

    Returns how many repos were asked. A failure leaves the flag unset, so the
    next start tries again; asking twice is harmless (the reindex task dedupes).
    """
    if not code_graph_switch.CODE_GRAPH_ENABLED:
        logger.info("Code graph backfill skipped: CODE_GRAPH_ENABLED is false")
        return 0
    if not env_bool("CODE_GRAPH_BACKFILL", False):
        logger.info("Code graph backfill skipped: set CODE_GRAPH_BACKFILL=true or reindex "
                    "a connector to build its code graph")
        return 0
    target = backfill_version()
    flag_key = f"{MIGRATION_FLAG_PREFIX}{target}"
    global_key = f"{MIGRATION_FLAG_PREFIX}{PARSER_VERSION}"
    own_of = dict(_bumped_languages())
    try:
        flag = await config_service.get_config(flag_key, use_cache=False)
        if isinstance(flag, dict) and flag.get("done") is True:
            return 0
        # A repo without blocks has nothing a language bump changes: it is asked again only for a new PARSER_VERSION.
        global_flag = flag if global_key == flag_key else await config_service.get_config(global_key, use_cache=False)
    except Exception as e:
        # An unreadable flag is not "not done": skipping is safe, re-asking every repo to reindex is not.
        logger.error("Code graph backfill skipped: its completion flag could not be read (%s)", type(e).__name__)
        return 0
    include_unbuilt = not (isinstance(global_flag, dict) and global_flag.get("done") is True)

    asked = 0

    async def backfill_org(org_id: str) -> None:
        nonlocal asked
        asked_key = f"{ASKED_PREFIX}{org_id}"
        # Unreadable: this org fails and the flag stays unset (an outage is not an empty list).
        asked_before = _decoded_asked(await config_service.get_config(
            asked_key, use_cache=False, raise_on_error=True)) if own_of else {}
        held: dict[str, set[str]] = {}
        asked_now: dict[str, set[str]] = {}
        repos = await find_stale_repos(graph_provider, org_id, include_unbuilt=include_unbuilt,
                                       asked=asked_before, held=held)
        try:
            for repo in repos:
                if asked:
                    await asyncio.sleep(pause_seconds)
                connector = repo.connector_name.replace(" ", "").lower()
                event = build_reindex_event(
                    event_type=f"{connector}.reindex", org_id=repo.org_id, connector_id=repo.connector_id,
                    connector_name=connector, record_group_id=repo.record_group_id, depth=-1,
                )
                await kafka_service.publish_event(event["topic"], {
                    "eventType": event["eventType"],
                    "timestamp": get_epoch_timestamp_in_ms(),
                    "payload": event["payload"],
                })
                asked += 1
                for language in repo.languages:
                    asked_now.setdefault(_asked_tag(language, own_of[language]), set()).add(repo.record_group_id)
                if repo.text_language:
                    logger.info("Code graph backfill: re-indexing %s (a %s file was read as text, at %s)",
                                repo.record_group_id, repo.text_language, target)
                else:
                    logger.info("Code graph backfill: re-indexing %s (%d of %d blocks stale, at %s)",
                                repo.record_group_id, repo.blocks - repo.current_blocks, repo.blocks, target)
        finally:
            # Whatever another org does, and also after a failed publish: the groups asked so far are kept.
            if own_of:
                try:
                    await config_service.update_config(
                        asked_key, lambda current: _merged_asked(current, asked_now, held))
                except Exception:
                    # Not fatal: the flag is still set, so these groups are asked again at the next language release
                    # at most, not at every start.
                    logger.warning("Code graph backfill: the org's asked list was not saved", exc_info=True)

    if await for_each_org(graph_provider, "code_graph_backfill", backfill_org, logger, raise_on_error=True):
        logger.warning("Code graph backfill did not finish for every org; it will look again on the next start")
        return asked
    try:
        if include_unbuilt and global_key != flag_key:
            # This run covered everything PARSER_VERSION's own run would, so later language bumps skip unbuilt repos.
            # Saved first: a failed save of this run's own flag below then leaves the run to be retried.
            await config_service.update_config(global_key, lambda _current: {"done": True, "repos": asked})
        await config_service.update_config(flag_key, lambda _current: {"done": True, "repos": asked})
    except Exception:
        logger.warning("Code graph backfill finished but its flag was not saved; "
                       "it will look again on the next start", exc_info=True)
    logger.info("Code graph backfill for %s: %d repo(s) re-indexed", target, asked)
    return asked
