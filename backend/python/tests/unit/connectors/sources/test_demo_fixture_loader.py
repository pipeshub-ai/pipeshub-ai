"""The demo fixture loader: `acme-corp.yaml` plus every `acme-corp.d/*.yaml`, and with the
full test company every `acme-corp.volume.d/*.yaml` too.

The connector, the knowledge-base harness and every test read the fixture
through this loader, so a bad extension file fails here, at load time,
instead of as a half-synced demo.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from app.connectors.sources.demo.fixture_loader import (
    FIRST_RUN_PERSONAS,
    FIXTURE_PATH,
    FixtureError,
    load_fixture,
)
from app.connectors.sources.demo.systems import PERSON_FIELDS

if TYPE_CHECKING:
    from pathlib import Path

MAIN = {
    "company": "Acme Corp",
    "groups": [{"id": "eng", "name": "Engineering"}],
    "people": [{"id": "alice", "name": "Alice", "email": "alice@acme-demo.example", "groups": ["eng"]}],
    "containers": [{"id": "repo", "system": "GITHUB", "kind": "repository", "name": "acme/repo", "group": "eng"}],
    "threads": [],
    "records": [
        {"id": "pr-1", "container": "repo", "type": "PULL_REQUEST", "title": "PR 1",
         "author": "alice", "created": "2026-04-01T00:00:00Z", "body": "text"},
    ],
    "questions": [{"id": "q1", "ask": "?"}],
    "pack_questions": {"sales": [{"id": "s1", "ask": "?"}]},
}


def _write(tmp_path: Path, main: dict, extras: dict[str, dict], volume: dict[str, dict] | None = None) -> Path:
    path = tmp_path / "acme-corp.yaml"
    path.write_text(yaml.safe_dump(main), encoding="utf-8")
    for directory, files in (("acme-corp.d", extras), ("acme-corp.volume.d", volume or {})):
        ext = tmp_path / directory
        ext.mkdir()
        for name, content in files.items():
            (ext / name).write_text(yaml.safe_dump(content), encoding="utf-8")
    return path


def _pr(n: int) -> dict:
    return {"records": [{"id": f"pr-{n}", "container": "repo", "type": "PULL_REQUEST", "title": f"PR {n}",
                         "author": "alice", "created": f"2026-04-0{n}T00:00:00Z", "body": "t"}]}


def test_the_volume_slices_load_only_when_asked_for(tmp_path: Path) -> None:
    path = _write(tmp_path, MAIN, {"10-a.yaml": _pr(2)}, {"20-b.yaml": _pr(3)})
    assert [r["id"] for r in load_fixture(path)["records"]] == ["pr-1", "pr-2"]
    assert [r["id"] for r in load_fixture(path, volume=True)["records"]] == ["pr-1", "pr-2", "pr-3"]


def test_both_directories_merge_in_one_file_name_order(tmp_path: Path) -> None:
    path = _write(tmp_path, MAIN, {"10-a.yaml": _pr(2), "30-c.yaml": _pr(4)}, {"20-b.yaml": _pr(3)})
    assert [r["id"] for r in load_fixture(path, volume=True)["records"]] == ["pr-1", "pr-2", "pr-3", "pr-4"]


def test_one_file_name_in_both_directories_fails_loading(tmp_path: Path) -> None:
    path = _write(tmp_path, MAIN, {"10-a.yaml": _pr(2)}, {"10-a.yaml": _pr(3)})
    assert load_fixture(path)["records"][-1]["id"] == "pr-2"
    with pytest.raises(FixtureError, match="10-a.yaml"):
        load_fixture(path, volume=True)


def test_a_volume_slice_may_name_what_the_default_slices_define(tmp_path: Path) -> None:
    path = _write(tmp_path, MAIN, {"00.yaml": _globex_extra()}, {"20.yaml": {"records": [
        {"id": "case-2", "container": "sf-globex", "type": "CASE", "title": "Case 2", "author": "alice", "owner": "alice",
         "reporter": "gina", "created": "2026-04-05T00:00:00Z", "body": "t"}]}})
    assert "case-2" in {r["id"] for r in load_fixture(path, volume=True)["records"]}


def _globex_extra() -> dict:
    return {
        "organizations": [{"id": "globex", "name": "Globex Corporation", "domain": "globex.example", "crm": True}],
        "people": [{"id": "gina", "name": "Gina", "email": "gina@globex.example", "kind": "external",
                    "company": "globex"}],
        "containers": [{"id": "sf-globex", "system": "SALESFORCE", "kind": "account", "name": "Globex",
                        "group": "eng", "organization": "globex"}],
        "records": [{"id": "case-1", "container": "sf-globex", "type": "CASE", "title": "Case 1",
                     "author": "alice", "owner": "alice", "reporter": "gina",
                     "created": "2026-04-02T00:00:00Z", "body": "text"}],
    }


def test_without_an_extension_directory_the_main_file_loads_unchanged(tmp_path: Path) -> None:
    fx = load_fixture(_write(tmp_path, MAIN, {}))
    assert fx["records"] == MAIN["records"]
    assert fx["questions"] == MAIN["questions"]
    assert fx["pack_questions"] == MAIN["pack_questions"]
    assert fx["organizations"] == []


def test_extension_lists_are_appended_in_file_name_order(tmp_path: Path) -> None:
    second = {"records": [{"id": "pr-3", "container": "repo", "type": "PULL_REQUEST", "title": "PR 3",
                           "author": "alice", "created": "2026-04-03T00:00:00Z", "body": "t"}]}
    first = {"records": [{"id": "pr-2", "container": "repo", "type": "PULL_REQUEST", "title": "PR 2",
                          "author": "alice", "created": "2026-04-02T00:00:00Z", "body": "t"}]}
    fx = load_fixture(_write(tmp_path, MAIN, {"20-b.yaml": second, "10-a.yaml": first}))
    assert [r["id"] for r in fx["records"]] == ["pr-1", "pr-2", "pr-3"]


def test_extensions_add_people_organizations_and_containers(tmp_path: Path) -> None:
    fx = load_fixture(_write(tmp_path, MAIN, {"00.yaml": _globex_extra()}))
    assert [o["id"] for o in fx["organizations"]] == ["globex"]
    assert [p["id"] for p in fx["people"]] == ["alice", "gina"]
    assert "sf-globex" in {c["id"] for c in fx["containers"]}


def test_only_the_shared_lists_merge_and_questions_stay_in_the_main_file(tmp_path: Path) -> None:
    with pytest.raises(FixtureError, match="questions"):
        load_fixture(_write(tmp_path, MAIN, {"00.yaml": {"questions": [{"id": "q9", "ask": "?"}]}}))


@pytest.mark.parametrize("extra, message", [
    ({"records": [{**MAIN["records"][0]}]}, "duplicate records id 'pr-1'"),
    ({"people": [{**MAIN["people"][0]}]}, "duplicate people id 'alice'"),
    ({"threads": [{"id": "pr-1", "container": "repo", "title": "t"}]}, "duplicate"),
])
def test_a_duplicate_id_fails_loading(tmp_path: Path, extra: dict, message: str) -> None:
    with pytest.raises(FixtureError, match=message):
        load_fixture(_write(tmp_path, MAIN, {"00.yaml": extra}))


def _record(**fields: object) -> dict:
    return {"id": "r-x", "container": "repo", "type": "PULL_REQUEST", "title": "x", "author": "alice",
            "created": "2026-04-01T00:00:00Z", "body": "t", **fields}


@pytest.mark.parametrize("extra, message", [
    ({"records": [_record(author="nobody")]}, "r-x.*author.*nobody"),
    ({"records": [_record(reviewers=["alice", "ghost"])]}, "r-x.*reviewers.*ghost"),
    ({"records": [_record(container="nowhere")]}, "r-x.*container.*nowhere"),
    ({"records": [_record(group="nogroup")]}, "r-x.*group.*nogroup"),
    ({"records": [_record(mentions_orgs=["initech"])]}, "r-x.*mentions_orgs.*initech"),
    ({"people": [{"id": "x", "name": "X", "email": "x@acme-demo.example", "groups": ["nope"]}]}, "x.*groups.*nope"),
    ({"people": [{"id": "x", "name": "X", "email": "x@initech.example", "kind": "external", "company": "initech"}]},
     "x.*company.*initech"),
    ({"containers": [{"id": "c", "system": "GMAIL", "kind": "mailbox", "name": "m", "group": "eng",
                      "owner": "ghost"}]}, "c.*owner.*ghost"),
    ({"containers": [{"id": "c", "system": "SALESFORCE", "kind": "account", "name": "m", "group": "eng",
                      "organization": "initech"}]}, "c.*organization.*initech"),
    ({"threads": [{"id": "t", "container": "nowhere", "title": "t"}]}, "t.*container.*nowhere"),
    ({"records": [_record(parent="no-such-epic")]}, "r-x.*parent.*no-such-epic"),
])
def test_a_dangling_reference_fails_loading(tmp_path: Path, extra: dict, message: str) -> None:
    with pytest.raises(FixtureError, match=message):
        load_fixture(_write(tmp_path, MAIN, {"00.yaml": extra}))


@pytest.mark.parametrize("record, message", [
    # The real Jira connector names no reviewers; the demo must not either.
    (_record(container="jira", type="TICKET", reviewers=["alice"]), "reviewers"),
    (_record(type="MAIL"), "GITHUB.*MAIL"),
])
def test_a_field_or_type_the_real_connector_does_not_emit_fails_loading(
    tmp_path: Path, record: dict, message: str,
) -> None:
    extra = {
        "containers": [{"id": "jira", "system": "JIRA", "kind": "project", "name": "J", "group": "eng"}],
        "records": [record],
    }
    with pytest.raises(FixtureError, match=message):
        load_fixture(_write(tmp_path, MAIN, {"00.yaml": extra}))


def test_a_salesforce_account_belongs_to_a_crm_organization(tmp_path: Path) -> None:
    extra = _globex_extra()
    extra["organizations"][0]["crm"] = False
    with pytest.raises(FixtureError, match="sf-globex.*crm"):
        load_fixture(_write(tmp_path, MAIN, {"00.yaml": extra}))


def test_an_external_person_needs_an_address_on_their_companys_domain(tmp_path: Path) -> None:
    extra = _globex_extra()
    extra["people"][0]["email"] = "gina@acme-demo.example"
    with pytest.raises(FixtureError, match="gina.*globex.example"):
        load_fixture(_write(tmp_path, MAIN, {"00.yaml": extra}))


@pytest.mark.parametrize("volume", [False, True], ids=["default", "volume"])
def test_the_bundled_fixture_loads_and_keeps_every_main_file_record(volume: bool) -> None:
    main = yaml.safe_load(FIXTURE_PATH.read_text(encoding="utf-8"))
    fx = load_fixture(volume=volume)
    assert fx["records"][: len(main["records"])] == main["records"]
    assert fx["questions"] == main["questions"]
    assert fx["pack_questions"] == main["pack_questions"]


# A first sync parses and embeds every record before search sees any, on whatever machine installed it.
DEFAULT_RECORD_BUDGET = 120


def test_the_bundled_default_stays_a_quick_first_sync() -> None:
    def stored(fx: dict) -> int:
        threads = {t["id"] for t in fx.get("threads", [])}
        return len(threads) + sum(1 for r in fx["records"] if r.get("thread") not in threads)

    default, volume = stored(load_fixture()), stored(load_fixture(volume=True))
    assert default <= DEFAULT_RECORD_BUDGET < volume


def test_the_default_company_adds_only_what_its_records_name() -> None:
    """A first sync creates people, accounts and places only when it has something about them: the rest of the
    cast (the extra sign-in personas among them) comes with the full test company."""
    fx = load_fixture()
    people = {p["id"]: p for p in fx["people"]}
    containers = {c["id"]: c for c in fx["containers"]}
    named = {"people": set(), "containers": set(), "organizations": set()}
    for item in fx["records"] + fx["threads"]:
        named["containers"].add(item["container"])
        named["organizations"].update(item.get("mentions_orgs") or [])
        for field in PERSON_FIELDS & set(item):
            value = item[field]
            named["people"].update(value if isinstance(value, list) else [value])
    for container_id in named["containers"]:
        container = containers[container_id]
        named["people"].add(container.get("owner"))
        named["organizations"].add(container.get("organization"))
    named["organizations"].update(people[p].get("company") for p in named["people"] if p in people)
    extension = {name: set() for name in named}
    for path in sorted(FIXTURE_PATH.with_suffix(".d").glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for name in extension:
            extension[name].update(item["id"] for item in data.get(name) or [])
    assert {name: sorted(extension[name] - named[name]) for name in named} == {name: [] for name in named}


@pytest.mark.parametrize(("volume", "missing"), [(False, "acme-corp.d"), (True, "acme-corp.d"), (True, "acme-corp.volume.d")])
def test_a_missing_extension_directory_fails_loading_instead_of_loading_fewer_records(
    tmp_path: Path, volume: bool, missing: str,
) -> None:
    """An absent directory used to read as an empty one: the company loaded without its extensions,
    and the sync then deleted every record it had stored from them."""
    path = _write(tmp_path, MAIN, {"10-a.yaml": _pr(2)}, {"20-b.yaml": _pr(3)})
    (tmp_path / missing / ("10-a.yaml" if missing == "acme-corp.d" else "20-b.yaml")).unlink()
    (tmp_path / missing).rmdir()
    with pytest.raises(FixtureError, match=missing):
        load_fixture(path, volume=volume)


def test_the_default_company_does_not_need_the_volume_directory(tmp_path: Path) -> None:
    path = _write(tmp_path, MAIN, {"10-a.yaml": _pr(2)}, {"20-b.yaml": _pr(3)})
    (tmp_path / "acme-corp.volume.d" / "20-b.yaml").unlink()
    (tmp_path / "acme-corp.volume.d").rmdir()
    assert [r["id"] for r in load_fixture(path)["records"]] == ["pr-1", "pr-2"]


def _persona(pid: str) -> dict:
    return {"people": [{"id": pid, "name": pid, "email": f"{pid}@acme-demo.example", "login": True, "groups": ["eng"]}]}


def test_the_first_run_personas_are_the_default_companys_alone(tmp_path: Path) -> None:
    """The first-run script creates the default company's sign-in personas; the full company's own get no account."""
    main = {**MAIN, "people": [{**MAIN["people"][0], "login": True}]}
    path = _write(tmp_path, main, {"90-late.yaml": _persona("bob")}, {"10-vol.yaml": _persona("carol")})
    default, full = load_fixture(path), load_fixture(path, volume=True)
    assert default[FIRST_RUN_PERSONAS] == ["alice@acme-demo.example", "bob@acme-demo.example"]
    # A default file that sorts after a volume file still counts as the default company's.
    assert full[FIRST_RUN_PERSONAS] == default[FIRST_RUN_PERSONAS]
    assert {p["email"] for p in full["people"] if p.get("login")} >= {"carol@acme-demo.example"}
