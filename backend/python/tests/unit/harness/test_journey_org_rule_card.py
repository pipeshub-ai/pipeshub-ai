"""The journey's ``approval.org_rule`` probe (deployment/e2e/journeys.py) passes only on a card that names the admin's
tool rule where the stack seeded it. Org approval policy is an edition's (edition_config.org_approval_rules), so on
this tree the rule is the operator's approvals document's and the card's layer is ``deployment``."""

from __future__ import annotations

import sys
from pathlib import Path

E2E = Path(__file__).resolve().parents[5] / "deployment" / "e2e"
sys.path.insert(0, str(E2E))
import journeys  # noqa: E402

from app import edition_config  # noqa: E402


def test_the_seeded_tool_rule_is_named_where_it_lives() -> None:
    assert journeys.RULE_LAYER == "deployment"
    assert edition_config.org_approval_rules is None
    assert journeys.names_seeded_rule({"reason": {"layer": "deployment", "rule": "tool", "toolId": "mcp@i/create_ticket"}})


def test_the_kinds_default_or_another_layer_does_not_pass() -> None:
    assert not journeys.names_seeded_rule({"reason": {"layer": "deployment", "rule": "writes"}})
    assert not journeys.names_seeded_rule({"reason": {"layer": "org", "rule": "tool"}})
    assert not journeys.names_seeded_rule({})
