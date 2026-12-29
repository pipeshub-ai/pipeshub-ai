"""The hand-back for a record that was saved while the rebuild of its vectors wrote its points."""

from __future__ import annotations

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

SAVED_MEANWHILE_LABEL = "The record was saved during the rebuild of its vectors"
NOT_RECORDED_LABEL = "The end of the rebuild of the record's vectors could not be written"


class RecordSavedMeanwhile(RequeueWithoutAttempt):
    """The rebuild is done again with what was saved, after a wait. Nothing is written on the record: the save's status stays.

    Not a failed attempt, but it counts toward the delivery backstop. Given up on there, a record that was saved again keeps what the save
    wrote; one that has not ``changed``, so that the write can never match, ends with a reason.
    """

    pauses_consumer = False
    give_up_user_reason = "The search index of this file could not be rebuilt, so PipesHub stopped trying. Reindex it later."

    def __init__(self, record_id: str, *, changed: bool) -> None:
        super().__init__(f"record {record_id} was saved while its points were rebuilt", delay_s=10.0)
        self.give_up_label = SAVED_MEANWHILE_LABEL if changed else NOT_RECORDED_LABEL
