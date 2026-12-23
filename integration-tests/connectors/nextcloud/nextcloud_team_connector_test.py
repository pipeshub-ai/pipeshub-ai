# pyright: ignore-file

"""
Nextcloud connector: a team connector, live
===========================================

An admin connects one Nextcloud account for the whole organization. It has its own
connector and run folder instead of the ``nextcloud_connector`` fixture, which makes a
personal connector: that one reaches public addresses only, while a team connector also
reaches ``nextcloud-source`` on the stack's private network.

  TC-TEAM-VISIBLE — another member of the organization, who has no Nextcloud account, finds and
                    opens the account's files: one from the first full sync, and one somebody
                    shared with the account that an incremental sync brought in
"""

import logging
import os
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from connectors.nextcloud.nextcloud_source_helper import NextcloudSourceHelper
from helper.connector_visibility import (
    found,
    search_connector_as,
    wait_until_searchable,
)
from helper.graph_provider import GraphProviderProtocol
from helper.second_user import SecondUser, describe_search
from helper.storage_incremental import sync_until_names_visible
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

logger = logging.getLogger("nextcloud-team-connector-test")

INDEXING_TIMEOUT_SEC = 600


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def team_connector(
    nextcloud_source: NextcloudSourceHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[dict[str, Any], None]:
    token = uuid.uuid4().hex[:8]
    folder, name = f"it-team-{token}", f"berth-plan-{token}.txt"
    text = f"Berth seven is reserved for the survey vessel Albatross on Tuesdays. Filed as {token}."
    nextcloud_source.put(f"{folder}/{name}", text)
    connector_id = None
    try:
        connector_id = pipeshub_client.create_connector(
            "Nextcloud", f"nextcloud-team-{token}", scope="team",
            config={"auth": {
                "baseUrl": os.getenv("NEXTCLOUD_CONNECTOR_URL", "http://nextcloud-source"),
                "username": nextcloud_source.user,
                "password": nextcloud_source.password,
            }},
        ).connector_id
        pipeshub_client.toggle_sync(connector_id, enable=True)
        yield {"connector_id": connector_id, "token": token, "name": name, "text": text}
    finally:
        try:
            if connector_id:
                pipeshub_client.delete_connector(connector_id)
                await graph_provider.assert_connector_graph_fully_cleaned(connector_id, timeout=300)
        finally:
            nextcloud_source.delete(folder)


async def _assert_member_reads(
    member: SecondUser, client: PipeshubClient, graph: GraphProviderProtocol,
    connector_id: str, name: str, text: str, query: str,
) -> None:
    record = await wait_until_searchable(graph, connector_id, name, timeout=INDEXING_TIMEOUT_SEC)
    results = search_connector_as(member, connector_id, query)
    assert found(results, record["virtualRecordId"]), (
        f"TC-TEAM-VISIBLE: another member could not find {name}. {describe_search(results)}"
    )
    opened = member.get(client._stream_record_path(str(record.get("_key") or record.get("id"))))
    assert (opened.status_code, opened.content) == (200, text.encode()), (
        f"TC-TEAM-VISIBLE: another member could not open {name}: HTTP {opened.status_code} {opened.text[:200]}"
    )


@pytest.mark.integration
@pytest.mark.nextcloud
@pytest.mark.asyncio(loop_scope="session")
class TestNextcloudTeamConnector:
    @pytest.mark.order(1)
    async def test_tc_team_visible_the_whole_organization_reads_the_accounts_files(
        self,
        team_connector: dict[str, Any],
        nextcloud_source: NextcloudSourceHelper,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
        second_user: SecondUser,
    ) -> None:
        """TC-TEAM-VISIBLE: what the account can open is the organization's, a file shared with the account too."""
        connector_id, token = team_connector["connector_id"], team_connector["token"]
        await _assert_member_reads(
            second_user, pipeshub_client, graph_provider, connector_id,
            team_connector["name"], team_connector["text"],
            "which berth is reserved for the survey vessel Albatross",
        )

        owner = (f"crane-owner-{token}", f"Owner-Pass-{token}-2026!")
        shared, shared_text = f"crane-rota-{token}.txt", f"The dockside crane is serviced every second Thursday. Filed as {token}."
        nextcloud_source.ensure_other_user(*owner)
        try:
            nextcloud_source.put(shared, shared_text, auth=owner)
            nextcloud_source.share_with_sync_user(owner, shared)
            nextcloud_source.wait_until_listed(shared)
            await sync_until_names_visible(pipeshub_client, graph_provider, connector_id, [shared])

            await _assert_member_reads(
                second_user, pipeshub_client, graph_provider, connector_id,
                shared, shared_text, "how often is the dockside crane serviced",
            )
        finally:
            nextcloud_source.delete_user(owner[0])
        logger.info("TC-TEAM-VISIBLE passed (connector %s)", connector_id)
