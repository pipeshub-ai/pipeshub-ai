"""What earlier versions stored of uploads of other repositories goes, once (``upload_repair``).

They read every upload the connected account can open: files as records of their own, images as part of the text of an
issue or a pull request. ``earlier_version`` is that code; each test stores with it and goes on with this version.
"""

import contextlib
import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.github_teams import upload_repair
from app.connectors.sources.github_teams.comments import CommentsHelper
from app.connectors.sources.github_teams.upload_repair import UploadRepair
from tests.integration.github_teams.helpers import fail
from tests.integration.github_teams.sim.model import (
    STORAGE_HOSTS,
    Review,
    ReviewComment,
    next_id,
)

BOTH_TRASH_MODES = True
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100

pytestmark = [
    pytest.mark.integration, pytest.mark.timeout(300), pytest.mark.behaviour(attachment_token_accepted=True),
]


@contextlib.contextmanager
def earlier_version() -> Iterator[None]:
    async def nothing(*_: object) -> bool:
        return True

    with pytest.MonkeyPatch.context() as m:
        m.setattr(CommentsHelper, "_own_uploads_only", lambda *_: None)
        m.setattr(UploadRepair, "check_files", nothing)
        m.setattr(UploadRepair, "read_texts_again", nothing)
        yield


@dataclass
class Files:
    """External ids of the linked files, by where they were uploaded, and the records an earlier version stored."""

    foreign: list[str]
    own: list[str]
    before: dict[str, dict[str, Any]]


async def _stored_by_an_earlier_version(world, org) -> Files:
    """An issue, a comment and a pull request that each link a file of this repository and one of another private one."""
    gh, repo = world.gh, org["repo"]
    papers = gh.add_repo(org["org"], "board-papers")
    if bot := org.get("bot"):
        papers.collaborators[bot.id] = "read"
    links = [(gh.upload(papers, f"secret{i}.txt", f"secret {i}".encode()), gh.upload(repo, f"own{i}.txt", f"own {i}".encode()))
             for i in range(3)]
    bodies = [f"[secret{i}.txt]({theirs}) and [own{i}.txt]({ours})" for i, (theirs, ours) in enumerate(links)]
    issue, talk = gh.add_issue(repo, "Links", body=bodies[0]), gh.add_issue(repo, "Talk")
    gh.comment(talk, bodies[1])
    pull = gh.add_pull(repo, "Change", body=bodies[2])
    parents = [f"{repo.id}/issues/{issue.number}", f"{repo.id}/issues/{talk.number}", f"{repo.id}/pull/{pull.number}"]
    with earlier_version():
        await world.sync()
        await world.sync()
    files = Files([f"{theirs}#{p}" for (theirs, _), p in zip(links, parents)],
                  [f"{ours}#{p}" for (_, ours), p in zip(links, parents)], await world.live_docs())
    assert {files.before[k]["indexingStatus"] for k in files.foreign + files.own} == {"COMPLETED"}
    assert set(files.foreign) <= await world.visible_to("alice@acme.com") and not gh.can_read(org["alice"], papers)
    return files


def _asked_again(world, since: int) -> list[str]:
    return [m["payload"]["recordId"] for _, m in world.producer.history[since:]
            if isinstance(m, dict) and m.get("eventType") == "reindexRecord"]


def _web_requests(world) -> int:
    return len([c for c in world.gh.calls if c.host == "github.com"])


async def _assert_healed(world, files: Files) -> None:
    """No content of a foreign file is left, its link still has a record, and the own files are open."""
    dropped = {m["payload"].get("virtualRecordId") for m in world.deleted_records()}
    now = await world.live_docs()
    for key in files.foreign:
        assert files.before[key]["virtualRecordId"] in dropped, f"the index keeps the text of {key}"
        assert not now[key].get("virtualRecordId") and now[key]["indexingStatus"] != "COMPLETED", now[key]
        with pytest.raises((HTTPException, httpx.HTTPStatusError)) as refused:  # the latter: GitHub itself does not find it
            await world.stream(key)
        assert getattr(refused.value, "response", refused.value).status_code == 404
    for key in files.own:
        assert now[key].get("virtualRecordId") and now[key]["indexingStatus"] == "COMPLETED", now[key]
        assert (await world.stream(key)).startswith(b"own ")


@pytest.mark.parametrize("full", [False, True], ids=["normal sync", "full sync"])
async def test_a_stored_file_of_another_repository_goes_with_its_content(world, org, full) -> None:
    files = await _stored_by_an_earlier_version(world, org)
    since = len(world.producer.history)
    await world.sync(full=full)
    await _assert_healed(world, files)
    now = await world.live_docs()
    assert [now[k]["id"] for k in files.own] == [files.before[k]["id"] for k in files.own]
    # What links a deleted file is read again: the issue, the issue with the comment and the pull request, each once.
    parents = [files.before[k.split("#")[1]]["id"] for k in files.foreign]
    assert sorted(_asked_again(world, since)) == sorted(parents)

    # Once: neither a normal nor a full sync asks about stored files or reads anything again.
    asked, since = _web_requests(world), len(world.producer.history)
    await world.sync(index=False)
    await world.sync(full=True, index=False)
    assert _web_requests(world) == asked and not _asked_again(world, since)


async def _unlink(world, org) -> None:
    for item in (*org["repo"].issues.values(), *org["repo"].pulls.values()):
        org.setdefault("texts", []).append((item, item.body, [(c, c.body) for c in item.comments]))
        world.gh.edit_issue(item, body="No links")
        for c in item.comments:
            world.gh.edit_comment(item, c, "No links")


async def _link_again(world, org) -> None:
    for item, body, comments in org["texts"]:
        world.gh.edit_issue(item, body=body)
        for c, text in comments:
            world.gh.edit_comment(item, c, text)


async def _leave_the_filter(world, org) -> None:
    org["other"] = world.gh.add_repo(org["org"], "other", files={"README.md": "# other\n"})
    world.select([org["other"]])


async def _enter_the_filter(world, org) -> None:
    world.select([org["repo"]])


async def _switch_off(world, org) -> None:
    org["repo"].has_issues = org["repo"].has_pull_requests = False


async def _switch_on(world, org) -> None:
    org["repo"].has_issues = org["repo"].has_pull_requests = True


@pytest.mark.parametrize(("away", "back"), [
    (_unlink, _link_again), (_leave_the_filter, _enter_the_filter), (_switch_off, _switch_on),
], ids=["the link", "the repository", "issues and pull requests"])
async def test_a_file_of_another_repository_does_not_come_back_with_its_content(world, org, away, back) -> None:
    """Away before the update, its record is in the trash (with the trash on), content and all. A record that comes
    back is read again, and search answers from its old content for as long as GitHub refuses the new read."""
    files = await _stored_by_an_earlier_version(world, org)
    with earlier_version():
        await away(world, org)
        await world.sync()
    assert not set(files.foreign) & set(await world.live_docs())
    await world.sync()
    await back(world, org)
    await world.sync()
    await world.sync()
    await _assert_healed(world, files)


async def test_a_file_goes_from_a_repository_that_is_public_by_now(world, org) -> None:
    """What counts is where a file was uploaded. In a public repository the leak is open to every linked account."""
    files = await _stored_by_an_earlier_version(world, org)
    org["repo"].visibility = "public"
    with earlier_version():
        await world.sync()
    assert set(files.foreign) <= await world.visible_to("bob@acme.com")
    await world.sync()
    await _assert_healed(world, files)


async def test_a_file_goes_from_a_repository_that_cannot_be_synced(world, org) -> None:
    """The connected account lost push access: GitHub no longer lists the readers, and the repository is skipped."""
    gh, repo = world.gh, org["repo"]
    org["bot"] = bot = gh.add_user("bot", "bot@acme.com")
    org["org"].members[bot.id] = "member"
    repo.collaborators[bot.id] = "write"
    gh.set_sync_account(bot)
    world.configure([repo])
    files = await _stored_by_an_earlier_version(world, org)
    repo.collaborators[bot.id] = "read"
    await world.sync(expect_error=True)
    await _assert_healed(world, files)


@pytest.mark.parametrize("status", [429, 500, 502, 403, 404])
async def test_no_stored_file_goes_while_github_gives_no_clear_answer(world, org, status) -> None:
    """Nor when it finds none for an hour, the read after the sync included."""
    files = await _stored_by_an_earlier_version(world, org)
    fault = fail(world, "github.com/user-attachments/files", status)
    await world.sync()
    now = await world.live_docs()
    assert {now[k]["indexingStatus"] for k in files.foreign + files.own} == {"COMPLETED"}
    world.gh.faults.remove(fault)
    await world.sync()
    await _assert_healed(world, files)
    now = await world.live_docs()
    assert [now[k]["id"] for k in files.own] == [files.before[k]["id"] for k in files.own]


async def test_a_file_github_does_not_find_goes_when_two_syncs_say_so(world, org) -> None:
    """Another repository's file that the connected account can no longer open: GitHub does not say whose it was."""
    files = await _stored_by_an_earlier_version(world, org)
    lost = files.foreign[0].split("#")[0]
    del world.gh.uploads[lost]
    await world.sync(index=False)
    assert (await world.live_docs())[files.foreign[0]]["indexingStatus"] == "COMPLETED"
    await world.sync()
    await _assert_healed(world, files)


@pytest.mark.parametrize("status", [404, 503])
async def test_the_storage_has_no_say_in_whose_a_file_is(world, org, status) -> None:
    """Its 404 is not GitHub's: taken for "another repository's", it deleted the own files."""
    files = await _stored_by_an_earlier_version(world, org)
    fault = fail(world, STORAGE_HOSTS[0], status)
    await world.sync()
    world.gh.faults.remove(fault)
    await _assert_healed(world, files)
    now = await world.live_docs()
    assert [now[k]["id"] for k in files.own] == [files.before[k]["id"] for k in files.own]


async def test_github_is_not_asked_on_and_on_while_it_does_not_answer(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    urls = [gh.upload(repo, f"own{i}.txt", b"own") for i in range(60)]
    gh.add_issue(repo, "Links", body=" ".join(f"[own.txt]({u})" for u in urls))
    with earlier_version():
        await world.sync()
    fault, asked = fail(world, "github.com/user-attachments/files", 502), _web_requests(world)
    await world.sync(index=False)
    tried = {c.path for c in gh.calls[-(_web_requests(world) - asked):] if c.host == "github.com"}
    assert 0 < len(tried) <= 24, f"{len(tried)} files were asked for"
    gh.faults.remove(fault)
    await world.sync(index=False)
    assert len([k for k, d in (await world.live_docs()).items() if k.startswith("https://") and d.get("virtualRecordId")]) == 60


# ------------------------------------------------------------------ images


def _text(world, doc: dict[str, Any]) -> str:
    return json.dumps(world.stored[doc["virtualRecordId"]])


async def test_the_texts_that_hold_an_image_are_read_again(world, org) -> None:
    """Whose an image is GitHub does not say. The texts an earlier version put one into are read once more, wherever
    in them it stands; an image that is open to everybody stays."""
    gh, repo = world.gh, org["repo"]
    papers, pub = gh.add_repo(org["org"], "board-papers"), gh.add_repo(org["org"], "pub", visibility="public")
    theirs, ours, public = (gh.upload(r, "shot.png", PNG, image=True) for r in (papers, repo, pub))
    alone = gh.add_issue(repo, "Only an image", body=f"![the deal]({theirs})")
    talk = gh.add_issue(repo, "Talk")
    gh.comment(talk, f"![pay by team]({theirs})")
    now = gh.clock.now()
    pull, review = gh.add_pull(repo, "Change"), gh.add_pull(repo, "Another")
    pull.review_comments.append(ReviewComment(next_id(), f"![line]({ours})", org["alice"], "pr.txt", 1, None, now, now))
    review.reviews.append(Review(next_id(), f"![seen]({theirs})", org["alice"], "COMMENTED", now))
    shown = gh.add_issue(repo, "Logo", body=f"![the logo]({public})")
    plain = gh.add_issue(repo, "Plain", body="No image")
    with earlier_version():
        await world.sync()
    before = await world.live_docs()
    held = {f"{repo.id}/issues/{i.number}" for i in (alone, talk, shown)} | {f"{repo.id}/pull/{p.number}" for p in (pull, review)}
    assert {k for k, d in before.items() if d["recordType"] in ("TICKET", "PULL_REQUEST") and "base64" in _text(world, d)} == held

    since, calls = len(world.producer.history), len(gh.calls)
    await world.sync()
    docs = await world.live_docs()
    assert {k for k in held if "base64" in _text(world, docs[k])} == {f"{repo.id}/issues/{shown.number}"}
    assert "the deal" in _text(world, docs[f"{repo.id}/issues/{alone.number}"])
    assert sorted(_asked_again(world, since)) == sorted(before[k]["id"] for k in held)
    assert not [c for c in gh.calls[calls:] if c.path.endswith(f"/issues/{plain.number}")], "a text without an image was read"

    # Once, however often it is synced: the open image is still in its text.
    since = len(world.producer.history)
    for full in (False, True, False):
        await world.sync(full=full)
    assert not _asked_again(world, since)


async def _with_images(world, org, count: int) -> list[str]:
    gh, repo = world.gh, org["repo"]
    papers = gh.add_repo(org["org"], "board-papers")
    image = gh.upload(papers, "shot.png", PNG, image=True)
    keys = [f"{repo.id}/issues/{gh.add_issue(repo, f'Issue {i}', body=f'![shot]({image})').number}" for i in range(count)]
    with earlier_version():
        await world.sync()
    return keys


async def _left(world, keys: list[str]) -> list[str]:
    docs = await world.live_docs()
    return [k for k in keys if "base64" in _text(world, docs[k])]


async def test_the_texts_are_read_again_a_part_with_each_sync(world, org, monkeypatch) -> None:
    monkeypatch.setattr(upload_repair, "_REQUESTS_AT_MOST", 4)  # two issues
    monkeypatch.setattr(upload_repair, "_TEXTS_PAGE", 1)
    keys = await _with_images(world, org, 5)
    left = [len(await _left(world, keys))]
    for _ in range(4):
        since = len(world.producer.history)
        await world.sync()
        assert len(_asked_again(world, since)) <= 2
        left.append(len(await _left(world, keys)))
    assert left == [5, 3, 1, 0, 0]


@contextlib.contextmanager
def _no_answer_where_the_texts_are_stored(world) -> Iterator[None]:
    """As each store has it: nothing for a read that fails, or the error with ``raise_on_error``."""
    graph, mapping = world.connector.data_store_provider.graph_provider, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value

    def failing(real: Callable[..., Awaitable[Any]], nothing: object) -> Callable[..., Awaitable[Any]]:
        async def run(*args: object, raise_on_error: bool = False, **kwargs: object) -> object:
            if mapping not in (*args, *kwargs.values()):
                return await real(*args, raise_on_error=raise_on_error, **kwargs)
            if raise_on_error:
                raise ConnectionError("no answer")
            return nothing

        return run

    with pytest.MonkeyPatch.context() as m:
        for name, nothing in (("get_document", None), ("get_nodes_by_filters", []), ("get_nodes_by_field_in", [])):
            m.setattr(graph, name, failing(getattr(graph, name), nothing))
        yield


async def test_no_image_stays_because_the_graph_did_not_answer(world, org) -> None:
    """For one sync nothing says where the texts are stored. That is not "no text stored"."""
    keys = await _with_images(world, org, 2)
    since = len(world.producer.history)
    with _no_answer_where_the_texts_are_stored(world):
        await world.sync()
    assert await _left(world, keys) == keys and not _asked_again(world, since)
    await world.sync()
    assert not await _left(world, keys)


async def test_a_text_that_could_not_be_read_is_asked_for_again(world, org) -> None:
    """Until it is read, search answers from its old text."""
    keys = await _with_images(world, org, 2)
    before = await world.live_docs()
    fault, since = fail(world, f"/issues/{keys[0].rsplit('/', 1)[-1]}", 502), len(world.producer.history)
    await world.sync()
    assert await _left(world, keys) == [keys[0]]
    # What the indexing service writes when it gives up on a record.
    await world.graph.update_node(before[keys[0]]["id"], "records", {"indexingStatus": "FAILED"})
    world.gh.faults.remove(fault)
    await world.sync()
    assert not await _left(world, keys)
    assert sorted(_asked_again(world, since)) == sorted([before[keys[0]]["id"]] * 2 + [before[keys[1]]["id"]])


@pytest.mark.parametrize(("away", "back"), [
    (_leave_the_filter, _enter_the_filter), (_switch_off, _switch_on),
], ids=["the repository", "issues and pull requests"])
async def test_a_text_does_not_come_back_with_an_image(world, org, away, back) -> None:
    """Out of the filter, or with its issues off, at the update. A text that comes back is read again; here GitHub fails
    just then, and search would go on answering from the old one."""
    keys = await _with_images(world, org, 2)
    before = await world.live_docs()
    with earlier_version():
        await away(world, org)
        await world.sync()
    await world.sync()
    await back(world, org)
    await world.sync(index=False)
    fault = fail(world, f"api.github.com/repos/{org['repo'].full_name}/issues/{keys[0].rsplit('/', 1)[-1]}", 502)
    await world.index()
    world.gh.faults.remove(fault)
    assert world.index_failures, "the read did not fail"
    now = await world.live_docs()
    if now[keys[0]].get("virtualRecordId"):  # with nothing stored, as after a deletion for good, there is nothing to answer from
        await world.graph.update_node(now[keys[0]]["id"], "records", {"indexingStatus": "FAILED"})
    for _ in range(2):
        await world.sync()
    now = await world.live_docs()
    old = [before[k]["virtualRecordId"] for k in keys]
    assert not [k for k in keys if now[k].get("virtualRecordId") and "base64" in _text(world, now[k])]
    assert all(now[k].get("virtualRecordId") or v in {m["payload"].get("virtualRecordId") for m in world.deleted_records()}
               for k, v in zip(keys, old)), "the index keeps an old text that nothing replaced"


async def test_a_text_that_still_waits_is_not_asked_for_twice(world, org) -> None:
    keys = await _with_images(world, org, 2)
    since = len(world.producer.history)
    for _ in range(3):
        await world.sync(index=False)
    assert len(_asked_again(world, since)) == 2 == len(await _left(world, keys))
    await world.sync()
    assert not await _left(world, keys)
