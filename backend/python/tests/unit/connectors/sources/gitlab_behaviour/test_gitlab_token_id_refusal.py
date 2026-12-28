"""A refused save of the token's GitLab account id.

- It is reported on every run until a save succeeds, also when the same connector object runs again.
- It blocks no other work: new issues are written, a confidential grant of a member who left is trimmed, and an
  assignee keeps access.
- The creator's id read at init is reported too when its save is refused, and the other id is still saved.
- A store that raises once on the compare-and-set is tried again and the write lands.
"""

from __future__ import annotations

import logging

import pytest
from gitlab_server_fake import REPORTER
from gitlab_world import ALICE, BOB, BOT, CAROL, WEB, build_acme

from app.connectors.sources.gitlab import token_ids
from app.connectors.sources.gitlab.connector import GitLabSyncIncompleteError
from app.connectors.sources.gitlab.token_ids import read_token_ids, remember_token_id

LOG = logging.getLogger(__name__)

TEXT = "could not remember the GitLab account the token signs in as"


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(token_ids.asyncio, "sleep", instant)


def grants(db, key: str) -> set[str]:
    return {str(p.email or f"group:{p.external_id}").lower() for p in db.record_permissions.get(key, [])}


def issue_key(iid: int) -> str:
    return str(WEB * 1000 + iid)


def refuse(harness, uid: int) -> object:
    real = harness.config.compare_and_set_config

    async def refused(path, expected, new) -> bool:
        return False if path.endswith(f"/{uid}") else await real(path, expected, new)

    harness.config.compare_and_set_config = refused
    return real


async def one_run(harness, connector=None) -> tuple[object, bool]:
    """Returns the connector and whether the run reported itself incomplete."""
    try:
        return await harness.sync(connector), False
    except GitLabSyncIncompleteError:
        return (connector or harness.connectors[-1]), True


@pytest.mark.parametrize("same_object", [pytest.param(True, id="same_connector"), pytest.param(False, id="new")])
async def test_a_refused_save_is_reported_every_run_until_one_succeeds(harness, gitlab, db, same_object) -> None:
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    real = refuse(harness, ALICE)
    connector = await harness.connector() if same_object else None
    for run in range(3):
        c, incomplete = await one_run(harness, connector)
        assert TEXT in c.sync_problems and incomplete, (run, c.sync_problems)
    harness.config.compare_and_set_config = real
    c, incomplete = await one_run(harness, connector)
    assert c.sync_problems == [] and not incomplete, c.sync_problems
    c, incomplete = await one_run(harness, connector)
    assert c.sync_problems == [] and not incomplete, c.sync_problems


async def test_a_refused_save_blocks_no_other_work(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.projects[WEB].members[BOB] = REPORTER
    gitlab.token_for(BOT)
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=CAROL, assignees=[BOB])
    gitlab.add_issue(WEB, 8, "Other", "2026-09-08T10:00:00Z", confidential=True, author=CAROL, assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    refuse(harness, BOT)  # for the whole probe
    c, incomplete = await one_run(harness)
    assert c.sync_problems == [TEXT] and incomplete, c.sync_problems
    assert {"carol@example.com", "bob@example.com"} <= grants(db, issue_key(7)), grants(db, issue_key(7))
    assert "alice@example.com" in grants(db, issue_key(8)), grants(db, issue_key(8))
    gitlab.add_issue(WEB, 91, "Written while refused", "2026-10-01T10:00:00Z", author=CAROL)
    gitlab.groups["acme"].members.pop(BOB, None)
    gitlab.projects[WEB].members.pop(BOB, None)
    for _ in range(3):
        c, incomplete = await one_run(harness)
        assert c.sync_problems == [TEXT] and incomplete, c.sync_problems
    assert issue_key(91) in db.records, sorted(db.records)
    assert not db.can_read("bob@example.com", issue_key(7)), grants(db, issue_key(7))
    assert "carol@example.com" in grants(db, issue_key(7)), grants(db, issue_key(7))
    assert "alice@example.com" in grants(db, issue_key(8)), grants(db, issue_key(8))


async def test_the_creators_id_read_at_init_is_reported_when_its_save_is_refused(harness, gitlab, db) -> None:
    """ids are saved in sorted order (ops-bot 1 before alice 2): ops-bot's refused save must not stop alice's."""
    build_acme(gitlab)
    gitlab.token_for(BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    connector = await harness.connector()  # init reads GET /user as ops-bot
    gitlab.token_for(ALICE)
    refuse(harness, BOT)
    c, incomplete = await one_run(harness, connector)
    assert c._gitlab_user_id == BOT and c._token_account_id == str(ALICE), (c._gitlab_user_id, c._token_account_id)
    assert TEXT in c.sync_problems and incomplete, c.sync_problems
    # The refusal of one id does not stop the other from being saved.
    assert str(ALICE) in await read_token_ids(harness.config, c.connector_id), "the token account was not saved"


async def test_a_store_that_raises_on_the_write_once_is_tried_again(harness, gitlab, db) -> None:
    real = harness.config.compare_and_set_config
    failed: list[str] = []

    async def raises_once(path, expected, new) -> bool:
        if not failed:
            failed.append(path)
            raise ConnectionError("store down for a moment")
        return await real(path, expected, new)

    harness.config.compare_and_set_config = raises_once
    assert await remember_token_id(harness.config, LOG, "conn-retry", "77", ["alice@example.com"]) is True
    assert failed and await read_token_ids(harness.config, "conn-retry") == {"77": {"alice@example.com"}}
