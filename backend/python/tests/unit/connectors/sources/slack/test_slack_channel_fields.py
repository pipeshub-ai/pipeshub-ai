"""A Slack conversation's kind and sharing, decided once for both Slack connectors from the conversation object."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.slack.common.channel_fields import (
    channel_sharing,
    channel_type,
)

if TYPE_CHECKING:
    from app.connectors.sources.slack.individual.connector import (
        SlackIndividualConnector,
    )
    from app.connectors.sources.slack.team.connector import SlackConnector


@pytest.mark.parametrize(("conversation", "expected"), [
    ({"is_im": True, "is_private": True}, "DM"),
    ({"is_mpim": True, "is_private": True}, "GROUP_DM"),
    # A DM flag wins over a private flag, whatever else the object says.
    ({"is_im": True, "is_mpim": True, "is_private": True}, "DM"),
    ({"is_private": True, "is_channel": True}, "PRIVATE"),
    # A private channel made before March 2021 says is_group and is_private, not is_channel.
    ({"is_group": True, "is_private": True}, "PRIVATE"),
    ({"is_channel": True, "is_private": False}, "PUBLIC"),
    ({"is_channel": True}, "PUBLIC"),
    ({"is_private": False}, "PUBLIC"),
])
def test_the_kind_is_decided_by_dm_then_group_dm_then_private(conversation: dict, expected: str) -> None:
    assert channel_type(conversation) == expected


@pytest.mark.parametrize("conversation", [{}, {"name": "general"}, {"is_group": True}, {"is_im": False, "is_mpim": False}])
def test_a_kind_the_object_does_not_state_is_left_unknown(conversation: dict) -> None:
    assert channel_type(conversation) is None


@pytest.mark.parametrize(("conversation", "expected"), [
    ({"is_shared": True, "is_ext_shared": True}, "EXTERNAL"),
    # Shared with another organization and inside one's own Enterprise organization: the outside share decides.
    ({"is_shared": True, "is_ext_shared": True, "is_org_shared": True}, "EXTERNAL"),
    ({"is_shared": True, "is_org_shared": True}, "ORG"),
    ({"is_shared": False}, "NONE"),
    ({"is_shared": False, "is_ext_shared": False, "is_org_shared": False}, "NONE"),
    # Awaiting approval to become an outside share: Slack says to treat it as shared, even on one workspace.
    ({"is_pending_ext_shared": True}, "EXTERNAL"),
    ({"is_shared": False, "is_pending_ext_shared": True}, "EXTERNAL"),
    ({"is_shared": True, "is_org_shared": True, "is_pending_ext_shared": True}, "EXTERNAL"),
])
def test_the_sharing_is_external_then_org_then_none(conversation: dict, expected: str) -> None:
    assert channel_sharing(conversation) == expected


@pytest.mark.parametrize("conversation", [
    {},                                   # the object did not say
    {"is_shared": True},                  # shared, but neither way said
    {"is_shared": None},
])
def test_a_sharing_the_object_does_not_state_is_left_unknown(conversation: dict) -> None:
    assert channel_sharing(conversation) is None


def _team() -> SlackConnector:
    from tests.unit.connectors.sources.test_slack_team_connector import _make_connector
    return _make_connector()


def _individual() -> SlackIndividualConnector:
    from tests.unit.connectors.sources.test_slack_individual_connector import (
        _make_connector,
    )
    return _make_connector()


@pytest.mark.parametrize("make", [_team, _individual], ids=["team", "individual"])
def test_both_connectors_keep_the_kind_and_sharing_on_the_channel_group(make) -> None:
    c = make()
    shared = c._to_channel_record_group({"id": "C1", "name": "partners", "is_channel": True, "is_shared": True, "is_ext_shared": True})
    dm = c._to_channel_record_group({"id": "D1", "is_im": True, "user": "USLACKBOT"})
    unsaid = c._to_channel_record_group({"id": "C2", "name": "x", "is_private": True})
    assert (shared.channel_type, shared.channel_sharing) == ("PUBLIC", "EXTERNAL")
    assert (dm.channel_type, dm.channel_sharing) == ("DM", None)
    assert (unsaid.channel_type, unsaid.channel_sharing) == ("PRIVATE", None)


def test_the_group_document_holds_what_was_decided_and_leaves_out_what_was_not() -> None:
    c = _team()
    said = c._to_channel_record_group({"id": "C1", "name": "a", "is_channel": True, "is_shared": False}).to_arango_base_record_group()
    unsaid = c._to_channel_record_group({"id": "C2", "name": "b"}).to_arango_base_record_group()
    assert (said["channelType"], said["channelSharing"]) == ("PUBLIC", "NONE")
    # Never a null: every store merges a group update, so a key left out keeps what an earlier save decided.
    assert "channelType" not in unsaid and "channelSharing" not in unsaid


def test_a_group_of_another_source_writes_neither() -> None:
    from app.config.constants.arangodb import Connectors
    from app.models.entities import RecordGroup, RecordGroupType
    doc = RecordGroup(name="n", external_group_id="x", connector_name=Connectors.GOOGLE_DRIVE, connector_id="c",
                      group_type=RecordGroupType.DRIVE).to_arango_base_record_group()
    assert "channelType" not in doc and "channelSharing" not in doc


def test_a_stored_group_reads_its_kind_and_sharing_back() -> None:
    c = _team()
    doc = c._to_channel_record_group({"id": "C1", "name": "a", "is_mpim": True, "is_shared": False}).to_arango_base_record_group()
    from app.models.entities import RecordGroup
    back = RecordGroup.from_arango_base_record_group(doc)
    assert (back.channel_type, back.channel_sharing) == ("GROUP_DM", "NONE")
