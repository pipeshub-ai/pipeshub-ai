"""AI settings that cannot be read are an outage, never "no AI model is set up".

``get_llm`` / ``get_llm_for_role`` read the settings with ``raise_on_error=True``, so a store that does not answer raises
``AISettingsUnavailableError`` (retried, or paused) instead of ``LLMNotConfiguredError`` (final). These drive the real
config stack (``ConfigurationService`` over the real ``EncryptedKeyValueStore``); only the backend behind it is fake, and
it fails the way the Redis, etcd and PostgreSQL stores do. The callers below are real code end to end.
"""

from __future__ import annotations

import io
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config.constants.service import config_node_constants
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.models.blocks import BlocksContainer
from app.modules.pipeline.models import StageOutcome
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.transformers.document_extraction import DocumentExtraction
from app.services.extraction.client import ExtractionClient
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.parsing.interface import ParseErrorCode
from app.utils.llm import (
    AI_SETTINGS_UNREADABLE,
    LLM_MISSING_FOR_FILE,
    LLMNotConfiguredError,
    get_llm,
    get_llm_for_role,
)
from app.utils.table_enrichment import indexing_llm_or_none
from app.utils.user_errors import TEMPORARY_PROBLEM, to_user_reason
from tests.support import stage_worker_harness as hs
from tests.support.model_placement import no_placement_pin
from tests.unit.agents.actions.test_parse_file import (
    _citations,
    _make_file_record,
    _make_parser,
)
from tests.unit.api.routes.test_extraction_routes import _build_app as _extraction_app
from tests.unit.api.routes.test_parsing_routes import _indexer_client, _indexer_parses
from tests.unit.config.test_configuration_service import _build_service
from tests.unit.config.test_encrypted_store import _make_encrypted_store

if TYPE_CHECKING:
    from collections.abc import Callable

classify_error = MessageErrorClassifier.classify_by_exception
log = logging.getLogger("ai-settings-outage-test")

AI_MODELS_KEY = config_node_constants.AI_MODELS.value
STORE_HOST = "10.0.0.7:2379"
DEFAULT = {"provider": "openAI", "isDefault": True, "modelKey": "m-default", "configuration": {"model": "gpt-x"}}
ROLE = {**DEFAULT, "isDefault": False, "modelKey": "m-role"}

# Each backend raises its own type: a ConnectionError from Redis/etcd/PostgreSQL, a timeout, a driver error.
STORE_ERRORS = [ConnectionError, TimeoutError, RuntimeError]


class _Backend:
    """A key-value backend under the real encrypted wrapper: a read numbered ``n`` (from 1) for which ``fails(n)`` holds
    raises, as the Redis, etcd and PostgreSQL stores do on an outage; any other read answers what is held."""

    def __init__(
        self, values: dict[str, Any] | None = None, *, fails: Callable[[int], bool] = lambda n: False,
        error: type[Exception] = ConnectionError,
    ) -> None:
        self.values = values or {}
        self.fails = fails
        self.error = error
        self.reads = 0

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        self.reads += 1
        if self.fails(self.reads):
            raise self.error(f"Failed to get key: config store at {STORE_HOST} did not answer")
        return self.values.get(key)


def _config(backend: _Backend, encryption: Any = None) -> Any:  # noqa: ANN401
    """ConfigurationService over the real EncryptedKeyValueStore over ``backend``."""
    store, _, _ = _make_encrypted_store(store_mock=backend, encryption_mock=encryption)
    return _build_service(store=store)


class _Cipher:
    """The store's cipher, reversible: the AI settings are stored encrypted, and plain JSON under their key is refused."""

    @staticmethod
    def encrypt(value: str) -> str:
        return "aa:bb:" + value.encode().hex()

    @staticmethod
    def decrypt(value: str, *_: Any) -> str:  # noqa: ANN401
        return bytes.fromhex(value.split(":")[2]).decode()


def _saved(saved: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
    values = {} if saved is None else {AI_MODELS_KEY: _Cipher.encrypt(json.dumps(saved))}
    return _config(_Backend(values, **kwargs), _Cipher())


def _down(error: type[Exception] = ConnectionError) -> Any:  # noqa: ANN401
    return _config(_Backend(fails=lambda n: True, error=error))


def _nothing_saved() -> Any:  # noqa: ANN401
    return _saved()


@pytest.fixture(autouse=True)
def _models_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """No placement rule refuses, and a configured model builds (no provider SDK)."""
    no_placement_pin(monkeypatch)
    monkeypatch.setattr("app.utils.llm.get_generator_model", lambda *a, **k: MagicMock(name="model"))


def _assert_outage(raised: BaseException, cause: type[Exception] = ConnectionError) -> None:
    assert isinstance(raised, AISettingsUnavailableError), f"raised {type(raised).__name__}: {raised}"
    # The store's own error, under the configuration layer's outage error when it wraps one (which reports a timeout
    # as a ConnectionError saying the store did not answer in time).
    causes = [raised.__cause__, getattr(raised.__cause__, "__cause__", None)]
    expected = {cause, ConnectionError} if cause is TimeoutError else {cause}
    assert expected & {type(c) for c in causes if c is not None}, causes
    assert str(raised) == AI_SETTINGS_UNREADABLE
    assert STORE_HOST not in str(raised)


# --------------------------------------------------------------------------------------------------------------------
# get_llm / get_llm_for_role
# --------------------------------------------------------------------------------------------------------------------


class TestReadingTheSettings:
    @pytest.mark.parametrize("error", STORE_ERRORS)
    async def test_get_llm_raises_a_store_outage_as_an_outage(self, error: type[Exception]) -> None:
        with pytest.raises(Exception) as raised:
            await get_llm(_down(error))
        _assert_outage(raised.value, error)

    @pytest.mark.parametrize("error", STORE_ERRORS)
    async def test_get_llm_for_role_raises_a_store_outage_as_an_outage(self, error: type[Exception]) -> None:
        with pytest.raises(Exception) as raised:
            await get_llm_for_role(_down(error), "indexing")
        _assert_outage(raised.value, error)

    async def test_a_value_that_cannot_be_decrypted_is_an_outage_not_no_model(self) -> None:
        """A stored value that comes back and cannot be decrypted (a changed SECRET_KEY) is not "nothing saved"."""
        encryption = MagicMock()
        encryption.decrypt.side_effect = ValueError("authentication tag mismatch")
        config = _config(_Backend({AI_MODELS_KEY: "iv:ciphertext:tag"}), encryption)
        with pytest.raises(Exception) as raised:
            await get_llm_for_role(config, "indexing")
        _assert_outage(raised.value, ValueError)

    async def test_a_failed_role_read_does_not_silently_pick_the_default_model(self) -> None:
        saved = {"llm": [DEFAULT, ROLE], "modelRoles": {"indexing": {"modelType": "llm", "modelKey": "m-role"}}}
        with pytest.raises(Exception) as raised:
            await get_llm_for_role(_saved(saved, fails=lambda n: n == 1), "indexing")
        _assert_outage(raised.value)

    async def test_a_failed_read_while_falling_back_to_the_default_is_an_outage(self) -> None:
        """The role read answers, the role does not resolve, and the default model's own read fails."""
        saved = {"llm": [DEFAULT], "modelRoles": {"indexing": {"modelType": "llm", "modelKey": "gone"}}}
        with pytest.raises(Exception) as raised:
            await get_llm_for_role(_saved(saved, fails=lambda n: n == 2), "indexing")
        _assert_outage(raised.value)

    @pytest.mark.parametrize("saved", [None, {}, {"embedding": [{"provider": "x"}]}, {"llm": []}])
    async def test_nothing_saved_is_still_no_model(self, saved: Any) -> None:  # noqa: ANN401
        with pytest.raises(LLMNotConfiguredError):
            await get_llm(_saved(saved))
        with pytest.raises(LLMNotConfiguredError):
            await get_llm_for_role(_saved(saved), "indexing")

    async def test_a_role_that_does_not_resolve_still_falls_back_to_the_default(self) -> None:
        saved = {"llm": [DEFAULT], "modelRoles": {"indexing": {"modelType": "llm", "modelKey": "gone"}}}
        _, chosen = await get_llm_for_role(_saved(saved), "indexing")
        assert chosen["modelKey"] == "m-default"

    async def test_a_resolved_role_is_used(self) -> None:
        saved = {"llm": [DEFAULT, ROLE], "modelRoles": {"indexing": {"modelType": "llm", "modelKey": "m-role"}}}
        _, chosen = await get_llm_for_role(_saved(saved), "indexing")
        assert chosen["modelKey"] == "m-role"


# --------------------------------------------------------------------------------------------------------------------
# Parsing: a CSV in process, the parsing service, table enrichment
# --------------------------------------------------------------------------------------------------------------------


async def _csv_in_process(config: Any) -> BaseException:  # noqa: ANN401
    from app.events.processor import Processor

    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=log, config_service=config, indexing_pipeline=MagicMock(), graph_provider=AsyncMock(),
            parsers={"csv": MagicMock()}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )
    with pytest.raises(BaseException) as raised:
        [e async for e in proc.process_delimited_document("data.csv", "rec-1", b"a,b\n1,2\n", "vr-1")]
    return raised.value


def _route_parser(config: Any) -> MagicMock:  # noqa: ANN401
    """A parser whose parse() resolves the indexing model first, as CSV, Excel and table enrichment do."""
    parser = MagicMock()

    async def parse(*_args: object, **_kwargs: object) -> None:
        await get_llm_for_role(config, "indexing")

    parser.parse = parse
    return parser


class TestParsing:
    async def test_in_process_a_csv_read_during_the_outage_is_retried(self) -> None:
        raised = await _csv_in_process(_down())
        assert classify_error(raised) == MessageErrorType.TRANSIENT, f"{type(raised).__name__}: {raised}"
        assert to_user_reason(raised) == TEMPORARY_PROBLEM

    async def test_through_the_parsing_service_the_outage_is_one_424(self) -> None:
        parser = _route_parser(_down())
        statuses: list[int] = []
        _, raised = await _indexer_parses(parser, _indexer_client(parser, statuses))
        assert statuses == [424], f"route answered {statuses}"
        assert getattr(raised, "code", None) == ParseErrorCode.PARSE_BACKPRESSURE
        assert classify_error(raised) == MessageErrorType.TRANSIENT

    async def test_table_enrichment_does_not_keep_plain_rows_for_good_during_the_outage(self) -> None:
        with pytest.raises(Exception) as raised:
            await indexing_llm_or_none(_down(), log)
        _assert_outage(raised.value)

    @pytest.mark.parametrize("saved", [
        {"llm": [DEFAULT]}, {"slm": [ROLE], "modelRoles": {"indexing": {"modelKey": "m-role", "modelType": "slm"}}},
    ])
    async def test_a_model_that_cannot_be_built_is_retried_and_never_called_a_damaged_file(
        self, saved: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.utils.llm.get_generator_model", MagicMock(side_effect=ValueError("bad deployment")))
        in_process = await _csv_in_process(_saved(saved))
        assert classify_error(in_process) == MessageErrorType.TRANSIENT, f"{type(in_process).__name__}: {in_process}"
        assert to_user_reason(in_process) == TEMPORARY_PROBLEM

        parser = MagicMock()

        async def parse(*_args: object, **_kwargs: object) -> None:
            await indexing_llm_or_none(_saved(saved), log)

        parser.parse = parse
        statuses: list[int] = []
        _, raised = await _indexer_parses(parser, _indexer_client(parser, statuses))
        assert statuses == [424], f"route answered {statuses}"
        assert classify_error(raised) == MessageErrorType.TRANSIENT

    async def test_table_enrichment_with_no_model_still_keeps_plain_rows(self) -> None:
        assert await indexing_llm_or_none(_nothing_saved(), log) is None


# --------------------------------------------------------------------------------------------------------------------
# The classify stage, in process and through the Extraction service
# --------------------------------------------------------------------------------------------------------------------


class _IO:
    """The classify stage's IO; ``classify`` is the in-process extractor or the extraction client."""

    def __init__(self, classify_fn: Any) -> None:  # noqa: ANN401
        self._classify = classify_fn

    async def current_record_ids(self, job: Any) -> list[str]:  # noqa: ANN401
        return list(job.record_ids)

    async def load_blocks(self, job: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    async def departments(self, org: str) -> list[str]:
        return []

    async def classify(self, blocks: BlocksContainer, org: str, departments: Any = None) -> Any:  # noqa: ANN401
        return await self._classify(blocks, org, departments)


def _in_process_classify(config: Any) -> Any:  # noqa: ANN401
    extraction = DocumentExtraction(log, MagicMock(), config)

    async def run(blocks: BlocksContainer, org: str, departments: Any) -> Any:  # noqa: ANN401
        return await extraction.classify(blocks.blocks, org, departments, "report.pdf", "FILE")

    return run


async def _stage(classify_fn: Any) -> Any:  # noqa: ANN401
    return await ClassifyStage().run(hs.make_job(), _IO(classify_fn))


def _extraction_answer(config: Any) -> httpx.Response:  # noqa: ANN401
    wire = TestClient(_extraction_app(DocumentExtraction(log, MagicMock(), config))).post(
        "/api/v1/extract/classify",
        json={"block_container": {"blocks": [], "block_groups": []}, "org_id": "org-123", "record_name": "report.pdf"},
    )
    return httpx.Response(wire.status_code, json=wire.json())


async def _stage_through_the_service(reply: httpx.Response) -> Any:  # noqa: ANN401
    client = ExtractionClient(service_url="http://fake-extraction:8093", max_retries=1, config_service=MagicMock())
    client._context_length_ceiling = AsyncMock(return_value=None)  # type: ignore[method-assign]
    with patch.object(client, "_post_for_job", new=AsyncMock(return_value=reply)):
        return await _stage(lambda blocks, org, departments: client.classify(blocks, org, departments))


class TestClassifyStage:
    async def test_in_process_the_stage_waits_for_the_settings_store_without_a_send(self) -> None:
        result = await _stage(_in_process_classify(_down()))
        assert result.outcome is StageOutcome.PAUSED, f"{result.outcome}: {result.reason}"
        assert result.sent is False
        # Names the store, so a pause that reaches the wall does not blame the model provider.
        assert result.waited_for == "AI settings store"
        assert result.reason == f"Classification deferred: {AI_SETTINGS_UNREADABLE}"

    async def test_in_process_the_stage_with_no_model_is_still_skipped(self) -> None:
        result = await _stage(_in_process_classify(_nothing_saved()))
        assert result.outcome is StageOutcome.SKIPPED

    async def test_the_extraction_service_answers_the_outage_with_a_424_that_sent_nothing(self) -> None:
        reply = _extraction_answer(_down())
        assert reply.status_code == 424, f"service answered {reply.status_code}: {reply.json()}"
        assert reply.json()["sent"] is False

    async def test_through_the_extraction_service_the_stage_waits_without_a_send(self) -> None:
        result = await _stage_through_the_service(_extraction_answer(_down()))
        assert result.outcome is StageOutcome.PAUSED, f"{result.outcome}: {result.reason}"
        assert result.sent is False

    async def test_through_the_extraction_service_no_model_is_still_a_422_and_skipped(self) -> None:
        reply = _extraction_answer(_nothing_saved())
        assert reply.status_code == 422 and reply.json()["error_code"] == LLMNotConfiguredError.code
        assert (await _stage_through_the_service(reply)).outcome is StageOutcome.SKIPPED


# --------------------------------------------------------------------------------------------------------------------
# Chat: a spreadsheet read by an agent (attachments and the Drive / OneDrive / SharePoint file tools)
# --------------------------------------------------------------------------------------------------------------------


def _workbook() -> bytes:
    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.active.append(["name", "value"])
    raw = io.BytesIO()
    workbook.save(raw)
    return raw.getvalue()


async def _chat_parses_a_spreadsheet(config: Any) -> str:  # noqa: ANN401
    parser = _make_parser()
    parser._config = config
    record = _make_file_record(
        extension="xlsx", mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    ok, payload = await parser.parse(record, _workbook(), None, None, MagicMock(), citations=_citations())
    assert ok is False
    return payload[0].error


class TestChat:
    async def test_a_spreadsheet_read_during_the_outage_is_told_to_try_again(self) -> None:
        assert await _chat_parses_a_spreadsheet(_down()) == AI_SETTINGS_UNREADABLE

    async def test_a_spreadsheet_with_no_model_says_what_to_do(self) -> None:
        assert await _chat_parses_a_spreadsheet(_nothing_saved()) == LLM_MISSING_FOR_FILE
