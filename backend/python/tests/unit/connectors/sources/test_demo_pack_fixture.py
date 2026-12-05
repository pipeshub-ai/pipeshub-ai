"""Guards on the Acme Corp demo stories behind the vertical Build Packs.

The packs (sales, support, marketing, finance, HR) each ask golden questions kept
under `pack_questions`, apart from the chat landing's `questions`. These checks
catch the ways a pack's demo would quietly break: a question naming a record that
no longer exists, a "who can see this" lesson visible to the wrong persona or to
the installing admin, and a restricted fact that leaks into an open record.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.connectors.sources.demo.connector as demo_connector
from app.connectors.sources.demo.fixture_loader import load_fixture, split_threads
from app.connectors.sources.demo.harness.kb_harness import mentions

FIXTURE = Path(demo_connector.__file__).resolve().parent / "fixture" / "acme-corp.yaml"


@pytest.fixture(scope="module", params=[False, True], ids=["default", "full_company"])
def fx(request: pytest.FixtureRequest) -> dict:
    """Both companies: a restricted record of the full test company leaks the same way."""
    return load_fixture(volume=request.param)


@pytest.fixture(scope="module")
def default_fx() -> dict:
    """The default company alone: its stories (installer access, retold facts) are not the full company's."""
    return load_fixture()


def _audiences_of(fx: dict) -> dict[str, frozenset[str]]:
    """The groups that can read each stored record, as the sync writes it.

    Read off what the connector hands the entity processor: a record's own group permission, and
    its container's group too when the record inherits from the container (the processor writes
    an inherit edge to the container's record group for a record that does)."""
    processor = MagicMock()
    processor.org_id = "org-demo"
    processor.on_new_records = AsyncMock()
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-pack"), processor, MagicMock(), MagicMock(), "demo-1",
    )
    connector._bodies = demo_connector.render_bodies(fx)
    containers = {c["id"]: c for c in fx["containers"]}
    record_groups = {cid: SimpleNamespace(id=f"rg-{cid}") for cid in containers}
    asyncio.run(connector._sync_records(fx, record_groups, 1))
    (batch,) = processor.on_new_records.await_args.args
    audiences: dict[str, frozenset[str]] = {}
    for record, permissions in batch:
        readers = {p.external_id for p in permissions}
        if record.inherit_permissions:
            readers.add(containers[record.external_record_group_id]["group"])
        audiences[record.external_record_id] = frozenset(readers)
    # A thread's messages are stored as the thread, so they are read by whoever reads it.
    _, by_thread = split_threads(fx)
    for tid, messages in by_thread.items():
        for message in messages:
            audiences[message["id"]] = audiences[tid]
    return audiences


@pytest.fixture(scope="module")
def _audiences(fx: dict) -> dict[str, frozenset[str]]:
    return _audiences_of(fx)


def _group_of_record(audiences: dict[str, frozenset[str]]) -> dict[str, str]:
    """The one group that reads each record: a record readable by two is a leak, so it fails here."""
    wide = sorted(rid for rid, groups in audiences.items() if len(groups) != 1)
    assert wide == [], f"records readable by more than one group: {wide[:5]}"
    return {rid: next(iter(groups)) for rid, groups in audiences.items()}


def _pack_questions(fx: dict) -> list[dict]:
    return [q for qs in fx.get("pack_questions", {}).values() for q in qs]


def test_pack_expectations_name_records_that_exist(fx: dict) -> None:
    known = {r["id"] for r in fx["records"]} | {t["id"] for t in fx.get("threads", [])}
    keys = ("must_cite", "must_cite_any_of", "must_cite_any_of_2", "stretch_cite_any_of", "must_not_cite", "restricted")
    missing = {q["id"]: sorted(x for k in keys for x in q.get(k, []) if x not in known) for q in _pack_questions(fx)}
    assert not {k: v for k, v in missing.items() if v}, missing
    ids = [q["id"] for q in _pack_questions(fx) + fx["questions"]]
    assert len(ids) == len(set(ids)), "question ids must be unique"


def test_each_pack_lesson_is_visible_to_exactly_its_reader(fx: dict, _audiences: dict) -> None:
    # Every pack has one "who can see this" question; the restricted record must be
    # readable by the persona that "cites" it, hidden from the other, and never
    # handed to the installing admin.
    people = {p["id"]: p for p in fx["people"]}
    groups = {g["id"]: g for g in fx["groups"]}
    group_of_record = _group_of_record(_audiences)
    lessons = [q for q in _pack_questions(fx) if q.get("restricted")]
    assert {q["id"] for q in lessons}, "the packs need their restricted questions"
    for q in lessons:
        (group,) = {group_of_record[x] for x in q["restricted"]}
        assert not groups[group].get("installer_joins"), f"{q['id']}: the installer must not see {group}"
        for persona, expect in q["personas"].items():
            member = group in people[persona].get("groups", [])
            assert member == (expect == "cites"), f"{q['id']}: {persona} ({expect}) membership of {group}"


# The facts are the default company's story: the full company retells other topics in other groups' records.
def test_pack_restricted_facts_come_only_from_restricted_records(default_fx: dict) -> None:
    group_of_record = _group_of_record(_audiences_of(default_fx))
    for q in (q for q in _pack_questions(default_fx) if q.get("restricted")):
        (group,) = {group_of_record[x] for x in q["restricted"]}
        facts = q.get("restricted_facts", [])
        assert facts, f"{q['id']} needs facts that catch a leak in the answer text"
        inside = " ".join(r["body"] for r in default_fx["records"] if r["id"] in q["restricted"]).lower()
        outside = " ".join(r["body"] for r in default_fx["records"] if group_of_record[r["id"]] != group).lower()
        assert [f for f in facts if not mentions(inside, f)] == [], q["id"]
        assert [f for f in facts if mentions(outside, f)] == [], q["id"]


def test_every_team_reader_group_is_open_to_the_installer(default_fx: dict) -> None:
    # Team folders carry the shared content the admin who adds the demo should see;
    # only the folders behind a "who can see this" lesson stay closed.
    groups = {g["id"]: g for g in default_fx["groups"]}
    lesson_groups = {"pricing-committee"} | {
        _group_of_record(_audiences_of(default_fx))[x] for q in _pack_questions(default_fx) for x in q.get("restricted", [])
    }
    closed = sorted(c["id"] for c in default_fx["containers"] if c["group"] not in lesson_groups and not groups[c["group"]].get("installer_joins"))
    assert closed == [], closed


def test_no_open_folder_holds_a_restricted_record(fx: dict, _audiences: dict) -> None:
    # The leak this guards: a record restricted to a group of its own, filed in a folder
    # another group reads, is readable by everyone who can read the folder, unless the
    # sync stops it inheriting from the folder.
    containers = {c["id"]: c for c in fx["containers"]}
    restricted = {r["id"]: r["group"] for r in fx["records"] if r.get("group") and r["group"] != containers[r["container"]]["group"]}
    leaks = sorted(rid for rid, group in restricted.items() if _audiences[rid] != {group})
    assert leaks == [], {rid: sorted(_audiences[rid]) for rid in leaks}


def test_every_record_has_one_reading_group(_audiences: dict) -> None:
    _group_of_record(_audiences)


def test_s1_is_scored_on_the_call_notes_not_the_at_risk_thread(default_fx: dict) -> None:
    q = next(q for q in _pack_questions(default_fx) if q["id"] == "s1")
    assert "drive-sales-northwind-call-0416" in q["must_cite"]
    assert "slack-deals-0410" not in q.get("must_cite_any_of", []) + q.get("must_cite", [])


def test_u2_is_scored_on_finances_resolution(default_fx: dict) -> None:
    q = next(q for q in _pack_questions(default_fx) if q["id"] == "u2")
    required = set(q.get("must_cite", [])) | set(q.get("must_cite_any_of", []))
    assert required and required <= {"jira-fin-37", "jira-fin-38"}, required


@pytest.mark.parametrize(
    ("summary", "later"),
    [
        # A record that states a story's current status must be dated after the
        # records it summarises, or the demo answers with a stale status.
        ("drive-sales-northwind-plan", "drive-sales-northwind-call-0416"),
        ("jira-sup-121", "jira-fin-37"),
        ("jira-sup-121", "jira-fin-38"),
        ("drive-fin-q2-budget", "jira-fin-38"),
    ],
)
def test_a_status_record_is_current_with_its_story(default_fx: dict, summary: str, later: str) -> None:
    records = {r["id"]: r for r in default_fx["records"]}

    def last(r: dict) -> str:
        return str(r.get("updated") or r["created"])

    assert last(records[summary]) >= last(records[later]), (summary, later)


def test_closed_stories_say_so(default_fx: dict) -> None:
    records = {r["id"]: r for r in default_fx["records"]}
    assert "**On track.**" in records["drive-sales-northwind-plan"]["body"]
    assert "**Status:** Done" in records["jira-sup-121"]["body"]



def test_sup_121_points_to_finance_instead_of_answering_for_it(default_fx: dict) -> None:
    # If the support ticket repeats finance's resolution, an answer stops there and
    # never cites FIN-37 or FIN-38, which u2 requires.
    body = next(r for r in default_fx["records"] if r["id"] == "jira-sup-121")["body"]
    assert "FIN-37" in body and "FIN-38" in body
    assert "22 April" not in body and "6 May" not in body


def test_the_onboarding_checklist_is_named_for_the_first_week(default_fx: dict) -> None:
    # h2 asks what a new engineer does "in their first week"; the record should say so.
    rec = next(r for r in default_fx["records"] if r["id"] == "drive-people-onboarding-eng")
    assert "first week" in rec["title"].lower()
    assert "## First week" in rec["body"]


def test_team_records_do_not_retell_the_export_timeout_story(default_fx: dict) -> None:
    # q2 ("which customers reported export timeouts, and what fixed it?") must find
    # the support cases and the engineering fix. Team records that restate the
    # symptom or the customer list pushed the fix out of search results.
    teams = {"drive-sales", "slack-deals", "drive-marketing", "slack-launch", "drive-deal-desk", "drive-launch-core"}
    assert teams <= {r["container"] for r in default_fx["records"]}
    symptom = re.compile(r"timed out|timing out|timeout|CS00044", re.I)
    customers = ("Northwind", "Contoso", "Fabrikam")
    offenders = []
    for r in default_fx["records"]:
        if r["container"] not in teams:
            continue
        if symptom.search(r["body"]) or sum(c in r["body"] for c in customers) > 1:
            offenders.append(r["id"])
    assert offenders == [], offenders
