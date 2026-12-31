"""ClassifyStage: fingerprint inputs, outcome mapping for every extractor failure, and saving."""

from collections.abc import Awaitable, Callable

import pytest

from app.exceptions.indexing_exceptions import EntityLookupStoreUnavailableError
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.modules.pipeline.models import (
    Priority,
    StageFailure,
    StageJob,
    StageOutcome,
)
from app.modules.pipeline.policy import DEFAULT_POLICY, PipelinePolicy
from app.modules.pipeline.stage import Deadline
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.transformers.document_extraction import (
    ExtractionContentFilteredError,
    ExtractionLLMError,
    ExtractionTooLargeError,
)
from app.services.base_client import (
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
)
from app.services.extraction.client import ExtractionClientError
from app.services.resource_governor.models import ParseTier
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError


def _job(**overrides: object) -> StageJob:
    fields: dict[str, object] = {
        "stage": "classify", "stage_version": 1, "org_id": "org-1", "virtual_record_id": "vr-1",
        "rev": "rev-a", "record_ids": ("rec-1", "rec-2"), "connector_id": "conn-1", "tier": ParseTier.LIGHT,
        "priority": Priority.BULK, "trigger": "embed", "text_digest": "text-1", "blocks_digest": "b",
        "text_chars": 10, "has_tables": False, "has_images": False,
    }
    fields.update(overrides)
    return StageJob.model_validate(fields)


class _IO:
    def __init__(self) -> None:
        self.bound = ["rec-1"]
        self.blocks: BlocksContainer | None = BlocksContainer(blocks=[], block_groups=[])
        self.depts = ["Engineering", "Legal"]
        self.model = "llm:gpt-x"
        self.config: dict[str, object] = {"record": ["a.pdf", "FILE"], "resolution": "apply"}
        self.outcome: SemanticMetadata | BaseException | None = SemanticMetadata(summary="s", categories=["Security"])
        self.saved: list[tuple[list[str], SemanticMetadata]] = []
        self.save_error: BaseException | None = None
        self.has_metadata = True
        self.restored: list[SemanticMetadata] = []
        self.fence: Callable[[], Awaitable[bool]] | None = None
        self.classified = 0

    @property
    def policy(self) -> PipelinePolicy:
        return DEFAULT_POLICY

    @property
    def deadline(self) -> Deadline:
        return Deadline(60)

    async def current_record_ids(self, job: StageJob) -> list[str]:
        return list(self.bound)

    async def departments(self, org_id: str) -> list[str]:
        return list(self.depts)

    async def model_identity(self, org_id: str) -> str:
        return self.model

    async def classify_config(self, job: StageJob) -> dict[str, object]:
        return dict(self.config)

    async def load_blocks(self, job: StageJob) -> BlocksContainer | None:
        return self.blocks

    async def classify(self, blocks: BlocksContainer, org_id: str, departments: list[str]) -> SemanticMetadata | None:
        self.classified += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def stored_metadata_present(self, job: StageJob) -> bool:
        return self.has_metadata

    async def restore_stored_metadata(
        self, job: StageJob, metadata: SemanticMetadata, *, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> None:
        if self.save_error is not None:
            raise self.save_error
        self.fence = still_current
        self.restored.append(metadata)

    async def save(self, job: StageJob, record_ids: list[str], metadata: SemanticMetadata) -> None:
        if self.save_error is not None:
            raise self.save_error
        self.saved.append((record_ids, metadata))


class TestFingerprint:
    @pytest.mark.asyncio
    async def test_is_stable_for_the_same_inputs_in_any_department_order(self) -> None:
        io_a, io_b = _IO(), _IO()
        io_b.depts = ["Legal", "Engineering"]
        stage = ClassifyStage()
        assert (await stage.fingerprint(_job(), io_a)).digest() == (await stage.fingerprint(_job(), io_b)).digest()

    @pytest.mark.asyncio
    async def test_an_org_without_departments_has_the_digest_of_the_defaults_it_is_offered(self) -> None:
        """Seeding the default departments into an org that had none (PostgreSQL) leaves the org's digest as it is: the prompt offered the
        same defaults before. A digest stored by an earlier build hashed the empty list, so a record classified then is classified once
        more on its next reindex."""
        from app.config.constants.arangodb import DepartmentNames

        unseeded, seeded = _IO(), _IO()
        unseeded.depts, seeded.depts = [], [d.value for d in reversed(DepartmentNames)]
        stage = ClassifyStage()
        assert (await stage.fingerprint(_job(), unseeded)).digest() == (await stage.fingerprint(_job(), seeded)).digest()

    @pytest.mark.parametrize("change", ["text", "model", "departments", "record", "resolution"])
    @pytest.mark.asyncio
    async def test_changes_with_text_model_or_departments(self, change: str) -> None:
        stage, io = ClassifyStage(), _IO()
        before = (await stage.fingerprint(_job(), io)).digest()
        job = _job()
        if change == "text":
            job = _job(text_digest="text-2")
        elif change == "model":
            io.model = "llm:gpt-y"
        elif change == "record":
            io.config["record"] = ["b.pdf", "FILE"]
        elif change == "resolution":
            io.config["resolution"] = "off"
        else:
            io.depts = ["Engineering"]
        assert (await stage.fingerprint(job, io)).digest() != before


def test_applies_to_text_or_images_when_classification_is_on() -> None:
    stage = ClassifyStage()
    assert stage.applies(_job().view, DEFAULT_POLICY)
    assert stage.applies(_job(text_chars=0, has_images=True).view, DEFAULT_POLICY)
    assert not stage.applies(_job(text_chars=0).view, DEFAULT_POLICY)
    assert not stage.applies(_job().view, PipelinePolicy(classification=False))


@pytest.mark.asyncio
async def test_saves_for_the_records_still_on_this_revision() -> None:
    io = _IO()
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.COMPLETED and result.items == 1
    assert io.saved[0][0] == ["rec-1"]


@pytest.mark.asyncio
async def test_a_superseded_revision_is_stale_and_saves_nothing() -> None:
    io = _IO()
    io.bound = []
    assert (await ClassifyStage().run(_job(), io)).outcome is StageOutcome.STALE
    assert io.saved == []


@pytest.mark.asyncio
async def test_an_unreadable_stored_record_is_retried() -> None:
    io = _IO()
    io.blocks = None
    assert (await ClassifyStage().run(_job(), io)).outcome is StageOutcome.RETRY


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (LLMNotConfiguredError("No LLM is configured"), StageOutcome.SKIPPED),
        (ServiceUnavailableError("breaker open"), StageOutcome.PAUSED),
        (ExtractionLLMError("no output"), StageOutcome.RETRY),
        (ExtractionContentFilteredError(), StageOutcome.FAILED),
        (ExtractionTooLargeError(), StageOutcome.FAILED),
        (ExtractionClientError(message="500"), StageOutcome.RETRY),
        (ServiceCallError("422 invalid", status_code=422), StageOutcome.FAILED),
        (LLMUnavailableError("provider refused the connection"), StageOutcome.PAUSED),
        (ServiceBackpressureError("slow down", retry_after=5.0), StageOutcome.PAUSED),
        (ServiceCallError("503 after retries", status_code=503), StageOutcome.RETRY),
        (ServiceCallError("429 after retries", status_code=429), StageOutcome.RETRY),
        (ServiceCallError("no status", status_code=None), StageOutcome.RETRY),
    ],
)
@pytest.mark.asyncio
async def test_extractor_failures_map_to_outcomes(error: BaseException, outcome: StageOutcome) -> None:
    io = _IO()
    io.outcome = error
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is outcome
    assert io.saved == []


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (ExtractionContentFilteredError(), StageFailure.CONTENT_FILTERED),
        (ExtractionTooLargeError(), StageFailure.TOO_LARGE),
        (ServiceCallError("422 invalid", status_code=422), StageFailure.EXTRACTION_SERVICE_REFUSED),
    ],
)
@pytest.mark.asyncio
async def test_a_final_failure_names_its_cause(error: BaseException, failure: StageFailure) -> None:
    io = _IO()
    io.outcome = error
    assert (await ClassifyStage().run(_job(), io)).failure is failure


@pytest.mark.asyncio
async def test_nothing_to_classify_is_skipped() -> None:
    io = _IO()
    io.outcome = None
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.SKIPPED and result.record_view is not None


@pytest.mark.asyncio
async def test_a_provider_outage_carries_how_long_to_wait() -> None:
    io = _IO()
    io.outcome = LLMUnavailableError("down", retry_after=25.0)
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED and result.retry_after_s == 25.0


@pytest.mark.asyncio
async def test_a_completed_run_keeps_its_classification_as_output() -> None:
    result = await ClassifyStage().run(_job(), _IO())
    assert result.outcome is StageOutcome.COMPLETED
    assert result.output is not None and SemanticMetadata.model_validate_json(result.output).categories == ["Security"]


@pytest.mark.asyncio
async def test_a_record_reindexed_meanwhile_ends_the_job_stale() -> None:
    from app.modules.pipeline.leases import RevisionSuperseded

    io = _IO()
    io.save_error = RevisionSuperseded("rec-1")
    assert (await ClassifyStage().run(_job(), io)).outcome is StageOutcome.STALE


@pytest.mark.asyncio
async def test_a_record_that_stays_busy_is_retried() -> None:
    from app.modules.pipeline.leases import RecordBusy

    io = _IO()
    io.save_error = RecordBusy("record rec-1 stayed busy")
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.RETRY and "busy" in (result.reason or "")


@pytest.mark.asyncio
async def test_a_kept_classification_goes_back_without_a_model_call() -> None:
    io = _IO()
    io.has_metadata = False
    stage = ClassifyStage()
    assert not await stage.output_present(_job(), io)
    kept = SemanticMetadata(summary="s", categories=["Security"]).model_dump_json()

    async def unchanged() -> bool:
        return True

    assert await stage.restore_output(_job(), io, kept, still_current=unchanged)
    assert io.restored[0].categories == ["Security"] and io.fence is unchanged
    assert not await stage.restore_output(_job(), io, "not json")


@pytest.mark.asyncio
async def test_a_summary_point_that_is_not_stored_on_restore_fails_the_delivery_and_never_reads_as_no_kept_output() -> None:
    """The restore puts the summary point back first. When that fails the error reaches the consumer, which retries the delivery: the kept
    classification is still there, so the retry restores again. A False would run the stage, which calls the model again."""
    from app.exceptions.indexing_exceptions import IndexingError

    io = _IO()
    io.has_metadata = False
    io.save_error = IndexingError("Summary point of record r1 was not stored")
    kept = SemanticMetadata(summary="s", categories=["Security"]).model_dump_json()

    stage = ClassifyStage()
    with pytest.raises(IndexingError):
        await stage.restore_output(_job(), io, kept)
    assert io.classified == 0

    io.save_error = None      # the consumer's retry: the same kept output, restored again, still with no model call
    assert await stage.restore_output(_job(), io, kept)
    assert io.classified == 0 and [m.categories for m in io.restored] == [["Security"]]


@pytest.mark.asyncio
async def test_a_resolution_lookup_outage_is_retried() -> None:
    from app.exceptions.indexing_exceptions import EntityLookupUnavailableError

    io = _IO()
    io.save_error = EntityLookupUnavailableError("vector store down")
    assert (await ClassifyStage().run(_job(), io)).outcome is StageOutcome.RETRY


async def _lookup_failure(
    status: int, body: dict[str, str], monkeypatch: pytest.MonkeyPatch, allowance: int | None = None,
) -> BaseException:
    """What ``run_lookup`` raises when the embedding call of a candidates lookup is answered with ``status``, in a run that
    may make ``allowance`` failed sends (None: no bound)."""
    import logging

    import httpx
    import openai

    from app.exceptions.indexing_exceptions import EntityLookupUnavailableError
    from app.modules.entity_resolution import lookup as lookup_module
    from app.services.llm_gateway import wire
    from app.services.llm_gateway.embedding_gateway import EmbeddingGateway

    monkeypatch.setattr(lookup_module, "LOOKUP_RETRY_DELAY_SECONDS", 0.0)
    response = httpx.Response(status, json=body, request=httpx.Request("POST", "http://gateway/v1/embeddings"))

    async def request() -> None:
        try:
            wire.admit_request()  # what the client's request hook does before each request leaves
        except wire.SendAllowanceSpent as spent:
            raise openai.APIConnectionError(request=response.request) from spent
        wire.note_request_sent()
        wire.note_response(status)
        raise openai.APIStatusError(f"Error code: {status} - {body}", response=response, body=body)

    async def embed() -> None:
        await EmbeddingGateway().call(request)

    with wire.metered(wire.SendMeter(allowance=allowance)), pytest.raises(EntityLookupUnavailableError) as raised:
        await lookup_module.run_lookup(embed, lookup="candidates", logger=logging.getLogger("test"))
    return raised.value


@pytest.mark.asyncio
@pytest.mark.parametrize("allowance", [None, 1])  # a run of the worker may make one failed send
async def test_a_resolution_lookup_refused_for_budget_waits_for_the_budget_and_keeps_the_classification(
    monkeypatch: pytest.MonkeyPatch, allowance: int | None,
) -> None:
    """The lookup embeds the names before it searches. A gateway budget refusal of that call is not retried (the retry is
    refused too and spends an attempt): the job waits for the budget and the next wake only saves."""
    body = {"type": "budget_exceeded", "message": "budget exceeded: 100.0048 >= 100.0000 dollars"}
    io = _IO()
    io.save_error = await _lookup_failure(402, body, monkeypatch, allowance)
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED
    assert result.waited_for == "model budget" and result.sent is False
    assert SemanticMetadata.model_validate_json(result.output) == SemanticMetadata(summary="s", categories=["Security"])
    assert io.saved == []

    io.save_error = None  # the budget is back: the kept classification is saved without a second model call
    resumed = await ClassifyStage().resume_paused(_job(), io, result.output)
    assert resumed is not None and resumed.outcome is StageOutcome.COMPLETED
    assert io.classified == 1 and len(io.saved) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503])
async def test_a_resolution_lookup_the_model_provider_failed_is_not_called_a_database_outage(
    monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    io = _IO()
    io.save_error = await _lookup_failure(status, {"message": "down"}, monkeypatch, 1)
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED and result.waited_for is None
    assert SemanticMetadata.model_validate_json(result.output) == SemanticMetadata(summary="s", categories=["Security"])
    assert io.saved == []


@pytest.mark.asyncio
async def test_a_resolution_lookup_refused_for_another_reason_is_still_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    io = _IO()
    io.save_error = await _lookup_failure(413, {"type": "invalid_request", "message": "too large"}, monkeypatch)
    assert (await ClassifyStage().run(_job(), io)).outcome is StageOutcome.RETRY


@pytest.mark.asyncio
async def test_a_resolution_lookup_whose_store_is_down_waits_without_spending_an_attempt() -> None:
    io = _IO()
    io.save_error = EntityLookupStoreUnavailableError("Entity lookup 'candidates' could not run; resolution is deferred")
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED
    assert result.sent is False  # the model call answered: nothing for the pause budget to count
    assert io.saved == []
    assert result.waited_for == "vector or graph database"


class _ResolvesThenFails(_IO):
    """A save that resolves names in place, as the real one does, before its lookup fails."""

    async def save(self, job: StageJob, record_ids: list[str], metadata: SemanticMetadata) -> None:
        metadata.categories = ["Resolved"]
        raise EntityLookupStoreUnavailableError("Entity lookup 'candidates' could not run; resolution is deferred")


@pytest.mark.asyncio
async def test_a_store_pause_keeps_the_classification_as_the_model_gave_it() -> None:
    result = await ClassifyStage().run(_job(), _ResolvesThenFails())
    assert result.outcome is StageOutcome.PAUSED
    assert SemanticMetadata.model_validate_json(result.output) == SemanticMetadata(summary="s", categories=["Security"])


@pytest.mark.asyncio
async def test_resuming_a_paused_classification_saves_it_without_calling_the_model() -> None:
    io, kept = _IO(), SemanticMetadata(summary="kept", categories=["Legal"])
    result = await ClassifyStage().resume_paused(_job(), io, kept.model_dump_json())
    assert result is not None and result.outcome is StageOutcome.COMPLETED
    assert io.classified == 0 and io.saved == [(["rec-1"], kept)]


@pytest.mark.asyncio
async def test_a_resume_that_pauses_again_keeps_the_same_classification() -> None:
    io, kept = _IO(), SemanticMetadata(summary="kept", categories=["Legal"])
    io.save_error = EntityLookupStoreUnavailableError("Entity lookup 'candidates' could not run; resolution is deferred")
    result = await ClassifyStage().resume_paused(_job(), io, kept.model_dump_json())
    assert result is not None and result.outcome is StageOutcome.PAUSED
    assert SemanticMetadata.model_validate_json(result.output) == kept and io.classified == 0


@pytest.mark.asyncio
async def test_a_kept_classification_that_does_not_parse_is_not_used() -> None:
    assert await ClassifyStage().resume_paused(_job(), _IO(), "{not json") is None


@pytest.mark.asyncio
async def test_resuming_after_every_record_moved_on_is_stale() -> None:
    io = _IO()
    io.bound = []
    result = await ClassifyStage().resume_paused(_job(), io, SemanticMetadata(summary="s").model_dump_json())
    assert result is not None and result.outcome is StageOutcome.STALE and io.saved == []


@pytest.mark.parametrize(
    ("error", "sends"),
    [
        pytest.param(ServiceUnavailableError("breaker open", delivered=False), 0, id="open-circuit"),
        pytest.param(ServiceBackpressureError("slow down", retry_after=5.0), 0, id="busy-before-any-work"),
        pytest.param(ServiceUnavailableError("read timeout after retries", delivered=True), 1, id="sent-no-answer"),
    ],
)
@pytest.mark.asyncio
async def test_a_service_outage_counts_a_send_only_when_the_request_may_have_reached_it(
    error: BaseException, sends: int
) -> None:
    """A request the service may have received and never answered may have reached the model: one failed send, not
    charged. A refusal before any work sent nothing."""
    from app.modules.pipeline.pause_budget import PauseLimits, pause_verdict
    from app.services.llm_gateway.gateway import llm_job

    io = _IO()
    io.outcome = error
    with llm_job("classify:vr:rev"):
        result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED
    decision = pause_verdict(
        None, sent=result.sent, trial=result.trial, chargeable=result.chargeable, charged=result.charged,
        requests=result.requests, now_ms=1, ledger_now=0, limits=PauseLimits(),
    )
    assert (decision.state.sends, decision.state.charged) == (sends, 0)


@pytest.mark.asyncio
async def test_a_content_filter_refusal_says_so_in_the_reason() -> None:
    io = _IO()
    io.outcome = ExtractionContentFilteredError()
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.FAILED and "content filter" in (result.reason or "")


class _BudgetRefusedOnSave(_IO):
    async def save(self, job: StageJob, record_ids: list[str], metadata: SemanticMetadata) -> None:
        import httpx
        import openai

        body = {"type": "budget_exceeded", "message": "budget exceeded: 1 >= 1 dollars"}
        response = httpx.Response(402, json=body, request=httpx.Request("POST", "http://gateway/v1/chat/completions"))
        raise openai.APIStatusError(f"Error code: 402 - {body}", response=response, body=body)


@pytest.mark.asyncio
async def test_a_budget_refusal_while_saving_waits_and_keeps_the_paid_classification() -> None:
    """Entity resolution can call the model during the save; the classification already paid for must not be bought again."""
    io = _BudgetRefusedOnSave()
    result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED and result.waited_for == "model budget" and result.sent is False
    assert SemanticMetadata.model_validate_json(result.output) == SemanticMetadata(summary="s", categories=["Security"])


def _connection_error() -> BaseException:
    import httpx
    import openai

    return openai.APIConnectionError(request=httpx.Request("POST", "http://provider/v1/embeddings"))


class _SummaryEmbedFailsOnSave(_IO):
    """A save that resolves names in place, then fails to embed the summary as the vector store reports it: the SDK's
    connection error, wrapped in the batch's ``VectorStoreError``. ``refused`` makes it the send allowance's refusal (the
    request never left); otherwise it is a real network failure."""

    def __init__(self, *, refused: bool) -> None:
        super().__init__()
        self.refused = refused

    async def save(self, job: StageJob, record_ids: list[str], metadata: SemanticMetadata) -> None:
        from app.exceptions.indexing_exceptions import VectorStoreError
        from app.services.llm_gateway.wire import SendAllowanceSpent

        metadata.categories = ["Resolved"]
        error = _connection_error()
        if self.refused:
            error.__cause__ = SendAllowanceSpent("the stage job has used its sends; this request was not sent")
        raise VectorStoreError("Failed to store batch 0", details={"batch_index": 0}) from error


@pytest.mark.asyncio
async def test_a_save_refused_by_the_send_allowance_waits_and_keeps_the_paid_classification() -> None:
    """The run's one failed send was made before the save; the summary's embedding is then refused before it leaves. The job
    pauses with what the run sent (the pause budget counts it) and keeps the classification, so the next run only saves."""
    from app.services.llm_gateway.gateway import llm_job

    io = _SummaryEmbedFailsOnSave(refused=True)
    with llm_job("classify:vr-1:rev-a", allowance=1) as trace:
        trace.meter.failed = 1  # the failed send that used the allowance
        result = await ClassifyStage().run(_job(), io)
    assert result.outcome is StageOutcome.PAUSED and result.waited_for is None
    assert (result.sent, result.requests) == (True, 1)
    assert SemanticMetadata.model_validate_json(result.output) == SemanticMetadata(summary="s", categories=["Security"])

    # the next run resumes from the kept classification: no model call, and a refusal there keeps it again
    resumed = await ClassifyStage().resume_paused(_job(), _SummaryEmbedFailsOnSave(refused=True), result.output)
    assert resumed is not None and resumed.outcome is StageOutcome.PAUSED and resumed.output == result.output


@pytest.mark.asyncio
async def test_a_network_failure_while_saving_is_still_raised() -> None:
    """Only the allowance's refusal pauses: a connection error that is a real one reaches the worker as before."""
    from app.exceptions.indexing_exceptions import VectorStoreError
    from app.services.llm_gateway.gateway import llm_job

    with llm_job("classify:vr-1:rev-a", allowance=1), pytest.raises(VectorStoreError):
        await ClassifyStage().run(_job(), _SummaryEmbedFailsOnSave(refused=False))


@pytest.mark.asyncio
async def test_a_dropped_extraction_reply_retries_and_charges_what_was_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stage retries the call (counted), and the job has been charged what the service recorded, as recorded."""
    from unittest.mock import AsyncMock

    import httpx

    from app.services.extraction.client import ExtractionClient
    from app.services.llm_gateway import remote_usage
    from app.services.llm_gateway.gateway import llm_job
    from tests.support.scripted_http import Script, install

    async def read(job_key: str, request_id: str) -> dict | None:
        return {"failed": 2, "charged": 1}

    monkeypatch.setattr(remote_usage, "read", read)
    client = ExtractionClient(service_url="http://fake-extraction:8093", max_retries=3, retry_delay=0.0)
    client._auth_headers = AsyncMock(return_value={})  # type: ignore[method-assign]

    class _Dropped(_IO):
        async def classify(self, blocks: BlocksContainer, org_id: str, departments: list[str]) -> SemanticMetadata | None:
            return await client.classify(blocks, org_id, departments)

    with install(client, Script(httpx.ReadError("connection reset"))), llm_job("classify:vr-1:rev-a", allowance=7) as trace:
        result = await ClassifyStage().run(_job(), _Dropped())
    assert result.outcome is StageOutcome.RETRY
    assert (trace.requests, trace.unavailable) == (2, 0)


@pytest.mark.parametrize(("departments", "in_graph", "lost"), [
    (["Legal"], False, True), (["Legal"], True, False), (["Nowhere"], False, False), ([], False, False),
])
@pytest.mark.asyncio
async def test_a_department_alone_is_missed_only_when_the_organization_has_it(departments: list[str], in_graph: bool, lost: bool) -> None:
    class _Graph(_IO):
        async def labels_lost(self, job: StageJob) -> bool:
            return not in_graph

    kept = SemanticMetadata(departments=departments).model_dump_json()
    assert await ClassifyStage().output_lost(_job(), _Graph(), kept) is lost
