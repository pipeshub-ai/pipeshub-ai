"""What a person is told about a stage's state, from the reason the state keeps.

The kept reason is for whoever operates the install: it can quote an exception (a host, a database error, a model's
answer). It stays in the stage state and the log. ``reason_for_users`` is what an API answer shows in its place: the
reasons written for people as they are, and a plain sentence for any other. Text it does not know is never passed on.
"""

import re

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.pause_budget import shared_refusal_reason
from app.modules.pipeline.policy import parse_ai_mode_reason

# How the kept reasons of a waiting stage begin. The stages write them and ``_WAITS_FOR`` reads them.
MODEL_PROVIDER_DOWN = "Model provider unavailable"
ENTITIES_PROVIDER_DOWN = "Named-entity model provider unavailable"
EXTRACTION_SERVICE_DOWN = "Extraction service unavailable"
EXTRACTION_SERVICE_FAILED = "Extraction service failed"
ENTITY_LOOKUP_DEFERRED = "Entity resolution deferred"
AI_SETTINGS_DEFERRED = "Classification deferred"
MODEL_BUDGET_SPENT = "Waiting for model budget"
_PARKED = "Parked: the model provider"

# Failures written for people.
MODEL_ACCESS_REFUSED = (
    "The model gateway does not let PipesHub's background key use this model, so retrying cannot help. "
    "Allow the model for that key in the gateway, or clear the key in the connection's identity forwarding "
    "settings, then re-index."
)
ENTITIES_TOO_LARGE = "The document is too large for named-entity extraction"

_MODEL_DOWN = "The AI model provider is not available right now."
_EXTRACTION_DOWN = "PipesHub's extraction service is not available right now."
_AI_SETTINGS_DOWN = "The workspace's AI settings can't be read right now."
_WAITS_FOR = (
    (MODEL_PROVIDER_DOWN, _MODEL_DOWN),
    (ENTITIES_PROVIDER_DOWN, _MODEL_DOWN),
    (_PARKED, _MODEL_DOWN),
    (EXTRACTION_SERVICE_DOWN, _EXTRACTION_DOWN),
    (EXTRACTION_SERVICE_FAILED, _EXTRACTION_DOWN),
    (ENTITY_LOOKUP_DEFERRED, "PipesHub's vector or graph database is not available right now."),
    (AI_SETTINGS_DEFERRED, _AI_SETTINGS_DOWN),
    (MODEL_BUDGET_SPENT, "The AI model's usage limit has been reached."),
)
_TEMPORARY_PROBLEM = "This step hit a temporary problem."
_RETRIES = "PipesHub will try again automatically."

ENTITIES_FAILED = (
    "PipesHub couldn't find the names of people, companies and other things in this file. Try Reindex; if it keeps "
    "failing, ask your admin for help."
)
STAGE_FAILED = "This step failed. Try Reindex; if it keeps failing, ask your admin for help."

# The pause budget's failure reasons (``pause_budget.fail_reason``). The provider label they may carry names the model's
# host, and a refused re-dispatch adds the last kept reason after them.
_LAST_STATUS = " Last status: "
_PROVIDER_LABEL = re.compile(
    r"^(The model provider|This document was sent to the model \d+ times without success) \(.*?\)"
    r"(?=\.| was unavailable for | while the provider )"
)
_BUDGET_FAILURE = re.compile(
    r"^(?:The model budget was still spent after \S+ h of waiting for it\. "
    r"|The [a-zA-Z ]+ was unavailable for \S+ h\. "
    r"|This document was sent to the model \d+ times without success(?:\. | while the provider was serving other requests, ))"
)


def _waiting(reason: str) -> str:
    from app.ai_mode.errors import AI_MODE_UNREADABLE
    from app.utils.llm import AI_SETTINGS_UNREADABLE

    if reason in (AI_MODE_UNREADABLE, AI_SETTINGS_UNREADABLE):
        return f"{_AI_SETTINGS_DOWN} {_RETRIES}"
    why = next((words for start, words in _WAITS_FOR if reason.startswith(start)), _TEMPORARY_PROBLEM)
    return f"{why} {_RETRIES}"


def _failed(stage: str, reason: str) -> str:
    from app.ai_mode.errors import AI_MODE_NOT_UNDERSTOOD
    from app.utils.user_errors import (
        ENRICHMENT_CONTENT_FILTERED,
        ENRICHMENT_FAILED,
        ENRICHMENT_TOO_LARGE,
    )

    if reason in (
        ENRICHMENT_TOO_LARGE, ENRICHMENT_CONTENT_FILTERED, ENTITIES_TOO_LARGE, AI_MODE_NOT_UNDERSTOOD,
        shared_refusal_reason(),
    ):
        return reason
    if reason.startswith(MODEL_ACCESS_REFUSED):
        return MODEL_ACCESS_REFUSED
    budget = _PROVIDER_LABEL.sub(r"\1", reason.partition(_LAST_STATUS)[0])
    if _BUDGET_FAILURE.match(budget):
        return budget
    return {"classify": ENRICHMENT_FAILED, "entities": ENTITIES_FAILED}.get(stage, STAGE_FAILED)


def reason_for_users(stage: str, status: ProgressStatus, reason: str | None) -> str | None:
    """The reason an API answer gives for ``stage`` in ``status``, or None when there is nothing to say."""
    if not reason or not reason.strip():
        return None
    # A skip's reason is written for people: the record shows the same one. So is the AI mode's, on any status.
    if status is ProgressStatus.SKIPPED or parse_ai_mode_reason(reason) is not None:
        return reason
    if status is ProgressStatus.COMPLETED:
        return None
    if status is ProgressStatus.FAILED:
        return _failed(stage, reason)
    return _waiting(reason)
