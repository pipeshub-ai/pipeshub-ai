"""run_lookup tells a store that is down or timing out from any other failure, and does not repeat a search that gave up."""

import logging
from unittest.mock import AsyncMock

import pytest

from app.exceptions.indexing_exceptions import (
    EntityLookupStoreUnavailableError,
    EntityLookupUnavailableError,
)
from app.modules.entity_resolution import lookup as lookup_module
from app.modules.entity_resolution.lookup import LOOKUP_ATTEMPTS, run_lookup
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.vector_db.models import SearchFailureKind
from app.services.vector_db.search_retry import VectorSearchUnavailableError

LOG = logging.getLogger("test")


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup_module, "LOOKUP_RETRY_DELAY_SECONDS", 0.0)


async def test_a_vector_search_that_gave_up_is_not_searched_again_and_reads_as_the_store_down() -> None:
    call = AsyncMock(side_effect=VectorSearchUnavailableError(SearchFailureKind.TIMEOUT, "entities"))
    with pytest.raises(EntityLookupStoreUnavailableError):
        await run_lookup(call, lookup="candidates", logger=LOG)
    assert call.await_count == 1


@pytest.mark.parametrize("error", [TimeoutError("graph timeout"), ConnectionError("refused")])
async def test_a_graph_timeout_or_refusal_is_retried_once_then_reads_as_the_store_down(error: Exception) -> None:
    call = AsyncMock(side_effect=error)
    with pytest.raises(EntityLookupStoreUnavailableError):
        await run_lookup(call, lookup="existing", logger=LOG)
    assert call.await_count == LOOKUP_ATTEMPTS


async def test_any_other_failure_stays_a_plain_deferral() -> None:
    call = AsyncMock(side_effect=ValueError("bad query"))
    with pytest.raises(EntityLookupUnavailableError) as raised:
        await run_lookup(call, lookup="existing", logger=LOG)
    assert type(raised.value) is EntityLookupUnavailableError
    assert call.await_count == LOOKUP_ATTEMPTS


def test_both_stay_transient_for_the_consumer() -> None:
    for error in (EntityLookupStoreUnavailableError("down"), EntityLookupUnavailableError("x")):
        assert MessageErrorClassifier.classify_by_exception(error) == MessageErrorType.TRANSIENT
