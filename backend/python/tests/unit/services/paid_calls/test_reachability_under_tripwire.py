"""With the tripwire armed (as in a pod that runs ``remotePaidCore``), every table format parses as a remote
record without reaching a paid entry point outside ``PaidCalls``.

Core's handler runs with the tripwire lifted (the endpoint is core's own code and is the one place that may pay); the pod's
side, everything the parser and the table library do, runs with it armed. The tripwire's error, wherever it is raised, is
recorded by a wrapper so that a handler which swallows it (the table library turns an ordinary failure into plain text, probe
p1) cannot hide it from the test.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from app.services.paid_calls import tripwire
from app.services.paid_calls.tripwire import PaidCallOutsideCore, in_process_paid_calls
from tests.support.paid_cache import CountingModel
from tests.unit.services.paid_calls.support import (
    Fabric,
    grant_context,
    make_world,
    remote_for,
)
from tests.unit.services.paid_calls.table_support import (
    Provider,
    Remote,
    install_provider,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_formats_equivalence import CASES

if TYPE_CHECKING:
    from collections.abc import Iterator


class CoreLifted:
    """An ASGI app that lifts the tripwire for the request it forwards (core's handler may pay)."""

    def __init__(self, app: Any) -> None:  # noqa: ANN401
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        with in_process_paid_calls():
            await self.app(scope, receive, send)


_WRAPPER_NAMES = ("guarded", "guarded_async")


def _wrappers_left() -> list[str]:
    """Every module that still holds a tripwire wrapper under some name."""
    import sys
    import types

    found = []
    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for key, value in list(namespace.items()):
            if (
                isinstance(value, types.FunctionType)
                and value.__code__.co_name in _WRAPPER_NAMES
                and value.__code__.co_filename == tripwire.__file__
            ):
                found.append(f"{getattr(module, '__name__', '?')}.{key}")
    return found


@pytest.fixture(autouse=True)
def _no_wrapper_outlives_the_test() -> Iterator[None]:
    """A wrapper left in a module leaks into every later test of the process (a table call in an unrelated test then
    raises ``PaidCallOutsideCore``). It is the last teardown of this module's tests."""
    yield
    assert _wrappers_left() == []


class Armed(list):
    """The names of every paid entry point reached outside ``PaidCalls``, plus the patcher a test uses while armed."""

    patch: pytest.MonkeyPatch


@pytest.fixture
def armed() -> Iterator[Armed]:
    """The tripwire installed, with every raise recorded where it happens.

    A test patches through ``armed.patch``, never through the ``monkeypatch`` fixture: that one is undone after this fixture
    (an autouse fixture elsewhere already holds it), and it would restore the wrapper it saw when the test patched a module,
    into a module the tripwire has already left. Here the patches come out first, then the tripwire."""
    raised = Armed()
    real_guard = tripwire._guard

    def recording_guard(name: str) -> None:
        try:
            real_guard(name)
        except PaidCallOutsideCore:
            raised.append(name)
            raise

    with pytest.MonkeyPatch.context() as own, pytest.MonkeyPatch.context() as tests_patches:
        raised.patch = tests_patches
        own.setattr(tripwire, "_guard", recording_guard)
        tripwire.install_tripwire()
        try:
            yield raised
        finally:
            tests_patches.undo()
            tripwire.uninstall_tripwire()


async def open_armed_remote() -> Remote:
    model = CountingModel("indexing")

    async def table_model(_config: Any, _org: str) -> Any:  # noqa: ANN401
        return model

    world = make_world(table_model=table_model)
    fabric = Fabric({"core": CoreLifted(world.app)})
    paid = remote_for(fabric)
    run = await paid.open_run(grant_context(jti="jti1"), orphan={})
    return Remote(world, fabric, paid, run, model)


@pytest.mark.parametrize("case", list(CASES))
async def test_a_table_format_parses_remote_with_the_tripwire_armed(
    armed: Armed, case: str,
) -> None:
    """One fixture per table format; the tripwire never fires, and the tables were enriched (so the test did not pass
    by degrading every table to plain text)."""
    provider = install_provider(armed.patch, Provider())
    remote = await open_armed_remote()
    with paid_cache(armed.patch), remote.record():
        await CASES[case]()
    assert armed == [], f"a paid entry point was reached outside PaidCalls: {armed}"
    assert provider.total >= 1, "no table call was made: the case did not exercise the route"


async def test_the_recorder_sees_a_raise_the_library_swallowed(armed: Armed) -> None:
    """The negative control of p1: a table call that bypasses ``PaidCalls`` in a remote record is recorded, whatever the
    handler around it does with the error. Run with the provider installed as the format tests are: the stub that replaces
    the guarded entry point must not let the call through."""
    from app.utils import streaming, table_enrichment

    provider = install_provider(armed.patch, Provider())
    remote = await open_armed_remote()
    with remote.record():
        for module in (streaming, table_enrichment):
            with contextlib.suppress(Exception):
                await module.invoke_with_structured_output_and_reflection(object(), [], dict)
    assert armed == ["app.utils.streaming.invoke_with_structured_output_and_reflection"] * 2
    assert provider.total == 0


async def test_a_table_in_ocr_page_markdown_is_routed_or_absent(armed: Armed) -> None:
    """A scanned page whose markdown holds a pipe table and an HTML table. Docling may or may not build a table from
    OCR text; either way the page makes no call outside ``PaidCalls``."""
    from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy  # noqa: F401
    from app.utils.converters.docling_doc_to_blocks import DoclingDocToBlocksConverter  # noqa: F401

    markdown = (
        "# Page\n\n| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\n<table><tr><th>x</th><th>y</th></tr>"
        "<tr><td>1</td><td>2</td></tr></table>\n"
    )
    provider = install_provider(armed.patch, Provider())
    remote = await open_armed_remote()
    from tests.unit.services.paid_calls.test_table_formats_equivalence import (
        parse_docling_markdown,
    )

    with paid_cache(armed.patch), remote.record():
        shaped = await parse_docling_markdown(markdown)
    assert armed == []
    # Docling builds a table from the pipe table, and that table's enrichment went through core: the call is counted, and the
    # tripwire stayed quiet. If a Docling upgrade builds none, this fails and the case is looked at again (the pin).
    assert '"type":"table"' in shaped
    assert provider.total >= 1, "the table built from the page markdown was not enriched through PaidCalls"
