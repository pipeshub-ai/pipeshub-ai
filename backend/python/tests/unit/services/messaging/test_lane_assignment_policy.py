"""The OSS lane rule, as a table of cases.

The rule is a pure function of a connector and a snapshot of every lane's
load and owner, so each case builds the snapshot by hand and asks it directly.
The store's own tests (``test_lane_assignment.py``) run the same rule through
the Redis scripts.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.messaging.lanes.assignment_policy import (
    KEEP_CURRENT,
    NO_ORG,
    ConnectorClass,
    LaneLoad,
    LaneRequest,
    LaneSnapshot,
    admin_lane_move_allowed,
    choose_connector_lane,
    is_large_class,
    max_lanes_per_org,
)

if TYPE_CHECKING:
    import pytest


def _snapshot(owners: dict[int, str], **loads: tuple[int, int] | tuple[int, int, bool]) -> LaneSnapshot:
    """One lane per owner entry (``None`` for unowned); ``lane3=(large, small[, busy])``."""
    lanes = []
    for lane in sorted(owners):
        large, small, *busy = loads.get(f"lane{lane}", (0, 0))
        lanes.append(LaneLoad(lane=lane, large=large, small=small, busy=bool(busy and busy[0])))
    fields = {f"org:{lane}": org for lane, org in owners.items() if org}
    return LaneSnapshot(lane_count=len(owners), lanes=tuple(lanes), fields=fields)


def _request(org: str | None = "a", current: int | None = None, hash_lane: int = 0) -> LaneRequest:
    return LaneRequest(
        connector_id="c", connector_class=ConnectorClass.TEAM.value, hash_lane=hash_lane, org_id=org, current_lane=current,
    )


def test_an_orgs_first_connector_gets_a_new_lane() -> None:
    assert choose_connector_lane(_request("b"), _snapshot({0: "a", 1: "a"}, lane0=(1, 0), lane1=(1, 0))) == 2


def test_a_connector_never_joins_another_orgs_lane_however_idle() -> None:
    assert choose_connector_lane(_request("b"), _snapshot({0: "a"})) == 1


def test_a_free_lane_of_its_own_org_is_reused_before_a_new_one() -> None:
    snapshot = _snapshot({0: "a", 1: "b", 2: "a"}, lane0=(1, 0), lane2=(0, 0, True))
    assert choose_connector_lane(_request("a"), snapshot) == 2


def test_the_least_busy_free_lane_wins() -> None:
    snapshot = _snapshot({0: "a", 1: "a"}, lane0=(0, 0, True))
    assert choose_connector_lane(_request("a"), snapshot) == 1


def test_among_equal_free_lanes_its_hash_lane_wins_so_a_connector_from_before_the_map_stays_with_its_events() -> None:
    assert choose_connector_lane(_request("a", hash_lane=2), _snapshot({0: None, 1: None, 2: None})) == 2
    assert choose_connector_lane(_request("a", hash_lane=2), _snapshot({0: None, 1: None, 2: None}, lane2=(0, 0, True))) == 0


def test_at_the_limit_it_joins_its_orgs_least_loaded_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "3")
    snapshot = _snapshot(
        {0: "a", 1: "a", 2: "a", 3: "b"}, lane0=(1, 2), lane1=(1, 0, True), lane2=(1, 1), lane3=(0, 0),
    )
    assert choose_connector_lane(_request("a"), snapshot) == 2


def test_the_limit_is_per_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "1")
    snapshot = _snapshot({0: "a"}, lane0=(1, 0))
    assert choose_connector_lane(_request("a"), snapshot) == 0
    assert choose_connector_lane(_request("b"), snapshot) == 1


def test_a_connector_alone_on_an_unowned_lane_keeps_it() -> None:
    """A lane from before lanes had owners: claimed in place, no move."""
    assert choose_connector_lane(_request("a", current=0), _snapshot({0: None, 1: None})) == 0


def test_claiming_an_unowned_lane_in_place_counts_toward_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two connectors of one org from before lanes had owners, each alone on its lane, limit 1: the first claims lane 0 in
    place; the second must join lane 0, not claim lane 1 as a second lane of the org."""
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "1")
    assert choose_connector_lane(_request("a", current=1), _snapshot({0: "a", 1: None}, lane0=(1, 0))) == 0


def test_a_lane_its_org_owns_is_kept_past_a_lowered_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "1")
    assert choose_connector_lane(_request("a", current=1), _snapshot({0: "a", 1: "a"}, lane0=(1, 0), lane1=(1, 0))) == 1


def test_a_connector_sharing_an_unowned_lane_moves_to_its_own() -> None:
    snapshot = _snapshot({0: None, 1: None}, lane0=(1, 0))  # someone else (of any org) is still on it
    assert choose_connector_lane(_request("a", current=0), snapshot) == 1  # an empty unowned lane before a new one
    taken = _snapshot({0: None, 1: "b"}, lane0=(1, 0))
    assert choose_connector_lane(_request("a", current=0), taken) == 2


def test_a_new_install_uses_its_configured_lanes_first() -> None:
    assert choose_connector_lane(_request("a"), _snapshot({0: "a", 1: None, 2: None}, lane0=(1, 0))) == 1


def test_a_connector_keeps_a_lane_its_org_owns() -> None:
    assert choose_connector_lane(_request("a", current=1), _snapshot({0: "a", 1: "a"}, lane1=(3, 3))) == 1


def test_events_without_an_org_get_lanes_of_their_own() -> None:
    snapshot = _snapshot({0: "a", 1: NO_ORG}, lane1=(0, 1))
    assert choose_connector_lane(_request(None), snapshot) == 2
    assert choose_connector_lane(_request(None, current=1), snapshot) == 1


def test_the_default_limit_is_sixteen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INDEXING_MAX_LANES_PER_ORG", raising=False)
    assert max_lanes_per_org() == 16
    monkeypatch.setenv("INDEXING_MAX_LANES_PER_ORG", "junk")
    assert max_lanes_per_org() == 16


def test_the_oss_rule_never_keeps_a_lane_by_saying_so() -> None:
    assert choose_connector_lane(_request(), _snapshot({})) is not KEEP_CURRENT


def test_only_team_connectors_count_as_large() -> None:
    assert is_large_class("team")
    assert not any(is_large_class(c) for c in ("personal", "kb", "system", "pinned"))


def test_this_edition_never_lets_an_administrator_move_a_connector() -> None:
    assert admin_lane_move_allowed("org-1", "slack-1") is False
