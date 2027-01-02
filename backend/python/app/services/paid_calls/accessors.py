"""The three accessors that replace the pod's decision reads.

Outside a remote record each does what the line it replaced did. In a remote record the pod reads no AI setting and builds
no model: the plan core signed answers the two decisions, and ``table_model`` makes core acquire the model as the site did.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.services.paid_calls.caps import AiMode, TablesPlan
from app.services.paid_calls.context import current_remote_record
from app.services.paid_calls.table_sites import TableModelHandle

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService


async def indexing_table_model(config_service: ConfigurationService) -> Any:  # noqa: ANN401
    """The indexing-role model a table call is made with: ``get_llm_for_role(config_service, "indexing", ...)``'s model, or in
    a remote record a handle, after core has acquired its own model and said yes. Raises what the acquisition raises
    (``LLMNotConfiguredError``, ``AISettingsUnavailableError``, ``LLMUnavailableError`` for a model that cannot be built)."""
    record = current_remote_record()
    if record is None:
        from app.exceptions.indexing_exceptions import IndexingError
        from app.utils.aimodels import INDEXING_SDK_RETRIES
        from app.utils.llm import (
            MODEL_NOT_STARTED,
            LLMUnavailableError,
            get_llm_for_role,
        )

        try:
            model, _config = await get_llm_for_role(
                config_service, "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
            )
        except (IndexingError, LLMUnavailableError):
            raise
        except Exception as exc:
            raise LLMUnavailableError(MODEL_NOT_STARTED) from exc
        return model
    if record.table_handle is None:
        await record.paid.table_model(record.run)
        record.table_handle = TableModelHandle(record)
    return record.table_handle


async def tables_allowed() -> bool:
    """``indexing_allows(TABLE_LLM)``: whether the AI mode lets a table be summarised by a model."""
    record = current_remote_record()
    if record is not None:
        return record.paid.plan().tables is TablesPlan.ALLOWED
    from app.modules.pipeline.ai_mode import TABLE_LLM, indexing_allows

    return await indexing_allows(TABLE_LLM)


async def mode_is_private() -> bool:
    """``(await indexing_mode()).private``."""
    record = current_remote_record()
    if record is not None:
        return record.paid.plan().mode is AiMode.PRIVATE
    from app.modules.pipeline.ai_mode import indexing_mode

    return (await indexing_mode()).private
