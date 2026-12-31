"""The checks themselves: a stand-in that gives something away must be noticed, or the live run proves nothing."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import evidence
import pytest
from answers import BY_PASSAGE, DEEP, QUICK, Seen
from orgs import NotOurOrg, check_ours, open_org, save
from people import Reply, ServerTrouble
from published import Drift
from standin import Standin, Stop

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from world import Install, World


def two_entries(world: World) -> None:
    folder = world.crm.folder("Acme", only=("dana",))
    closed = world.crm.folder("Legal", folder, only=("dana",))
    world.crm.entry("note", "Plan", folder)
    world.crm.entry("file", "Contract", closed)
    world.push.everything()


@pytest.mark.parametrize("way", ["search", "open", "chat", "mcp", "browse", "hint"])
def test_a_leak_is_noticed_wherever_it_is(way: str, world: World, standin: Standin) -> None:
    two_entries(world)
    world.answers.compare(deep=True)
    standin.leak = {way}
    with pytest.raises(AssertionError, match="LEAK|may not read"):
        world.answers.compare(deep=True)


@pytest.mark.parametrize("scenario", ["counts", "other org", "never sent"])
def test_the_group_scenarios_work_where_groups_are_taken(scenario: str, world: World, install: Install, standin: Standin) -> None:
    import test_live_10_groups as groups
    standin.groups_offered = True
    if scenario == "counts":
        groups.test_a_group_counts_for_its_members_or_is_refused(world)
    elif scenario == "other org":
        groups.test_the_same_group_id_in_another_org_gives_nothing(world, install)
    else:
        groups.test_an_item_shared_that_way_is_refused_and_nobody_reads_it(
            {"type": "group", "id": "never-sent"}, "groups_not_supported", world)


@pytest.mark.parametrize(("fault", "scenario", "says"), [
    ("stale", "counts", "LEAK"),  # a removed member stays in the group
    ("group id", "other org", "LEAK|may not read"),  # one group for both orgs
    ("nobody is in it", "counts", "should find"),
    ("odd answer", "counts", "does not say whether it takes groups"),
])
def test_a_wrong_group_answer_is_noticed(fault: str, scenario: str, says: str, world: World, install: Install, standin: Standin,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    import test_live_10_groups as groups
    standin.groups_offered = True
    world.answers.index_seconds = 0.5
    if fault == "nobody is in it":
        monkeypatch.setattr(standin, "in_group", lambda *_: False)
    elif fault == "odd answer":
        monkeypatch.setattr(world.source.client, "about", lambda: {"capabilities": {"groups": "yes"}})
    else:
        standin.leak = {fault}
    with pytest.raises(AssertionError, match=says):
        if scenario == "counts":
            groups.test_a_group_counts_for_its_members_or_is_refused(world)
        else:
            groups.test_the_same_group_id_in_another_org_gives_nothing(world, install)


def test_the_random_run_that_brought_a_reply_back_after_its_parent_moved(install: Install, world: World, standin: Standin,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from test_live_random import test_random_changes
    options = {"--random-minutes": 0, "--seed": 686906793, "--files-as-notes": False}
    test_random_changes(install, world, SimpleNamespace(getoption=options.get), monkeypatch)


def test_a_leak_in_a_try_that_was_asked_again_is_noticed(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana", "bob"))
    hidden = world.crm.entry("note", "Salaries", only=("dana",))
    world.push.entries(note, hidden)
    replies = iter([Reply(200, hidden.word), Reply(200, note.code)])
    with pytest.raises(AssertionError, match="LEAK"):
        world.answers.finds("bob", note, {"chat": lambda *_: Seen(next(replies), ())})


def test_a_leak_between_two_orgs_is_noticed(world: World, install: Install, standin: Standin) -> None:
    from test_live_15_two_orgs import nothing_crosses, twins
    other = twins(world, install)
    nothing_crosses(world, other)
    standin.leak = {"other org"}
    with pytest.raises(AssertionError, match="LEAK|may not read"):
        nothing_crosses(world, other)


def test_the_sub_folder_scenario_works_where_all_is_refused(world: World, standin: Standin) -> None:
    from test_live_16_sub_folder_access import made, only_if_offered
    standin.combine_all = False
    things = made(world)
    only_if_offered(world, things)
    assert {"item: all", "sub: all", "item in sub: all", "reply: all"}.isdisjoint(things)
    world.answers.compare(deep=True)


def test_the_others_work_where_all_is_refused(world: World, standin: Standin) -> None:
    from test_live_04_access_taken_away import (
        test_an_item_becomes_restricted as restricted,
    )
    from test_live_08_wrong_data import (
        test_who_else_may_read_is_never_assumed as never_assumed,
    )
    from test_live_13_folders_change import acme_folders, test_both_needed_narrows
    standin.combine_all = False
    restricted(world)
    never_assumed("note", world)
    acme_folders(world)
    world.push.everything()
    test_both_needed_narrows(world, {f.title.split()[0].lower(): f for f in world.crm.folders.values()})


def test_access_that_stays_after_it_was_taken_away_is_noticed(world: World, standin: Standin) -> None:
    note = world.crm.entry("note", "Plan", only=("dana", "bob"))
    world.push.entries(note)
    world.answers.compare()
    standin.leak = {"stale"}
    world.crm.share(note, only=("dana",))
    world.push.sharing(note)
    with pytest.raises(AssertionError, match="LEAK"):
        world.answers.compare()


def test_a_list_that_should_narrow_but_does_not_is_noticed(world: World, standin: Standin) -> None:
    folder = world.crm.folder("Acme", only=("dana", "omar"))
    world.crm.entry("note", "Plan", folder, also=("dana", "bob"), both=True)
    world.push.everything()
    world.answers.compare()
    standin.leak = {"inherit"}
    with pytest.raises(AssertionError, match="LEAK"):
        world.answers.compare()


def test_old_text_that_stays_is_noticed(world: World, standin: Standin) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.answers.compare()
    standin.leak = {"old"}
    old = world.crm.rewrite(note)
    world.push.entries(note)
    with pytest.raises(AssertionError, match="still shows the old text"):
        world.answers.old_words_are_gone(old, note)


def test_a_hit_without_the_text_is_no_find(world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch) -> None:
    """The right record with its title, link and id, and a passage that lacks the words asked for."""
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.answers.compare(deep=True)
    standin.leak = {"no text"}
    world.answers.index_seconds = 0.3
    with pytest.raises(AssertionError, match="dana should find Plan .* by now"):
        world.answers.learn("dana", note)
    monkeypatch.setattr(world.answers, "learn", lambda *_: "")  # past the wait, each way by itself
    for how in BY_PASSAGE:
        with pytest.raises(AssertionError, match=f"dana should find Plan .* by {how}"):
            world.answers.finds("dana", note, {how: {**QUICK, **DEEP}[how]})


def test_an_item_shown_by_its_title_alone_must_be_a_problem(world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch) -> None:
    import test_live_22_not_indexed as case
    monkeypatch.setitem(case.CANNOT_BE_READ, "a note", {})
    case.test_what_is_not_searchable_is_in_the_list_of_problems(world, "a note")  # found by its text
    standin.leak = {"no text"}
    with pytest.raises(AssertionError, match="a note: COMPLETED, None, and the list of problems is"):
        case.test_what_is_not_searchable_is_in_the_list_of_problems(world, "a note")


def test_old_text_that_nobody_saw_is_not_gone(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    old = world.crm.rewrite(note)
    world.push.entries(note)
    with pytest.raises(AssertionError, match="was never found as it was before"):
        world.answers.old_words_are_gone(old, note)


def test_something_missing_is_noticed(world: World) -> None:
    pushed = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(pushed)
    world.crm.entry("note", "Never pushed", only=("dana",))
    world.answers.index_seconds = 0.3
    with pytest.raises(AssertionError, match="dana should find Never pushed"):
        world.answers.compare()


def test_a_failing_server_is_not_no_access(world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("people.time.sleep", lambda _s: None)

    def broken(*_: object) -> None:
        raise Stop(503, None, "down")
    monkeypatch.setattr(standin, "search", broken)
    note = world.crm.entry("note", "Plan", only=("dana",))
    with pytest.raises(ServerTrouble):
        world.answers.finds_nothing("bob", note)


# The published description


def test_every_example_of_the_description_keeps_to_it(install: Install) -> None:
    published, count = install.published, 0
    for path, methods in published.paths.items():
        for method, route in methods.items():
            if method == "parameters":
                continue
            asked = ((route.get("requestBody") or {}).get("content") or {}).get("application/json") or {}
            for name, example in asked.get("examples", {}).items():
                assert not published.errors(asked["schema"], example["value"], "ask"), f"{path} {name}"
                count += 1
            for status, response in route["responses"].items():
                shared = published.components["responses"].get(response.get("$ref", "").rsplit("/", 1)[-1])
                for example in (shared or response).get("content", {}).get("application/json", {}).get("examples", {}).values():
                    published.check(method, path, int(status), example["value"])
                    count += 1
    assert count > 50


@pytest.mark.parametrize("spoil", [
    lambda a: a["results"][0].pop("index"),
    lambda a: a["results"][0].update(record_id="x"),
    lambda a: a["results"][0].update(content="saved"),
    lambda a: a["results"][0].update(content="stale"),
    lambda a: a.update(failed=1),
    lambda a: a["results"][0].update(error={"code": "container_not_found", "message": "x", "retryable": True, "retryAfterSeconds": 1}) or a.update(failed=1),
    lambda a: a["results"][0].update(error={"code": "no_such_code", "message": "x", "retryable": False}) or a.update(failed=1),
], ids=["a field missing", "a field misnamed", "an unknown word", "stale without an error", "a wrong count", "waiting helps, it says", "an unknown code"])
def test_an_answer_that_is_not_as_described_is_noticed(spoil: Callable[[dict], object], world: World, standin: Standin,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    real = standin.batch

    def spoilt(*given: object) -> tuple[int, dict]:
        status, answer = real(*given)
        spoil(answer)
        return status, answer
    monkeypatch.setattr(standin, "batch", spoilt)
    with pytest.raises(Drift):
        world.push.entries(world.crm.entry("note", "Plan", only=("dana",)))
    assert standin.drift
    standin.drift.clear()


def test_a_push_that_is_not_as_described_is_refused(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exporter as it was before the description changed."""
    from source_app.export import NotSaved
    real = world.push.access
    monkeypatch.setattr(world.push, "access", lambda thing: {k: v for k, v in real(thing).items() if k != "combine"})
    with pytest.raises(NotSaved, match=r"access\.combine"):
        world.push.folders(world.crm.folder("Top", only=("dana",)), world.crm.folder("Acme", next(iter(world.crm.folders.values()))))


# The org is ours, or nothing is written


def test_an_org_made_by_somebody_else_is_refused(install: Install, standin: Standin, tmp_path: Path) -> None:
    kept = tmp_path / "org.json"
    save(install.first, kept)
    assert kept.stat().st_mode & 0o777 == 0o600
    assert open_org(kept, standin.address).org_id == install.first.org_id
    with pytest.raises(NotOurOrg):
        open_org(kept, "http://127.0.0.1:1")
    name = standin.orgs[install.first.org_id]["registeredName"]
    standin.orgs[install.first.org_id]["registeredName"] = "Real Company"
    try:
        with pytest.raises(NotOurOrg):
            check_ours(install.first)
    finally:
        standin.orgs[install.first.org_id]["registeredName"] = name


def test_a_session_in_another_org_writes_nothing(install: Install, standin: Standin, monkeypatch: pytest.MonkeyPatch) -> None:
    before = len(standin.sources)
    monkeypatch.setattr(install.first, "admin", install.second.admin)
    with pytest.raises(NotOurOrg):
        install.first.new_source("wrong place")
    assert len(standin.sources) == before


def test_passwords_are_not_saved_inside_a_repository(install: Install, tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: elsewhere")  # a worktree has a file there, not a folder
    kept = tmp_path / "deeper" / "org.json"
    kept.parent.mkdir()
    with pytest.raises(SystemExit, match="git"):
        save(install.first, kept)
    assert not kept.exists()


def test_the_evidence_holds_no_secret(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence, "_file", None)
    kept = evidence.start(str(tmp_path))
    world.push.entries(world.crm.entry("file", "Contract", only=("dana",)))
    world.org.invite("guest")
    world.org.people["guest"].search("anything at all")
    world.org.people.pop("guest")
    world.source.client.sign_in()
    text = kept.read_text()
    assert "/ingest/uploads" in text or "/uploads" in text
    secrets = [world.source.client._secret, *(t for t in world.install.standin.tokens)]  # type: ignore[union-attr]
    assert not [s for s in secrets if s in text]
    assert not re.search(r"signature=\w", text)
    assert "cref_" not in text


def test_a_file_that_failed_and_is_not_listed_is_noticed(world: World, standin: Standin) -> None:
    import test_live_22_not_indexed as not_indexed
    standin.leak = {"not listed"}
    with pytest.raises(AssertionError, match="the list of problems is"):
        not_indexed.test_what_is_not_searchable_is_in_the_list_of_problems(world, "a PDF with a password")


def test_an_agent_that_reads_as_its_creator_is_noticed(world: World, standin: Standin) -> None:
    import test_live_19_agents as agents
    note = agents.plan.__wrapped__(world)
    standin.leak = {"agent"}
    with pytest.raises(AssertionError, match="LEAK"):
        agents.test_a_shared_agent_answers_for_who_asks(world, note, [])


@pytest.mark.parametrize("how", ["removed", "switched off"])
def test_an_account_that_comes_back_with_its_old_access_is_noticed(world: World, standin: Standin, how: str) -> None:
    import test_live_20_accounts_back as back
    standin.leak = {"comes back"}
    name = next(back.mia.__wrapped__(world))
    with pytest.raises(AssertionError, match="may not read"):
        back.test_nothing_until_an_admin_confirms_and_the_source_sends_again(world, name, how)


@pytest.mark.parametrize("way", ["search", "mcp", "chat"])
def test_an_account_that_waits_and_finds_it_only_by_asking_is_noticed(world: World, standin: Standin, way: str) -> None:
    """The source still lists the person, so the check may not go by the source's own list."""
    import test_live_20_accounts_back as back
    name = next(back.mia.__wrapped__(world))
    note = world.crm.entry("note", "Welcome", only=(name, "dana"))
    world.push.everything()
    world.answers.finds(name, note)
    steps = back.goes_and_comes_back(world, name, "switched off")
    next(steps)
    world.answers.people[name] = next(steps)
    world.answers.finds_nothing(name, note, back.EVERY_WAY)
    standin.leak = {way}
    with pytest.raises(AssertionError, match="LEAK"):
        world.answers.finds_nothing(name, note, back.EVERY_WAY)


def test_a_hidden_name_in_the_search_by_name_is_noticed(world: World, standin: Standin) -> None:
    import test_live_21_names as by_name
    standin.leak = {"names"}
    with pytest.raises(AssertionError):
        by_name.test_names_are_shown_to_readers_only_and_to_nobody_after_a_delete(world)
    with pytest.raises(AssertionError, match="LEAK: .* search by name"):
        world.answers.no_hidden_names("bob")


@pytest.mark.parametrize(("broken", "noticed"), [("no text", "should find"), ("no browsing", "could not browse")])
def test_a_reader_that_gets_nothing_is_noticed(
    broken: str, noticed: str, world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A title alone is not the text, and a refused walk through the folders names no hidden folder either."""
    two_entries(world)
    world.answers.compare(deep=True)

    def refused(_user: object) -> None:
        raise Stop(400, None, "Bad request")

    real = standin.open

    def titles_only(parts: list[str], user: dict) -> tuple:
        status, body, headers = real(parts, user)
        return status, {**body, "content": body["name"]} if parts[-1] == "content" else body, headers

    if broken == "no text":  # search still finds by the words of the text; reading gives the title alone
        monkeypatch.setattr(standin, "open", titles_only)
    else:
        monkeypatch.setattr(standin, "browse", refused)
    with pytest.raises(AssertionError, match=noticed):
        world.answers.compare(deep=True)


@pytest.mark.parametrize("way", ["names", "browse"])
def test_a_name_shown_to_an_account_that_waits_is_noticed(world: World, standin: Standin, way: str) -> None:
    import test_live_20_accounts_back as back
    name = next(back.mia.__wrapped__(world))
    acme = world.crm.folder("Acme", only=(name, "omar"))
    note = world.crm.entry("note", "Handbook", acme)
    world.push.everything()
    steps = back.goes_and_comes_back(world, name, "switched off")
    next(steps)
    world.answers.people[name] = next(steps)
    world.answers.no_hidden_names(name, acme, note)
    standin.leak = {way}
    with pytest.raises(AssertionError, match="LEAK"):
        world.answers.no_hidden_names(name, acme, note)


@pytest.mark.parametrize(("route", "how"), [("lookup", "find by link"), ("mcp", "MCP search")])
def test_a_way_that_refuses_to_look_is_noticed(
    route: str, how: str, world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person who may not ask at all is not a person who finds nothing."""
    from answers import DEEP, QUICK
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    way = {how: {**QUICK, **DEEP}[how]}
    world.answers.finds_nothing("bob", note, way)
    real = standin.mcp

    def refused(*_: object) -> None:
        raise Stop(400, None, "Bad request")

    def tool_refuses(body: dict, user: dict) -> tuple:
        if body["method"] == "initialize":
            return real(body, user)
        return 200, {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": "Search failed (HTTP 400)"}]}}, {}

    monkeypatch.setattr(standin, route, tool_refuses if route == "mcp" else refused)
    with pytest.raises(AssertionError, match=f"bob could not ask by {how}"):
        world.answers.finds_nothing("bob", note, way)


def test_a_link_that_tells_that_something_exists_is_noticed(world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.answers.finds_nothing("bob", note)
    real, record = standin.open, world.answers.pushed[note.id]

    def tells(parts: list[str], user: dict) -> tuple:
        try:
            return real(parts, user)
        except Stop:
            raise Stop(404, None, "Not yours" if record in parts else "Record not found") from None

    monkeypatch.setattr(standin, "open", tells)
    with pytest.raises(AssertionError, match="for a link that never existed"):
        world.answers.finds_nothing("bob", note)


def test_an_old_text_that_cannot_be_read_is_not_gone(world: World, standin: Standin, monkeypatch: pytest.MonkeyPatch) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.answers.compare()
    old = world.crm.rewrite(note)
    world.push.entries(note)
    world.answers.old_words_are_gone(old, note)

    def refused(*_: object) -> None:
        raise Stop(404, None, "Record not found")

    monkeypatch.setattr(standin, "open", refused)
    with pytest.raises(AssertionError, match="could not read"):
        world.answers.old_words_are_gone(old, note)
