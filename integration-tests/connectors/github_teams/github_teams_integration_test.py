# pyright: ignore-file

"""
GitHub Teams Connector – Integration Tests (pre-provisioned, read-only + self-cleaning mutations)
=================================================================================================

Scope comes from ``GH_TEAMS_TEST_ORG`` + the three repo env vars; fixture *shapes* are
discovered by the conftest rather than pinned, so a re-provisioned org needs no code
change. Only the two frozen blocks snapshots are pinned by number.

Every CI leg, every PR and the nightly cron share ONE GitHub org, and different PRs run
at the same time. The primary and public repos are therefore never written to: the three
mutation tests (orders 18-20) each create a throw-away connector scoped to the *mutation*
repo and assert by external id, so nothing another run does can reach an assertion here.
Code mutations are further confined to ``it/<run_id>/`` — the connector only syncs the
default branch, so concurrent runs share it and only a path namespace keeps them apart.
``README.md`` in this directory is the contract for adding tests.

  order 1  TC-SYNC-001            — full sync baseline + graph self-consistency
  order 2  TC-GH-RG-001           — org/repo/child record-group hierarchy + App edge
  order 3  TC-GH-USER-001         — AppUsers, USER_APP_RELATION, no team→app gate edge (private repo)
  order 3  TC-GH-AUTH-001         — the creator's link to the GitHub account the token belongs to
  order 4  TC-GH-ISSUE-001        — reference issue TICKET properties
  order 5  TC-GH-ISSUE-002        — hierarchy + BLOCKS relation + entity relations
  order 6  TC-GH-ATTACH-001       — issue AND PR body attachments exist after base sync
  order 7  TC-GH-ATTACH-002       — those attachment records index to COMPLETED
  order 8  TC-GH-ISSUE-BLOCKS-001 — streamed issue blocks snapshot
  order 9  TC-GH-PR-001           — merged PR PULL_REQUEST properties
  order 10 TC-GH-PR-BLOCKS-001    — streamed PR blocks snapshot
  order 11 TC-GH-CODE-001         — code file + folder record properties
  order 12 TC-GH-CODE-HIER-001    — folder PARENT_CHILD chain + folder inventory
  order 13 TC-GH-CODE-TS-001      — code/folder source timestamps (polled)
  order 14 TC-GH-PERM-001         — private repo ACL, role mapping, 2-hop inheritance
  order 15 TC-GH-PERM-002         — public repo ORG grant, no team→app gate edge (its own connector)
  order 15 TC-GH-PERM-003         — a colleague with no GitHub account: private and public refused, neither listed
  order 16 TC-GH-IDX-001          — indexing reaches COMPLETED / AUTO_INDEX_OFF
  order 17 TC-GH-CKPT-001         — issue / PR / code checkpoints at their exact values
  order 18 TC-INCR-ISSUE-001      — new issues (one pre-closed → DONE), then edit + not_planned close
  order 19 TC-INCR-PR-001         — PR update-only: no new record, version += 1; closed PR → CANCELLED
  order 20 TC-INCR-CODE-001       — new/update/rename/move/delete in one commit set; untouched file stable
  order 21 TC-FILTER-001          — REPO_IDS scoping: unlisted repos do not sync
  order 22 TC-FILTER-002          — Index Code Files off: records exist, AUTO_INDEX_OFF
  order 23 TC-GH-FILTEROPT-001    — org/repo picker options, search ranking, paging
  order 24 TC-GH-ONEREPO-001      — enable refused for an instance holding two repositories
  order 25 TC-GH-ONEREPO-002      — one repository saved via filters-sync enables and syncs alone
  order 26 TC-DEL-ISSUE-001       — an issue deleted on GitHub leaves PipesHub on the next sync
  order 27 TC-DEL-SCOPE-001       — selecting another repository removes the old one's records and groups
"""

import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.config.constants.arangodb import (  # type: ignore[import-not-found]  # noqa: E402
    CollectionNames,
    Connectors,
    MimeTypes,
    ProgressStatus,
)
from app.models.entities import RecordType  # type: ignore[import-not-found]  # noqa: E402
from app.sources.external.github.github_async import (  # type: ignore[import-not-found]  # noqa: E402
    GitHubAsyncRESTClient,
)
from helper.authenticated_identity import assert_authenticated_identity_link  # noqa: E402
from helper.graph_provider import GraphProviderProtocol  # noqa: E402
from helper.graph_provider_utils import (  # noqa: E402
    wait_for_record_by_external_id,
    wait_for_sync_completion,
    wait_until_graph_condition,
)
from helper.record_access import wait_for_record_access  # noqa: E402
from helper.second_user import SecondUser  # noqa: E402
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]  # noqa: E402
from validation.graph_entity_validator import (  # noqa: E402
    assert_graph_entity_matches,
    assert_graph_entity_with_edges,
    assert_user_app_edge,
)

from connectors.github_teams.constants import (  # noqa: E402
    ENV_BLOCKS_BOOTSTRAP,
    ENV_OVERSIZED_PATH,
    GH_INCR_PR_NUMBER,
    GH_INDEXING_WAIT_SEC,
    GH_IT_RUN_ID,
    GH_SYNC_WAIT_SEC,
    GH_TIMESTAMP_BACKFILL_WAIT_SEC,
    artifact_title,
    it_path,
)
from connectors.github_teams.github_block_utils import (  # noqa: E402
    ISSUE_BLOCKS_PATH,
    PR_BLOCKS_PATH,
    bootstrap_expected,
    keep_actual_if_different,
    load_expected,
    normalize_blocks_container,
    parse_connector_blocks_via_processor,
)
from connectors.github_teams.github_expected import (  # noqa: E402
    PROCESSOR_ASSIGNED_FIELDS,
    GitHubExpected,
    epoch_ms,
    expected_repo_grant_emails,
    expected_role_for_collaborator,
)
from connectors.github_teams.github_test_utils import (  # noqa: E402
    PINNED_PR_COMMENT_MARKER,
    FileChange,
    add_comment,
    add_sub_issue,
    blob_paths,
    blob_sha_for_path,
    delete_issue,
    commit_changes,
    create_github_connector,
    create_issue,
    dedicated_connector,
    delete_issue_comment,
    get_branch_head,
    get_issue,
    get_pull,
    get_tree,
    list_filter,
    list_issues_and_pulls,
    list_pulls,
    sync_filters,
    teardown_connector,
    tree_dirs,
    update_issue,
    update_pull,
)

logger = logging.getLogger("github-teams-it")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.github_teams,
    pytest.mark.asyncio(loop_scope="session"),
]

# ``created_at``/``updated_at`` are stamped by the processor at write time with
# wall-clock values a test cannot know. Every record comparison skips them.
_SKIP = PROCESSOR_ASSIGNED_FIELDS

# ``RecordGroup.from_arango_base_record_group`` does not hydrate
# ``inherit_permissions``, so a group read back from the graph always reports the
# model default regardless of what was written. Comparing the field would assert
# nothing; the tests assert the real INHERIT_PERMISSIONS edge instead.
_GROUP_SKIP = _SKIP | frozenset({"inherit_permissions"})

# ``extraction_status`` and ``md5_hash`` are written by the indexing pipeline after the
# record lands, so comparing them races the pipeline exactly the way ``indexing_status``
# (already in the validator's default skip set) would.
_RECORD_SKIP = _SKIP | frozenset({"extraction_status", "md5_hash"})

# TicketRecord.to_arango_record WRITES these three, but from_arango_record never reads
# them back, so a record loaded from the graph always reports the model default. They
# are asserted where they are observable instead: the single ASSIGNED_TO edge below
# covers what assignee_source_id exists to make possible.
_TICKET_UNHYDRATED = frozenset({
    "assignee_source_id", "reporter_source_id", "is_email_hidden",
})
_TICKET_SKIP = _RECORD_SKIP | _TICKET_UNHYDRATED

# Code-file source timestamps are filled by the background backfill that outlives the
# sync, so a comparison here races it. TC-GH-CODE-TS-001 polls for them instead.
_CODE_SKIP = _RECORD_SKIP | frozenset({"source_created_at", "source_updated_at"})

# PermissionType values as stored on a permission edge. The tests assert an edge
# carries one of these, not which one: the GitHub-role-to-level mapping is product
# policy, and pinning it would make the suite fail on a deliberate policy change
# rather than on a broken edge.
_VALID_PERMISSION_ROLES = frozenset({"OWNER", "WRITER", "READER", "COMMENTER", "OTHERS"})


async def _group_edge_count(
    graph_provider: GraphProviderProtocol,
    *,
    from_group: Any,
    to_group: Any,
    edge_collection: str,
) -> int:
    edges = await graph_provider.find_edges_between(
        CollectionNames.RECORD_GROUPS.value, from_group.id,
        CollectionNames.RECORD_GROUPS.value, to_group.id,
        edge_collection,
    )
    return len(edges or [])


async def _team_gate_edges(
    graph_provider: GraphProviderProtocol, org_id: str, connector_id: str,
) -> list[Any]:
    """(Teams all_{org})-[USER_APP_RELATION]->(App): never written by this connector, which
    withdraws one an earlier release left; it would let people with no GitHub account in."""
    return await graph_provider.find_edges_between(
        CollectionNames.TEAMS.value, f"all_{org_id}",
        CollectionNames.APPS.value, connector_id,
        CollectionNames.USER_APP_RELATION.value,
    ) or []


def _team_connector_ids(user: SecondUser) -> set[str]:
    """Team-scoped connector ids this non-admin user is shown in the connector list."""
    ids: set[str] = set()
    page = 1
    while True:
        resp = user.get(f"/api/v1/connectors/?scope=team&limit=200&page={page}")
        assert resp.status_code == 200, (
            f"listing team connectors as {user.email} failed: HTTP {resp.status_code} {resp.text[:300]}"
        )
        body = resp.json()
        ids.update(str(c.get("_key")) for c in body.get("connectors") or [])
        if not (body.get("pagination") or {}).get("hasNext"):
            return ids
        page += 1


def _restart_sync(pipeshub_client: PipeshubClient, connector_id: str) -> None:
    """Toggle off/on to trigger an incremental sync.

    ``run_incremental_sync`` is an alias for ``run_sync`` in this connector — the delta
    is entirely checkpoint-driven — so re-entering the sync is all that is needed.
    """
    pipeshub_client.toggle_sync(connector_id, enable=False)
    pipeshub_client.wait(5)
    pipeshub_client.toggle_sync(connector_id, enable=True)
    pipeshub_client.wait(8)


async def _resync(
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    connector_id: str,
) -> None:
    _restart_sync(pipeshub_client, connector_id)
    await wait_for_sync_completion(
        pipeshub_client, graph_provider, connector_id, timeout=GH_SYNC_WAIT_SEC,
    )


def _mutation_filters(state: dict[str, Any]) -> dict[str, Any]:
    return sync_filters(
        repo_ids=list_filter("in", [state["mutation_repo"]["full_name"]]),
    )


# The one file on the pinned PR's branch. Rewritten in place each run rather than
# namespaced per run, so the branch never accumulates files.
_PINNED_PR_FILE = "pr-fixture/change.txt"


def _connector_name(kind: str) -> str:
    return f"github-teams-{kind}-{GH_IT_RUN_ID}-{uuid.uuid4().hex[:6]}"


def _status_value(record: Any) -> str:
    """``status`` hydrates as a ``Status`` enum on tickets and a plain string on pull
    requests, so compare the value rather than ``str()`` of whichever came back."""
    return str(getattr(record.status, "value", record.status))


# =============================================================================
# TestGitHubTeamsConnector — sync baseline and structure
# =============================================================================


class TestGitHubTeamsConnector:
    """Full-sync baseline, record-group hierarchy, identity."""

    @pytest.mark.order(1)
    async def test_tc_sync_001_full_sync_graph_validation(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-SYNC-001: validate the graph after the fixture's full sync.

        Counts are asserted as *structural invariants* (which hold exactly, whatever
        the fixture contains) plus presence of every record the primary repo should
        have produced. An exact total would be the first thing to break when someone
        adds a file to the fixture repo, without catching any real defect.
        """
        connector_id = github_connector["connector_id"]

        total = await graph_provider.count_records(connector_id, scoped=True)
        by_type = {
            rt: await graph_provider.count_records_by_type(connector_id, rt, scoped=True)
            for rt in (
                RecordType.TICKET.value,
                RecordType.PULL_REQUEST.value,
                RecordType.CODE_FILE.value,
                RecordType.FILE.value,
            )
        }
        assert total > 0, "full sync produced no records"
        assert total == sum(by_type.values()), (
            f"records {total} != sum of known types {by_type} — an unexpected record "
            "type was synced"
        )

        # Every record belongs to exactly one record group and inherits permissions:
        # the connector puts the ACL on the repo group alone and every record inherits
        # into its child group, so a record with a direct PERMISSION edge is a bug.
        rg_edges = await graph_provider.count_record_group_edges(connector_id)
        assert rg_edges == total, (
            f"every record needs one BELONGS_TO→RecordGroup ({rg_edges} != {total})"
        )
        inherit = await graph_provider.count_inherit_permissions_edges(connector_id)
        assert inherit == total, (
            f"every record needs one INHERIT_PERMISSIONS edge ({inherit} != {total})"
        )

        # Primary repo content is all present, by external id.
        primary_id = github_connector["primary_repo"]["id"]
        for issue in github_connector["primary_issues"]:
            external_id = f"{primary_id}/issues/{issue['number']}"
            assert await graph_provider.get_record_by_external_id(connector_id, external_id), (
                f"issue #{issue['number']} missing from the graph ({external_id})"
            )
        for pr in github_connector["primary_pulls"]:
            external_id = f"{primary_id}/pull/{pr['number']}"
            assert await graph_provider.get_record_by_external_id(connector_id, external_id), (
                f"PR #{pr['number']} missing from the graph ({external_id})"
            )

        # Every blob on the default branch, by external id. This connector applies no
        # path exclusion of its own — every tree entry of type blob becomes a record —
        # so a missing one can only mean a dropped tree page or a truncated walk, and
        # neither moves any of the counts above.
        missing_blobs = []
        for entry in github_connector["primary_tree"]:
            if entry.get("type") != "blob":
                continue
            if not await graph_provider.get_record_by_external_id(
                connector_id, f"/{primary_id}/blob/{entry['path']}",
            ):
                missing_blobs.append(entry["path"])
        assert not missing_blobs, (
            f"blobs on {github_connector['primary_repo']['full_name']} with no CODE_FILE "
            f"record: {missing_blobs}"
        )

        graph_app = await graph_provider.get_app_metadata_by_connector_id(connector_id)
        assert graph_app is not None, f"apps document missing for connector {connector_id}"
        assert_graph_entity_matches(
            GitHubExpected.app_metadata_for_full_sync_baseline(github_connector),
            graph_app,
            entity="app_metadata",
            skip_compare=frozenset({
                "created_at_timestamp", "updated_at_timestamp", "auth_type", "is_active",
                "is_agent_active", "is_configured", "is_authenticated", "created_by",
                "updated_by", "status", "is_locked", "last_synced_by",
                "vector_membership_backfill_after_key",
            }),
        )
        logger.info("TC-SYNC-001 passed: %d records %s", total, by_type)

    @pytest.mark.order(2)
    async def test_tc_gh_rg_001_record_group_hierarchy(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-RG-001: org → repo → three child groups, and the App edge.

        The App-edge count is the load-bearing assertion. The processor creates a
        RecordGroup→App edge only for a group with **no parent**, so only the org group
        gets one. A regression that gives the repo group an App edge (or removes the
        org group's) makes connector stats read zero for an entire sync while every
        record is in fact stored and queryable — which is exactly what happened once.
        """
        connector_id = github_connector["connector_id"]
        primary = github_connector["primary_repo"]

        org_group = await graph_provider.get_record_group_by_external_id(
            connector_id, f"org-{github_connector['org_id']}",
        )
        assert org_group is not None, "org record group missing"
        await assert_graph_entity_with_edges(
            GitHubExpected.org_record_group(
                org_login=github_connector["org"],
                org_id=github_connector["org_id"],
                connector_id=connector_id,
            ),
            org_group, entity="record_group",
            connector_id=connector_id, graph_provider=graph_provider,
            skip_compare=_GROUP_SKIP,
        )

        repo_group = await graph_provider.get_record_group_by_external_id(
            connector_id, str(primary["id"]),
        )
        assert repo_group is not None, "repo record group missing"
        # Fields only: assert_graph_entity_with_edges would additionally demand a
        # belongsTo → App edge, which by design exists ONLY on the parentless org
        # group — the very invariant asserted at the end of this test.
        assert_graph_entity_matches(
            GitHubExpected.repo_record_group(primary, connector_id=connector_id),
            repo_group, entity="record_group", skip_compare=_GROUP_SKIP,
        )
        assert await _group_edge_count(
            graph_provider, from_group=repo_group, to_group=org_group,
            edge_collection=CollectionNames.BELONGS_TO.value,
        ) == 1, "repo group must belong to the org group"
        assert await _group_edge_count(
            graph_provider, from_group=repo_group, to_group=org_group,
            edge_collection=CollectionNames.INHERIT_PERMISSIONS.value,
        ) == 0, (
            "the repo group must NOT inherit from the org group: the org group carries "
            "the union of every repo's grants, so inheriting it would leak each repo to "
            "every other repo's users"
        )

        for kind in ("work-items", "pull-requests", "code-repository"):
            child = await graph_provider.get_record_group_by_external_id(
                connector_id, f"{primary['id']}-{kind}",
            )
            assert child is not None, f"child record group {kind} missing"
            assert_graph_entity_matches(
                GitHubExpected.child_record_group(
                    primary, kind=kind, connector_id=connector_id,
                ),
                child, entity="record_group", skip_compare=_GROUP_SKIP,
            )
            assert await _group_edge_count(
                graph_provider, from_group=child, to_group=repo_group,
                edge_collection=CollectionNames.BELONGS_TO.value,
            ) == 1, f"child group {kind} must belong to the repo group"
            # This edge is what makes a record resolve in two hops: the ACL lives on
            # the repo group alone, and each child inherits it.
            assert await _group_edge_count(
                graph_provider, from_group=child, to_group=repo_group,
                edge_collection=CollectionNames.INHERIT_PERMISSIONS.value,
            ) == 1, (
                f"child group {kind} must inherit permissions from the repo group, or "
                "its records resolve to nobody"
            )

        # One App edge per synced org — not one per group.
        app_edges = await graph_provider.count_app_record_group_edges(connector_id)
        assert app_edges == 1, (
            f"expected exactly 1 RecordGroup→App edge (the parentless org group), got "
            f"{app_edges}. Both fixture repos live in one org, so a different number "
            "means the App edge moved off the org group — connector stats would read 0."
        )
        logger.info("TC-GH-RG-001 passed: hierarchy verified, %d App edge(s)", app_edges)

    @pytest.mark.order(3)
    async def test_tc_gh_user_001_identity(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
        pipeshub_client: PipeshubClient,
    ) -> None:
        """TC-GH-USER-001: AppUsers keyed by numeric id, plus the team→app gate edge."""
        connector_id = github_connector["connector_id"]
        emails = github_connector["app_user_emails"]
        if not emails:
            pytest.skip(
                "No GitHub principal resolved to a PipesHub identity — the fixture org's "
                "members need emails that match PipesHub users for identity assertions."
            )

        for source_id in sorted(emails):
            user = await graph_provider.get_user_by_source_id(
                source_user_id=source_id, connector_id=connector_id,
            )
            # The lookup itself is the assertion: get_user_by_source_id queries on
            # sourceUserId, so a hit proves the AppUser is keyed by the GitHub numeric
            # id rather than the login. The field is not hydrated onto the model, so
            # reading it back would only ever return None.
            assert user is not None, (
                f"AppUser missing for GitHub id {source_id} — the connector binds "
                "principals by numeric id, which is what permissions, assignees and "
                "reporters all resolve through"
            )
            await assert_user_app_edge(
                source_id, connector_id=connector_id, graph_provider=graph_provider,
            )

        # Bots hold no PipesHub identity and are filtered at discovery.
        bot_ids = {
            str(c["id"]) for c in github_connector["primary_collaborators"]
            if c.get("type") and c["type"] != "User" and c.get("id") is not None
        }
        for bot_id in bot_ids:
            assert await graph_provider.get_user_by_source_id(
                source_user_id=bot_id, connector_id=connector_id,
            ) is None, f"bot account {bot_id} was synced as an AppUser"

        # The fixture connector holds only the private primary repo. Its users reach
        # the App through their own USER_APP_RELATION above; an org-wide gate edge
        # (never written, also not for a public repo: TC-GH-PERM-002) would list this
        # connector for every org member.
        gate_edges = await _team_gate_edges(graph_provider, pipeshub_client.org_id, connector_id)
        assert not gate_edges, (
            "private-repo connector carries the (Teams all_{org})→(App) USER_APP_RELATION "
            "gate edge; the connector must never let the org's All team through"
        )
        logger.info("TC-GH-USER-001 passed: %d identities, no gate edge", len(emails))

    @pytest.mark.order(3)
    async def test_tc_gh_auth_001_authenticated_identity(
        self,
        github_connector: dict[str, Any],
        github_rest: Any,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-AUTH-001: the creator is linked to the GitHub account the token belongs to.

        That link is what lets a creator whose PipesHub email differs see the account's
        permissions on this connector. It names the email the user sync bound the account
        to, the one its grants carry, and falls back to the public email of ``GET /user``
        (empty for most accounts) only when the user sync bound none.
        """
        me = await github_rest.get_json("/user")
        email = me.get("email")
        if me.get("id") is not None:
            bound = await graph_provider.get_user_by_source_id(str(me["id"]), github_connector["connector_id"])
            email = getattr(bound, "email", None) or email
        await assert_authenticated_identity_link(
            graph_provider, github_connector["connector_id"],
            email.strip() if isinstance(email, str) else None,
            str(me["id"]) if me.get("id") is not None else None,
        )
        logger.info("TC-GH-AUTH-001 passed: GitHub account %s", me.get("id"))


# =============================================================================
# TestGitHubTeamsIssues
# =============================================================================


class TestGitHubTeamsIssues:
    """Issue records, relations, and streamed content."""

    @pytest.mark.order(4)
    async def test_tc_gh_issue_001_ticket_properties(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-ISSUE-001: reference issue has correct TICKET properties + edges."""
        connector_id = github_connector["connector_id"]
        repo_id = github_connector["primary_repo"]["id"]
        issue = github_connector["reference_issue"]
        external_id = f"{repo_id}/issues/{issue['number']}"

        actual = await graph_provider.get_typed_record_by_external_id(connector_id, external_id)
        assert actual is not None, f"typed TICKET record missing for {external_id}"

        expected = GitHubExpected.ticket_record(
            issue, connector_id=connector_id, repo_id=repo_id,
            emails=github_connector["app_user_emails"],
        )
        await assert_graph_entity_with_edges(
            expected, actual, entity="ticket_record",
            connector_id=connector_id, graph_provider=graph_provider,
            skip_compare=_TICKET_SKIP,
        )

        if not issue.get("issue_field_values"):
            logger.info(
                "TC-GH-ISSUE-001: no issue_field_values on #%s — priority mapping not "
                "exercised (org-level issue fields are plan-dependent)", issue["number"],
            )
        logger.info("TC-GH-ISSUE-001 passed: issue #%s validated", issue["number"])

    @pytest.mark.order(5)
    async def test_tc_gh_issue_002_relations(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-ISSUE-002: hierarchy, external related records, and entity relations.

        Three shapes in one case because they all read the same single sync — splitting
        them would triple the fixture surface without adding coverage.
        """
        connector_id = github_connector["connector_id"]
        repo_id = github_connector["primary_repo"]["id"]
        checked = 0

        # (a) Sub-issue hierarchy.
        parent = github_connector["subissue_parent"]
        child = github_connector["subissue_child"]
        if parent and child:
            parent_external = f"{repo_id}/issues/{parent['number']}"
            child_external = f"{repo_id}/issues/{child['number']}"
            child_record = await graph_provider.get_typed_record_by_external_id(
                connector_id, child_external,
            )
            assert child_record is not None, f"sub-issue record missing ({child_external})"
            assert str(child_record.parent_external_record_id) == parent_external, (
                f"sub-issue parent is {child_record.parent_external_record_id!r}, "
                f"expected {parent_external!r}"
            )
            incoming = await graph_provider.get_record_incoming_relations(
                connector_id, child_external, "PARENT_CHILD",
            )
            assert parent_external in incoming, (
                f"PARENT_CHILD {parent_external} → {child_external} missing ({incoming!r})"
            )
            if not child.get("type"):
                child_type = getattr(child_record.type, "value", child_record.type)
                assert child_type == "SUBTASK", (
                    "an issue with a parent and no GitHub issue type must be typed "
                    f"SUBTASK, got {child_record.type!r}"
                )
            checked += 1
        else:
            logger.info("TC-GH-ISSUE-002: no sub-issue pair discovered — hierarchy skipped")

        # (b) External related record: exactly one BLOCKS edge, no inverse.
        blocker = github_connector["blocking_issue"]
        if blocker:
            blocker_external = f"{repo_id}/issues/{blocker['number']}"
            outgoing = await graph_provider.get_record_outgoing_relations(
                connector_id, blocker_external, "BLOCKS",
            )
            assert outgoing, f"no outgoing BLOCKS edge from {blocker_external}"
            for target in outgoing:
                # GitHub reports one dependency from both ends; the connector reads only
                # the blocking side, so a second inverse edge means both ends were read
                # and every link is now duplicated.
                inverse = await graph_provider.get_record_outgoing_relations(
                    connector_id, target, "BLOCKS",
                )
                assert blocker_external not in inverse, (
                    f"inverse BLOCKS edge {target} → {blocker_external} exists; GitHub "
                    "reports one dependency from both ends and only the blocking side "
                    "should be modelled"
                )
            checked += 1
        else:
            logger.info("TC-GH-ISSUE-002: no blocking issue discovered — BLOCKS skipped")

        # (c) Entity relations on the multi-assignee issue.
        multi = github_connector["multi_assignee_issue"]
        emails = github_connector["app_user_emails"]
        if multi:
            multi_external = f"{repo_id}/issues/{multi['number']}"
            record = await graph_provider.get_typed_record_by_external_id(
                connector_id, multi_external,
            )
            assert record is not None, f"record missing for {multi_external}"

            assignees = [a for a in multi["assignees"] if a.get("login")]
            primary_login = assignees[0]["login"]
            assert record.assignee == primary_login, (
                f"assignee must be GitHub's FIRST assignee ({primary_login}), got "
                f"{record.assignee!r} — a joined string matches no user and produces "
                "zero ASSIGNED_TO edges"
            )
            # assignee_source_id is written but never hydrated back (see
            # _TICKET_UNHYDRATED), so the observable consequence is asserted instead:
            # one ASSIGNED_TO edge per assignee. The record's people links resolve
            # each id to a member, or to a person node for someone who is not one.
            expected_email = emails.get(str(assignees[0]["id"]))
            assert record.assignee_email == expected_email, (
                "assignee_email must be the PRIMARY assignee's or None — never borrowed "
                f"from a co-assignee (expected {expected_email!r}, got "
                f"{record.assignee_email!r})"
            )

            assigned = await graph_provider.get_record_outgoing_entity_relations(
                connector_id, multi_external, "ASSIGNED_TO",
            )
            assignee_ids = {str(a["id"]) for a in assignees if a.get("id") is not None}
            assert len(assigned) == len(set(assigned)) == len(assignee_ids), (
                f"expected one ASSIGNED_TO edge per assignee ({len(assignee_ids)}), "
                f"got {assigned!r}"
            )
            # A target is the node's sourceUserId, else userId, else its key. A user that
            # already existed keeps its own userId; one the connector created carries the
            # GitHub id there; a non-member's edge ends on a person node with a generated
            # key. So members are matched on whatever their user node carries, as the Jira
            # test does, and what is left must be one edge per non-member.
            unmatched = set(assigned)
            non_members = 0
            for github_id in sorted(assignee_ids):
                email = emails.get(github_id)
                if not email:
                    non_members += 1
                    continue
                user_doc = await graph_provider.graph_find_user_by_email(email) or {}
                expected_ids = {github_id} | {
                    str(user_doc[k]) for k in ("sourceUserId", "userId", "_key", "id") if user_doc.get(k)
                }
                hit = expected_ids & unmatched
                assert hit, (
                    f"member assignee {github_id} ({email}): none of {sorted(expected_ids)} "
                    f"in ASSIGNED_TO targets {assigned!r}"
                )
                unmatched -= hit
            assert len(unmatched) == non_members, (
                f"expected {non_members} ASSIGNED_TO edge(s) to non-member person nodes, "
                f"got {sorted(unmatched)} left of {assigned!r}"
            )

            # Hidden-email tickets link the author as REPORTED_BY only: CREATED_BY comes
            # from creator_email, which GitHub never gives.
            creator = multi.get("user") or {}
            if emails.get(str(creator.get("id"))):
                related = await graph_provider.get_record_outgoing_entity_relations(
                    connector_id, multi_external, "REPORTED_BY",
                )
                assert related, f"REPORTED_BY edge missing on {multi_external}"
            checked += 1
        else:
            logger.info("TC-GH-ISSUE-002: no multi-assignee issue — entity relations skipped")

        if checked == 0:
            pytest.skip("None of the three relation shapes exist in the fixture repo")
        logger.info("TC-GH-ISSUE-002 passed: %d relation shape(s)", checked)

    @pytest.mark.order(8)
    async def test_tc_gh_issue_blocks_001_streamed_blocks(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
        pipeshub_client: PipeshubClient,
    ) -> None:
        """TC-GH-ISSUE-BLOCKS-001: streamed issue blocks vs snapshot.

        Comment blocks must be present. The "Index Comments" filter was deleted because
        it stripped every comment from manually-indexed tickets — a regression that
        reinstates that gating would show up here and nowhere else.

        Attachment records are TC-GH-ATTACH-001's job, and it runs first precisely
        because streaming a ticket persists newly-discovered attachment records as a
        side effect: asserting them after this ran could never tell a record the base
        sync built from one this stream created.
        """
        connector_id = github_connector["connector_id"]
        repo_id = github_connector["primary_repo"]["id"]
        number = github_connector["blocks_issue_number"]
        external_id = f"{repo_id}/issues/{number}"

        record = await graph_provider.get_record_by_external_id(connector_id, external_id)
        assert record is not None, (
            f"frozen blocks issue #{number} not synced. Set GH_TEAMS_BLOCKS_ISSUE_NUMBER "
            "to an issue that exists in the primary repo."
        )

        resp = pipeshub_client.stream_record(record.id)
        assert resp.status_code == 200, f"stream_record HTTP {resp.status_code}"
        content_type = (resp.headers.get("content-type") or "").lower()
        assert "application/blocks" in content_type, f"unexpected content-type {content_type!r}"

        parsed = await parse_connector_blocks_via_processor(resp.content)
        actual = normalize_blocks_container(parsed)
        if os.getenv(ENV_BLOCKS_BOOTSTRAP) == "1":
            bootstrap_expected(ISSUE_BLOCKS_PATH, actual)
        expected = load_expected(ISSUE_BLOCKS_PATH)
        keep_actual_if_different(ISSUE_BLOCKS_PATH, actual, expected)
        assert actual == expected, (
            "Parsed issue blocks do not match the expected snapshot. If the fixture "
            f"issue was edited, regenerate with {ENV_BLOCKS_BOOTSTRAP}=1 and review."
        )

        logger.info("TC-GH-ISSUE-BLOCKS-001 passed: issue #%s blocks validated", number)


def _attachment_key(url: str, parent_external_id: str) -> str:
    """An attachment record's external id: the upload URL and the issue or PR linking it."""
    return f"{url}#{parent_external_id}"


# =============================================================================
# TestGitHubTeamsAttachments
# =============================================================================


class TestGitHubTeamsAttachments:
    """Attachment FileRecords the BASE SYNC builds, for issues and PRs alike.

    Ordered ahead of every streaming case on purpose. Streaming a ticket or PR
    persists newly-discovered attachment records as a side effect, so once any stream
    has run there is no telling a record the sync built from one a stream created —
    and the sync path is the one that matters, because it is what populates
    attachments for records nobody has opened yet.
    """

    @staticmethod
    def _body_attachment_cases(state: dict[str, Any]) -> list[tuple[str, str, str]]:
        """``(label, parent external id, attachment url)`` for issue and PR.

        A kind that has no usable fixture is dropped with a loud warning rather than
        skipping the whole case: the other kind is still worth asserting, and a silent
        skip would read as coverage that does not exist.
        """
        repo_id = state["primary_repo"]["id"]
        cases: list[tuple[str, str, str]] = []

        issue_pair = state.get("issue_body_attachment")
        if issue_pair:
            issue, url = issue_pair
            cases.append(("issue", f"{repo_id}/issues/{issue['number']}", url))

        pr_pair = state.get("pr_body_attachment")
        if pr_pair:
            pull, url = pr_pair
            # Singular "pull", asymmetric with the plural "issues" above. An upload the
            # PR shares with the issue is its own record (keyed by URL and parent), so
            # a shared URL is real coverage too.
            cases.append(("pull request", f"{repo_id}/pull/{pull['number']}", url))
        else:
            logger.warning(
                "PR ATTACHMENT COVERAGE INACTIVE: no PR in the primary repo carries a "
                "non-image BODY attachment."
            )

        if not cases:
            pytest.fail(
                "No issue or PR in the primary repo carries a non-image BODY "
                "attachment. Attach one via the GitHub UI — a comment attachment will "
                "not do, because only body attachments are built during the base sync."
            )
        return cases

    @pytest.mark.order(6)
    async def test_tc_gh_attach_001_base_sync_attachment_records(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-ATTACH-001: issue and PR body attachments become FileRecords.

        Both sides are asserted because they come from two separate call sites —
        ``issues.py:266`` and ``pull_requests.py:180`` — that merely happen to look
        alike today. A change to one and not the other is exactly the drift that
        leaves PR attachments silently unsearchable.
        """
        connector_id = github_connector["connector_id"]
        cases = self._body_attachment_cases(github_connector)

        for label, parent_external_id, attachment_url in cases:
            attachment_id = _attachment_key(attachment_url, parent_external_id)
            # Polled, not read once: the fixture's sync wait returns when the record
            # count settles, which a batched sync can satisfy mid-flight. Nothing
            # streams between here and the sync, so a record that turns up during the
            # poll still came from the base sync.
            parent = await wait_for_record_by_external_id(
                graph_provider, connector_id, parent_external_id,
                timeout=GH_SYNC_WAIT_SEC,
                description=f"{label} parent record",
            )
            await wait_for_record_by_external_id(
                graph_provider, connector_id, attachment_id,
                timeout=GH_SYNC_WAIT_SEC,
                description=(
                    f"the {label} body attachment FileRecord, keyed by its URL and its "
                    f"parent ({attachment_id!r}) and built by the base sync"
                ),
            )
            attachment = await graph_provider.get_typed_record_by_external_id(
                connector_id, attachment_id,
            )
            assert attachment is not None, (
                f"the {label} attachment exists as a record but has no typed FileRecord"
            )

            assert getattr(attachment.record_type, 'value', attachment.record_type) == RecordType.FILE.value
            assert attachment.is_file is True
            assert attachment.external_record_id == attachment_id
            assert attachment.parent_external_record_id == parent_external_id
            assert attachment.external_record_group_id == parent.external_record_group_id, (
                f"the {label} attachment must sit in its parent's record group, so it "
                "resolves through the same ACL"
            )
            # Chat citation enrichment reads these two off the record doc rather than
            # the PARENT_CHILD edge, so a wrong parent_node_id dangles silently.
            assert attachment.is_dependent_node is True
            assert str(attachment.parent_node_id) == str(parent.id), (
                f"{label} attachment parent_node_id must be the parent's true DB id"
            )
            assert attachment.weburl == parent.weburl, (
                "weburl is the user-facing parent page; the raw download URL stays in "
                "external_record_id, which is what content streaming reads"
            )

            extension = attachment_url.rsplit(".", 1)[-1].lower()
            assert attachment.extension == extension
            assert attachment.mime_type == getattr(
                MimeTypes, extension.upper(), MimeTypes.UNKNOWN
            ).value
            assert attachment.preview_renderable is True
            logger.info("TC-GH-ATTACH-001: %s attachment (.%s) validated", label, extension)

        logger.info(
            "TC-GH-ATTACH-001 passed: base sync built %s attachment(s)",
            " + ".join(label for label, _, _ in cases),
        )

    @pytest.mark.order(7)
    async def test_tc_gh_attach_002_attachment_indexing(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-ATTACH-002: both attachment records reach COMPLETED.

        An attachment that is created but never handed to the pipeline is invisible to
        search while looking perfectly healthy in the graph, which is why the terminal
        state is asserted and not merely the record's existence.

        Settle-then-assert rather than poll-for-COMPLETED: a FAILED attachment reports
        itself immediately instead of burning the whole timeout and then blaming it.
        """
        connector_id = github_connector["connector_id"]
        terminal = {
            ProgressStatus.COMPLETED.value,
            ProgressStatus.FAILED.value,
            ProgressStatus.AUTO_INDEX_OFF.value,
        }

        cases = self._body_attachment_cases(github_connector)

        for label, parent_external_id, attachment_url in cases:
            attachment_id = _attachment_key(attachment_url, parent_external_id)

            async def _settled(url: str = attachment_id) -> bool:
                record = await graph_provider.get_record_by_external_id(connector_id, url)
                return bool(record) and str(
                    getattr(record, "indexing_status", "")
                ) in terminal

            await wait_until_graph_condition(
                connector_id,
                check=_settled,
                timeout=GH_INDEXING_WAIT_SEC,
                description=f"indexing to settle on the {label} attachment",
            )

            record = await graph_provider.get_record_by_external_id(
                connector_id, attachment_id,
            )
            status = str(record.indexing_status)
            assert status != ProgressStatus.AUTO_INDEX_OFF.value, (
                f"the {label} attachment is AUTO_INDEX_OFF under default filters. "
                "Attachments inherit their parent's indexing filter "
                "(comments.py::_attachments_indexing_enabled), so either that filter is "
                "off or enable_manual_sync is set — the latter disables every indexing "
                "filter at once."
            )
            assert status == ProgressStatus.COMPLETED.value, (
                f"the {label} attachment settled at {status!r}, not COMPLETED"
            )
            logger.info("TC-GH-ATTACH-002: %s attachment -> %s", label, status)

        logger.info(
            "TC-GH-ATTACH-002 passed: %s attachment(s) indexed",
            " + ".join(label for label, _, _ in cases),
        )


# =============================================================================
# TestGitHubTeamsPullRequests
# =============================================================================


class TestGitHubTeamsPullRequests:

    @pytest.mark.order(9)
    async def test_tc_gh_pr_001_pull_request_properties(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-PR-001: merged PR has correct PULL_REQUEST properties + edges."""
        connector_id = github_connector["connector_id"]
        repo_id = github_connector["primary_repo"]["id"]
        pr = github_connector["merged_pr"]
        if not pr:
            pytest.skip("No merged PR in the primary repo — seed one (see README.md)")

        # Singular "pull", unlike the plural "issues".
        external_id = f"{repo_id}/pull/{pr['number']}"
        actual = await graph_provider.get_typed_record_by_external_id(connector_id, external_id)
        assert actual is not None, f"typed PULL_REQUEST record missing for {external_id}"

        expected = GitHubExpected.pull_request_record(
            pr, connector_id=connector_id, repo_id=repo_id,
            emails=github_connector["app_user_emails"],
        )
        await assert_graph_entity_with_edges(
            expected, actual, entity="pull_request_record",
            connector_id=connector_id, graph_provider=graph_provider,
            skip_compare=_RECORD_SKIP,
        )
        assert str(actual.status) == "DONE", (
            "a merged PR maps to DONE via merged_at; reading `.merged` instead would "
            "both be wrong on the listing payload and force a per-PR fetch"
        )

        logger.info("TC-GH-PR-001 passed: PR #%s validated", pr["number"])

    @pytest.mark.order(10)
    async def test_tc_gh_pr_blocks_001_streamed_blocks(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
        pipeshub_client: PipeshubClient,
    ) -> None:
        """TC-GH-PR-BLOCKS-001: streamed PR blocks vs snapshot.

        Covers description, commit list, per-file diffs with their inline review
        threads, and conversation comments — the whole PR block builder in one compare.
        """
        connector_id = github_connector["connector_id"]
        repo_id = github_connector["primary_repo"]["id"]
        number = github_connector["blocks_pr_number"]
        external_id = f"{repo_id}/pull/{number}"

        record = await graph_provider.get_record_by_external_id(connector_id, external_id)
        assert record is not None, (
            f"frozen blocks PR #{number} not synced. Set GH_TEAMS_BLOCKS_PR_NUMBER to a "
            "PR that exists in the primary repo."
        )

        resp = pipeshub_client.stream_record(record.id)
        assert resp.status_code == 200, f"stream_record HTTP {resp.status_code}"
        assert "application/blocks" in (resp.headers.get("content-type") or "").lower()

        parsed = await parse_connector_blocks_via_processor(resp.content)
        actual = normalize_blocks_container(parsed)
        if os.getenv(ENV_BLOCKS_BOOTSTRAP) == "1":
            bootstrap_expected(PR_BLOCKS_PATH, actual)
        expected = load_expected(PR_BLOCKS_PATH)
        keep_actual_if_different(PR_BLOCKS_PATH, actual, expected)
        assert actual == expected, (
            "Parsed PR blocks do not match the expected snapshot. If the fixture PR was "
            f"edited, regenerate with {ENV_BLOCKS_BOOTSTRAP}=1 and review."
        )
        logger.info("TC-GH-PR-BLOCKS-001 passed: PR #%s blocks validated", number)


# =============================================================================
# TestGitHubTeamsCodeFiles
# =============================================================================


class TestGitHubTeamsCodeFiles:

    @pytest.mark.order(11)
    async def test_tc_gh_code_001_code_and_folder_properties(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
        github_rest: GitHubAsyncRESTClient,
    ) -> None:
        """TC-GH-CODE-001: CodeFileRecord and folder FileRecord properties."""
        connector_id = github_connector["connector_id"]
        repo = github_connector["primary_repo"]
        tree = github_connector["primary_tree"]
        path = github_connector["nested_code_path"]
        if not path:
            pytest.skip("No nested code path in the primary repo — seed one (see README.md)")

        blob = next(
            (e for e in tree if e.get("path") == path and e.get("type") == "blob"), None,
        )
        assert blob and blob.get("sha"), f"no blob sha for {path}"
        # Nothing in this suite pushes to the primary repo, so its head is still the
        # commit the full sync read the tree at.
        head = await get_branch_head(
            github_rest, github_connector["org"], repo["name"], repo["default_branch"],
        )

        external_id = f"/{repo['id']}/blob/{path}"
        actual = await graph_provider.get_typed_record_by_external_id(connector_id, external_id)
        assert actual is not None, f"typed CODE_FILE record missing for {external_id}"
        await assert_graph_entity_with_edges(
            GitHubExpected.code_file_record(
                repo=repo, path=path, sha=blob["sha"], size=blob.get("size"),
                commit_sha=head, connector_id=connector_id,
            ),
            actual, entity="code_file_record",
            connector_id=connector_id, graph_provider=graph_provider,
            skip_compare=_CODE_SKIP,
        )

        # Folder record for the file's immediate parent.
        parent_path = path.rpartition("/")[0]
        folder_external = f"/{repo['id']}/tree/{parent_path}"
        folder = await graph_provider.get_typed_record_by_external_id(
            connector_id, folder_external,
        )
        assert folder is not None, f"folder record missing for {folder_external}"
        assert folder.is_file is False, (
            "folder records must carry is_file=False. A past incident rebuilt records "
            "from bare graph nodes, defaulting is_file to True and flipping every "
            "touched folder into a file."
        )

        # Extensionless files get extension=None, not "".
        ext_path = github_connector["extensionless_code_path"]
        if ext_path:
            ext_record = await graph_provider.get_typed_record_by_external_id(
                connector_id, f"/{repo['id']}/blob/{ext_path}",
            )
            assert ext_record is not None, f"record missing for {ext_path}"
            assert ext_record.extension is None, (
                f"{ext_path} has no extension, so extension must be None, not "
                f"{ext_record.extension!r}"
            )
        logger.info("TC-GH-CODE-001 passed: %s + parent folder validated", path)

    @pytest.mark.order(12)
    async def test_tc_gh_code_hier_001_folder_hierarchy(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-CODE-HIER-001: full PARENT_CHILD chain + folder inventory."""
        connector_id = github_connector["connector_id"]
        repo = github_connector["primary_repo"]
        tree = github_connector["primary_tree"]
        path = github_connector["nested_code_path"]
        if not path or "/" not in path:
            pytest.skip("No nested code path in the primary repo — seed one (see README.md)")

        # Walk file → parent → ... → root, asserting each link.
        current = f"/{repo['id']}/blob/{path}"
        segments = path.split("/")[:-1]
        for depth in range(len(segments), 0, -1):
            expected_parent = f"/{repo['id']}/tree/{'/'.join(segments[:depth])}"
            actual_parent = await graph_provider.get_record_parent_external_id(
                connector_id, current,
            )
            assert actual_parent == expected_parent, (
                f"parent of {current} is {actual_parent!r}, expected {expected_parent!r}"
            )
            incoming = await graph_provider.get_record_incoming_relations(
                connector_id, current, "PARENT_CHILD",
            )
            assert expected_parent in incoming, (
                f"PARENT_CHILD {expected_parent} → {current} missing ({incoming!r})"
            )
            current = expected_parent

        # Top-level folder has no parent.
        root_parent = await graph_provider.get_record_parent_external_id(connector_id, current)
        assert root_parent in (None, ""), (
            f"top-level folder {current} must have no parent, got {root_parent!r}"
        )

        # Folder inventory: one record per distinct directory the synced files imply.
        expected_dirs = tree_dirs(tree)
        folder_count = await graph_provider.count_records_by_type(
            connector_id, RecordType.FILE.value, scoped=True,
        )
        assert folder_count >= len(expected_dirs), (
            f"graph has {folder_count} FILE records but the primary repo alone implies "
            f"{len(expected_dirs)} directories"
        )
        for directory in sorted(expected_dirs):
            assert await graph_provider.get_record_by_external_id(
                connector_id, f"/{repo['id']}/tree/{directory}",
            ), f"folder record missing for directory {directory!r}"
        logger.info("TC-GH-CODE-HIER-001 passed: %d directories", len(expected_dirs))

    @pytest.mark.order(13)
    async def test_tc_gh_code_ts_001_source_timestamps(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-CODE-TS-001: code files and folders carry source timestamps.

        The backfill that fills these is scheduled fire-and-forget AFTER run_sync
        returns, so it is still running when the sync reports finished. This polls for
        arrival and never asserts absence — a snapshot assertion here is a guaranteed
        flake, in either direction.
        """
        connector_id = github_connector["connector_id"]
        repo = github_connector["primary_repo"]
        path = github_connector["nested_code_path"]
        if not path:
            pytest.skip("No nested code path in the primary repo — seed one (see README.md)")

        file_external = f"/{repo['id']}/blob/{path}"
        folder_external = f"/{repo['id']}/tree/{path.rpartition('/')[0]}"

        async def _dated(external_id: str) -> bool:
            record = await graph_provider.get_record_by_external_id(connector_id, external_id)
            return bool(
                record
                and getattr(record, "source_created_at", None)
                and getattr(record, "source_updated_at", None)
            )

        await wait_until_graph_condition(
            connector_id,
            check=lambda: _dated(file_external),
            timeout=GH_TIMESTAMP_BACKFILL_WAIT_SEC,
            description=f"source timestamps on {path}",
        )
        await wait_until_graph_condition(
            connector_id,
            check=lambda: _dated(folder_external),
            timeout=GH_TIMESTAMP_BACKFILL_WAIT_SEC,
            description=f"aggregated timestamps on folder {folder_external}",
        )

        file_record = await graph_provider.get_record_by_external_id(connector_id, file_external)
        folder_record = await graph_provider.get_record_by_external_id(connector_id, folder_external)
        assert folder_record.source_created_at <= file_record.source_created_at, (
            "a folder's created date is the MIN over its children, so it cannot be "
            "later than a file it contains"
        )
        assert folder_record.source_updated_at >= file_record.source_updated_at, (
            "a folder's updated date is the MAX over its children, so it cannot be "
            "earlier than a file it contains"
        )
        logger.info("TC-GH-CODE-TS-001 passed: file and folder timestamps aggregate correctly")


# =============================================================================
# TestGitHubTeamsPermissions
# =============================================================================


class TestGitHubTeamsPermissions:

    @pytest.mark.order(14)
    async def test_tc_gh_perm_001_private_repo_acl(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-PERM-001: private repo — collaborator ACL on the repo group only.

        The ACL lives on the ``{repo.id}`` group alone; the three child groups carry an
        empty ACL and an INHERIT_PERMISSIONS edge, so a record resolves in two hops.
        Writing the same ACL four times would work but quadruples the delete-and-recreate
        cost on every sync.
        """
        connector_id = github_connector["connector_id"]
        repo = github_connector["primary_repo"]
        emails = github_connector["app_user_emails"]

        repo_group_perms = await graph_provider.count_permission_edges_to_record_groups(
            connector_id, str(repo["id"]),
        )
        expected_grants = expected_repo_grant_emails(
            github_connector["primary_collaborators"], emails,
        )
        assert repo_group_perms == len(expected_grants), (
            f"repo group has {repo_group_perms} PERMISSION edge(s), expected "
            f"{len(expected_grants)} ({sorted(expected_grants)}). A principal with no "
            "PipesHub identity has nothing to grant to, a custom repository role maps "
            "to no PermissionType, and grants are deduped per email — all three "
            "legitimately reduce the count."
        )

        repo_group = await graph_provider.get_record_group_by_external_id(
            connector_id, str(repo["id"]),
        )
        assert repo_group is not None

        # The count above proves how many principals were granted, not that the edges
        # themselves are well-formed. Check each one: it exists, there is exactly one,
        # it points user -> repo group, and it is a USER permission carrying a valid
        # role. The specific level is deliberately NOT pinned — that mapping is product
        # policy and may change; what must hold is that the edge is correctly shaped.
        checked_roles = 0
        for collaborator in github_connector["primary_collaborators"]:
            source_id = str(collaborator.get("id"))
            # A collaborator on a custom repository role maps to no PermissionType and
            # correctly gets no edge, so those are skipped rather than asserted on.
            grantable = expected_role_for_collaborator(collaborator)
            if not emails.get(source_id) or grantable is None:
                continue
            user = await graph_provider.get_user_by_source_id(
                source_user_id=source_id, connector_id=connector_id,
            )
            assert user is not None, f"AppUser missing for granted collaborator {source_id}"
            edges = await graph_provider.find_edges_between(
                CollectionNames.USERS.value, user.id,
                CollectionNames.RECORD_GROUPS.value, repo_group.id,
                CollectionNames.PERMISSION.value,
            )
            assert len(edges) == 1, (
                f"{collaborator.get('login')} should hold exactly one PERMISSION edge "
                f"to the repo group, found {len(edges)}"
            )
            props = edges[0]
            assert props.get("type") == "USER", (
                f"a collaborator grant must be a USER permission, got {props.get('type')!r}"
            )
            assert props.get("role") in _VALID_PERMISSION_ROLES, (
                f"{collaborator.get('login')} holds edge role {props.get('role')!r}, "
                f"which is not a PermissionType ({sorted(_VALID_PERMISSION_ROLES)})"
            )
            checked_roles += 1
        assert checked_roles, (
            "no collaborator role could be verified — every collaborator either failed "
            "to resolve to a PipesHub identity or carries a custom repository role"
        )

        for kind in ("work-items", "pull-requests", "code-repository"):
            child_perms = await graph_provider.count_permission_edges_to_record_groups(
                connector_id, f"{repo['id']}-{kind}",
            )
            assert child_perms == 0, (
                f"child group {kind} must carry an EMPTY ACL and inherit from the repo "
                f"group, but has {child_perms} PERMISSION edge(s)"
            )
            child_group = await graph_provider.get_record_group_by_external_id(
                connector_id, f"{repo['id']}-{kind}",
            )
            # inherit_permissions is not hydrated on read-back, so assert the edge.
            assert await _group_edge_count(
                graph_provider, from_group=child_group, to_group=repo_group,
                edge_collection=CollectionNames.INHERIT_PERMISSIONS.value,
            ) == 1, f"child group {kind} does not inherit from the repo group"

        # A private repo has no visibility floor: access comes solely from collaborators.
        assert repo.get("visibility") == "private"
        logger.info(
            "TC-GH-PERM-001 passed: %d grant(s) on the repo group, %d role(s) verified",
            repo_group_perms, checked_roles,
        )

    @pytest.mark.order(15)
    async def test_tc_gh_perm_002_public_repo_org_grant(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
        pipeshub_client: PipeshubClient,
    ) -> None:
        """TC-GH-PERM-002: public repo — the visibility-derived ORG grant.

        A public repo is readable by anyone with a GitHub account, so the ORG grant
        reaches the PipesHub users linked to a GitHub account, and no one else.

        The org group *does* legitimately carry an ORG edge — it accumulates the union
        of every repo's grants. What keeps that union from leaking is that nothing
        inherits FROM it: the repo group deliberately does not, which is what this test
        asserts alongside the grant itself.

        An instance syncs exactly one repository, so the public repo gets its own
        connector here. The shared fixture connector holds only the private primary
        repo, which is where the negative half is asserted.
        """
        primary = github_connector["primary_repo"]
        public = github_connector["public_repo"]

        # The mirror image first: a PRIVATE repo has no visibility floor, so it must
        # carry no org-wide grant at all. Without this the ORG assertion below would
        # still pass if the connector handed every repo an ORG grant regardless of
        # visibility.
        private_group = await graph_provider.get_record_group_by_external_id(
            github_connector["connector_id"], str(primary["id"]),
        )
        assert private_group is not None, "private primary repo record group missing"
        private_org_edges = await graph_provider.find_edges_between(
            CollectionNames.ORGS.value, pipeshub_client.org_id,
            CollectionNames.RECORD_GROUPS.value, private_group.id,
            CollectionNames.PERMISSION.value,
        )
        assert not private_org_edges, (
            f"private repo {primary['full_name']} carries an org-wide PERMISSION edge; "
            "access to a private repo must come solely from collaborators"
        )

        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=github_connector["token"], name=_connector_name("perm-public"),
            filters=sync_filters(repo_ids=list_filter("in", [public["full_name"]])),
            min_records=1,
        ) as connector_id:
            public_group = await graph_provider.get_record_group_by_external_id(
                connector_id, str(public["id"]),
            )
            assert public_group is not None, "public repo record group missing"

            # The ORG grant is materialised as a PERMISSION edge from the organization
            # node to the record group. Counting edges alone would pass on collaborator
            # grants and never notice the visibility-derived one was missing.
            org_edges = await graph_provider.find_edges_between(
                CollectionNames.ORGS.value, pipeshub_client.org_id,
                CollectionNames.RECORD_GROUPS.value, public_group.id,
                CollectionNames.PERMISSION.value,
            )
            assert org_edges, (
                f"public repo {public['full_name']} has no organization → record-group "
                "PERMISSION edge; the visibility-derived Permission(READ, ORG) is missing"
            )
            org_props = org_edges[0]
            assert org_props.get("type") == "ORG", (
                f"the visibility grant must be an ORG permission, got {org_props.get('type')!r}"
            )
            assert org_props.get("role") in _VALID_PERMISSION_ROLES, (
                f"ORG grant carries role {org_props.get('role')!r}, which is not a "
                f"PermissionType ({sorted(_VALID_PERMISSION_ROLES)})"
            )
            repo_group_perms = await graph_provider.count_permission_edges_to_record_groups(
                connector_id, str(public["id"]),
            )

            # The ORG grant reaches only users linked to a GitHub account: people without
            # an account in GitHub read nothing, so the org's All team never passes the gate.
            gate_edges = await _team_gate_edges(graph_provider, pipeshub_client.org_id, connector_id)
            assert not gate_edges, (
                f"public-repo connector has {len(gate_edges)} (Teams all_{{org}})→(App) "
                "USER_APP_RELATION gate edge(s); expected none"
            )

            # The org group legitimately carries the union of every repo's grants, which
            # is why nothing may inherit FROM it — the repo group deliberately does not.
            org_group = await graph_provider.get_record_group_by_external_id(
                connector_id, f"org-{github_connector['org_id']}",
            )
            assert org_group is not None
            assert await _group_edge_count(
                graph_provider, from_group=public_group, to_group=org_group,
                edge_collection=CollectionNames.INHERIT_PERMISSIONS.value,
            ) == 0, (
                "the public repo group must not inherit from the org group; the org group "
                "holds the union of every repo's grants in this org"
            )
        logger.info(
            "TC-GH-PERM-002 passed: %d grant(s) on the public repo group",
            repo_group_perms,
        )

    @pytest.mark.order(15)
    async def test_tc_gh_perm_003_colleague_without_github_account(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
        pipeshub_client: PipeshubClient,
        second_user: SecondUser,
        github_rest: Any,
    ) -> None:
        """TC-GH-PERM-003: what a colleague with no GitHub account can open.

        PERM-001 and PERM-002 check the edges; this asks the product, as a fresh org
        member with no GitHub account. Neither the private repo's issue nor the public
        repo's content opens, whatever signed-out visitors see on github.com, and neither
        connector is listed. The public half waits for the record to be synced first, so
        it cannot pass on a record that is simply missing.
        """
        primary = github_connector["primary_repo"]
        issue = github_connector["reference_issue"]
        private_record = await graph_provider.get_record_by_external_id(
            github_connector["connector_id"], f"{primary['id']}/issues/{issue['number']}",
        )
        assert private_record is not None, f"private issue #{issue['number']} missing"
        wait_for_record_access(
            second_user, private_record.id, expect_access=False,
            description=f"issue #{issue['number']} in private repo {primary['full_name']}",
        )

        public = github_connector["public_repo"]
        # A named file rather than whatever the graph returns first, so a failure says
        # which record and does not depend on query order.
        public_paths = sorted(blob_paths(await get_tree(
            github_rest, github_connector["org"], public["name"], public["default_branch"],
        )))
        assert public_paths, f"public repo {public['full_name']} has no files to open"
        public_path = public_paths[0]
        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=github_connector["token"], name=_connector_name("perm-colleague"),
            filters=sync_filters(repo_ids=list_filter("in", [public["full_name"]])),
            min_records=1,
        ) as connector_id:
            public_record = await wait_for_record_by_external_id(
                graph_provider, connector_id, f"/{public['id']}/blob/{public_path}",
                description=f"{public_path} from public repo {public['full_name']}",
            )
            wait_for_record_access(
                second_user, public_record.id, expect_access=False,
                description=f"{public_path} in public repo {public['full_name']}",
            )

            # The gate also decides which team connectors a non-admin is listed: the
            # colleague has no GitHub account, so neither connector is listed.
            listed = _team_connector_ids(second_user)
            assert connector_id not in listed, (
                f"public-repo connector {connector_id} is listed for {second_user.email}, "
                "who has no GitHub account"
            )
            assert github_connector["connector_id"] not in listed, (
                f"private-repo connector {github_connector['connector_id']} is listed for "
                f"{second_user.email}, who is no collaborator on {primary['full_name']}"
            )
        logger.info("TC-GH-PERM-003 passed: private and public refused, neither connector listed")


# =============================================================================
# TestGitHubTeamsIndexing
# =============================================================================


class TestGitHubTeamsIndexing:

    @pytest.mark.order(16)
    async def test_tc_gh_idx_001_indexing_terminal_state(
        self,
        github_connector: dict[str, Any],
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-IDX-001: issue, PR and code file reach COMPLETED; oversized file is
        AUTO_INDEX_OFF with a reason."""
        connector_id = github_connector["connector_id"]
        repo = github_connector["primary_repo"]
        repo_id = repo["id"]

        targets = [f"{repo_id}/issues/{github_connector['reference_issue']['number']}"]
        if github_connector["merged_pr"]:
            targets.append(f"{repo_id}/pull/{github_connector['merged_pr']['number']}")
        if github_connector["nested_code_path"]:
            targets.append(f"/{repo_id}/blob/{github_connector['nested_code_path']}")

        async def _completed(external_id: str) -> bool:
            record = await graph_provider.get_record_by_external_id(connector_id, external_id)
            return bool(
                record
                and str(getattr(record, "indexing_status", "")) == ProgressStatus.COMPLETED.value
            )

        for external_id in targets:
            await wait_until_graph_condition(
                connector_id,
                check=lambda eid=external_id: _completed(eid),
                timeout=GH_INDEXING_WAIT_SEC,
                description=f"indexing COMPLETED for {external_id}",
            )

        oversized = os.getenv(ENV_OVERSIZED_PATH)
        if oversized:
            record = await graph_provider.get_record_by_external_id(
                connector_id, f"/{repo_id}/blob/{oversized}",
            )
            assert record is not None, (
                f"oversized file {oversized} must still get a record — it stays visible "
                "and name-searchable, only its content is not indexed"
            )
            assert str(record.indexing_status) == ProgressStatus.AUTO_INDEX_OFF.value
            assert record.reason, "an AUTO_INDEX_OFF oversized file must carry a reason"
        else:
            logger.info(
                "TC-GH-IDX-001: %s unset — oversized-file handling not exercised",
                ENV_OVERSIZED_PATH,
            )
        logger.info("TC-GH-IDX-001 passed: %d record(s) indexed", len(targets))

    @pytest.mark.order(17)
    async def test_tc_gh_ckpt_001_sync_points(
        self,
        github_connector: dict[str, Any],
        github_rest: Any,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-CKPT-001: one checkpoint per per-repo data group, at the right value.

        Three independent checkpoints keyed ``GITHUB TEAMS/{repo_id}-{kind}/`` — note
        the space in the connector name and the trailing slash from the empty entity
        id. Issues and PRs store the sweep's high-water ``updated_at``; code stores the
        default-branch HEAD. A missing or stale checkpoint is invisible in the graph:
        the next sync silently re-walks the whole repo and re-upserts every record,
        which is a reindex storm nothing else in this suite can see.

        Exact values, not presence: the primary repo is read-only, so each watermark
        must equal the newest ``updated_at`` GitHub reports for the listing the
        connector reads, and the code checkpoint must sit on HEAD. GitHub's issues
        listing holds the pull requests too, and the sweep moves past both: stopping
        at the newest issue would list every later pull request again on each sync.
        """
        connector_id = github_connector["connector_id"]
        repo = github_connector["primary_repo"]
        repo_id = repo["id"]

        def key(kind: str) -> str:
            return f"{Connectors.GITHUB_TEAMS.value}/{repo_id}-{kind}/"

        issues_listing = await list_issues_and_pulls(
            github_rest, github_connector["org"], repo["name"],
        )
        watermarks: dict[str, int] = {
            "work-items": max(epoch_ms(i["updated_at"]) for i in issues_listing),
        }
        if github_connector["primary_pulls"]:
            watermarks["pull-requests"] = max(
                epoch_ms(p["updated_at"]) for p in github_connector["primary_pulls"]
            )
        else:
            logger.warning(
                "PR CHECKPOINT COVERAGE INACTIVE: %s has no pull requests", repo["full_name"],
            )

        for kind, expected in watermarks.items():
            point = await graph_provider.get_sync_point(connector_id, key(kind))
            assert point, (
                f"no sync point stored for {key(kind)}; the next sync re-walks every "
                f"{kind.replace('-', ' ')} in the repo instead of the delta"
            )
            actual = point.get("last_sync_time")
            assert actual is not None and int(actual) == expected, (
                f"{key(kind)} is at {actual!r}, expected {expected} — the newest "
                f"updated_at on the primary repo's {kind.replace('-', ' ')} listing. "
                "The sweep advances this to its high-water mark only after every page "
                "succeeds, so a different value means the sweep stopped early or the "
                "watermark was computed from the wrong field."
            )

        code_key = key("code-repository")
        code_point = await graph_provider.get_sync_point(connector_id, code_key)
        assert code_point, f"no sync point stored for {code_key}"
        head = await get_branch_head(
            github_rest, github_connector["org"], repo["name"], repo["default_branch"],
        )
        assert code_point.get("last_commit_sha") == head, (
            f"code checkpoint is {code_point.get('last_commit_sha')!r} but the branch "
            f"HEAD is {head!r}; the next incremental sync compares from the wrong commit"
        )
        # A default-branch rename is detected by comparing the stored name, and forces
        # a full re-baseline; a wrong stored name either misses the rename or forces a
        # re-baseline every run.
        assert code_point.get("default_branch") == repo["default_branch"]
        assert code_point.get("full_name") == repo["full_name"]
        logger.info(
            "TC-GH-CKPT-001 passed: %d watermark(s) exact, code at %s",
            len(watermarks), head[:8],
        )


# =============================================================================
# TestGitHubTeamsIncremental — dedicated connectors, mutation repo
# =============================================================================


class TestGitHubTeamsIncremental:
    """Mutation cases. Each owns its connector and asserts only by external id."""

    @pytest.mark.order(18)
    async def test_tc_incr_issue_001_new_issue_and_update(
        self,
        github_connector: dict[str, Any],
        github_rest: Any,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-INCR-ISSUE-001: new issues arrive on the next incremental; an edit bumps
        the version; state changes map to Status; untouched records stay put.

        Three issues share the two resyncs. The parent is edited and closed as
        ``not_planned`` in the update leg (version bump + CANCELLED). A third issue is
        closed as ``completed`` before the first sync ever sees it (straight to DONE).
        The sub-issue is never touched after its link is made: ``since`` is inclusive,
        so the update-leg sweep re-fetches it anyway, and an unchanged revision must
        come back as an idempotent upsert rather than a new version — a resync that
        bumps untouched records re-embeds the whole repo every run.
        """
        state = github_connector
        org = state["org"]
        repo_name = state["mutation_repo_name"]
        repo_id = state["mutation_repo"]["id"]

        parent_num: int | None = None
        child_num: int | None = None
        done_num: int | None = None
        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("incr-issue"),
            filters=_mutation_filters(state),
        ) as connector_id:
            try:
                parent = await create_issue(
                    github_rest, org, repo_name,
                    title=artifact_title("IncrIssue"), body="Incremental sync test issue.",
                )
                parent_num = parent["number"]
                child = await create_issue(
                    github_rest, org, repo_name,
                    title=artifact_title("SubIssue"), body="Sub-issue of the above.",
                )
                child_num = child["number"]
                done = await create_issue(
                    github_rest, org, repo_name,
                    title=artifact_title("DoneIssue"),
                    body="Closed as completed before the first sync.",
                )
                done_num = done["number"]
                await update_issue(
                    github_rest, org, repo_name, done_num,
                    state="closed", state_reason="completed",
                )

                sub_issues_supported = True
                try:
                    await add_sub_issue(github_rest, org, repo_name, parent_num, child["id"])
                except Exception as e:
                    sub_issues_supported = False
                    logger.info(
                        "TC-INCR-ISSUE-001: sub-issue link unavailable (%s); hierarchy "
                        "assertion skipped", e,
                    )

                await _resync(pipeshub_client, graph_provider, connector_id)

                parent_external = f"{repo_id}/issues/{parent_num}"
                child_external = f"{repo_id}/issues/{child_num}"
                done_external = f"{repo_id}/issues/{done_num}"
                before = await wait_for_record_by_external_id(
                    graph_provider, connector_id, parent_external,
                    description="TC-INCR-ISSUE-001 new issue (the `since` clock)",
                )
                child_before = await wait_for_record_by_external_id(
                    graph_provider, connector_id, child_external,
                    description="TC-INCR-ISSUE-001 second new issue",
                )
                await wait_for_record_by_external_id(
                    graph_provider, connector_id, done_external,
                    description="TC-INCR-ISSUE-001 pre-closed issue",
                )
                done_record = await graph_provider.get_typed_record_by_external_id(
                    connector_id, done_external,
                )
                assert done_record is not None, "typed record missing for the pre-closed issue"
                assert _status_value(done_record) == "DONE", (
                    f"an issue closed as completed must map to DONE, got "
                    f"{done_record.status!r}"
                )

                if sub_issues_supported:
                    child_record = await graph_provider.get_record_by_external_id(
                        connector_id, child_external,
                    )
                    assert str(child_record.parent_external_record_id) == parent_external, (
                        "sub-issue link created before the sync must produce a parent "
                        f"reference, got {child_record.parent_external_record_id!r}"
                    )

                # --- update leg ---
                old_version = int(before.version)
                new_title = artifact_title("Edited")
                # Title edit and a not_planned close in one PATCH, so the resync that
                # proves the version bump also proves the CANCELLED mapping.
                await update_issue(
                    github_rest, org, repo_name, parent_num,
                    title=new_title, state="closed", state_reason="not_planned",
                )
                await add_comment(
                    github_rest, org, repo_name, parent_num, "Comment added by TC-INCR-ISSUE-001.",
                )
                pipeshub_client.wait(5)
                await _resync(pipeshub_client, graph_provider, connector_id)

                after = await graph_provider.get_record_by_external_id(
                    connector_id, parent_external,
                )
                assert after is not None, "record disappeared after update"
                assert after.version == old_version + 1, (
                    f"expected version {old_version + 1}, got {after.version}"
                )
                assert new_title in (after.record_name or ""), (
                    f"edited title not reflected: {after.record_name!r}"
                )
                live = await get_issue(github_rest, org, repo_name, parent_num)
                assert str(after.external_revision_id) == str(epoch_ms(live["updated_at"])), (
                    "external_revision_id must track the source updated_at in epoch ms"
                )
                after_typed = await graph_provider.get_typed_record_by_external_id(
                    connector_id, parent_external,
                )
                assert after_typed is not None, "typed record missing after update"
                assert _status_value(after_typed) == "CANCELLED", (
                    f"an issue closed as not_planned must map to CANCELLED, got "
                    f"{after_typed.status!r}; collapsing it to DONE loses the difference "
                    "between finished and abandoned work"
                )

                child_after = await graph_provider.get_record_by_external_id(
                    connector_id, child_external,
                )
                assert child_after is not None, "the untouched sub-issue disappeared"
                assert child_after.id == child_before.id, (
                    "the untouched sub-issue must keep its record vertex"
                )
                assert child_after.version == child_before.version, (
                    f"the untouched sub-issue's version moved {child_before.version} → "
                    f"{child_after.version}. An unchanged revision must be an idempotent "
                    "upsert; bumping it re-queues every untouched issue for indexing on "
                    "every sync."
                )
                assert child_after.external_revision_id == child_before.external_revision_id
                logger.info(
                    "TC-INCR-ISSUE-001 passed: version %s → %s, CANCELLED + DONE mapped, "
                    "untouched sub-issue stable", old_version, after.version,
                )
            finally:
                for number in (done_num, child_num, parent_num):
                    if number:
                        await delete_issue(github_rest, org, repo_name, number)

    @pytest.mark.order(19)
    async def test_tc_incr_pr_001_update_only(
        self,
        github_connector: dict[str, Any],
        github_rest: Any,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-INCR-PR-001: editing an existing PR updates the SAME record.

        This case deliberately creates **no** pull request. GitHub has no API to delete
        one — not REST, not a ``deletePullRequest`` GraphQL mutation — so a PR opened
        per run would accumulate in the mutation repo forever. Instead one long-lived
        PR is pinned (``GH_INCR_PR_NUMBER``) and every run pushes a commit, edits the
        description and adds a comment to it.

        Assertions are written to survive a concurrent run touching the same PR:
        version must *increase* rather than land on an exact number, and the revision
        is compared against the value read live at assert time.
        """
        state = github_connector
        org = state["org"]
        repo_name = state["mutation_repo_name"]
        repo_id = state["mutation_repo"]["id"]
        number = GH_INCR_PR_NUMBER

        pr = await get_pull(github_rest, org, repo_name, number)
        if pr.get("state") != "open":
            pytest.skip(
                f"pinned PR #{number} is {pr.get('state')}; it must stay open — see "
                "GH_TEAMS_INCR_PR_NUMBER"
            )
        head_branch = pr["head"]["ref"]
        comment_id: int | None = None

        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("incr-pr"),
            filters=_mutation_filters(state), min_records=1,
        ) as connector_id:
            try:
                external_id = f"{repo_id}/pull/{number}"
                before = await wait_for_record_by_external_id(
                    graph_provider, connector_id, external_id,
                    description="TC-INCR-PR-001 pinned PR baseline",
                )
                before_id = before.id
                before_version = int(before.version)
                # last_commit_sha lives on PullRequestRecord, not on the base Record
                # that get_record_by_external_id returns — reading it off the untyped
                # record silently yields None on both sides and the comparison below
                # can never fail.
                before_typed = await graph_provider.get_typed_record_by_external_id(
                    connector_id, external_id,
                )
                assert before_typed is not None, f"typed PR record missing for {external_id}"
                before_sha = before_typed.last_commit_sha
                assert before_sha, (
                    "baseline PR record carries no last_commit_sha; the connector reads "
                    "it from head.sha on the /pulls listing payload"
                )
                pr_count_before = await graph_provider.count_records_by_type(
                    connector_id, RecordType.PULL_REQUEST.value, scoped=True,
                )

                # The mutation repo carries closed, never-merged PRs left by earlier
                # fixtures, and no read-only repo in the suite has one. One is enough
                # to pin the CANCELLED branch: merged_at is None and state is closed.
                closed = next(
                    (
                        p for p in await list_pulls(github_rest, org, repo_name, state="closed")
                        if p.get("merged_at") is None
                    ),
                    None,
                )
                if closed is None:
                    logger.warning(
                        "CANCELLED PR COVERAGE INACTIVE: %s/%s has no closed unmerged PR",
                        org, repo_name,
                    )
                else:
                    closed_external = f"{repo_id}/pull/{closed['number']}"
                    await wait_for_record_by_external_id(
                        graph_provider, connector_id, closed_external,
                        description="TC-INCR-PR-001 closed unmerged PR",
                    )
                    closed_typed = await graph_provider.get_typed_record_by_external_id(
                        connector_id, closed_external,
                    )
                    assert closed_typed is not None, f"typed PR record missing for {closed_external}"
                    assert _status_value(closed_typed) == "CANCELLED", (
                        f"PR #{closed['number']} is closed with merged_at=None and must map "
                        f"to CANCELLED, got {closed_typed.status!r}"
                    )

                # --- three kinds of update, no creation ---
                await commit_changes(
                    github_rest, org, repo_name, head_branch,
                    [FileChange.upsert(
                        _PINNED_PR_FILE,
                        f"Updated by integration-test run {GH_IT_RUN_ID}.\n",
                    )],
                    message=f"TC-INCR-PR-001 commit ({GH_IT_RUN_ID})",
                    allow_paths=(_PINNED_PR_FILE,),
                )
                await update_pull(
                    github_rest, org, repo_name, number,
                    body=(
                        "Long-lived fixture for `TC-INCR-PR-001`.\n\n"
                        f"Last updated by run `{GH_IT_RUN_ID}`.\n"
                    ),
                )
                comment = await add_comment(
                    github_rest, org, repo_name, number,
                    f"Conversation comment from {PINNED_PR_COMMENT_MARKER} {GH_IT_RUN_ID}.",
                )
                comment_id = comment.get("id")

                pipeshub_client.wait(5)
                await _resync(pipeshub_client, graph_provider, connector_id)

                after = await graph_provider.get_record_by_external_id(connector_id, external_id)
                assert after is not None, "pinned PR record disappeared after update"
                # The identity check is the point: an edit must reuse the record rather
                # than produce a second one.
                assert after.id == before_id, (
                    "an updated PR must reuse its record, not create a new one "
                    f"({before_id} → {after.id})"
                )
                assert after.version > before_version, (
                    f"version must advance after an edit ({before_version} → "
                    f"{after.version})"
                )
                live = await get_pull(github_rest, org, repo_name, number)
                assert str(after.external_revision_id) == str(epoch_ms(live["updated_at"])), (
                    "external_revision_id must track the source updated_at in epoch ms"
                )
                after_typed = await graph_provider.get_typed_record_by_external_id(
                    connector_id, external_id,
                )
                assert after_typed is not None, "typed PR record missing after update"
                assert after_typed.last_commit_sha, "last_commit_sha was cleared by the update"
                assert after_typed.last_commit_sha != before_sha, (
                    "pushing a commit must move last_commit_sha "
                    f"(still {before_sha!r})"
                )
                pr_count_after = await graph_provider.count_records_by_type(
                    connector_id, RecordType.PULL_REQUEST.value, scoped=True,
                )
                assert pr_count_after == pr_count_before, (
                    f"updating a PR must not add a record ({pr_count_before} → "
                    f"{pr_count_after}). Nothing in this suite opens a PR any more, so "
                    "this count is stable even under concurrent runs."
                )
                logger.info(
                    "TC-INCR-PR-001 passed: pinned PR #%s, version %s → %s",
                    number, before_version, after.version,
                )
            finally:
                # The PR is long-lived, so anything this run added to it must come back
                # off or it accumulates one item per run.
                if comment_id:
                    await delete_issue_comment(github_rest, org, repo_name, comment_id)

    @pytest.mark.order(20)
    async def test_tc_incr_code_001_all_deltas(
        self,
        github_connector: dict[str, Any],
        github_rest: Any,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-INCR-CODE-001: new / update / rename / move / delete in one commit set.

        All five in one commit and one resync: a resync costs minutes, and the deltas
        are independent, so splitting them would quadruple the wall clock for no extra
        coverage. Every path is inside ``it/<run_id>/`` — concurrent runs share this
        branch and their files land in the same compare, which is harmless because
        every assertion here is by external id and every added or deleted body carries
        the run id: GitHub pairs a delete with any add of the same blob sha as a rename,
        another run's add included.
        """
        state = github_connector
        org = state["org"]
        repo_name = state["mutation_repo_name"]
        repo = state["mutation_repo"]
        repo_id = repo["id"]
        branch = repo["default_branch"]

        # Paths for this run only.
        steady = it_path("code", "steady.txt")      # never touched after the baseline
        keep = it_path("code", "keep.txt")          # updated in place
        renamed_from = it_path("code", "before.txt")  # renamed within its directory
        renamed_to = it_path("code", "after.txt")
        # The move source lives alone in its own directory so that directory becomes
        # EMPTY after the move — that is what exercises _cleanup_emptied_folders. With
        # it under `code/` (which keeps other files) the sweep would never run.
        moved_from = it_path("movesrc", "moving.txt")
        moved_to = it_path("moved", "moving.txt")
        doomed = it_path("code", "doomed.txt")        # deleted
        fresh = it_path("added", "nested", "new.txt")  # new file in a new folder chain

        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("incr-code"),
            filters=_mutation_filters(state), min_records=1,
        ) as connector_id:
            # Artifacts are reaped by the module teardown (reap_own_artifacts), which
            # clears this run's whole namespace whether or not the test succeeded.

            rename_content = f"rename me {GH_IT_RUN_ID}\n"  # same bytes at both paths → pure rename
            move_content = f"move me {GH_IT_RUN_ID}\n"

            # --- baseline commit + sync ---
            await commit_changes(
                github_rest, org, repo_name, branch,
                [
                    FileChange.upsert(steady, "leave me alone\n"),
                    FileChange.upsert(keep, "v1\n"),
                    FileChange.upsert(renamed_from, rename_content),
                    FileChange.upsert(moved_from, move_content),
                    FileChange.upsert(doomed, f"delete me {GH_IT_RUN_ID}\n"),
                ],
                message=f"TC-INCR-CODE-001 baseline ({GH_IT_RUN_ID})",
            )
            await _resync(pipeshub_client, graph_provider, connector_id)

            def blob_id(path: str) -> str:
                return f"/{repo_id}/blob/{path}"

            baseline = {}
            for path in (steady, keep, renamed_from, moved_from, doomed):
                baseline[path] = await wait_for_record_by_external_id(
                    graph_provider, connector_id, blob_id(path),
                    description=f"TC-INCR-CODE-001 baseline {path}",
                )

            # --- one commit carrying all five deltas ---
            await commit_changes(
                github_rest, org, repo_name, branch,
                [
                    FileChange.upsert(keep, "v2 modified\n"),
                    FileChange.delete(renamed_from),
                    FileChange.upsert(renamed_to, rename_content),
                    FileChange.delete(moved_from),
                    FileChange.upsert(moved_to, move_content),
                    FileChange.delete(doomed),
                    FileChange.upsert(fresh, f"brand new {GH_IT_RUN_ID}\n"),
                ],
                message=f"TC-INCR-CODE-001 deltas ({GH_IT_RUN_ID})",
            )
            await _resync(pipeshub_client, graph_provider, connector_id)

            # (a) NEW — record plus its folder chain.
            await wait_for_record_by_external_id(
                graph_provider, connector_id, blob_id(fresh),
                description=f"TC-INCR-CODE-001 new file {fresh}",
            )
            for directory in (it_path("added"), it_path("added", "nested")):
                assert await graph_provider.get_record_by_external_id(
                    connector_id, f"/{repo_id}/tree/{directory}",
                ), f"folder record missing for new directory {directory}"
            # Present is not enough — the chain must be wired, or the new file is
            # unreachable by navigation even though every record exists.
            assert await graph_provider.get_record_parent_external_id(
                connector_id, blob_id(fresh),
            ) == f"/{repo_id}/tree/{it_path('added', 'nested')}"
            assert await graph_provider.get_record_parent_external_id(
                connector_id, f"/{repo_id}/tree/{it_path('added', 'nested')}",
            ) == f"/{repo_id}/tree/{it_path('added')}"

            # (b) UPDATE — same record, new blob sha, version bumped.
            updated = await graph_provider.get_typed_record_by_external_id(
                connector_id, blob_id(keep),
            )
            assert updated is not None
            live_sha = await blob_sha_for_path(github_rest, org, repo_name, keep, branch)
            assert str(updated.file_hash) == str(live_sha), (
                "a modified file must carry the new blob sha"
            )
            assert updated.version == int(baseline[keep].version) + 1, (
                f"modified file version {updated.version} != "
                f"{int(baseline[keep].version) + 1}"
            )

            # (c) RENAME — the DB vertex is reused, so the id survives the new id.
            renamed = await wait_for_record_by_external_id(
                graph_provider, connector_id, blob_id(renamed_to),
                description=f"TC-INCR-CODE-001 renamed file {renamed_to}",
            )
            assert renamed.id == baseline[renamed_from].id, (
                "on_records_moved must reuse the existing vertex so permission and "
                f"parent edges survive ({baseline[renamed_from].id} → {renamed.id})"
            )
            assert renamed.version == int(baseline[renamed_from].version), (
                "a pure rename carries the same blob sha, so content_changed is "
                f"False and the version must NOT bump (got {renamed.version})"
            )
            assert await graph_provider.get_record_by_external_id(
                connector_id, blob_id(renamed_from),
            ) is None, "the old path must no longer resolve after a rename"
            assert await graph_provider.get_record_parent_external_id(
                connector_id, blob_id(renamed_to),
            ) == f"/{repo_id}/tree/{it_path('code')}", (
                "a rename within one directory must leave the parent folder unchanged"
            )

            # (d) MOVE — new parent folder edge; the emptied source folder is swept.
            moved = await wait_for_record_by_external_id(
                graph_provider, connector_id, blob_id(moved_to),
                description=f"TC-INCR-CODE-001 moved file {moved_to}",
            )
            assert moved.id == baseline[moved_from].id, "a move must reuse the vertex"
            new_parent = await graph_provider.get_record_parent_external_id(
                connector_id, blob_id(moved_to),
            )
            assert new_parent == f"/{repo_id}/tree/{it_path('moved')}", (
                f"moved file's parent is {new_parent!r}, expected the new directory"
            )
            # _cleanup_emptied_folders: the source directory held only this file, so it
            # must be gone. Without this the connector would leave permanent ghost
            # folders behind every move — a real incident on the full-sync side.
            assert await graph_provider.get_record_by_external_id(
                connector_id, f"/{repo_id}/tree/{it_path('movesrc')}",
            ) is None, (
                f"{it_path('movesrc')} became empty after the move and must have been "
                "swept, but its folder record is still there"
            )

            # (e) DELETE — record gone. The incremental delete path has no valve.
            assert await graph_provider.get_record_by_external_id(
                connector_id, blob_id(doomed),
            ) is None, f"deleted file {doomed} still has a record"

            # (g) UNTOUCHED — the incremental path must leave it alone. A resync that
            #     re-upserts every file passes (a)-(e) and still re-embeds the repo.
            steady_after = await graph_provider.get_record_by_external_id(
                connector_id, blob_id(steady),
            )
            assert steady_after is not None, f"untouched file {steady} disappeared"
            assert steady_after.id == baseline[steady].id, "an untouched file must keep its vertex"
            assert steady_after.version == int(baseline[steady].version), (
                f"untouched file version moved {baseline[steady].version} → "
                f"{steady_after.version}; the incremental sync rewrote records outside "
                "the compare delta"
            )
            assert str(steady_after.external_revision_id) == str(baseline[steady].external_revision_id)

            # (f) Timestamps written by the first sync survived this resync.
            #     Neo4j `SET n += null` deletes a property, so upserting a record
            #     built with None dates silently wiped whatever the backfill filled.
            await wait_until_graph_condition(
                connector_id,
                check=lambda: _has_dates(graph_provider, connector_id, blob_id(keep)),
                timeout=GH_TIMESTAMP_BACKFILL_WAIT_SEC,
                description="source timestamps survived the incremental resync",
            )
            logger.info("TC-INCR-CODE-001 passed: new/update/rename/move/delete verified")


async def _has_dates(
    graph_provider: GraphProviderProtocol, connector_id: str, external_id: str
) -> bool:
    record = await graph_provider.get_record_by_external_id(connector_id, external_id)
    return bool(
        record
        and getattr(record, "source_created_at", None)
        and getattr(record, "source_updated_at", None)
    )


# =============================================================================
# TestGitHubTeamsFilters — dedicated connectors over the read-only repos
# =============================================================================


class TestGitHubTeamsFilters:
    """Filter behaviour. Both cases build their own connector over repos nothing
    writes to, so they are the most parallel-safe tests in the suite."""

    @pytest.mark.order(21)
    async def test_tc_filter_001_repo_scoping(
        self,
        github_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-FILTER-001: ``REPO_IDS in`` is authoritative — unlisted repos do not sync.

        Asserting that the listed repo arrived is the easy half and proves little; a
        connector that ignored the filter entirely would still pass it. The assertion
        that matters is the negative one: the *unlisted* repo must be wholly absent,
        record group included. A filter written to the wrong config path is silently
        ignored and syncs everything, which is exactly what this catches.
        """
        state = github_connector
        public = state["public_repo"]
        primary = state["primary_repo"]

        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("filter-scope"),
            filters=sync_filters(repo_ids=list_filter("in", [public["full_name"]])),
            min_records=1,
        ) as connector_id:
            included = await graph_provider.get_record_group_by_external_id(
                connector_id, str(public["id"]),
            )
            assert included is not None, (
                f"{public['full_name']} was listed in REPO_IDS but produced no record "
                "group"
            )

            excluded = await graph_provider.get_record_group_by_external_id(
                connector_id, str(primary["id"]),
            )
            assert excluded is None, (
                f"{primary['full_name']} is NOT in REPO_IDS yet has a record group — "
                "the filter was ignored, most likely written to the wrong config path "
                "(it must be config.filters.sync.values.repo_ids)"
            )

            # And no content leaked in either: the primary repo's issues must be absent.
            for issue in state["primary_issues"][:3]:
                external_id = f"{primary['id']}/issues/{issue['number']}"
                assert await graph_provider.get_record_by_external_id(
                    connector_id, external_id,
                ) is None, (
                    f"issue #{issue['number']} from the unlisted repo was synced "
                    f"({external_id})"
                )

            total = await graph_provider.count_records(connector_id, scoped=True)
            assert total > 0, "the listed repo produced no records at all"
            logger.info(
                "TC-FILTER-001 passed: only %s synced (%d records)",
                public["full_name"], total,
            )

    @pytest.mark.order(22)
    async def test_tc_filter_002_code_files_indexing_off(
        self,
        github_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-FILTER-002: ``Index Code Files = false`` stops indexing, not syncing.

        An indexing filter is not a sync filter: the record is still created so the
        file stays visible and name-searchable, and only its content indexing is
        switched off via ``AUTO_INDEX_OFF``. Treating it as a sync filter — dropping
        the records — would silently lose data the user can still see in GitHub.

        Folders carry the same flag as the files they contain: they hold no content,
        so publishing indexing events for them when their files are off is pure waste.
        """
        state = github_connector
        public = state["public_repo"]

        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("filter-index"),
            filters={
                "sync": {"values": {"repo_ids": list_filter("in", [public["full_name"]])}},
                # FilterCollection.from_dict drops any entry missing operator/type, so a
                # bare {"code_files": False} would be ignored and the flag never applied.
                "indexing": {
                    "values": {
                        "code_files": {"operator": "is", "type": "boolean", "value": False},
                    },
                },
            },
            min_records=1,
        ) as connector_id:
            code_files = await graph_provider.fetch_records_by_type(
                connector_id, RecordType.CODE_FILE.value,
            )
            assert code_files, (
                "no CODE_FILE records at all — an indexing filter must not stop the "
                "records being created, only their content being indexed"
            )
            off = ProgressStatus.AUTO_INDEX_OFF.value
            for record in code_files:
                status = record.get("indexingStatus")
                assert status == off, (
                    f"{record.get('recordName')!r} has indexingStatus {status!r}, "
                    f"expected {off} with Index Code Files switched off"
                )

            folders = await graph_provider.fetch_records_by_type(
                connector_id, RecordType.FILE.value,
            )
            for record in folders:
                status = record.get("indexingStatus")
                assert status == off, (
                    f"folder {record.get('recordName')!r} has indexingStatus "
                    f"{status!r}; folders take the same flag as the code files they "
                    "contain"
                )

            # Issues and PRs have their own filters and must be untouched by this one.
            tickets = await graph_provider.fetch_records_by_type(
                connector_id, RecordType.TICKET.value,
            )
            for record in tickets:
                assert record.get("indexingStatus") != off, (
                    f"ticket {record.get('recordName')!r} was switched off by the "
                    "CODE_FILES filter; issues have their own filter"
                )
            logger.info(
                "TC-FILTER-002 passed: %d code file(s) + %d folder(s) AUTO_INDEX_OFF, "
                "%d ticket(s) unaffected",
                len(code_files), len(folders), len(tickets),
            )

    @pytest.mark.order(23)
    async def test_tc_gh_filteropt_001_dynamic_filter_options(
        self,
        github_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
    ) -> None:
        """TC-GH-FILTEROPT-001: the ORG_IDS and REPO_IDS pickers.

        These are what an admin actually picks from when scoping a connector, and the
        ids they return are fed straight back as sync-filter values — so an id in a
        different shape than the filter expects produces a connector that syncs
        nothing, with no error anywhere.

        Search deliberately reaches past the token's orgs into public GitHub
        (``_search_scoped_repos``), so this pins the *ranking* rather than exclusion:
        in-scope repos must come first, or an admin typing their own repo's name gets
        a stranger's repo at the top of the list.
        """
        connector_id = github_connector["connector_id"]
        org = github_connector["org"]
        primary_full = github_connector["primary_repo"]["full_name"]
        public_full = github_connector["public_repo"]["full_name"]
        mutation_full = github_connector["mutation_repo"]["full_name"]

        def options(filter_key: str, **params: Any) -> dict[str, Any]:
            resp = pipeshub_client.request(
                "GET",
                f"/api/v1/connectors/{connector_id}/filters/{filter_key}/options",
                params={"page": 1, "limit": 20, **params},
            )
            assert resp.status_code == 200, (
                f"{filter_key} options HTTP {resp.status_code}: {resp.text[:200]}"
            )
            body = resp.json()
            assert body.get("success") is True, f"{filter_key} options: {body!r}"
            return body

        # --- ORG_IDS: the token's orgs, keyed by login. ---
        org_body = options("org_ids")
        org_ids = [o["id"] for o in org_body["options"]]
        assert org in org_ids, (
            f"the fixture org {org!r} is missing from the org picker ({org_ids}); the "
            "connector could not be scoped to it through the UI at all"
        )
        for option in org_body["options"]:
            assert option["id"], "an org option with a blank id cannot be selected"
            assert option["label"], "an org option with a blank label renders empty"

        # --- REPO_IDS: full names, which is exactly what the sync filter consumes. ---
        repo_body = options("repo_ids", limit=100)
        repo_ids = [o["id"] for o in repo_body["options"]]
        for full_name in (primary_full, public_full, mutation_full):
            assert full_name in repo_ids, (
                f"{full_name} is missing from the repo picker. The picker feeds "
                "REPO_IDS, and TC-FILTER-001 proves the sync filter matches on this "
                "exact owner/repo form, so a repo absent here is unselectable."
            )
        assert all("/" in rid for rid in repo_ids), (
            f"every repo option id must be owner/repo — the shape REPO_IDS matches on; "
            f"got {[r for r in repo_ids if '/' not in r][:3]}"
        )
        # Without a search term the picker must stay inside the token's orgs.
        assert all(rid.split("/", 1)[0] == org for rid in repo_ids), (
            "the unsearched repo picker leaked a repo outside the token's orgs: "
            f"{[r for r in repo_ids if r.split('/', 1)[0] != org][:3]}"
        )

        # --- Search: in-scope repos rank ahead of public ones. ---
        needle = primary_full.split("/", 1)[1]
        search_ids = [o["id"] for o in options("repo_ids", search=needle)["options"]]
        assert primary_full in search_ids, (
            f"searching the repo picker for {needle!r} did not return {primary_full}"
        )
        in_scope = [i for i, rid in enumerate(search_ids) if rid.split("/", 1)[0] == org]
        out_scope = [i for i, rid in enumerate(search_ids) if rid.split("/", 1)[0] != org]
        if in_scope and out_scope:
            assert max(in_scope) < min(out_scope), (
                "public search hits are interleaved with the token's own repos "
                f"({search_ids[:6]}). The scoped pass runs first precisely so an "
                "admin's own repository outranks a same-named public one."
            )

        # --- Paging: a truncated page must advertise that more exist. ---
        page_one = options("repo_ids", limit=1)
        assert len(page_one["options"]) == 1, (
            f"limit=1 returned {len(page_one['options'])} option(s)"
        )
        assert page_one["hasMore"] is True, (
            "hasMore must be True while repos remain, or the picker stops paging and "
            "silently hides every repo after the first"
        )

        # --- A non-dynamic filter must refuse, not return an empty list. ---
        refused = pipeshub_client.request(
            "GET",
            f"/api/v1/connectors/{connector_id}/filters/issues/options",
            params={"page": 1, "limit": 20},
        )
        assert refused.status_code == 400, (
            "'issues' is a BOOLEAN indexing filter with no dynamic options, so the "
            f"endpoint must refuse it; got HTTP {refused.status_code}. Returning an "
            "empty option list instead would look like 'no repos found'."
        )

        logger.info(
            "TC-GH-FILTEROPT-001 passed: %d org(s), %d repo(s), search + paging verified",
            len(org_ids), len(repo_ids),
        )

    @pytest.mark.order(24)
    async def test_tc_gh_onerepo_001_enable_refused_for_two_repositories(
        self,
        github_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-ONEREPO-001: an instance holding two repositories is refused on Enable.

        One repository per instance is enforced at the toggle, the gate every connector
        passes before it syncs; an instance configured before the rule never went through
        the save check. It must be refused with a message telling the user to narrow the
        selection down, and stay disabled.
        """
        state = github_connector
        two = [state["primary_repo"]["full_name"], state["public_repo"]["full_name"]]
        connector_id = create_github_connector(
            pipeshub_client, token=state["token"], name=_connector_name("onerepo-refused"),
            filters=sync_filters(repo_ids=list_filter("in", two)),
        )
        try:
            resp = pipeshub_client.request(
                "POST", f"/api/v1/connectors/{connector_id}/toggle", json={"type": "sync"},
            )
            assert resp.status_code == 400, (
                "enabling an instance that holds two repositories must be refused; got "
                f"HTTP {resp.status_code}: {resp.text[:300]}"
            )
            assert "Narrow it down to one" in resp.text, (
                "the refusal must tell the user to narrow the selection to one "
                f"repository; body: {resp.text[:300]}"
            )
            assert not pipeshub_client.get_connector(connector_id).get("isActive"), (
                "the enable was refused yet the connector is active"
            )
        finally:
            # Log, never raise: a cleanup error must not replace the assertion that failed.
            try:
                await teardown_connector(pipeshub_client, graph_provider, connector_id)
            except Exception as e:
                logger.error("connector %s cleanup leaked: %s", connector_id, e)
        logger.info("TC-GH-ONEREPO-001 passed: two repositories refused on enable")

    @pytest.mark.order(25)
    async def test_tc_gh_onerepo_002_single_repository_saves_enables_and_syncs(
        self,
        github_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-GH-ONEREPO-002: one repository saved through filters-sync enables and syncs,
        and nothing else does.

        The happy path through every check the rule added: the save route validates the
        merged config, the toggle validates the stored one, and ``run_sync`` checks it
        again before calling GitHub. A regression in any of them either refuses a valid
        instance or lets a second repository in.
        """
        state = github_connector
        public = state["public_repo"]
        primary = state["primary_repo"]
        connector_id = create_github_connector(
            pipeshub_client, token=state["token"], name=_connector_name("onerepo-sync"),
        )
        try:
            saved = pipeshub_client.request(
                "PUT", f"/api/v1/connectors/{connector_id}/config/filters-sync",
                json={"filters": sync_filters(repo_ids=list_filter("in", [public["full_name"]]))},
            )
            assert saved.status_code == 200, (
                "saving exactly one repository must succeed; got HTTP "
                f"{saved.status_code}: {saved.text[:300]}"
            )

            pipeshub_client.toggle_sync(connector_id, enable=True)
            await wait_for_sync_completion(
                pipeshub_client, graph_provider, connector_id,
                min_records=1, timeout=GH_SYNC_WAIT_SEC,
            )
            assert await graph_provider.get_record_group_by_external_id(
                connector_id, str(public["id"]),
            ) is not None, f"{public['full_name']} was saved and enabled but did not sync"
            assert await graph_provider.get_record_group_by_external_id(
                connector_id, str(primary["id"]),
            ) is None, (
                f"{primary['full_name']} was never selected yet synced; the instance must "
                "hold exactly one repository"
            )
        finally:
            try:
                await teardown_connector(pipeshub_client, graph_provider, connector_id)
            except Exception as e:
                logger.error("connector %s cleanup leaked: %s", connector_id, e)
        logger.info(
            "TC-GH-ONEREPO-002 passed: %s saved, enabled and synced alone", public["full_name"],
        )



# =============================================================================
# TestGitHubTeamsRemovals
# =============================================================================


async def _record_live(graph_provider: GraphProviderProtocol, connector_id: str, external_id: str) -> bool:
    record = await graph_provider.get_record_by_external_id(connector_id, external_id)
    # With the trash on, a removed record stays, marked deleted, until the purge.
    return record is not None and not getattr(record, "is_deleted", False)


async def _wait_record_gone(
    graph_provider: GraphProviderProtocol, connector_id: str, external_id: str, description: str,
) -> None:
    async def _gone() -> bool:
        record = await graph_provider.get_record_by_external_id(connector_id, external_id)
        # With the trash on, a removed record stays, marked deleted, until the purge.
        return record is None or bool(getattr(record, "is_deleted", False))

    await wait_until_graph_condition(
        connector_id, check=_gone, timeout=GH_SYNC_WAIT_SEC, description=description,
    )


class TestGitHubTeamsRemovals:
    """What leaves GitHub or the sync's scope leaves PipesHub. Each case owns its
    connector over the mutation repo, like the incremental cases."""

    @pytest.mark.order(26)
    async def test_tc_del_issue_001_deleted_issue_is_removed(
        self,
        github_connector: dict[str, Any],
        github_rest: Any,
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        """TC-DEL-ISSUE-001: GitHub has no feed of deleted issues; the connector finds
        them by comparing issue totals and confirming each missing number (410). A
        kept sibling proves nothing else is removed."""
        state = github_connector
        org, repo_name = state["org"], state["mutation_repo_name"]
        repo_id = state["mutation_repo"]["id"]
        doomed_num: int | None = None
        kept_num: int | None = None
        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("del-issue"),
            filters=_mutation_filters(state),
        ) as connector_id:
            try:
                doomed_num = (await create_issue(
                    github_rest, org, repo_name, title=artifact_title("DeleteMe"), body="Removed by TC-DEL-ISSUE-001.",
                ))["number"]
                kept_num = (await create_issue(
                    github_rest, org, repo_name, title=artifact_title("KeepMe"), body="Kept by TC-DEL-ISSUE-001.",
                ))["number"]
                await _resync(pipeshub_client, graph_provider, connector_id)
                for number in (doomed_num, kept_num):
                    await wait_for_record_by_external_id(
                        graph_provider, connector_id, f"{repo_id}/issues/{number}",
                        description="TC-DEL-ISSUE-001 issue before the delete",
                    )

                if not await delete_issue(github_rest, org, repo_name, doomed_num):
                    pytest.skip("the token cannot delete issues (deleteIssue needs repo admin)")
                deleted, doomed_num = doomed_num, None
                await _resync(pipeshub_client, graph_provider, connector_id)

                await _wait_record_gone(
                    graph_provider, connector_id, f"{repo_id}/issues/{deleted}",
                    "TC-DEL-ISSUE-001 deleted issue to leave PipesHub",
                )
                kept = await graph_provider.get_record_by_external_id(connector_id, f"{repo_id}/issues/{kept_num}")
                assert kept is not None and not getattr(kept, "is_deleted", False), (
                    "only the deleted issue may be removed"
                )
            finally:
                for number in (doomed_num, kept_num):
                    if number:
                        await delete_issue(github_rest, org, repo_name, number)
        logger.info("TC-DEL-ISSUE-001 passed")

    @pytest.mark.order(27)
    async def test_tc_del_scope_001_switching_repository_removes_the_old_one(
        self,
        github_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
        github_rest: GitHubAsyncRESTClient,
    ) -> None:
        """TC-DEL-SCOPE-001: after the admin selects another repository, the old one's
        records and record groups are gone (before the fix a full sync left them in the
        graph and the index, unreachable). Read-only on GitHub."""
        state = github_connector
        mutation, public = state["mutation_repo"], state["public_repo"]
        # A named record of the old repository, so the test checks records and not only groups.
        mutation_paths = sorted(blob_paths(await get_tree(
            github_rest, state["org"], mutation["name"], mutation["default_branch"],
        )))
        if not mutation_paths:
            pytest.skip("No file in the mutation repo — seed one (see README.md)")
        old_file = f"/{mutation['id']}/blob/{mutation_paths[0]}"
        async with dedicated_connector(
            pipeshub_client, graph_provider,
            token=state["token"], name=_connector_name("del-scope"),
            filters=_mutation_filters(state),
        ) as connector_id:
            assert await graph_provider.get_record_group_by_external_id(connector_id, str(mutation["id"])) is not None
            await wait_until_graph_condition(
                connector_id,
                check=lambda: _record_live(graph_provider, connector_id, old_file),
                timeout=GH_SYNC_WAIT_SEC, description=f"TC-DEL-SCOPE-001 {old_file} synced",
            )

            pipeshub_client.toggle_sync(connector_id, enable=False)
            pipeshub_client.wait(5)
            saved = pipeshub_client.request(
                "PUT", f"/api/v1/connectors/{connector_id}/config/filters-sync",
                json={"filters": sync_filters(repo_ids=list_filter("in", [public["full_name"]]))},
            )
            assert saved.status_code == 200, f"HTTP {saved.status_code}: {saved.text[:300]}"
            pipeshub_client.toggle_sync(connector_id, enable=True)

            async def _switched() -> bool:
                old = await graph_provider.get_record_group_by_external_id(connector_id, str(mutation["id"]))
                new = await graph_provider.get_record_group_by_external_id(connector_id, str(public["id"]))
                old_record_left = not await _record_live(graph_provider, connector_id, old_file)
                return old is None and new is not None and old_record_left

            await wait_until_graph_condition(
                connector_id, check=_switched, timeout=GH_SYNC_WAIT_SEC,
                description="TC-DEL-SCOPE-001 old repository removed, new one synced",
            )
        logger.info("TC-DEL-SCOPE-001 passed")
