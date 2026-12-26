"""The knowledge tools' ``people`` argument resolved to ``filters.people`` clauses (TS-AGT-02, TS-AGT-03, TS-ISO-01,
TS-ISO-02, TS-ISO-04, TS-ISO-05).

A name or email names nodes; only a node linked by the roles to a record of the reader-checked map the search reads is
a candidate, and nodes sharing an email are one person. "me" is the token's own user. An ambiguous name answers with
the pick-by-email reply and searches nothing; no match and nothing readable get one reply, which never repeats what
was sent; a lookup that fails or times out is an error.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import entity_filters
from app.agents.actions.knowledge_graph.ops.entity_records import LOOKUP_FAILED_MSG
from app.agents.actions.knowledge_graph.ops.people_args import (
    MAX_PEOPLE_ARGS,
    NO_PEOPLE,
    PeopleArgsError,
    author_ids_for,
    people_clauses_or_answer,
    resolve_people_args,
    with_people_clauses,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.retrieval.allowed_scope import Scope
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.person_roles import ROLE_NAMES

CONTEXT = EntityAccessContext(
    org_id="org-1",
    user_key="ukey",
    app_level_app_ids=frozenset(),
    record_level_app_ids=frozenset({"jira-1"}),
    record_group_ids=frozenset(),
    app_names={"jira-1": "Jira"},
)
PRIYA = {"id": "u-p", "fullName": "Priya Raman", "email": "priya@x.io"}
PRIYA_STUB = {"id": "p-p", "fullName": "Priya", "email": "Priya@x.io"}
NAMESAKE = {"id": "u-n", "fullName": "Priya Raman", "email": "praman@y.io"}
HIDDEN = {"id": "u-h", "fullName": "Hidden Person", "email": "hidden@x.io"}


class _World:
    """Users and people of org-1. ``readable`` holds the node ids linked by the roles to a record of the reader-checked
    map; the store's ``find_people_linked_to_records`` returns only those (with the coarse fragment test), so every
    other node is invisible to the lookup, as it is on a real store."""

    def __init__(self, users: list[dict], persons: list[dict] = (), readable: dict[str, int] | None = None) -> None:
        self.users, self.persons = list(users), list(persons)
        self.readable = set(readable or {})
        self.graph = MagicMock()
        self.probe = AsyncMock(side_effect=self._linked)
        self.graph.find_people_linked_to_records = self.probe
        self.retrieval = MagicMock()
        self.retrieval.allowed_scope = AsyncMock(return_value=Scope(checked={"vr-1": "r-1"}))

    async def _linked(self, org_id: str, fragment: str, *, record_ids: list[str], edge_types: list[str]) -> list[dict]:
        assert org_id == "org-1" and record_ids == ["r-1"]
        rows = [{**u, "collection": "users"} for u in self.users] + [{**p, "collection": "person"} for p in self.persons]
        return [
            r for r in rows if r["id"] in self.readable
            and (fragment in r["fullName"].lower() or fragment in r["email"].lower())
        ]

    def state(self, **extra: object) -> dict[str, Any]:
        return {
            "org_id": "org-1", "user_id": "user-1", "user_email": "me@x.io", "graph_provider": self.graph,
            "retrieval_service": self.retrieval, **extra,
        }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    monkeypatch.setattr(entity_filters, "get_entity_access_context", AsyncMock(return_value=CONTEXT))
    return _World


async def test_name_email_and_me_resolve(world: Any) -> None:  # noqa: ANN401
    """TS-AGT-02: a name, an email and "me" each become a clause; nodes sharing an email are one person."""
    w = world([PRIYA], [PRIYA_STUB], readable={"u-p": 0})
    by_name = await resolve_people_args(w.state(), [{"person": "Priya Raman", "roles": ["author"]}])
    by_email = await resolve_people_args(w.state(), [{"person": "PRIYA@x.io", "roles": ["author", "editor"]}])
    me = await resolve_people_args(w.state(), [{"person": " Myself ", "roles": ["assignee"]}])

    assert by_name.reply is None and by_name.clauses == [{"roles": ["author"], "ids": ["u-p"]}]
    # Only the node linked to a readable record: the search widens the clause to the email's other nodes itself.
    assert by_email.clauses == [{"roles": ["author", "editor"], "ids": ["u-p"]}]
    # "me" is the token's own user: resolved by the retrieval service from the token, never looked up by name here.
    assert me.clauses == [{"roles": ["assignee"], "self": True}]
    for word in ("me", "i", "MYSELF"):
        assert (await resolve_people_args(w.state(), [{"person": word, "roles": ["owner"]}])).clauses == [
            {"roles": ["owner"], "self": True},
        ]


async def test_entries_are_anded_as_clauses_in_order(world: Any) -> None:  # noqa: ANN401
    w = world([PRIYA], readable={"u-p": 3})
    out = await resolve_people_args(w.state(), [
        {"person": "me", "roles": ["assignee"]}, {"person": "priya@x.io", "roles": ["reporter"]},
    ])
    assert out.clauses == [{"roles": ["assignee"], "self": True}, {"roles": ["reporter"], "ids": ["u-p"]}]


async def test_the_probe_reads_the_roles_asked(world: Any) -> None:  # noqa: ANN401
    w = world([PRIYA], readable={"u-p": 0})
    await resolve_people_args(w.state(), [{"person": "priya@x.io", "roles": ["editor", "author"]}])
    assert sorted(w.probe.await_args.kwargs["edge_types"]) == ["AUTHORED_BY", "LAST_MODIFIED_BY"]


async def test_ambiguous_returns_pick_by_email_and_no_search(world: Any) -> None:  # noqa: ANN401
    """TS-AGT-03: two readable people of one name: the pick-by-email reply, and no clauses to search with."""
    w = world([PRIYA, NAMESAKE], readable={"u-p": 0, "u-n": 2})
    out = await resolve_people_args(w.state(), [{"person": "Priya Raman", "roles": ["author"]}])

    assert out.clauses is None
    assert out.reply is not None
    assert "priya@x.io" in out.reply and "praman@y.io" in out.reply
    assert "Call again with the email of the person meant in people[0].person." in out.reply
    assert "nothing was searched" in out.reply


@pytest.mark.parametrize("ask", [resolve_people_args, people_clauses_or_answer, lambda s, p: author_ids_for(s, p, ("author",))])
async def test_the_people_it_lists_leave_what_was_read_incomplete(world: Any, ask: Any) -> None:  # noqa: ANN401
    """Search, the timeline and the listing: the people are known from records the reply does not name."""
    w = world([PRIYA, NAMESAKE], readable={"u-p": 0, "u-n": 2})
    several, one = w.state(), w.state()
    await ask(several, [{"person": "Priya Raman", "roles": ["author"]}])
    await ask(one, [{"person": "priya@x.io", "roles": ["author"]}])
    assert sources_read_of_state(several) == {"recordIds": [], "complete": False}
    assert sources_read_of_state(one) is None


async def test_a_namesake_with_nothing_readable_is_never_named(world: Any) -> None:  # noqa: ANN401
    """TS-ISO-04: a person linked only to records the reader cannot read is no candidate, so never named."""
    w = world([PRIYA, NAMESAKE], readable={"u-p": 0})
    out = await resolve_people_args(w.state(), [{"person": "Priya Raman", "roles": ["author"]}])
    assert out.reply is None
    assert out.clauses == [{"roles": ["author"], "ids": ["u-p"]}]


async def test_no_match_and_unreadable_same_reply(world: Any) -> None:  # noqa: ANN401
    """TS-AGT-03, TS-ISO-02, TS-ISO-04: no one by that name and a person with nothing readable get the same reply,
    which names neither the input nor anyone."""
    replies = []
    for users, readable, asked in (
        ([], {}, "Nobody Atall"),
        ([HIDDEN], {}, "Hidden Person"),
        ([HIDDEN], {}, "hidden@x.io"),
    ):
        w = world(users, readable=readable)
        out = await resolve_people_args(w.state(), [{"person": asked, "roles": ["author"]}])
        assert out.clauses is None
        replies.append(out.reply)
    assert replies[0] == replies[1] == replies[2]
    assert "Hidden" not in replies[0] and "hidden@x.io" not in replies[0] and "Nobody" not in replies[0]
    assert "people[0].person" in replies[0]


async def test_answer_is_the_same_as_with_unreadable_people_deleted(world: Any) -> None:  # noqa: ANN401
    """The unreadable-records property for this resolver: the answer for a world with a person readable only through unreadable
    records equals the answer for the same world with that person deleted."""
    for asked in ("Priya Raman", "praman@y.io", "Priya"):
        with_hidden = world([PRIYA, NAMESAKE], [PRIYA_STUB], readable={"u-p": 1})
        without = world([PRIYA], [PRIYA_STUB], readable={"u-p": 1})
        entry = [{"person": asked, "roles": ["author", "assignee"]}]
        assert await resolve_people_args(with_hidden.state(), entry) == await resolve_people_args(without.state(), entry)


async def test_other_org_ids_and_emails_name_no_one(world: Any) -> None:  # noqa: ANN401
    """TS-ISO-01: the lookups run in the state's org only; a person of another org is not found there, and the reply
    is the no-match one, which does not echo the value."""
    w = world([], readable={})
    out = await resolve_people_args(w.state(), [{"person": "priya@other-org.io", "roles": ["author"]}])
    assert out.clauses is None and "other-org" not in (out.reply or "")
    for call in w.probe.await_args_list:
        assert call.args[0] == "org-1"


async def test_more_than_3_entries_refused(world: Any) -> None:  # noqa: ANN401
    w = world([PRIYA], readable={"u-p": 0})
    entries = [{"person": "me", "roles": ["author"]}] * (MAX_PEOPLE_ARGS + 1)
    with pytest.raises(PeopleArgsError, match="at most 3"):
        await resolve_people_args(w.state(), entries)
    w.probe.assert_not_awaited()


async def test_unknown_role_refused_with_role_list(world: Any) -> None:  # noqa: ANN401
    w = world([PRIYA], readable={"u-p": 0})
    with pytest.raises(PeopleArgsError) as raised:
        await resolve_people_args(w.state(), [{"person": "Priya", "roles": ["author", "bossman"]}])
    message = str(raised.value)
    assert message.startswith("people[0].roles names a role that is not known")
    assert ", ".join(ROLE_NAMES) in message
    assert "bossman" not in message and "Priya" not in message
    w.probe.assert_not_awaited()


@pytest.mark.parametrize("bad", [
    "Priya",
    [{"person": "Priya"}],
    [{"person": "", "roles": ["author"]}],
    [{"person": "Priya", "roles": []}],
    [{"person": "Priya", "roles": ["author"], "org": "org-2"}],
    [{"person": "x" * 400, "roles": ["author"]}],
    ["Priya"],
])
async def test_malformed_entries_refused_before_any_lookup(world: Any, bad: object) -> None:  # noqa: ANN401
    w = world([PRIYA], readable={"u-p": 0})
    with pytest.raises(PeopleArgsError):
        await resolve_people_args(w.state(), bad)  # type: ignore[arg-type]
    w.probe.assert_not_awaited()


async def test_no_people_is_no_filter(world: Any) -> None:  # noqa: ANN401
    w = world([])
    assert await resolve_people_args(w.state(), None) == NO_PEOPLE
    assert await resolve_people_args(w.state(), []) == NO_PEOPLE


@pytest.mark.parametrize("org", ["", None])
async def test_empty_org_id_raises_before_any_query(world: Any, org: str | None) -> None:  # noqa: ANN401
    """TS-ISO-05."""
    w = world([PRIYA], readable={"u-p": 0})
    with pytest.raises(ValueError, match="org_id"):
        await resolve_people_args(w.state(org_id=org), [{"person": "Priya", "roles": ["author"]}])
    w.probe.assert_not_awaited()
    w.probe.assert_not_awaited()


async def test_outage_is_an_error_never_no_match(world: Any) -> None:  # noqa: ANN401
    """An outage is not an absence: a failed probe answers the lookup-failed error, not the no-match reply."""
    w = world([PRIYA], readable={"u-p": 0})
    w.probe.side_effect = PermissionVerificationUnavailableError()
    clauses, answer = await people_clauses_or_answer(w.state(), [{"person": "Priya", "roles": ["author"]}])
    assert clauses is None
    assert json.loads(answer or "") == {"status": "error", "message": LOOKUP_FAILED_MSG, "results": [], "result_count": 0}


async def test_answers_are_json_with_no_results(world: Any) -> None:  # noqa: ANN401
    w = world([PRIYA, NAMESAKE], readable={"u-p": 0, "u-n": 0})
    _, ambiguous = await people_clauses_or_answer(w.state(), [{"person": "Priya Raman", "roles": ["author"]}])
    _, refused = await people_clauses_or_answer(w.state(), [{"person": "Priya", "roles": ["nope"]}])
    clauses, none = await people_clauses_or_answer(w.state(), [{"person": "me", "roles": ["author"]}])
    assert json.loads(ambiguous or "")["status"] == "success" and json.loads(ambiguous or "")["results"] == []
    assert json.loads(refused or "")["status"] == "error"
    assert none is None and clauses == [{"roles": ["author"], "self": True}]


def test_tool_clauses_are_anded_to_the_turns() -> None:
    turn = {"apps": ["a"], "people": [{"roles": ["author"], "emails": ["x@y.io"]}]}
    out = with_people_clauses(turn, [{"roles": ["assignee"], "self": True}])
    assert out["people"] == [{"roles": ["author"], "emails": ["x@y.io"]}, {"roles": ["assignee"], "self": True}]
    assert turn["people"] == [{"roles": ["author"], "emails": ["x@y.io"]}]
    assert with_people_clauses(turn, None) is turn
    assert with_people_clauses({"apps": []}, [{"roles": ["author"], "ids": ["u"]}])["people"] == [
        {"roles": ["author"], "ids": ["u"]},
    ]


async def test_a_timed_out_lookup_is_an_error_not_no_match(world: Any) -> None:  # noqa: ANN401
    """R1-1: a check that runs out of time fails closed, as an error; it is never read as "nobody readable"."""
    w = world([PRIYA], readable={"u-p": 0})
    w.probe.side_effect = TimeoutError()
    clauses, answer = await people_clauses_or_answer(w.state(), [{"person": "Priya", "roles": ["author"]}])
    assert clauses is None and json.loads(answer or "")["message"] == LOOKUP_FAILED_MSG


async def test_reader_scope_nothing_readable_is_no_match_and_unavailable_is_an_error(world: Any) -> None:  # noqa: ANN401
    w = world([PRIYA], readable={"u-p": 0})
    w.retrieval.allowed_scope.return_value = Scope(early={"status": "accessible_records_not_found"})
    out = await resolve_people_args(w.state(), [{"person": "Priya", "roles": ["author"]}])
    assert out.clauses is None and "people[0].person" in (out.reply or "")
    w.probe.assert_not_awaited()
    w.retrieval.allowed_scope.return_value = Scope(early={"status": "permission_check_unavailable"})
    clauses, answer = await people_clauses_or_answer(w.state(), [{"person": "Priya", "roles": ["author"]}])
    assert clauses is None and json.loads(answer or "")["status"] == "error"


async def test_the_scope_is_the_searchs_with_no_people_narrowing(world: Any) -> None:  # noqa: ANN401
    """The probe reads the map the search with people reads: the turn's scope, record-level (``people: []``), for the
    reader, the caller and the token user."""
    w = world([PRIYA], readable={"u-p": 0})
    state = w.state(filters={"apps": ["app-1"], "people": [{"roles": ["author"], "self": True}]})
    await resolve_people_args(state, [{"person": "Priya", "roles": ["author"]}])
    args, kwargs = w.retrieval.allowed_scope.await_args
    assert args[0] == "user-1" and args[1] == "org-1"
    assert args[2]["people"] == [] and list(args[2]["apps"]) == ["app-1"]
    assert kwargs == {"caller_user_id": None, "people_self_user_id": "user-1"}


async def test_the_label_comes_only_from_nodes_with_a_readable_record(world: Any) -> None:  # noqa: ANN401
    """R1-3: two nodes share an email; only one is linked to a readable record. The label never shows the other
    node's name, which exists only through an unreadable record."""
    smith = {"id": "u-s", "fullName": "Alex Smith", "email": "alex@x.io"}
    codename = {"id": "p-c", "fullName": "Alex Codename", "email": "alex@x.io"}
    brown = {"id": "u-b", "fullName": "Alex Brown", "email": "brown@x.io"}
    w = world([smith, brown], [codename], readable={"u-s": 0, "u-b": 0})
    out = await resolve_people_args(w.state(), [{"person": "Alex", "roles": ["author"]}])
    assert out.reply is not None and "Alex Smith (alex@x.io)" in out.reply and "Alex Brown" in out.reply
    assert "Codename" not in out.reply
    lean = world([smith, brown], readable={"u-s": 0, "u-b": 0})
    assert out == await resolve_people_args(lean.state(), [{"person": "Alex", "roles": ["author"]}])
    # The clause holds only the readable node: the search widens it to the same email itself.
    single = await resolve_people_args(w.state(), [{"person": "alex@x.io", "roles": ["author"]}])
    assert single.clauses == [{"roles": ["author"], "ids": ["u-s"]}]


async def test_names_known_only_through_unreadable_records_never_push_a_readable_one_out(world: Any) -> None:  # noqa: ANN401
    """R1-5: 3300 people named "Priya A..." with nothing readable do not hide or crowd out the one readable Priya, and no
    ceiling refuses the name: the lookup starts at the readable records and matches the name only among their people."""
    hidden = [{"id": f"p-{n:04d}", "fullName": f"Priya A{n:04d}", "email": f"a{n}@hidden.io"} for n in range(3300)]
    readable = {"id": "p-r", "fullName": "Priya Raman", "email": "priya@x.io"}
    w = world([], [*hidden, readable], readable={"p-r": 0})
    out = await resolve_people_args(w.state(), [{"person": "Priya", "roles": ["author"]}])
    assert out.reply is None and out.clauses == [{"roles": ["author"], "ids": ["p-r"]}]
    assert w.probe.await_count == 1 and w.probe.await_args.args[1] == "priya"
    lean = world([], [readable], readable={"p-r": 0})
    assert out == await resolve_people_args(lean.state(), [{"person": "Priya", "roles": ["author"]}])


async def test_exact_or_prefix_is_decided_among_readable_people_only(world: Any) -> None:  # noqa: ANN401
    """An exact namesake known only through unreadable records must not turn a readable prefix match into no match."""
    exact_hidden = {"id": "p-h", "fullName": "Pri", "email": "pri@hidden.io"}
    prefix_readable = {"id": "p-r", "fullName": "Priya Raman", "email": "priya@x.io"}
    full = world([], [exact_hidden, prefix_readable], readable={"p-r": 0})
    lean = world([], [prefix_readable], readable={"p-r": 0})
    entry = [{"person": "Pri", "roles": ["author"]}]
    assert await resolve_people_args(full.state(), entry) == await resolve_people_args(lean.state(), entry)
    assert (await resolve_people_args(full.state(), entry)).clauses == [{"roles": ["author"], "ids": ["p-r"]}]


async def test_every_readable_user_of_a_matched_email_is_kept(world: Any) -> None:  # noqa: ANN401
    """A user found by name brings every readable user of the same email, also one whose name and email lack the words
    asked for (a second account, found by a second read); a same-email user linked to nothing readable stays out."""
    named = {"id": "u-1", "fullName": "Asha Raman", "email": "ar@x.io"}
    second = {"id": "u-2", "fullName": "R", "email": "AR@x.io"}
    hidden = {"id": "u-3", "fullName": "Q", "email": "ar@x.io"}
    w = world([named, second, hidden], readable={"u-1": 0, "u-2": 0})
    out = await resolve_people_args(w.state(), [{"person": "Asha Raman", "roles": ["author"]}])
    assert out.reply is None and out.clauses == [{"roles": ["author"], "ids": ["u-1", "u-2"]}]
    assert [c.args[1] for c in w.probe.await_args_list] == ["asha", "ar@x.io"]


@pytest.mark.parametrize("bound", ["publications_off", "caller_check_fails", "caller_is_the_reader"])
async def test_on_a_callers_behalf_the_lookup_is_bounded_by_the_caller_as_the_search_is(world: Any, bound: str) -> None:  # noqa: ANN401
    """For the person lookup: with publications off the people search is bounded by the caller's own check, so
    the lookup is too. A person known only through a record the caller cannot read is never named; a failed caller
    check is an error, never "no one"; with no other caller nothing more is asked."""
    w = world([PRIYA], readable={"u-p": 0})
    w.retrieval.allowed_scope.return_value = Scope(checked={"vr-1": "r-1"}, publication_scope=None)
    if bound == "caller_check_fails":
        w.retrieval._within_caller_access = AsyncMock(side_effect=RuntimeError("store down"))
    else:
        w.retrieval._within_caller_access = AsyncMock(return_value={})
    caller = "user-1" if bound == "caller_is_the_reader" else "u-caller"
    state = w.state(user_info={"userId": "user-1", "orgId": "org-1", "callerUserId": caller})
    if bound == "caller_check_fails":
        with pytest.raises(PermissionVerificationUnavailableError):
            await resolve_people_args(state, [{"person": "Priya", "roles": ["author"]}])
        return
    if bound == "caller_is_the_reader":
        args = await resolve_people_args(state, [{"person": "Priya", "roles": ["author"]}])
        assert args.clauses and args.clauses[0]["ids"] == ["u-p"]
        w.retrieval._within_caller_access.assert_not_awaited()
        return
    out = await resolve_people_args(state, [{"person": "Priya", "roles": ["author"]}])
    assert out.clauses is None and out.reply and "Priya" not in out.reply
    w.probe.assert_not_awaited()
    kw = w.retrieval._within_caller_access.await_args
    assert kw.args == ({"vr-1": "r-1"}, "u-caller", "org-1") and kw.kwargs == {"record_exact": True}


async def test_with_emails_hidden_the_choice_prints_no_address(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """docs/record-query.md, "Person labels": with HIDE_EMAIL a member is named without their email, and the reply does
    not ask for one, since a member's email is then no match key."""
    monkeypatch.setenv("HIDE_EMAIL", "true")
    smith = {"id": "u-s", "fullName": "Alex Smith", "email": "alex@x.io"}
    brown = {"id": "u-b", "fullName": "Alex Brown", "email": "brown@x.io"}
    w = world([smith, brown], readable={"u-s": 0, "u-b": 0})
    out = await resolve_people_args(w.state(), [{"person": "Alex", "roles": ["author"]}])
    assert out.reply is not None and "- Alex Smith\n" in out.reply + "\n" and "- Alex Brown" in out.reply
    assert "@" not in out.reply and "with the email" not in out.reply
