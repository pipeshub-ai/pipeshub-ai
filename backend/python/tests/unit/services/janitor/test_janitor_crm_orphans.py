"""``crmOrphans``: the walk over the organisations. What a page deletes is tested on the real stores (the ``crm_orphans``
scenario of ``tests/cleanup_contract``)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import app as app_package
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import current_org_id
from app.services.janitor.tasks import crm_orphans
from app.services.janitor.tasks.crm_orphans import CrmOrphansTask, Page
from tests.unit.services.janitor.support import FakeGraph, make_ctx


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> dict:
    """What ``sweep_page`` answers, by (organisation, kind, after); nothing for any other."""
    answers: dict = {"calls": []}

    async def sweep_page(_graph, org_id: str, kind: str, after: str | None, **_kw) -> Page:
        assert current_org_id() == org_id
        answers["calls"].append((org_id, kind, after))
        answer = answers.get((org_id, kind, after), Page())
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(crm_orphans, "sweep_page", sweep_page)
    return answers


KINDS = tuple(crm_orphans.KINDS)


def test_nodes_that_name_no_organisation_come_last() -> None:
    assert KINDS == ("people", "accounts", "oldPeople", "oldAccounts")


async def test_a_batch_passes_the_organisations_with_nothing_and_ends_after_one_page(pages: dict) -> None:
    graph = FakeGraph(["org-a", "org-b", "org-c"])
    pages["org-b", "people", None] = Page(examined=2, deleted=1, kept=1, next_key="p2")
    pages["org-b", "people", "p2"] = Page(examined=1, deleted=1)

    first = await CrmOrphansTask().run_batch(make_ctx(graph))
    assert pages["calls"] == [*(("org-a", kind, None) for kind in KINDS), ("org-b", "people", None)]
    assert (first.processed, first.deleted, first.skipped, first.more) == (2, 1, 1, True)

    second = await CrmOrphansTask().run_batch(make_ctx(graph, cursor=first.cursor))
    assert pages["calls"][5:] == [("org-b", "people", "p2")] and second.more

    last = await CrmOrphansTask().run_batch(make_ctx(graph, cursor=second.cursor))
    assert pages["calls"][6:] == [*(("org-b", kind, None) for kind in KINDS[1:]), *(("org-c", kind, None) for kind in KINDS)]
    assert last.cursor == {} and not last.more


async def test_an_organisation_that_fails_does_not_hold_the_others_back(pages: dict) -> None:
    graph = FakeGraph(["org-a", "org-b"])
    pages["org-a", "people", None] = RuntimeError("one bad node")

    first = await CrmOrphansTask().run_batch(make_ctx(graph))
    assert first.failed == 1 and first.more and first.cursor == {"org": "org-a", "phase": "accounts", "after": None}

    rest = await CrmOrphansTask().run_batch(make_ctx(graph, cursor=first.cursor))
    assert pages["calls"][-1] == ("org-b", KINDS[-1], None) and not rest.failed and not rest.more


async def test_organisations_that_cannot_be_listed_fail_the_batch() -> None:
    """Read as none, the walk would look finished."""
    graph = FakeGraph()
    graph.fail_on = {"get_all_orgs"}
    with pytest.raises(RuntimeError):
        await CrmOrphansTask().run_batch(make_ctx(graph))


def test_every_connector_that_writes_contacts_is_known() -> None:
    """The people of one missing from ``CONTACT_WRITERS`` are deleted while it still syncs them. An account is told by its
    record group's ``dealOf`` link, so a connector that writes accounts must write that link too."""
    sources = {p: p.read_text(encoding="utf-8") for p in Path(app_package.__file__).parent.rglob("sources/**/*.py")}

    def users(*names: str) -> set[str]:
        used = re.compile(r"CollectionNames\.(?:" + "|".join(names) + r")\b")
        return {p.parent.name.upper() for p, text in sources.items() if used.search(text)}

    assert users("CONTACT", "LEAD", "MEMBER_OF") == set(crm_orphans.CONTACT_WRITERS)
    assert users("PROSPECT", "CUSTOMER") == users("DEAL_OF") == set(crm_orphans.ACCOUNT_WRITERS)
    assert {CollectionNames.CONTACT.value, CollectionNames.LEAD.value} == set(crm_orphans.KINDS["people"].links)
