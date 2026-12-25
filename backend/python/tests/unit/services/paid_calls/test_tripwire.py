"""In a ``remotePaidCore`` process only a legacy record can reach a paid entry point."""

import asyncio
from collections.abc import Iterator

import pytest

from app.services.paid_calls import tripwire
from app.services.paid_calls.tripwire import (
    PaidCallOutsideCore,
    in_process_paid_calls,
    install_tripwire,
    uninstall_tripwire,
)


@pytest.fixture
def wired() -> Iterator[list[str]]:
    names = install_tripwire()
    try:
        yield names
    finally:
        uninstall_tripwire()


def test_every_entry_point_exists_and_is_wrapped(wired) -> None:
    assert set(wired) == {f"{m}.{a}" for m, a in tripwire.ENTRY_POINTS}


async def test_planted_bypasses_raise_outside_a_legacy_record(wired) -> None:
    from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider
    from app.modules.ocr.vlm import LocalVlmProvider
    from app.services.llm_gateway.gateway import get_llm_gateway
    from app.utils.llm import get_llm, get_llm_for_role, get_vision_llm
    from app.utils.streaming import invoke_with_structured_output_and_reflection

    with pytest.raises(PaidCallOutsideCore):
        await get_llm_for_role(object(), "indexing")
    with pytest.raises(PaidCallOutsideCore):
        await get_llm(object())
    # On its own: it goes on to build another model when `get_llm_for_role` raises.
    with pytest.raises(PaidCallOutsideCore):
        await get_vision_llm(object())
    with pytest.raises(PaidCallOutsideCore):
        get_llm_gateway()
    with pytest.raises(PaidCallOutsideCore):
        await invoke_with_structured_output_and_reflection(object(), [], dict)
    with pytest.raises(PaidCallOutsideCore):
        await LocalVlmProvider.recognize(object(), b"", [1], timeout_s=1)
    with pytest.raises(PaidCallOutsideCore):
        await AzureDocumentIntelligenceProvider.recognize(object(), b"", [1], timeout_s=1)


async def test_a_module_that_imported_the_name_early_is_wrapped_too(wired) -> None:
    """The parsers hold ``from x import get_llm_for_role``; wrapping the source module alone would miss them."""
    from app.modules.parsers.pdf import vlm_ocr_strategy
    from app.utils import table_enrichment

    with pytest.raises(PaidCallOutsideCore):
        await vlm_ocr_strategy.get_llm_for_role(object(), "indexing")
    with pytest.raises(PaidCallOutsideCore):
        vlm_ocr_strategy.get_llm_gateway()
    with pytest.raises(PaidCallOutsideCore):
        await table_enrichment.cached_model_call("x", llm=None, template=None, rendered="", call=None, encode=None, decode=None)


async def test_a_legacy_record_reaches_the_gateway_and_only_inside_its_flag(wired) -> None:
    from app.services.llm_gateway.gateway import get_llm_gateway

    with in_process_paid_calls():
        assert get_llm_gateway() is not None
        assert await asyncio.to_thread(get_llm_gateway) is not None      # threads copy the context
        assert await asyncio.create_task(asyncio.to_thread(get_llm_gateway)) is not None
    with pytest.raises(PaidCallOutsideCore):
        get_llm_gateway()
    # another record's task does not inherit this one's flag
    flagged = asyncio.Event()
    release = asyncio.Event()

    async def legacy_record() -> None:
        with in_process_paid_calls():
            flagged.set()
            await release.wait()

    holder = asyncio.create_task(legacy_record())
    await flagged.wait()
    with pytest.raises(PaidCallOutsideCore):
        get_llm_gateway()
    release.set()
    await holder


def test_uninstall_restores_the_originals() -> None:
    from app.services.llm_gateway import gateway

    before = gateway.get_llm_gateway
    install_tripwire()
    assert gateway.get_llm_gateway is not before
    uninstall_tripwire()
    assert gateway.get_llm_gateway is before
