"""``find_members``: which member a name means, and what the agent is told when that is not settled."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops.entity_records import LOOKUP_FAILED_MSG
from app.agents.actions.knowledge_graph.ops.members import execute_find_members
from app.core import org_context
from harness_core.tools.tags import TAG_PEOPLE_ENUMERATE
from tests.support.log_capture import failure_line

ANN, JOANNA = {"name": "Ann Lee", "email": "ann@acme.test"}, {"name": "Joanna Roe", "email": "joanna@acme.test"}
SAM_K, SAM_R = {"name": "Sam Khan", "email": "sam.k@acme.test"}, {"name": "Sam Roe", "email": "sam.r@acme.test"}


class _Graph:
    """The member list as every store searches it: the text anywhere in the name or the email, or with ``match_email``
    False in a name that holds no address."""

    def __init__(self, members: list[dict[str, Any]]) -> None:
        self.members = members

    async def get_organization_users(
        self, org_id: str, *, search: str, limit: int, raise_on_error: bool, match_email: bool = True,
    ) -> tuple[list[dict[str, Any]], int]:
        assert org_id == "org-1" and raise_on_error, "a failed read must not look like no such member"

        def searched(member: dict[str, Any]) -> str:
            name = member["name"] or ""
            if match_email:
                return f"{name}\n{member['email']}".lower()
            return "" if "@" in name else name.lower()

        found = [m for m in self.members if search.lower() in searched(m)]
        return found[:limit], len(found)


async def _find(names: Any, members: list[dict[str, Any]]) -> tuple[bool, str]:  # noqa: ANN401
    with org_context.for_org("org-1", job="test"):
        return await execute_find_members({"graph_provider": _Graph(members)}, names)


@pytest.mark.parametrize(
    ("asked", "members", "answer"),
    [
        ("sam", [SAM_K, ANN], '"sam": Sam Khan (sam.k@acme.test)'),
        ("ann@acme.test", [ANN, JOANNA], '"ann@acme.test": Ann Lee (ann@acme.test)'),
        ("Ann", [JOANNA, ANN], '"Ann": Ann Lee (ann@acme.test)'),
        ("Ann Lee", [{"name": "Lee, Ann M.", "email": "al@acme.test"}, JOANNA], '"Ann Lee": Lee, Ann M. (al@acme.test)'),
        ("Sam", [SAM_K, SAM_R], '"Sam": 2 members: Sam Khan (sam.k@acme.test); Sam Roe (sam.r@acme.test). Ask the user which one.'),
        (
            "Ann Lee",
            [ANN, {"name": "Lee, Ann", "email": "al@acme.test"}],
            '"Ann Lee": 2 members: Ann Lee (ann@acme.test); Lee, Ann (al@acme.test). Ask the user which one.',
        ),
        ("Pat", [{"name": "", "email": "pat.roe@acme.test"}], '"Pat": pat.roe@acme.test'),
    ],
)
async def test_a_name_gives_the_member_or_the_members_it_may_mean(asked: str, members: list[dict[str, Any]], answer: str) -> None:
    assert await _find([asked], members) == (True, answer)


@pytest.mark.parametrize(("asked", "member"), [("Jo", JOANNA), ("Ann Roe", ANN), ("Ali", {"name": None, "email": "alice@acme.test"})])
async def test_a_similar_name_is_not_taken_for_the_one_asked(asked: str, member: dict[str, Any]) -> None:
    """The assistant wrote to Alice when it was asked to write to Ali."""
    ok, text = await _find([asked], [member])
    assert ok and text.startswith(f'"{asked}": no member has exactly this name. Similar: ') and member["email"] in text
    assert text.endswith("Ask the user whether one of them is meant.")


async def test_a_name_no_member_has_is_asked_for_not_taken_from_a_mail() -> None:
    ok, text = await _find(["Priya", "Ann"], [ANN])
    assert ok
    nobody, found = text.splitlines()
    assert nobody.startswith('"Priya": no member has this name. Ask the user for the address')
    assert found == '"Ann": Ann Lee (ann@acme.test)'


@pytest.mark.parametrize("others", [1500, 999])  # 999 and Ann fill the page: one more may have been added after the count
async def test_one_whole_word_match_decides_nothing_while_matches_may_be_unread(others: int) -> None:
    crowd = [{"name": f"Joanna {i}", "email": f"j{i}@acme.test"} for i in range(others)]
    ok, text = await _find(["Ann"], [*crowd[:50], ANN, *crowd[50:]])
    assert ok and text.startswith(f'"Ann": {others + 1} members: Ann Lee (ann@acme.test); ')
    assert text.endswith(f" and {others - 4} more. Ask the user which one.")


@pytest.mark.parametrize("names", [None, [], ["  ", "."], [str(i) for i in range(11)]])
async def test_no_name_or_too_many_is_refused(names: list[str] | None) -> None:
    ok, text = await _find(names, [ANN])
    assert not ok and "1 to 10 names" in text


async def test_a_failed_read_is_said_as_one(caplog: pytest.LogCaptureFixture) -> None:
    graph = AsyncMock()
    graph.get_organization_users.side_effect = ConnectionError("store down at 10.0.0.7")
    with org_context.for_org("org-1", job="test"):
        assert await execute_find_members({"graph_provider": graph}, ["Ann"]) == (False, LOOKUP_FAILED_MSG)
    failure_line(caplog.records, "find_members.failed", "unavailable", logging.WARNING, "10.0.0.7")


@pytest.mark.parametrize(
    ("asked", "members", "answer"),
    [
        ("sam", [SAM_K, ANN], '"sam": Sam Khan'),
        ("Sam", [SAM_K, SAM_R], '"Sam": 2 members: Sam Khan; Sam Roe. Ask the user which one.'),
        ("Jo", [JOANNA], '"Jo": no member has exactly this name. Similar: Joanna Roe. Ask the user whether one of them is meant.'),
    ],
)
async def test_with_emails_hidden_a_member_is_named_without_the_address(
    asked: str, members: list[dict[str, Any]], answer: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HIDE_EMAIL", "true")
    ok, text = await _find([asked], members)
    found, note = text.splitlines()
    assert ok and found == answer
    assert "emails are not shown here" in note and "ask the user" in note


@pytest.mark.parametrize(
    "asked", ["acme", "pat", "ann@acme.test", "nobody@acme.test", "@acme"],
    ids=["domain", "local-part", "a-members-address", "an-unknown-address", "fragment"],
)
async def test_with_emails_hidden_an_address_finds_and_confirms_nobody(asked: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """One member has no name, and one has their address stored as the name."""
    monkeypatch.setenv("HIDE_EMAIL", "true")
    unnamed = {"name": None, "email": "pat.roe@acme.test"}
    address_as_name = {"name": "pat.lim@acme.test", "email": "pat.lim@acme.test"}
    answer = await _find([asked], [ANN, unnamed, address_as_name])
    assert answer == await _find([asked], []), "the answer must not tell whether a member has the address"
    assert answer[0] and "acme.test" not in answer[1].replace(f'"{asked}"', "")


def test_a_service_account_agent_is_not_offered_it() -> None:
    """``PeopleListGate`` holds back what carries this tag on a run with the agent's own credentials."""
    assert TAG_PEOPLE_ENUMERATE in getattr(KnowledgeGraph.find_members, TOOL_META_ATTR).tags
