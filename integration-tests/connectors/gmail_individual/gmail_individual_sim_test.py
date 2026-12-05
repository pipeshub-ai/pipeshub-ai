# pyright: ignore-file

"""``gmail_sim``: the personal Gmail connector against the Gmail simulator, person by person.

Extends the ``gmail_individual`` suite. The people probed are the Workspace suite's plus the connected account.
Cases are listed in ``connectors/gmail/GMAIL_SIM_ITS.md``.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from app.config.constants.arangodb import ProgressStatus
from connectors.gmail.gmail_env import (
    ENV_CLIENT_ID,
    ENV_CLIENT_SECRET,
    ENV_REFRESH_TOKEN,
    PERSONAL_VARS,
    personal_env,
)
from connectors.gmail.gmail_sim import GmailSim, personal_oauth
from connectors.gmail.gmail_sim_world import (
    SourceWorld,
    admin_login,
    gmail_access,
    sim_accounts,
)
from connectors.google_drive_workspace.drive_sim_world import succeeded
from helper.oauth_token_helper import authenticate_connector_with_refresh_token
from helper.second_user import SecondUser
from helper.source_credentials import source_unavailable

pytestmark = [pytest.mark.integration, pytest.mark.gmail_sim, pytest.mark.asyncio(loop_scope="session")]

DAY_MS = 86_400_000


def scenario(env: Any) -> dict[str, Any]:
    domain = env.user.split("@", 1)[1]
    return {
        "domain": domain,
        "users": [{"key": "me", "email": env.user, "name": "Gmail Personal User"},
                  {"key": "colleague", "email": f"gsim-colleague@{domain}", "name": "Colleague"}],
        "drive_files": [{"key": "doc", "name": "doc.pdf", "owner": "colleague", "readers": ["me"]}],
        "mail": [
            {"key": "hello", "from": "colleague", "to": ["me"], "subject": "IT hello", "days_ago": 3,
             "attachments": [{"name": "agenda.pdf", "mime": "application/pdf"}], "drive_links": ["doc"]},
            {"key": "reply", "from": "me", "to": ["colleague"], "subject": "Re: IT hello", "reply_to": "hello",
             "days_ago": 2},
            {"key": "news", "from": "ext:news@vendor.example", "to": ["me"], "subject": "IT newsletter", "days_ago": 1},
            {"key": "old", "from": "colleague", "to": ["me"], "subject": "IT old", "days_ago": 200},
            {"key": "spam", "from": "ext:spam@junk.example", "to": ["me"], "subject": "IT spam", "days_ago": 1},
        ],
        "ops": [{"op": "spam", "user": "me", "message": "spam"}],
        "oauth": personal_oauth(env, "me"),
    }


class PersonalWorld(SourceWorld):
    def __init__(self, sim: GmailSim, client: Any, graph: Any, people: dict[str, SecondUser], env: Any) -> None:
        super().__init__(sim, client, graph, people)
        self.env = env

    async def start(self, *, filters: dict[str, Any] | None = None,
                    indexing: dict[str, bool] | None = None) -> str | None:
        values = {"enable_manual_sync": True, **(indexing or {})}
        config = {"auth": {"clientId": self.env.client_id, "clientSecret": self.env.client_secret},
                  "filters": {"indexing": {"values": {k: {"operator": "is", "type": "boolean", "value": v}
                                                      for k, v in values.items()}},
                              **({"sync": {"values": filters}} if filters else {})}}
        instance = self.client.create_connector(connector_type="Gmail",
                                                instance_name=f"gmail-personal-sim-{uuid.uuid4().hex[:8]}",
                                                scope="personal", config=config, auth_type="OAUTH")
        self.connector_id = instance.connector_id
        await authenticate_connector_with_refresh_token(
            connector_id=self.connector_id, refresh_token_env_var=ENV_REFRESH_TOKEN,
            token_url=f"{self.sim.base_url}/token", client_id_env_var=ENV_CLIENT_ID,
            client_secret_env_var=ENV_CLIENT_SECRET)
        return await self.enable()

    def access(self, *, keep: Any = None) -> dict[str, set[str]]:
        """Only the connected account's person, and the org admin who connected it, may open the mail."""
        mine = gmail_access(self.sim.expected(), [self.env.user], keep=keep, drive_links=False)[self.env.user]
        creator = next(iter(self.people))
        return {e: set(mine) if e in (self.env.user, creator) else set() for e in self.people}


@pytest_asyncio.fixture(loop_scope="session")
async def personal_world(pipeshub_client: Any, users_client: Any,
                         graph_provider: Any) -> AsyncGenerator[PersonalWorld, None]:
    try:
        env = personal_env()
    except ValueError as e:
        source_unavailable(f"The simulated Gmail account is not configured: {e}", secrets=PERSONAL_VARS)
    sim = GmailSim()
    sim.require_reachable()
    sim.load(scenario(env))
    domain = env.user.split("@", 1)[1]
    admin = admin_login(pipeshub_client)
    emails = [env.user, "gsim-pat@partner.example"]
    emails += [f"gsim-{k}@{domain}" for k in (
        "colleague", "alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi", "ivan", "judy", "nina",
        "oscar")]
    people = {admin.email: admin, **await sim_accounts(pipeshub_client, users_client, graph_provider, emails)}
    world = PersonalWorld(sim, pipeshub_client, graph_provider, people, env)
    try:
        yield world
    finally:
        world.remove_connector()


async def test_gmsim_ind_acc_001_only_the_account(personal_world: PersonalWorld) -> None:
    w = personal_world
    assert succeeded(await w.start())
    await w.assert_people_see("first sync", w.access())
    assert not w.sim.unmodeled(), w.sim.unmodeled()


async def test_gmsim_ind_sync_001_full_resync(personal_world: PersonalWorld) -> None:
    w = personal_world
    await w.start()
    before = await w.record_ids()
    w.sim.ops({"op": "deliver", "key": "backdated", "from": "colleague", "to": ["me"], "subject": "IT backdated",
               "days_ago": 100},
              {"op": "delete", "user": "me", "message": "news"},
              {"op": "expire_history", "user": "me"})
    assert succeeded(await w.sync(full=True))
    after = await w.record_ids()
    assert {e: i for e, i in after.items() if e in before} == {e: i for e, i in before.items() if e in after}
    # The deleted message's record stays behind, linked nowhere (TC-GMSIM-WS-SYNC-006).
    await w.assert_people_see("full resync", w.access(), exact_records=False)


async def test_gmsim_ind_flt_001_received_date(personal_world: PersonalWorld) -> None:
    w = personal_world
    start = int(time.time() * 1000) - 90 * DAY_MS
    await w.start()
    old = w.sim.message(w.env.user, "old")["id"]
    await w.set_filters({"received_date": {"operator": "is_after", "type": "datetime",
                                           "value": {"start": start, "end": None}}})
    await w.enable()
    await w.assert_people_see("narrowed", w.access(keep=lambda m: m["internal_ms"] >= start), exact_records=False)
    await w.set_filters({})
    await w.enable()
    assert old in await w.external_ids()
    await w.assert_people_see("cleared", w.access())


@pytest.mark.parametrize(("setting", "record_type"), [("mails", "MAIL"), ("attachments", "FILE")])
async def test_gmsim_ind_idx_001_excluded_type(personal_world: PersonalWorld, setting: str, record_type: str) -> None:
    w = personal_world
    await w.start(indexing={"enable_manual_sync": False, setting: False})
    records = await w.records()
    off = ProgressStatus.AUTO_INDEX_OFF.value
    excluded = [r for r in records if r["recordType"] == record_type]
    included = [r for r in records if r["recordType"] != record_type]
    assert excluded and included
    assert {r["indexingStatus"] for r in excluded} == {off}
    assert off not in {r["indexingStatus"] for r in included}
