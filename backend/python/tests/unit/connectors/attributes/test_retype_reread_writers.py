"""Every connector whose values the claim writer stores re-reads its records after a retype.

A save that retypes keys (a type changed in the source, or a catalog renumbered after its history was lost) leaves
each value stored under the old number unknown until its record is read again, and an incremental sync never reads a
record that did not change. So each such connector either hands ``register`` a ``before_retype`` that owes a full
re-read, stored before the save, or is listed below with what forces that read instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors
from app.models.entities import CLAIM_WRITING_CONNECTORS
from tests.unit.connectors.attributes.test_type_gen_floor_writers import (
    APP,
    SCOPE_SAVERS,
    _kit_saves,
)

if TYPE_CHECKING:
    from pathlib import Path

#: Connectors that force the re-read without ``before_retype``, and how.
EXEMPT: dict[Connectors, str] = {
    # A retype demotes the keys to building before the save (``AttributeKit.register`` fails the save when that
    # demotion fails), and ``_ticket_field_coverage_owed`` makes the next run read every ticket while chunk 1 is not
    # indexed.
    Connectors.ZENDESK: "the owed-coverage check reads every ticket while a key is building",
}


def test_every_claim_writing_connector_owes_a_full_re_read_on_a_retype() -> None:
    assert set(SCOPE_SAVERS) == set(CLAIM_WRITING_CONNECTORS), "a claim-writing connector is not pinned here"
    for connector, file in SCOPE_SAVERS.items():
        if connector in EXEMPT:
            continue
        registers = [c for c in _kit_saves(APP / file) if c.func.attr == "register"]  # type: ignore[attr-defined]
        assert registers, (connector, file)
        missing = [c.lineno for c in registers if not any(k.arg == "before_retype" for k in c.keywords)]
        assert not missing, f"{file}: register without before_retype at lines {missing}"


def test_every_exemption_names_a_claim_writing_connector_and_a_reason() -> None:
    assert set(EXEMPT) <= set(CLAIM_WRITING_CONNECTORS)
    assert all(reason.strip() for reason in EXEMPT.values())


def test_the_scan_finds_a_register_without_before_retype(tmp_path: Path) -> None:
    source = tmp_path / "c.py"
    source.write_text("async def f(self, kit):\n    await self._x_kit().register(c, o, f, floor=x)\n"
                      "    await kit.register(c, o, f, floor=x, before_retype=self._owe)\n")
    calls = _kit_saves(source)
    assert [any(k.arg == "before_retype" for k in c.keywords) for c in calls] == [False, True]
