"""CG34: the Tracked Branches sync filter is read, capped, and never makes a save a full sync."""
from app.connectors.core.registry.code_indexing_flags import (
    MAX_TRACKED_BRANCHES_PER_REPO,
    code_filters_need_full_sync,
    code_tracked_branch_patterns,
    tracked_branches,
    tracked_branches_filter_field,
)
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey

KEY = SyncFilterKey.TRACKED_BRANCHES.value


def _filters(value) -> FilterCollection:
    return FilterCollection.from_dict({KEY: {"type": "list", "operator": "in", "value": value}})


def test_patterns_are_read_trimmed_and_deduplicated() -> None:
    assert code_tracked_branch_patterns(None) == ()
    assert code_tracked_branch_patterns(_filters([" release/* ", "dev", "dev", ""])) == ("release/*", "dev")
    assert tracked_branches_filter_field().name == KEY


def test_the_synced_branch_is_left_out_and_the_count_is_capped() -> None:
    names = ["main", "dev", "release/1", "release/2", "feat/x"]
    assert tracked_branches(["release/*", "main", "dev"], names, "main") == ["dev", "release/1", "release/2"]
    many = [f"f/{i:03}" for i in range(MAX_TRACKED_BRANCHES_PER_REPO + 5)]
    assert tracked_branches(["f/*"], many, None) == many[:MAX_TRACKED_BRANCHES_PER_REPO]
    assert tracked_branches(["Release/*", "DEV"], names, "main") == [], "git branch names are case-sensitive"


def test_saving_tracked_branches_never_forces_a_full_sync() -> None:
    def config(sync) -> dict:
        return {"filters": {"sync": sync}}
    tracked = {"values": {KEY: {"operator": "in", "value": ["dev"]}}}
    assert not code_filters_need_full_sync(config({}), config(tracked)), "a first save of only tracked branches"
    with_exclude = {"values": {"exclude_paths": {"operator": "in", "value": ["docs/"]}}}
    both = {"values": {**with_exclude["values"], **tracked["values"]}}
    assert not code_filters_need_full_sync(config(with_exclude), config(both))
