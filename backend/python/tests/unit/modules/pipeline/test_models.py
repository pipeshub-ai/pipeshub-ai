"""Pipeline contracts: fingerprint digests (UNIT-FP-01..04), job identity, wire form."""

import pytest
from pydantic import ValidationError

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.models import (
    Priority,
    StageFingerprint,
    StageJob,
    StageState,
    StageStatePatch,
    stage_state_key,
    stage_state_rev,
)
from app.services.resource_governor.models import ParseTier


def _fingerprint(**overrides: object) -> StageFingerprint:
    fields: dict[str, object] = {
        "stage": "classify",
        "stage_version": 1,
        "input_digest": "text-digest",
        "config_digest": "config-digest",
    }
    fields.update(overrides)
    return StageFingerprint.model_validate(fields)


def _job(**overrides: object) -> StageJob:
    fields: dict[str, object] = {
        "stage": "classify",
        "stage_version": 2,
        "org_id": "org-1",
        "virtual_record_id": "vr-1",
        "rev": "abc123",
        "record_ids": ("rec-1", "rec-2"),
        "connector_id": "conn-1",
        "tier": ParseTier.LIGHT,
        "priority": Priority.BULK,
        "trigger": "embed",
        "text_digest": "t",
        "blocks_digest": "b",
        "text_chars": 10,
        "has_tables": False,
        "has_images": True,
    }
    fields.update(overrides)
    return StageJob.model_validate(fields)


class TestStageFingerprint:
    def test_equal_inputs_give_an_equal_digest(self) -> None:
        assert _fingerprint().digest() == _fingerprint().digest()

    @pytest.mark.parametrize(
        "change",
        [{"stage_version": 2}, {"input_digest": "other-text"}, {"config_digest": "other-config"}, {"stage": "embed"}],
    )
    def test_every_component_changes_the_digest(self, change: dict[str, object]) -> None:
        assert _fingerprint(**change).digest() != _fingerprint().digest()

    def test_digest_is_24_hex_characters(self) -> None:
        digest = _fingerprint().digest()
        assert len(digest) == 24
        int(digest, 16)


class TestStageJob:
    def test_identity_is_derived_from_revision_and_stage(self) -> None:
        job = _job()
        assert job.job_id == "vr-1:abc123:classify@2"
        assert job.state_key == stage_state_key("vr-1", "abc123", "classify") == "vr-1:abc123:classify"

    def test_wire_form_is_camel_case_and_round_trips(self) -> None:
        job = _job()
        payload = job.model_dump(mode="json", by_alias=True)
        assert payload["virtualRecordId"] == "vr-1"
        assert payload["recordIds"] == ["rec-1", "rec-2"]
        assert payload["jobId"] == job.job_id
        assert StageJob.model_validate(payload) == job

    def test_is_immutable(self) -> None:
        job = _job()
        with pytest.raises(ValidationError):
            job.attempt = 2  # type: ignore[misc]

    def test_needs_at_least_one_bound_record(self) -> None:
        with pytest.raises(ValidationError):
            _job(record_ids=())

    def test_rejects_a_zero_stage_version(self) -> None:
        with pytest.raises(ValidationError):
            _job(stage_version=0)


class TestStageState:
    def test_is_built_from_a_job_and_replays_it(self) -> None:
        job = _job(force=True, force_id="request-1")
        state = StageState.from_job(job, ProgressStatus.QUEUED, now_ms=10)
        assert state.key == job.state_key
        assert state.status is ProgressStatus.QUEUED
        assert state.to_job() == job

    def test_storage_form_round_trips(self) -> None:
        state = StageState.from_job(_job(), ProgressStatus.SKIPPED, now_ms=1, reason="not applicable")
        document = state.model_dump(mode="json", by_alias=True)
        assert document["status"] == "SKIPPED"
        assert document["virtualRecordId"] == "vr-1"
        assert document["tier"] == "light"
        assert StageState.model_validate(document) == state


class TestStageStatePatch:
    def test_writes_only_explicitly_set_fields(self) -> None:
        assert StageStatePatch(reason=None, attempt=2).fields() == {"reason": None, "attempt": 2}

    def test_uses_storage_field_names(self) -> None:
        assert StageStatePatch(finished_at_ms=5).fields() == {"finishedAtMs": 5}

    def test_dispatch_patch_carries_the_new_envelope_and_clears_reason(self) -> None:
        fields = StageStatePatch.dispatch(_job(force=True, force_id="request-1")).fields()
        assert (fields["force"], fields["forceId"]) == (True, "request-1")
        assert fields["recordIds"] == ["rec-1", "rec-2"]
        assert fields["reason"] is None

    def test_an_ordinary_dispatch_takes_a_forced_request_off_the_claim_and_leaves_what_was_answered(self) -> None:
        fields = StageStatePatch.dispatch(_job()).fields()
        assert (fields["force"], fields["forceId"]) == (False, None) and "forceAnswered" not in fields


class TestRecordView:
    def test_a_job_carries_its_view_and_can_be_built_from_one(self) -> None:
        job = _job()
        view = job.view
        assert (view.virtual_record_id, view.rev, view.has_images, view.text_chars) == ("vr-1", "abc123", True, 10)
        rebuilt = StageJob.for_view(view, stage="classify", stage_version=2, priority=Priority.BULK, trigger="embed")
        assert rebuilt == job


def test_the_revision_is_read_back_from_a_state_key() -> None:
    assert stage_state_rev(stage_state_key("vr-1", "0a1b2c3d4e5f6a7b", "entities")) == "0a1b2c3d4e5f6a7b"
    # Read from the right, so a virtual record id holding a colon still parses.
    assert stage_state_rev(stage_state_key("legacy:vr", "rev", "classify")) == "rev"


def test_a_job_reads_a_tier_or_priority_a_newer_release_added_as_heavy_and_bulk() -> None:
    payload = {**_job().model_dump(mode="json", by_alias=True), "tier": "nano", "priority": "urgent"}

    job = StageJob.model_validate(payload)

    assert (job.tier, job.priority) == (ParseTier.HEAVY, Priority.BULK)
    with pytest.raises(ValidationError):
        StageJob.model_validate({**payload, "tier": 3})
