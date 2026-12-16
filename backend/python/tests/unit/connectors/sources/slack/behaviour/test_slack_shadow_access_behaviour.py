"""Shadow user access: the person who authenticated a Slack Workspace connector sees what its token reads.

A bot token belongs to no Slack account the authenticator could be linked to, as the other
connectors link theirs. They hold the token, though, so Slack already shows them every channel
it fetches: each channel's access list carries a grant for them, rebuilt with the list on every
sync. A user token does name a Slack account, and that account is linked as usual.

A connector's records open only to members of its app. An authenticator outside the workspace
is not one through the user sync, so the grants come with the membership an external
collaborator gets, and it goes with them.
"""

import pytest
from slack_behaviour_fakes import BOT_TOKEN, USER_TOKEN, SlackError, SlackWorkspace
from slack_behaviour_setup import (
    ALICE,
    BOB,
    GENERAL,
    NOEMAIL,
    PARTNERS,
    SECRET,
    standard_workspace,
    workspace_config,
    workspace_connector,
)

from app.models.permission import EntityType, PermissionType

ADMIN = "it-admin@acme.com"
CHANNELS = (GENERAL, SECRET, PARTNERS)


@pytest.fixture
def workspace(slack: SlackWorkspace) -> SlackWorkspace:
    standard_workspace(slack)
    # A person with no email may be the authenticator, which leaves every user list incomplete;
    # here they are not in the workspace, so the list is complete and the authenticator can be judged.
    slack.users.remove(_user(slack, NOEMAIL))
    return slack


def _user(slack: SlackWorkspace, uid: str) -> dict:
    return next(u for u in slack.users if u["id"] == uid)


def grants_for(store, channel_id: str, email: str) -> list:
    return [
        p for p in store.group_access[channel_id]
        if p.entity_type == EntityType.USER and (p.email or "").lower() == email.lower()
    ]


class TestBotToken:
    async def test_the_authenticator_reads_every_channel_the_token_fetched(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        for channel_id in CHANNELS:
            (grant,) = grants_for(store, channel_id, ADMIN)
            assert grant.type == PermissionType.READ, channel_id

    async def test_the_members_keep_their_access_beside_the_authenticator(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.access_emails(SECRET) == {"alice@acme.com", "bob@acme.com", ADMIN}
        assert store.access_emails(PARTNERS) == {"alice@acme.com", "carol@partner.com", ADMIN}

    async def test_an_authenticator_who_is_already_a_member_is_granted_once(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = "Alice@Acme.com"
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert len(grants_for(store, SECRET, "alice@acme.com")) == 1
        assert grants_for(store, GENERAL, "alice@acme.com") == [], "a public channel names its members through the role"

    async def test_a_listed_authenticator_gets_no_grant_on_a_private_channel_they_are_not_in(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = "bob@acme.com"
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert grants_for(store, PARTNERS, "bob@acme.com") == []
        assert len(grants_for(store, SECRET, "bob@acme.com")) == 1, "their own membership still shows their channels"

    async def test_an_authenticator_the_workspace_now_lists_loses_the_grant_wherever_members_are_read(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        assert len(grants_for(store, PARTNERS, ADMIN)) == 1
        workspace.add_user("U0ADMIN", ADMIN, "Admin")
        workspace.channels[PARTNERS]["is_archived"] = True
        workspace.fail("conversations.members", SlackError("not_in_channel"), times=None,
                       when=lambda p: p.get("channel") == PARTNERS)

        await connector.run_sync()

        assert grants_for(store, SECRET, ADMIN) == [], "a channel rewritten from its members drops the token's view"
        # A channel whose members cannot be read keeps its stored grants, the token's view among them,
        # until a sync reads its members again.
        assert store.access_emails(PARTNERS) == {"alice@acme.com", "carol@partner.com", ADMIN}

    async def test_a_member_authenticator_who_never_had_the_token_view_keeps_a_channel_whose_members_cannot_be_read(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = "bob@acme.com"
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()
        workspace.channels[SECRET]["is_archived"] = True
        workspace.fail("conversations.members", SlackError("not_in_channel"), times=None,
                       when=lambda p: p.get("channel") == SECRET)

        await connector.run_sync()

        assert len(grants_for(store, SECRET, "bob@acme.com")) == 1

    async def test_a_person_without_an_email_still_leaves_an_unlisted_authenticator_the_view(
        self, workspace, store, checkpoints,
    ) -> None:
        # They hold the token, so Slack shows them these channels whatever the user list proves.
        workspace.add_user(NOEMAIL, None, "Nomail")
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        (grant,) = grants_for(store, PARTNERS, ADMIN)
        assert grant.type == PermissionType.READ

    async def test_an_unlisted_authenticator_still_gets_every_channel(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert len(grants_for(store, PARTNERS, ADMIN)) == 1

    async def test_a_bot_has_no_account_to_link_and_an_earlier_link_is_removed(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints, workspace_config(BOT_TOKEN))

        await connector.run_sync()

        assert store.links == []
        assert store.unlinks == 1


class TestNothingStored:
    async def test_the_grant_is_decided_on_every_sync_and_never_stored(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, config = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert len(grants_for(store, PARTNERS, ADMIN)) == 1
        assert not [key for key in config.others if key.endswith("/authenticatorGrant")]


class TestUpdates:
    async def test_a_new_authenticator_replaces_the_old_one_on_the_next_sync(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        store.authenticator_email = "new-admin@acme.com"
        await connector.run_sync()

        for channel_id in CHANNELS:
            assert grants_for(store, channel_id, ADMIN) == [], channel_id
            assert len(grants_for(store, channel_id, "new-admin@acme.com")) == 1, channel_id

    async def test_a_member_removed_from_a_channel_still_loses_access(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        workspace.members[SECRET] = [ALICE]
        await connector.run_sync()

        assert store.access_emails(SECRET) == {"alice@acme.com", ADMIN}

    async def test_an_authenticator_the_graph_cannot_name_adds_no_grant(self, workspace, store, checkpoints) -> None:
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.access_emails(SECRET) == {"alice@acme.com", "bob@acme.com"}


class TestUserToken:
    async def test_the_account_a_user_token_belongs_to_is_linked(self, workspace, store, checkpoints) -> None:
        workspace.auth_user_id = BOB
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints, workspace_config(USER_TOKEN))

        await connector.run_sync()

        assert store.links == [("bob@acme.com", BOB)]
        assert store.unlinks == 0
        assert len(grants_for(store, SECRET, ADMIN)) == 1
        assert store.external_members == {ADMIN}


def calls(store) -> list[str]:
    return [method for method, _ in store.events]


class TestMembership:
    async def test_an_authenticator_outside_the_workspace_becomes_a_member_of_the_app(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.external_members == {ADMIN}

    async def test_an_authenticator_in_the_workspace_keeps_the_membership_the_user_sync_gave(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = "Alice@Acme.com"
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.external_members == set()

    async def test_the_membership_is_judged_once_every_channel_is_written(self, workspace, store, checkpoints) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        channel_writes = [
            i for i, (method, ids) in enumerate(store.events)
            if method == "on_new_record_groups" and set(ids) & set(CHANNELS)
        ]
        assert channel_writes
        assert calls(store).index("on_external_app_users") > max(channel_writes)
        assert calls(store).index("reap_external_app_users") > calls(store).index("on_external_app_users")

    async def test_a_former_authenticator_loses_the_membership_with_the_grants(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        store.authenticator_email = "new-admin@acme.com"
        await connector.run_sync()

        assert store.external_members == {"new-admin@acme.com"}

    async def test_an_authenticator_the_graph_cannot_name_gets_none_and_a_former_one_loses_theirs(
        self, workspace, store, checkpoints,
    ) -> None:
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)
        await connector.run_sync()

        store.authenticator_email = None
        store.events.clear()
        await connector.run_sync()

        assert "on_external_app_users" not in calls(store)
        assert store.external_members == set()

    async def test_a_membership_that_cannot_be_written_does_not_stop_the_sync(
        self, workspace, store, checkpoints, monkeypatch,
    ) -> None:
        async def _unavailable(*_: object) -> None:
            raise RuntimeError("graph unavailable")

        monkeypatch.setattr(store, "on_external_app_users", _unavailable)
        monkeypatch.setattr(store, "reap_external_app_users", _unavailable)
        store.authenticator_email = ADMIN
        connector, _ = await workspace_connector(store, checkpoints)

        await connector.run_sync()

        assert store.access_emails(SECRET) == {"alice@acme.com", "bob@acme.com", ADMIN}
        assert workspace.calls_to("conversations.history"), "the messages were still read"
