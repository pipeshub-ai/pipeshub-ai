"""A tool the loop grants mid-run (``LATE_TOOLS``) is recorded by its own provenance rule, through the real assembly.

The record fetch is registered and granted by a hook once records exist, so it is never in the catalog the stamp is
built from. Its rule comes from where its effect does (``late_rule`` beside ``late_effect``); without it the result is
recorded as undeclared, which makes the turn's label unknown.
"""

from __future__ import annotations

import logging

import pytest

from harness_core.provenance.stamp import PROVENANCE_EVENT
from tests.harness_replay import durable_driver
from tests.harness_replay.wire import drive_captured
from tests.support.parity_cases.harness_cases import load_cases

pytestmark = pytest.mark.usefixtures("flow_guard_off")


async def test_late_1_a_record_fetch_granted_mid_run_is_recorded_by_the_records_rule(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.harness.assembly.loop import LATE_TOOLS
    from harness_core.testing import ModelScript
    from harness_core.testing.model_script import Reply, ToolCallSpec, Turn

    (case,) = [c for c in load_cases() if c.id == "chat-01-kb-answer"]
    for n, name in enumerate(LATE_TOOLS):
        script = ModelScript(
            id=f"late-{n}",
            turns=[
                Turn(reply=Reply(tool_calls=[ToolCallSpec(id=f"f{n}", name=name, args={"record_ids": ["rec-kb-refund"]})])),
                Turn(reply=Reply(text="Refunds are accepted within 30 days of purchase.")),
            ],
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            driven = await drive_captured(durable_driver.drive, case.drive_spec(), script)
        assert "tools.provenance_undeclared" not in caplog.text, name
        recorded = [e.data for e in driven.result.events if e.type == PROVENANCE_EVENT]
        assert [r["rule"] for r in recorded] == ["records"], (name, recorded)
