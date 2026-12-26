"""``dependency_unavailable_wait``: which parse failures say the parsing service is unavailable and nothing of the record.

Only a refusal that used nothing of the record is an outage (a record waits for it, no attempt is counted). A request that
reached the service and failed there stays a counted failure: the record may have caused it (a file that kills the pod).
The client's own answers are checked end to end: the delivered flag a ``ParsingClientError`` carries is set from what
the service answered.
"""
# ruff: noqa: ANN202

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.modules.indexing.rate_limit_deferral import (
    provider_rate_limit_wait,
    provider_refusal_wait,
)
from app.services.base_client import (
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
)
from app.services.parsing.client import ParsingClient, ParsingClientError
from app.services.parsing.interface import ParseErrorCode
from app.services.parsing.outage import dependency_outage
from tests.support.scripted_http import Script, install, response

if TYPE_CHECKING:
    from collections.abc import Callable


def dependency_unavailable_wait(exc: BaseException) -> float | None:
    outage = dependency_outage(exc)
    return None if outage is None else outage.wait_s


SECRET = {"scopedJwtSecret": "scoped-secret-for-tests"}


class _Config:
    async def get_config(self, *_a: object, **_k: object) -> dict[str, str]:
        return SECRET


def _client() -> ParsingClient:
    return ParsingClient(service_url="http://fake-parsing:8092", config_service=_Config(), max_retries=2, retry_delay=0.0)


def _body(code: str, **details: object) -> dict:
    return {"success": False, "error": {"code": code, "message": "m", "details": details}}


def _no_sleep():
    return patch("app.services.base_client.asyncio.sleep", new=AsyncMock())


async def _parse(client: ParsingClient, script: Script) -> ParsingClientError:
    with install(client, script), _no_sleep(), pytest.raises(ParsingClientError) as raised:
        await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    return raised.value


# -- the classifier -------------------------------------------------------------------------------------------------------


def test_an_open_circuit_and_a_connection_never_made_are_an_outage() -> None:
    assert dependency_unavailable_wait(ServiceUnavailableError("open", status_code=503, delivered=False, service_name="ParsingService")) == 0.0
    refused = ServiceUnavailableError("refused", delivered=False, service_name="ParsingService")
    refused.__cause__ = httpx.ConnectError("refused")
    assert dependency_unavailable_wait(refused) == 0.0


def test_a_request_that_may_have_reached_the_service_is_counted_as_before() -> None:
    assert dependency_unavailable_wait(ServiceUnavailableError("5xx", status_code=503, service_name="ParsingService")) is None  # delivered defaults to True
    assert dependency_unavailable_wait(ServiceUnavailableError("lost reply", delivered=True, service_name="ParsingService")) is None
    reset = httpx.RemoteProtocolError("Server disconnected without sending a response")
    assert dependency_unavailable_wait(reset) is None


def test_a_drain_keeps_its_own_hand_back() -> None:
    assert dependency_unavailable_wait(ServiceUnavailableError("stopping", delivered=False, drained=True)) is None


def test_a_429_is_an_outage_and_carries_its_retry_after() -> None:
    assert dependency_unavailable_wait(ServiceBackpressureError("busy", retry_after=7.0, service_name="ParsingService")) == 7.0
    assert dependency_unavailable_wait(ServiceBackpressureError("busy", retry_after=7.0, delivered=True, service_name="ParsingService")) is None
    assert dependency_unavailable_wait(ServiceCallError("busy", status_code=429)) is None  # no proof nothing was sent
    assert dependency_unavailable_wait(ServiceCallError("boom", status_code=500)) is None


@pytest.mark.parametrize(
    ("code", "waits", "expected"),
    [
        (ParseErrorCode.PARSE_BACKPRESSURE, True, 5.0),
        (ParseErrorCode.PARSE_BACKPRESSURE, False, None),
        (ParseErrorCode.PARSE_FAILED, True, None),
    ],
)
def test_only_a_backpressure_answer_that_used_nothing_is_an_outage(code: ParseErrorCode, waits: bool, expected: float | None) -> None:
    error = ParsingClientError(code, "m", {"retry_after": 5.0}, waits_for_service=waits)
    assert dependency_unavailable_wait(error) == expected


def test_the_wrapped_outage_is_found_through_its_cause_only() -> None:
    outage = ServiceUnavailableError("open", delivered=False, service_name="ParsingService")
    wrapped = RuntimeError("could not parse")
    wrapped.__cause__ = outage
    assert dependency_unavailable_wait(wrapped) == 0.0
    try:
        try:
            raise outage
        except ServiceUnavailableError:
            raise RuntimeError("another failure") from None
    except RuntimeError as got:
        assert got.__context__ is outage and dependency_unavailable_wait(got) is None


def test_a_cause_cycle_ends() -> None:
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert dependency_unavailable_wait(a) is None


# -- the client sets the flag from what the service answered ------------------------------------------------------------


async def test_a_424_that_sent_nothing_is_an_outage() -> None:
    """The AI settings could not be read: the 424 carries no ``sent``; nothing of the record was used."""
    error = await _parse(_client(), Script(response(424, {}, _body("PARSE_BACKPRESSURE", reason="ai_settings_unavailable"))))
    assert error.waits_for_service is True and dependency_unavailable_wait(error) == 0.0


async def test_a_424_after_a_send_that_may_have_reached_the_model_is_counted() -> None:
    sent = await _parse(_client(), Script(response(424, {}, _body("PARSE_BACKPRESSURE", sent=True))))
    assert sent.waits_for_service is False and dependency_unavailable_wait(sent) is None


async def test_a_424_after_an_earlier_5xx_of_the_same_call_is_counted() -> None:
    """The 5xx may have been the file failing the service; a 424 after it does not clear the file."""
    script = Script(response(503, {}, _body("PARSE_FAILED")), response(424, {}, _body("PARSE_BACKPRESSURE", reason="ai_settings_unavailable")))
    error = await _parse(_client(), script)
    assert len(script.requests) == 2
    assert error.waits_for_service is False and dependency_unavailable_wait(error) is None


async def test_a_429_past_the_clients_budget_is_an_outage_unless_an_earlier_send_was_delivered() -> None:
    client = _client()
    with patch.object(client, "_post_multipart", new=AsyncMock(side_effect=ServiceBackpressureError("busy", retry_after=5.0))):
        error = await _parse(client, Script())
    assert error.code == ParseErrorCode.PARSE_BACKPRESSURE and dependency_unavailable_wait(error) == 5.0
    client = _client()
    delivered = ServiceBackpressureError("busy", retry_after=5.0, delivered=True, service_name="ParsingService")
    with patch.object(client, "_post_multipart", new=AsyncMock(side_effect=delivered)):
        error = await _parse(client, Script())
    assert dependency_unavailable_wait(error) is None


async def test_a_parse_failure_is_never_an_outage() -> None:
    error = await _parse(_client(), Script(response(422, {}, _body("PARSE_FAILED"))))
    assert dependency_unavailable_wait(error) is None


async def test_a_refused_connection_is_an_outage_and_a_reset_one_is_not() -> None:
    client = _client()
    script = Script(httpx.ConnectError("refused"))
    with install(client, script), _no_sleep(), pytest.raises(ServiceUnavailableError) as refused:
        await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    assert dependency_unavailable_wait(refused.value) == 0.0
    client = _client()
    script = Script(httpx.RemoteProtocolError("Server disconnected without sending a response"))
    with install(client, script), _no_sleep(), pytest.raises(ServiceCallError) as reset:
        await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    assert dependency_unavailable_wait(reset.value) is None


def test_a_hand_back_that_has_its_own_wait_is_not_taken_over() -> None:

    refused = ServiceUnavailableError("refused", delivered=False, service_name="ParsingService")
    from app.exceptions.indexing_exceptions import IndexingError
    from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

    class _Other(IndexingError, RequeueWithoutAttempt):
        pass

    other = _Other("a hand-back with its own wait")
    other.__cause__ = refused
    assert dependency_unavailable_wait(other) is None


def test_docling_not_serving_is_the_same_class() -> None:
    from app.services.docling.client import DoclingNotServing

    outage = dependency_outage(DoclingNotServing("Docling is not serving"))
    assert outage is not None and outage.dependency == "docling" and outage.wait_s == DoclingNotServing.HANDBACK_DELAY_S


def test_the_ai_settings_outage_has_its_own_reason() -> None:
    from app.utils.user_errors import (
        WAITING_FOR_AI_SETTINGS,
        WAITING_FOR_PARSING_CAPACITY,
    )

    settings = ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "m", {"reason": "ai_settings_unavailable"}, waits_for_service=True)
    assert dependency_outage(settings).reason == WAITING_FOR_AI_SETTINGS
    assert dependency_outage(ServiceUnavailableError("o", delivered=False, service_name="ParsingService")).reason == WAITING_FOR_PARSING_CAPACITY


def test_another_services_outage_is_not_the_parsing_services() -> None:
    assert dependency_unavailable_wait(ServiceUnavailableError("open", delivered=False, service_name="ExtractionService")) is None


async def test_a_424_after_an_earlier_delivered_answer_of_the_call_is_counted() -> None:
    """The earlier answer (a 5xx then a 410, the parse sent again) may have been the file failing the service."""
    client = _client()
    script = Script(response(424, {}, _body("PARSE_BACKPRESSURE", reason="ai_settings_unavailable")))
    with install(client, script), _no_sleep(), pytest.raises(ParsingClientError) as raised:
        await client._parse_once(
            b"d", "a.csv", "text/csv", "csv", None, None, skip_table_enrichment=False, file_path=None, extra_fields={},
            earlier_delivered=True,
        )
    assert raised.value.waits_for_service is False and dependency_unavailable_wait(raised.value) is None


@pytest.mark.parametrize("earlier", [True, False])
@pytest.mark.parametrize(("details", "wait"), [
    ({"sent": True, "rate_limited": True, "retry_after": 120}, provider_rate_limit_wait),
    ({"sent": False, "retry_after": 120}, provider_refusal_wait),
])
async def test_a_model_provider_that_cannot_serve_is_waited_for_unless_an_earlier_answer_was_delivered(
    details: dict, wait: Callable[[BaseException], float | None], earlier: bool,
) -> None:
    client = _client()
    script = Script(response(424, {}, _body("PARSE_BACKPRESSURE", **details)))
    with install(client, script), _no_sleep(), pytest.raises(ParsingClientError) as raised:
        await client._parse_once(
            b"d", "a.csv", "text/csv", "csv", None, None, skip_table_enrichment=False, file_path=None, extra_fields={},
            earlier_delivered=earlier,
        )
    assert wait(raised.value) == (None if earlier else 120)


@pytest.mark.parametrize("earlier", [True, False])
async def test_a_refusal_after_an_earlier_delivered_answer_is_counted_through_its_cause(earlier: bool) -> None:
    """503 then 410 then the parse sent again: the refusal's own cause (429, no connection) must carry the earlier delivery."""
    kwargs = {"skip_table_enrichment": False, "file_path": None, "extra_fields": {}, "earlier_delivered": earlier}
    for refusal in (
        ServiceBackpressureError("busy", retry_after=5.0, service_name="ParsingService"),
        ServiceUnavailableError("refused", delivered=False, service_name="ParsingService"),
    ):
        client = _client()
        with patch.object(client, "_post_multipart", new=AsyncMock(side_effect=refusal)), pytest.raises(Exception) as raised:
            await client._parse_once(b"d", "a.csv", "text/csv", "csv", None, None, **kwargs)
        assert (dependency_unavailable_wait(raised.value) is None) is earlier, type(refusal).__name__
