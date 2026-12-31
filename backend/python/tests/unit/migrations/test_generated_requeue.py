"""CG12: the second pass of the file-type re-queue takes back the generated files a code connector now indexes symbols-only,
once per connector and rules key (M12)."""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.connectors.core.registry import code_indexing_flags as flags
from app.migrations.file_type_requeue.generated import (
    FLAG_PREFIX,
    OUTBOX_DIRECTORY,
    run_generated_requeue,
)
from app.models.entities import RecordType
from app.modules.parsers.code_parser.path_policy import BUILTIN_RULES_VERSION
from app.utils.user_errors import GENERATED_FILE_SKIPPED
from tests.unit.migrations.test_file_type_requeue import (
    FakeConfig,
    FakeGraph,
    FakeKafka,
    FakeLock,
    _file,
)

pytestmark = pytest.mark.asyncio
GITHUB = {"_key": "c-gh", "orgId": "org-1", "type": Connectors.GITHUB.value, "isActive": True}
ON, OFF = f"{BUILTIN_RULES_VERSION}:g1", f"{BUILTIN_RULES_VERSION}:g0"


class _Graph(FakeGraph):
    async def list_unsupported_page(self, *args: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        rows = await super().list_unsupported_page(*args)
        for row in rows:
            row["recordName"] = self.records[row["_key"]].record_name  # the page rows carry it (UNSUPPORTED_PAGE_FIELDS)
        return rows


def _code(key: str, name: str, reason: str | None = GENERATED_FILE_SKIPPED) -> Any:  # noqa: ANN401
    record = _file(key, name, ext=name.rsplit(".", 1)[-1], mime="text/plain", connector="c-gh", record_type=RecordType.CODE_FILE)
    record.reason = reason
    return record


def _graph() -> _Graph:
    return _Graph([GITHUB], [
        _code("a", "wire_gen.go"),                          # a header file: taken back
        _code("b", "app.min.js"),                           # refused by its name again: left
        _code("c", "blob.bin", reason="binary"),            # refused for another reason: left
    ])


def _config(on: bool, flag: str | None = None) -> FakeConfig:
    values: dict[str, Any] = {"/services/connectors/c-gh/config": {
        "filters": {"indexing": {"values": {"generated_files": {"operator": "is", "value": on, "type": "boolean"}}}},
    }}
    if flag:
        values[f"{FLAG_PREFIX}c-gh"] = {"rules": flag}
    return FakeConfig(values)


async def _run(graph: _Graph, config: FakeConfig, kafka: FakeKafka | None = None) -> FakeKafka:
    kafka = kafka or FakeKafka()
    await run_generated_requeue(config, graph, kafka, logging.getLogger("generated-requeue"), lock=FakeLock(), pause_seconds=0)
    return kafka


async def test_the_header_files_of_a_connector_with_the_switch_on_are_queued_once() -> None:
    graph, config = _graph(), _config(True)
    kafka = await _run(graph, config)
    assert kafka.ids() == ["a"]
    assert graph.status("a") == ProgressStatus.QUEUED.value
    assert graph.status("b") == graph.status("c") == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert config.values[f"{FLAG_PREFIX}c-gh"]["rules"] == ON
    again = await _run(graph, config)
    assert again.ids() == []  # the flag stops a second pass


async def test_a_record_refused_again_is_not_queued_again() -> None:
    graph, config = _graph(), _config(True)
    await _run(graph, config)
    graph.records["a"].indexing_status = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value  # a minified body: the same reason
    graph.records["a"].reason = GENERATED_FILE_SKIPPED
    assert (await _run(graph, config)).ids() == []


async def test_with_the_switch_off_nothing_moves_and_a_later_on_runs_the_pass_again() -> None:
    graph, config = _graph(), _config(False, flag=ON)
    assert (await _run(graph, config)).ids() == []
    assert config.values[f"{FLAG_PREFIX}c-gh"]["rules"] == OFF
    config.values["/services/connectors/c-gh/config"] = _config(True).values["/services/connectors/c-gh/config"]
    flags._generated_on.clear()  # the indexer's 30 s memory of the switch, past
    assert (await _run(graph, config)).ids() == ["a"]


async def test_an_unsent_event_writes_no_flag_and_the_outbox_resends_it() -> None:
    graph, config = _graph(), _config(True)
    await _run(graph, config, FakeKafka(ack=False))
    assert f"{FLAG_PREFIX}c-gh" not in config.values
    assert any(k.startswith(OUTBOX_DIRECTORY) for k in config.values)
    assert (await _run(graph, config)).ids() == ["a"]  # the drain sends what was moved


async def test_a_new_rules_version_runs_the_pass_again() -> None:
    graph, config = _graph(), _config(True, flag=f"{BUILTIN_RULES_VERSION - 1}:g1")
    assert (await _run(graph, config)).ids() == ["a"]


async def test_a_filter_save_after_the_pass_runs_it_again() -> None:
    """F7: on, off, on inside one look: a header file refused while off comes back, since the app's filters were saved after
    the pass. Without such a save the flag stops a second pass (above)."""
    app = dict(GITHUB)
    graph = _Graph([app], [_code("a", "wire_gen.go")])
    config = _config(True)
    await _run(graph, config)
    ran_at = config.values[f"{FLAG_PREFIX}c-gh"]["timestamp"]
    graph.records["a"].indexing_status = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value  # refused while the switch was off
    graph.records["a"].reason = GENERATED_FILE_SKIPPED
    assert (await _run(graph, config)).ids() == []
    app["indexingFiltersChangedAt"] = ran_at + 1
    assert (await _run(graph, config)).ids() == ["a"]
    assert (await _run(graph, config)).ids() == []  # the new flag is later than the save


async def test_a_filter_save_while_the_pass_reads_the_settings_runs_it_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass stamps when it started, not when it finished: a save it never read is newer than its flag."""
    from app.migrations.file_type_requeue import generated

    app = dict(GITHUB)
    graph = _Graph([app], [_code("a", "wire_gen.go")])
    config = _config(True)
    parks = generated._parks_everything

    async def saved_meanwhile(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        app["indexingFiltersChangedAt"] = generated.get_epoch_timestamp_in_ms() + 1  # the save lands after the pass began
        return await parks(*args, **kwargs)

    monkeypatch.setattr(generated, "_parks_everything", saved_meanwhile)
    assert (await _run(graph, config)).ids() == ["a"]
    monkeypatch.setattr(generated, "_parks_everything", parks)
    graph.records["a"].indexing_status = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value  # refused under the settings it never read
    graph.records["a"].reason = GENERATED_FILE_SKIPPED
    assert (await _run(graph, config)).ids() == ["a"]
