"""Fixture mistakes the demo sync would otherwise trip over after it has started writing.

Each case is a fixture that loaded before and then either failed mid-sync, wrote
something other than what it says, or dropped a link without a word. Loading
now names the item instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from app.config.constants.arangodb import RecordRelations
from app.connectors.sources.demo.fixture_loader import (
    FixtureError,
    check_relation_types,
    load_fixture,
    restricted_group,
    split_threads,
)

if TYPE_CHECKING:
    from pathlib import Path

MAIN = {
    "company": "Acme Corp",
    "groups": [{"id": "eng", "name": "Engineering"}, {"id": "ops", "name": "Operations"}],
    "people": [
        {"id": "alice", "name": "Alice", "email": "alice@acme-demo.example", "groups": ["eng"]},
        {"id": "omar", "name": "Omar", "email": "omar@acme-demo.example", "groups": ["eng"]},
    ],
    "containers": [
        {"id": "repo", "system": "GITHUB", "kind": "repository", "name": "acme/repo", "group": "eng"},
        {"id": "general", "system": "SLACK", "kind": "channel", "name": "#general", "group": "eng"},
        {"id": "random", "system": "SLACK", "kind": "channel", "name": "#random", "group": "eng"},
        {"id": "mail", "system": "GMAIL", "kind": "mailbox", "name": "omar", "group": "eng"},
    ],
    "threads": [{"id": "t-1", "container": "general", "title": "a thread"}],
    "records": [
        {"id": "pr-1", "container": "repo", "type": "PULL_REQUEST", "title": "PR 1",
         "author": "alice", "created": "2026-04-01T00:00:00Z", "body": "text"},
        {"id": "m-1", "container": "general", "thread": "t-1", "type": "MESSAGE", "title": "m1",
         "author": "alice", "created": "2026-04-01T08:00:00Z", "body": "first"},
    ],
}


def _write(tmp_path: Path, extra: object, main: dict | None = None) -> Path:
    path = tmp_path / "acme-corp.yaml"
    path.write_text(yaml.safe_dump(main or MAIN), encoding="utf-8")
    ext = tmp_path / "acme-corp.d"
    ext.mkdir()
    (ext / "00.yaml").write_text(yaml.safe_dump(extra), encoding="utf-8")
    return path


def _record(**fields: object) -> dict:
    return {"id": "r-x", "container": "repo", "type": "PULL_REQUEST", "title": "x", "author": "alice",
            "created": "2026-04-02T00:00:00Z", "body": "t", **fields}


def _message(**fields: object) -> dict:
    return {"id": "m-x", "container": "general", "thread": "t-1", "type": "MESSAGE", "title": "mx",
            "author": "alice", "created": "2026-04-01T09:00:00Z", "body": "t", **fields}


def _mail(**fields: object) -> dict:
    return {"id": "mail-x", "container": "mail", "type": "MAIL", "title": "x", "from": "omar", "to": ["alice"],
            "created": "2026-04-02T00:00:00Z", "body": "t", **fields}


@pytest.mark.parametrize("extra, message", [
    # A relation or parent naming nothing the sync stores was dropped silently.
    ({"records": [_record(relations=[{"type": "RELATED", "to": "pr-404"}])]}, "r-x.*relations.*pr-404"),
    ({"records": [_record(parent="pr-404")]}, "r-x.*parent.*pr-404"),
    # A message inside a thread is stored as part of the thread, never on its own.
    ({"records": [_record(relations=[{"type": "RELATED", "to": "m-1"}])]}, "r-x.*relations.*m-1"),
    ({"records": [_record(parent="m-1")]}, "r-x.*parent.*m-1"),
    # A section that is not a list merged its keys as ids.
    ({"records": {"r-x": {}}}, "00.yaml.*records must be a list"),
    # A record or thread with no container failed with a KeyError, or not until rendering.
    ({"records": [_record(container=None)]}, "r-x.*container is required"),
    ({"threads": [{"id": "t-2", "title": "no channel"}]}, "t-2.*container is required"),
    # A container with no readers failed the sync after users and groups were written.
    ({"containers": [{"id": "c", "system": "SLACK", "kind": "channel", "name": "#c"}]}, "c.*group is required"),
    # One id where the field takes a list was read letter by letter, and a list where it takes one id failed.
    ({"records": [_mail(to="alice")]}, "mail-x.*to holds a list of person ids"),
    ({"records": [_mail(**{"from": ["omar"]})]}, "mail-x.*from holds one person id"),
    # A message naming another channel's thread was shown and stored in that thread's channel.
    ({"records": [_message(container="random")]}, "m-x.*thread t-1 is in general, not random"),
    # A thread is one record with one permission: a message readable by another group would widen or narrow it.
    ({"records": [_message(group="ops")]}, r"thread t-1.*different groups \['eng', 'ops'\]"),
    # A group's members must be people the fixture has.
    ({"groups": [{"id": "all", "name": "All", "members": ["ghost"]}]}, "all.*members.*ghost"),
])
def test_a_fixture_the_sync_cannot_write_as_written_fails_loading(tmp_path: Path, extra: dict, message: str) -> None:
    with pytest.raises(FixtureError, match=message):
        load_fixture(_write(tmp_path, extra))


def test_an_empty_sequence_at_the_top_level_fails_loading(tmp_path: Path) -> None:
    with pytest.raises(FixtureError, match="00.yaml.*mapping"):
        load_fixture(_write(tmp_path, []))


def test_an_empty_extension_file_still_loads(tmp_path: Path) -> None:
    path = _write(tmp_path, {})
    (tmp_path / "acme-corp.d" / "00.yaml").write_text("", encoding="utf-8")
    assert [r["id"] for r in load_fixture(path)["records"]] == ["pr-1", "m-1"]


def test_relations_and_parents_may_point_at_a_thread_or_a_later_file(tmp_path: Path) -> None:
    extra = {"records": [
        _record(relations=[{"type": "RELATED", "to": "t-1"}, {"type": "IMPLEMENTS", "to": "pr-2"}], parent="pr-1"),
        _record(id="pr-2"),
        _record(id="r-in-thread", parent="t-1"),
    ]}
    assert {r["id"] for r in load_fixture(_write(tmp_path, extra))["records"]} >= {"r-x", "pr-2", "r-in-thread"}


def test_a_groups_members_join_it_without_editing_the_frozen_main_file(tmp_path: Path) -> None:
    fx = load_fixture(_write(tmp_path, {"groups": [{"id": "all", "name": "All", "members": ["alice", "omar"]}]}))
    groups = {p["id"]: p["groups"] for p in fx["people"]}
    assert groups == {"alice": ["eng", "all"], "omar": ["eng", "all"]}


def test_the_bundled_companys_staff_personas_read_the_all_staff_spaces() -> None:
    for volume in (False, True):
        people = {p["id"]: p for p in load_fixture(volume=volume)["people"]}
        assert "all-staff" in people["alice"]["groups"] and "all-staff" in people["bob"]["groups"]


def test_thread_messages_are_ordered_by_instant_not_by_how_the_time_is_written() -> None:
    from datetime import UTC, datetime

    fx = {"threads": [{"id": "t"}], "records": [
        {"id": "late", "thread": "t", "created": "2026-04-08T08:00:00Z"},
        # 07:30 UTC: earlier, though its text sorts after 08:00Z.
        {"id": "early", "thread": "t", "created": "2026-04-08T09:30:00+02:00"},
        # Unquoted in YAML, a time is read as a datetime, which used to sort before any text on the same day.
        {"id": "latest", "thread": "t", "created": datetime(2026, 4, 8, 9, 0, tzinfo=UTC)},
    ]}
    _, threads = split_threads(fx)
    assert [m["id"] for m in threads["t"]] == ["early", "late", "latest"]


def test_an_unknown_relation_type_fails_before_a_sync_writes() -> None:
    fx = {"records": [_record(relations=[{"type": "RELTAED", "to": "pr-1"}])]}
    with pytest.raises(FixtureError, match="r-x.*RELTAED"):
        check_relation_types(fx, {r.name for r in RecordRelations})


@pytest.mark.parametrize("volume", [False, True], ids=["default", "volume"])
def test_the_bundled_fixture_names_only_relation_types_the_graph_has(volume: bool) -> None:
    check_relation_types(load_fixture(volume=volume), {r.name for r in RecordRelations})


def test_a_record_names_its_own_group_only_when_it_differs_from_its_containers() -> None:
    container = {"id": "mail", "group": "eng"}
    assert restricted_group({"group": "ops"}, container) == "ops"
    assert restricted_group({"group": "eng"}, container) is None
    assert restricted_group({}, container) is None


def test_a_child_of_a_restricted_record_must_be_restricted_itself(tmp_path: Path) -> None:
    """A record filed under another inherits that record's readers, so an open child of a restricted
    parent would be readable by the parent's group as well as its folder's."""
    parent = _mail(id="mail-secret", group="ops")
    with pytest.raises(FixtureError, match="mail-open.*parent mail-secret is restricted"):
        load_fixture(_write(tmp_path, {"records": [parent, _mail(id="mail-open", parent="mail-secret")]}))


def test_a_restricted_child_of_a_restricted_record_loads(tmp_path: Path) -> None:
    extra = {"records": [_mail(id="mail-secret", group="ops"), _mail(id="mail-sub", parent="mail-secret", group="ops")]}
    assert "mail-sub" in {r["id"] for r in load_fixture(_write(tmp_path, extra))["records"]}


def test_a_child_of_a_restricted_thread_must_be_restricted_itself(tmp_path: Path) -> None:
    extra = {"records": [_message(group="ops"), _record(id="reply", parent="t-1")]}
    main = {**MAIN, "records": [r for r in MAIN["records"] if r["id"] != "m-1"]}
    with pytest.raises(FixtureError, match="reply.*parent t-1 is restricted"):
        load_fixture(_write(tmp_path, extra, main))
