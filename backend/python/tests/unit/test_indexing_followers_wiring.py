"""The ``pipeline-followers`` topic and group are provisioned with the stage topics (the duplicate-copy enrichment)."""

from types import SimpleNamespace

from app.indexing_main import PRIORITY_GROUP, _indexing_groups
from app.modules.pipeline.followers import FOLLOWER_GROUP, FOLLOWER_TOPIC
from app.modules.pipeline.registry import StageRegistry


def test_the_follower_group_is_an_expected_indexing_group_beside_the_stage_groups() -> None:
    registry = StageRegistry()
    groups = _indexing_groups(SimpleNamespace(group_id="records", topics=["record-events"]), "priority", registry)
    assert groups[FOLLOWER_GROUP] == [FOLLOWER_TOPIC] == ["pipeline-followers"]
    assert groups[PRIORITY_GROUP] == ["priority"] and groups["records"] == ["record-events"]
