# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Salesforce: reading who may see what from Salesforce.

Each user's access to each record and account (UserRecordAccess), the tasks a restriction rule hides from them
(salesforce_restriction_rules.py), the readers of products, who reads a file that is private on its record, roles and
public groups and queues with their members. The free connector keeps syncing content
and calls these methods; without a licence key a company-wide connector reads none of this (the processor's licence
gate).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, AsyncGenerator, Dict, List, Set, Tuple
from urllib.parse import quote

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    replace_action_item,
)
from app.connectors.core.base.data_processor.source_accounts import grant_fence
from app.connectors.sources.salesforce.api_errors import (
    ACCOUNT_CHANGED,
    SalesforceRequestFailed,
    salesforce_error,
)
from app.connectors.sources.salesforce.eligibility import (
    INTERNAL_USER_TYPE,
    PRODUCT_READER_USER_TYPES,
    READER_USER_TYPES,
    READERS_SOQL,
    external_addresses,
)
from app.connectors.sources.salesforce.field_security import (
    FieldSecurity,
    IncompleteListError,
    refused_for_good,
)
from app.connectors.sources.salesforce.rows import (
    SalesforceGroup,
    SalesforceRole,
    SalesforceUser,
    _parse_salesforce_timestamp,
    _sanitize_soql_id,
    _sanitize_soql_ids_batch,
)
from app.connectors.sources.salesforce.session import asks_no_more
from app.connectors.sources.salesforce.sight import (
    ACCOUNTS,
    FILES,
    PRODUCTS,
    SETUP,
    USERS,
    kind_of,
    stored_nodes,
)
from app.connectors.sources.salesforce.sync_notices import (
    ACCESS_KEPT,
    ACCESS_NOT_FOLLOWED,
    NEW_READERS_WAIT,
    PEOPLE_UNSEEN,
    Notice,
    nothing_can_be_asked,
    stopped_sync_notice,
    task_rules_unclear,
    task_rules_unfollowed,
    task_rules_unread,
    unreadable_list,
)
from app.ee.permission_sync.salesforce_restriction_rules import (
    EDITION_SOQL,
    EDITIONS_WITHOUT_RULES,
    RULES_SOQL,
    TASK_ID_PREFIX,
    TaskAccess,
    TaskRule,
    task_rules,
)
from app.models.entities import (
    AppRole,
    AppUser,
    AppUserGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.cache.invalidation_hooks import notify_connector_permissions_changed
from app.services.graph_db.conditions import EdgeSpec
from app.services.notification.types import NotificationSeverity, NotificationType
from app.utils.error_class import classify_error, error_text, log_failure
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from app.connectors.core.base.data_store.data_store import TransactionStore
    from app.connectors.sources.salesforce.connector import SalesforceRawPageStream
    from app.connectors.sources.salesforce.eligibility import SalesforceEligibility
    from app.models.entities import FileRecord
    from app.sources.client.salesforce.salesforce import SalesforceResponse

# The files private on their records, each with the people it was granted to when that was last written.
PRIVATE_FILES_SYNC_POINT_KEY = "private_files"
# The restriction rules Salesforce last gave (``rules``), when (``readAt``), when one last hid tasks (``ruledAt``), and when
# a sync last had both them and what they compare, so that it knew who sees which task (``followedAt``). While Salesforce
# gives none: the org's edition (``edition``), and when that was asked (``editionAt``). All of it is of one org (``org``).
TASK_RULES_SYNC_POINT_KEY = "task_rules"
# For so long what was last known counts while Salesforce does not say it. Then only holders of View All Data see tasks.
TASK_RULES_COUNT_FOR_DAYS = 14
TASK_RULES_ITEM = "salesforce_restriction_rules"
_COMPARED = "people and tasks its restriction rules compare"
# The step that reads each kind of stored record (an account group shows its account).
_READ_BY = {
    RecordType.DEAL.value: "Opportunity",
    RecordType.CASE.value: "Case",
    RecordType.TASK.value: "Task",
    RecordType.PRODUCT.value: "Product2",
    RecordGroupType.SALESFORCE_ORG.value: "Account",
}
_DAY_MS = 24 * 60 * 60 * 1000


class SalesforcePermissionsMixin:
    """The permission-reading half of ``SalesforceConnector``."""

    # Salesforce takes at most 5 query subrequests in one composite call (of its 25), and
    # at most 200 RecordIds in one UserRecordAccess query (REST API, Composite; Object
    # Reference, UserRecordAccess).
    URA_IDS_PER_QUERY = 200
    QUERIES_PER_COMPOSITE = 5
    # After so many access checks in a row without an answer nobody else is asked about.
    UNANSWERED_AT_MOST = 10

    # Of the running sync: how far its access step is ("due", "started", "done"), whether it runs after the sync stopped
    # elsewhere, whether any check got an answer, how many in a row got none, and what ended the asking.
    _access_step = "due"
    _after_stop = False
    _answered = False
    _unanswered = 0
    _access_cut: Exception | None = None
    # Whether Salesforce gave it the restriction rules, and what its admins are told when it did not.
    _rules_read = False
    _rules_notice: Notice | None = None

    def _start_access(self) -> None:
        """A sync begins."""
        self._access_step, self._after_stop = "due", False
        self._rules_read, self._rules_notice = False, None

    async def _follow_access(self, api_version: str) -> None:
        """The access step of a sync."""
        self._access_step, self._answered, self._unanswered, self._access_cut = "started", False, 0, None
        await self._sync_permissions_edges(api_version=api_version)
        self._access_step = "done"
        if self._rules_notice is not None:
            await self._tell_daily(self._rules_notice.message, self._rules_notice)

    async def _follow_access_after_stop(self, error: Exception) -> None:
        """The access step of a sync that stopped before it, for ``error``: what was taken from people in Salesforce goes
        here too. Nobody gets another record, as the sync read only part of what they would see; only who may read a
        private file is always read whole. Nothing is asked when Salesforce answers no request. Never raises: the sync
        failed for ``error``."""
        if self._access_step != "due" or not self.data_source or nothing_can_be_asked(error) or not await self._licensed_access():
            return
        self._after_stop = True
        try:
            api_version = await self._get_api_version()
            await self._look_around(api_version, get_epoch_timestamp_in_ms())
            await self._follow_access(api_version)
            if self._access_cut is None:      # who reads a private file: the step for it comes before this one, and did not end
                self._access_step = "started"
                await self._settle_private_files(await self._file_links(api_version).run(remove=False))
                self._access_step = "done"
        except Exception as e:
            log_failure(self.logger, "sync_step.failed", e, level=logging.WARNING, include_error_text=False,
                        step="salesforce_access")

    async def _notify_stop(self, error: Exception, *, told: bool) -> None:
        """Tell why the sync stopped (``told``: the platform has). Where access could not follow Salesforce either, the
        notice says so, for each reason once a day."""
        stopped = stopped_sync_notice(error)
        answer = salesforce_error(error)
        if answer is None or answer.error_code != ACCOUNT_CHANGED:
            # Their day comes also where no sync reaches its end.
            unseen = self._unseen_notes(stopped=self._access_step != "done" or self._access_cut is not None)
            stopped = replace(stopped, message=" ".join((stopped.message, *unseen)))
        followed = self._access_step == "done" and not self.kept_unread_access
        if followed or not await self._licensed_access():
            if not told:
                await self._notify(stopped)
            return
        notice = replace(stopped, message=f"{stopped.message} {ACCESS_NOT_FOLLOWED}")
        if told:
            notice = Notice(NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING,
                            "access may be out of date", ACCESS_NOT_FOLLOWED)
        await self._tell_daily((stopped.event, classify_error(error)), notice)

    async def _tell_daily(self, reason: object, notice: Notice) -> None:
        """Send ``notice``, unless one was sent for ``reason`` within a day. Kept in memory, as the platform's own record of
        repeats is."""
        now = get_epoch_timestamp_in_ms()
        told = {said: at for said, at in self.__dict__.get("_told", {}).items() if now - at < _DAY_MS}
        if reason not in told and await self._notify(notice, suppress_repeats=False):
            told[reason] = now
        self._told = told

    async def _licensed_access(self) -> bool:
        """Whether this connector's access is synced at all. A failed look counts as yes: it only adds a warning."""
        try:
            return not await self.data_entities_processor.skips_permission_writes(self.connector_id)
        except Exception as e:
            log_failure(self.logger, "sync_step.failed", e, level=logging.WARNING, step="salesforce_access")
            return True

    def _note_access_check(self, failed: Exception | None) -> None:
        """Count the checks without an answer, and end the asking once nobody gets one. Where others are answered, a
        refusal is about what was asked."""
        if failed is None:
            self._answered, self._unanswered = True, 0
            return
        self._unanswered += not (self._answered and refused_for_good(failed))
        if self._access_cut is None and (nothing_can_be_asked(failed) or self._unanswered >= self.UNANSWERED_AT_MOST):
            self._access_cut = failed
            log_event(self.logger, "salesforce.access.cut", level=logging.WARNING, unanswered=self._unanswered,
                      error_class=classify_error(failed))

    async def _iter_record_access(
        self,
        user_id: str,
        user_email: str,
        record_ids: List[str],
        api_version: str,
        incomplete: set | None = None,
        refused: set | None = None,
    ) -> AsyncGenerator[tuple[str, str, str], None]:
        """
        Yields (record_id, user_email, access_level) tuples for a given user,
        streaming results as each composite batch resolves. A query that failed
        adds the user's email to ``incomplete``: what was yielded is then not the
        user's full access, and to ``refused`` (lower case) when Salesforce will not answer it
        later either. Nothing is asked once Salesforce answers nobody (``_access_cut``).
        """
        unique_ids = list(dict.fromkeys(rid for rid in record_ids if rid))
        if not unique_ids or not user_id:
            return

        try:
            safe_user_id = _sanitize_soql_id(user_id)
        except ValueError:
            self.logger.warning("Invalid Salesforce user ID in access check: %r", user_id)
            if incomplete is not None:
                incomplete.add(user_email)
            return

        base_query_url = f"/services/data/v{api_version}/query/"

        sub_requests: list[dict[str, Any]] = []
        batch_ids: dict[str, list[str]] = {}
        for i in range(0, len(unique_ids), self.URA_IDS_PER_QUERY):
            safe_ids = _sanitize_soql_ids_batch(
                unique_ids[i : i + self.URA_IDS_PER_QUERY], self.logger, "access check",
            )
            if not safe_ids:
                continue
            ids_str = "','".join(safe_ids)
            query = (
                f"SELECT RecordId, MaxAccessLevel FROM UserRecordAccess "
                f"WHERE UserId='{safe_user_id}' "
                f"AND RecordId IN ('{ids_str}')"
            )
            reference = f"access_batch_{i}"
            batch_ids[reference] = safe_ids
            sub_requests.append({
                "method": "GET",
                "url": f"{base_query_url}?q={quote(query)}",
                "referenceId": reference,
            })

        for i in range(0, len(sub_requests), self.QUERIES_PER_COMPOSITE):
            if self._access_cut is not None or asks_no_more():
                if incomplete is not None:
                    incomplete.add(user_email)
                return
            batch = sub_requests[i : i + self.QUERIES_PER_COMPOSITE]
            answered: set = set()
            failed: Exception | None = None
            try:
                response = await self.data_source.composite(
                    version=api_version,
                    data={"compositeRequest": batch}
                )
                if not response.success or not response.data:
                    self.logger.error(f"Composite access check failed: {response.error}")
                    status = getattr(response, "status_code", None)
                    failed = SalesforceRequestFailed(
                        status if isinstance(status, int) else None, getattr(response, "message", None) or response.error,
                    )
                else:
                    items = response.data.get("compositeResponse") or []
                    for item in items:
                        reference = item.get("referenceId")
                        body = item.get("body")
                        if item.get("httpStatusCode") != 200 or not isinstance(body, dict):
                            continue
                        if not body.get("done", True):
                            # 200 ids fit on one page; anything else is not the whole answer.
                            continue
                        answered.add(reference)
                        for row in body.get("records") or []:
                            rec_id = row.get("RecordId")
                            max_access = row.get("MaxAccessLevel")

                            if max_access in ("All", "Transfer"):
                                access_level = "OWNER"
                            elif max_access in ("Edit", "Delete"):
                                access_level = "WRITER"
                            elif max_access == "Read":
                                access_level = "READER"
                            else:
                                continue  # Skip OTHERS entirely — no yield, no DB write

                            yield rec_id, user_email, access_level
                    if not answered:
                        first = items[0] if items else {}
                        failed = SalesforceRequestFailed(first.get("httpStatusCode"), first.get("body"))
            except Exception as e:
                self.logger.error(
                    f"Error processing access batch {i} for user {user_id}: {error_text(e)}",
                    exc_info=True
                )
                failed = e
            self._note_access_check(failed)
            if incomplete is not None and any(sub["referenceId"] not in answered for sub in batch):
                incomplete.add(user_email)
            if refused is not None and failed is not None and refused_for_good(failed):
                refused.add(user_email.lower())

    async def _sync_roles(
        self,
        role_records_pages: SalesforceRawPageStream,
        user_role_records_pages: SalesforceRawPageStream,
    ) -> None:
        """Sync roles with their member users.  The user-role stream is drained first
        into a map (bounded by user count, the smaller of the two); roles then stream
        through with per-page commits."""
        # Without a licence key no role or group is read from Salesforce; the processor keeps the stored ones.
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return
        try:
            self.logger.info("Starting Salesforce role sync...")
            if not self.data_source:
                self.logger.error("Salesforce data source not initialized")
                return

            # Drain user-role records into the lookup map first.
            role_to_app_users: Dict[str, List[AppUser]] = {}
            async for page in user_role_records_pages:
                for r in page:
                    user = SalesforceUser.model_validate(r)
                    role_id = user.UserRoleId
                    if not role_id:
                        continue
                    role_to_app_users.setdefault(role_id, []).append(
                        self.user_to_app_user(user),
                    )

            total_roles = 0
            async for page in role_records_pages:
                if not page:
                    continue
                roles_batch: List[Tuple[AppRole, List[AppUser]]] = []
                for r in page:
                    role = SalesforceRole.model_validate(r)
                    members = role_to_app_users.get(role.Id, [])
                    roles_batch.append((self.role_to_app_role(role), members))
                if roles_batch:
                    await self.data_entities_processor.on_new_app_roles(roles_batch)
                    total_roles += len(roles_batch)

            self.logger.info("Finished syncing %d Salesforce roles", total_roles)

        except Exception as e:
            self.logger.error(f"Error syncing roles: {error_text(e)}", exc_info=True)
            raise

    async def _sync_user_groups(
        self,
        api_version: str,
        group_records_pages: SalesforceRawPageStream,
    ) -> None:
        """Sync Public Groups and Queues with flattened membership hierarchy.

        The flattened-membership map is fetched once before the page loop (it is the
        cross-page lookup); each page of group records then commits independently.
        """
        # Without a licence key no role or group is read from Salesforce; the processor keeps the stored ones.
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return
        try:
            self.logger.info("Starting Salesforce Public Groups and Queues sync...")

            flattened_user_memberships = await self._flatten_group_members(api_version)
            if not flattened_user_memberships:
                self.logger.warning("No flattened group memberships found")
                # Still drain the input so the producer can release resources.
                async for _ in group_records_pages:
                    pass
                return

            org_id = self.data_entities_processor.org_id
            total_groups = 0

            async for page in group_records_pages:
                user_groups_batch: List[Tuple[AppUserGroup, List[AppUser]]] = []
                for r in page:
                    group = SalesforceGroup.model_validate(r)
                    group_id = group.Id
                    if not group_id:
                        continue
                    user_data_set = flattened_user_memberships.get(group_id, set())
                    if not user_data_set:
                        self.logger.debug(
                            "Group %s (%s) has no users", group.Name or "", group_id,
                        )
                        continue
                    app_user_group = AppUserGroup(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_user_group_id=group_id,
                        name=group.Name or "",
                        org_id=org_id,
                        description=f"Salesforce {group.Type or ''}",
                        source_created_at=_parse_salesforce_timestamp(group.CreatedDate),
                        source_updated_at=_parse_salesforce_timestamp(group.LastModifiedDate),
                    )
                    app_users = [
                        AppUser(
                            app_name=self.connector_name,
                            connector_id=self.connector_id,
                            source_user_id=user_id,
                            email=email,
                            full_name="",
                            org_id=org_id,
                        )
                        for user_id, email in user_data_set
                    ]
                    if app_users:
                        user_groups_batch.append((app_user_group, app_users))

                if user_groups_batch:
                    await self.data_entities_processor.on_new_user_groups(user_groups_batch)
                    total_groups += len(user_groups_batch)

            self.logger.info(
                "Finished syncing %d Salesforce Public Groups/Queues", total_groups,
            )

        except Exception as e:
            self.logger.error(f"Error syncing user groups: {error_text(e)}", exc_info=True)
            raise

    async def _sync_permissions_edges(self, api_version: str) -> None:
        """
        Sync all Salesforce permission edges in three phases:
        1. Pre-fetch records, record-groups, and DB users in one transaction.
        2. Collect (user, record, access_level) tuples from Salesforce concurrently
           (API calls only — no DB writes during collection).
        3. Replace the permission edges of every record and record group whose access
           was read for every user; a record some user's read failed for keeps its
           stored edges and only gains the fresh ones (unknown is not empty).

        A task a restriction rule hides from somebody is left out for them. While the sharing default opens products to
        everybody, they are not read one by one: the product group's readers are the users whose permission sets grant
        Read on Product2 (``_sync_product_readers``). Otherwise those users get the products Salesforce shows each, and
        only then the group is emptied: nobody is without products while the default changes.

        Of a kind of record this sync could not read for now, and of tasks when Salesforce does not say now what its rules
        compare, people only lose access: nobody gets a record they could not open before (``closed``).
        """
        # These edges are written straight to the store, so the processor's licence gate is asked here.
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return
        self._left_out_of_sight = False
        # 1. Users who can sign in: active, not frozen and of a type that is someone's account.
        sf_users: List[Dict[str, str]] = []
        async for page in self._soql_query_paginated(api_version=api_version, q=READERS_SOQL):
            for u in page:
                if u.get("Id") and u.get("Email"):
                    sf_users.append(u)
        eligibility = self._eligibility(api_version)
        frozen = await eligibility.frozen_user_ids()
        if frozen is None:
            # Unknown is not empty: a frozen user would be granted. Nobody is linked to the connector without that list, so
            # the linked people are those who could sign in when it was last read. Only they are read for, and what
            # anybody lost since still goes. With nobody linked it was never read, and nothing is written.
            people = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
            linked = {u.source_user_id for u in people}
            # Salesforce goes on saying what a frozen user may open. One of them stays linked while another with the same
            # address can sign in: then that one is asked about. So is an employee's user beside the linked one of a partner.
            frozen = await self._last_frozen()
            able = {u["Id"] for u in sf_users if u.get("UserType") == INTERNAL_USER_TYPE} - frozen
            others = {(u.email or "").lower() for u in people if u.source_user_id not in able}
            sf_users = [u for u in sf_users if u["Id"] in linked or u["Email"].lower() in others]
            if not sf_users:
                self.logger.warning("Salesforce frozen users unreadable; record permissions are synced once they are read")
                return
            self.kept_unread_access = True      # one of them may be frozen since
        sf_users = [u for u in sf_users if u.get("Id") not in frozen]
        unseen = await self._unseen_people(api_version, sf_users)

        # 2. Fetch records, record groups, and matching DB users in one transaction
        org_id = self.data_entities_processor.org_id
        async with self.data_store_provider.transaction() as tx_store:
            salesforce_records = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value,
                field="recordType",
                values=[RecordType.DEAL.value, RecordType.TASK.value, RecordType.CASE.value, RecordType.PRODUCT.value],
                raise_on_error=True,
            )
            # A record in the trash is gone from Salesforce, which gives no answer about it.
            salesforce_records = [
                r for r in salesforce_records
                if r.get("connectorId") == self.connector_id and not r.get("isDeleted")
            ]
            salesforce_records = self._in_sight(salesforce_records)
            # Products take their readers from the product group, or each from Salesforce (own_products):
            # the per-user edges stored on them are removed, and written again only in the second case.
            product_record_ids = [
                (r.get("id") or r.get("_key")) for r in salesforce_records
                if r.get("recordType") == RecordType.PRODUCT.value and (r.get("id") or r.get("_key"))
            ]
            # A record the last full sync no longer saw (outside the sync filters) was unlinked
            # from the hierarchy. Granting it here would make it readable again on the next
            # incremental sync, so only records still in the hierarchy get readers.
            linked = set(await tx_store.filter_linked_record_ids(
                [rid for rid in ((r.get("id") or r.get("_key")) for r in salesforce_records) if rid]))
            salesforce_records = [r for r in salesforce_records if (r.get("id") or r.get("_key")) in linked]
            products = [r for r in salesforce_records if r.get("recordType") == RecordType.PRODUCT.value]
            salesforce_records = [r for r in salesforce_records if r.get("recordType") != RecordType.PRODUCT.value]

            salesforce_record_groups = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORD_GROUPS.value,
                field="groupType",
                values=[RecordGroupType.SALESFORCE_ORG.value],
                raise_on_error=True,
            )
            salesforce_record_groups = [r for r in salesforce_record_groups if r.get("connectorId") == self.connector_id]
            salesforce_record_groups = self._in_sight(salesforce_record_groups)

            # PipesHub users of this org whose email matches a Salesforce user. Salesforce
            # emails are case-insensitive; a user of another PipesHub org is never matched.
            emails = {u["Email"] for u in sf_users} | {u["Email"].lower() for u in sf_users}
            emails |= {person.email for person in unseen.values()}
            db_users = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.USERS.value,
                field="email",
                values=sorted(emails),
                raise_on_error=True,
            )

        # 3. Build O(1) lookup maps to avoid per-record DB round-trips
        parent_org_id = self._get_parent_org_id()
        ext_id_to_record_id: Dict[str, str] = {
            r.get("externalRecordId"): (r.get("id") or r.get("_key"))
            for r in salesforce_records
            if r.get("externalRecordId") and (r.get("id") or r.get("_key"))
        }
        ext_id_to_rg_id: Dict[str, str] = {
            r.get("externalGroupId"): (r.get("id") or r.get("_key"))
            for r in salesforce_record_groups
            if r.get("externalGroupId") and (r.get("id") or r.get("_key"))
        }
        email_to_user_id: Dict[str, str] = {
            u.get("email").lower(): (u.get("id") or u.get("_key"))
            for u in (db_users or [])
            if u.get("email") and (u.get("id") or u.get("_key"))
            and u.get("orgId") == (parent_org_id or org_id)
        }
        # Only Salesforce users with a PipesHub account get edges, so only they are read. Of an address another account
        # held before, only the account that holds it now is: these edges are written by email, outside the processor's
        # grant check, so an earlier account's record access must never be read for that address's user.
        sf_users = [u for u in sf_users if u["Email"].lower() in email_to_user_id]
        accounts = self.data_entities_processor.source_accounts(self.connector_id)
        await accounts.ensure_loaded([u["Email"] for u in sf_users])
        sf_users = [u for u in sf_users if accounts.admits(u["Email"], u.get("Id"))]
        # An external user is let in with an account here only, and not before the files for internal users only are closed
        # (_hides_internal_files). One who joined since this sync found none gets nothing from it. And where it could not
        # close them, they keep what they hold and get the rest from the next one. An employee who is an external user too
        # reads what the employee may.
        active = {u.get("id") or u.get("_key") for u in db_users or [] if u.get("isActive") and not u.get("isDisabled")}
        external = {
            email for email in external_addresses(sf_users) if email_to_user_id[email] in active and self._external != set()
        }
        sf_users = [u for u in sf_users if u.get("UserType") == INTERNAL_USER_TYPE or u["Email"].lower() in external]
        waiting = external if external and not await self._internal_files_closed(api_version) else set()

        products_open = await self._products_open(api_version)
        if products_open is None:
            self.kept_unread_access = True
        closed_kinds = {kind for kind, step in _READ_BY.items() if self._after_stop or step in self._failed_now}
        if closed_kinds and not self._after_stop:
            self._problems.note(NEW_READERS_WAIT)
        if "file links" in self._failed_objects:      # the step that writes who reads a private file
            self._problems.note(ACCESS_KEPT)
        product_readers: set[str] | None = set()
        by_group: set[str] = set()      # who reads the products through their group so far, where that matters
        if products_open is None:
            product_record_ids = []     # who reads them stays as it is stored
        else:
            nobody_new = RecordType.PRODUCT.value in closed_kinds
            if nobody_new or not products_open or unseen:
                by_group = await self._product_group_readers(email_to_user_id)
            product_readers = await self._sync_product_readers(
                eligibility, sf_users, by_group=products_open, only=by_group if nobody_new else None,
                stay=[person for email, person in unseen.items() if email in by_group], api_version=api_version,
            )
            if product_readers is None:
                closed_kinds.add(RecordType.PRODUCT.value)
        product_ids: dict[str, str] = {
            r["externalRecordId"]: (r.get("id") or r.get("_key")) for r in products if r.get("externalRecordId")
        }
        own_products = product_ids if products_open is False else {}

        salesforce_external_ids = list(ext_id_to_record_id.keys())
        salesforce_rg_external_ids = list(ext_id_to_rg_id.keys())

        if not salesforce_external_ids and not salesforce_rg_external_ids and not product_record_ids:
            self.logger.info("No Salesforce records found to sync permissions for.")
            if products_open is False:
                await self._grant_products([])
            return

        self.logger.info(
            "Syncing permissions for %d users across %d records and %d record groups.",
            len(sf_users), len(salesforce_external_ids), len(salesforce_rg_external_ids),
        )

        # 4. Collect all permission tuples from Salesforce API concurrently (no DB writes)
        MAX_CONCURRENT_USERS = 5
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_USERS)

        # Users (lower-cased emails) some of whose access could not be read this run, and some of whose products; of these, to
        # whose products Salesforce refused an answer. And who keeps the products they hold themselves (``only_held``).
        unknown_users: set = set(unseen)
        unknown_products: set = set(unseen)
        refused_products: set = set()
        kept_products: set = set()

        def may_read_products(user: dict[str, str]) -> bool:
            return user.get("UserType") in PRODUCT_READER_USER_TYPES and (
                product_readers is None or user.get("Id") in product_readers)

        async def access_of(user: dict[str, str]) -> list[tuple[str, str, str, bool]]:
            found = await self._sync_permissions_for_user(
                user=user,
                salesforce_external_ids=salesforce_external_ids,
                salesforce_record_group_external_ids=salesforce_rg_external_ids,
                api_version=api_version,
                semaphore=semaphore,
                incomplete=unknown_users,
            )
            if own_products and may_read_products(user):
                # Apart: a refusal to answer about products says nothing of the person's other access.
                found += await self._sync_permissions_for_user(
                    user=user,
                    salesforce_external_ids=list(own_products),
                    salesforce_record_group_external_ids=[],
                    api_version=api_version,
                    semaphore=semaphore,
                    incomplete=unknown_products,
                    refused=refused_products,
                )
            return found

        people = [u["Id"] for u in sf_users]
        task_ids = [r["externalRecordId"] for r in salesforce_records
                    if r.get("recordType") == RecordType.TASK.value and r.get("externalRecordId")]
        # Before the checks of each person, as these can use up the day's requests, and last, as they can take hours and a
        # task can change hands meanwhile.
        earlier = await self._task_access(api_version, people, task_ids)
        results = await asyncio.gather(*(access_of(user) for user in sf_users), return_exceptions=True)
        task_access = await self._task_access(api_version, people, task_ids, earlier, last=True)
        if task_access is None:
            self.kept_unread_access = True
            closed_kinds.add(RecordType.TASK.value)
        node_of = {**ext_id_to_record_id, **own_products, **ext_id_to_rg_id}
        closed = {
            (n.get("id") or n.get("_key")) for n in salesforce_records + products + salesforce_record_groups
            if (n.get("recordType") or n.get("groupType")) in closed_kinds
        }
        # Products open to everybody, but to nobody new in this sync: who holds some of their own reads only these.
        only_held = closed.intersection(product_ids.values()) if products_open else set()

        async def shown_to(user: dict[str, str], found: list[tuple[str, str, str, bool]]) -> list[tuple[str, str, str, bool]]:
            """What the restriction rules leave the person, and of a closed kind only what they can open already."""
            await asyncio.sleep(0)      # with 200,000 records for each of 1,000 people, others get a turn
            left = task_access.left_to(user["Id"]) if task_access else None
            if left is not None:
                found = [t for t in found if t[1] in left or not t[1].startswith(TASK_ID_PREFIX)]
            if closed:
                email = user["Email"].lower()
                held = await self._held_by(email, email_to_user_id[email], closed & set(ext_id_to_rg_id.values()))
                if email in by_group:      # which shows them every product
                    held |= set(own_products.values())
                if may_read_products(user) and not held.isdisjoint(only_held):
                    kept_products.add(email)
                found = [t for t in found if node_of.get(t[1]) not in closed or node_of[t[1]] in held]
            return found

        all_permission_tuples: List[Tuple[str, str, str, bool]] = []
        account_of: list[str | None] = []     # the Salesforce user each tuple was read for, index by index
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                self.logger.error(
                    "Failed to collect permissions for user %s: %s",
                    sf_users[i].get("Id"), result,
                )
                unknown_users.add(sf_users[i]["Email"].lower())
                if (own_products or only_held) and may_read_products(sf_users[i]):
                    unknown_products.add(sf_users[i]["Email"].lower())
            else:
                shown = await shown_to(sf_users[i], result)  # type: ignore[arg-type]
                all_permission_tuples.extend(shown)
                account_of.extend([sf_users[i].get("Id")] * len(shown))

        self.logger.info("Collected %d permission tuples total.", len(all_permission_tuples))
        # What went out of sight while they were asked about stays as it is stored too.
        await self._confirm_sight(api_version, *self._sight.one_by_one)
        for nodes, id_field, by_ext_id in (
            (salesforce_records, "externalRecordId", ext_id_to_record_id),
            (salesforce_record_groups, "externalGroupId", ext_id_to_rg_id),
        ):
            for ext_id in {n.get(id_field) for n in nodes} - {n.get(id_field) for n in self._in_sight(nodes)}:
                by_ext_id.pop(ext_id, None)

        # 5. One transaction: rewrite the permission edges of every record and record group
        #    from this read. A user whose read was incomplete keeps their stored edges to
        #    them (unknown is not empty); everyone else's revocations apply now.
        #    SALESFORCE_ORG record groups carry no ORG-level permission edges, so wiping all
        #    PERMISSION edges to them is safe.
        delete_targets = [
            (rid, CollectionNames.RECORDS.value) for rid in ext_id_to_record_id.values()
        ] + [
            (rgid, CollectionNames.RECORD_GROUPS.value) for rgid in ext_id_to_rg_id.values()
        ] + [
            (pid, CollectionNames.RECORDS.value) for pid in product_record_ids
        ]
        if unknown_users or unknown_products:
            self.logger.warning(
                "Access of %d user(s) could not be read in full; they keep their stored "
                "permission edges until a later sync reads them in full.",
                len(unknown_users | unknown_products),
            )
            if self._access_cut is None and (unknown_users | unknown_products) - unseen.keys():        # else the notice of the cut says it
                self._problems.note(ACCESS_KEPT)
            self.kept_unread_access = True
        ext_id_of = {node_id: ext_id for ext_id, node_id in node_of.items()}

        def still_shown(email: str, edges: list[dict]) -> list[dict]:
            """Access kept unread goes all the same when a rule hides the task."""
            left = task_access.left_to(*(u["Id"] for u in sf_users if u["Email"].lower() == email)) if task_access else None
            return edges if left is None else [
                edge for edge in edges
                if ext_id_of[edge["to_id"]] in left or not ext_id_of[edge["to_id"]].startswith(TASK_ID_PREFIX)
            ]

        org_by_node_id: dict[str, str | None] = {
            (n.get("id") or n.get("_key")): n.get("orgId")
            for n in salesforce_records + salesforce_record_groups
        }
        narrowed_orgs: set[str | None] = set()
        record_edges: list[dict] = []
        rg_edges: list[dict] = []
        try:
            async def write_permissions(tx_store: TransactionStore) -> tuple[list[dict], list[dict]]:
                # Fresh each attempt: a re-run after a deadlock must not write them twice.
                record_edges: list[dict] = []
                rg_edges: list[dict] = []
                kept_edges = await self._stored_edges_of(
                    tx_store, unknown_products | kept_products, email_to_user_id, set(product_ids.values()), set(),
                )
                for email in unknown_users:
                    edges = await self._stored_edges_of(
                        tx_store, {email}, email_to_user_id,
                        set(ext_id_to_record_id.values()), set(ext_id_to_rg_id.values()),
                    )
                    kept_edges += edges if email in unseen else still_shown(email, edges)
                held = {(edge["from_id"], edge["to_id"]) for edge in await self._stored_edges_of(
                    tx_store, waiting, email_to_user_id,
                    set(ext_id_to_record_id.values()), set(ext_id_to_rg_id.values()),
                )}
                for node_id, collection in delete_targets:
                    if await tx_store.delete_edges_to(
                        node_id, collection, CollectionNames.PERMISSION.value
                    ):
                        narrowed_orgs.add(org_by_node_id.get(node_id))

                for email, ext_id, access_level, is_group in all_permission_tuples:
                    user_internal_id = email_to_user_id.get((email or "").lower())
                    if not user_internal_id:
                        self.logger.debug("Skipping a permission: no DB user has its email")
                        continue
                    try:
                        perm_type = PermissionType(access_level)
                    except ValueError:
                        self.logger.warning(
                            "Unknown access level %r for user %s, skipping", access_level, user_internal_id
                        )
                        continue

                    if email.lower() in waiting and (
                        user_internal_id, (ext_id_to_rg_id if is_group else ext_id_to_record_id).get(ext_id),
                    ) not in held:
                        continue

                    permission = Permission(email=email, type=perm_type, entity_type=EntityType.USER)
                    if is_group:
                        target_id = ext_id_to_rg_id.get(ext_id)
                        if not target_id:
                            continue
                        rg_edges.append(permission.to_arango_permission(
                            from_id=user_internal_id,
                            from_collection=CollectionNames.USERS.value,
                            to_id=target_id,
                            to_collection=CollectionNames.RECORD_GROUPS.value,
                        ))
                    else:
                        target_id = ext_id_to_record_id.get(ext_id) or own_products.get(ext_id)
                        if not target_id:
                            continue
                        record_edges.append(permission.to_arango_permission(
                            from_id=user_internal_id,
                            from_collection=CollectionNames.USERS.value,
                            to_id=target_id,
                            to_collection=CollectionNames.RECORDS.value,
                        ))

                if kept_edges:
                    await tx_store.batch_create_edges(kept_edges, collection=CollectionNames.PERMISSION.value)
                if record_edges:
                    await tx_store.batch_create_edges(record_edges, collection=CollectionNames.PERMISSION.value)
                if rg_edges:
                    await tx_store.batch_create_edges(rg_edges, collection=CollectionNames.PERMISSION.value)
                return record_edges, rg_edges

            async with grant_fence().shared():      # judged and written with no change of hands in between
                # Judged again on the state read now (recheck), not only before the crawl: another process may have
                # given an address to a new account meanwhile, and these edges are written by email. A tuple of an
                # account that no longer holds its address is dropped. shortcut: across processes the window is the
                # transaction below.
                asked = [Permission(email=t[0], external_id=sid, type=PermissionType.READ, entity_type=EntityType.USER)
                         for t, sid in zip(all_permission_tuples, account_of)]
                admitted = {id(p) for p in await accounts.recheck(asked)}
                all_permission_tuples[:] = [t for t, p in zip(all_permission_tuples, asked) if id(p) in admitted]
                record_edges, rg_edges = await self.data_store_provider.execute_in_transaction(write_permissions)
            if not unknown_users and not unknown_products:       # their stored grants were written back unread (kept_unread_access)
                self.data_entities_processor.note_records_grants_read(
                    self.connector_id, [node_id for node_id, collection in delete_targets
                                        if collection == CollectionNames.RECORDS.value])
                for group_id in ext_id_to_rg_id.values():      # handed to the processor without their grants (_sync_accounts)
                    self.data_entities_processor._note_access_read(
                        self.connector_id, CollectionNames.RECORD_GROUPS.value, group_id)
            # Whose access could not be read holds what was stored, so maybe also what an external user of theirs may open.
            if not external and not unknown_users and not self._left_out_of_sight:
                await self._note_external_access(held=False)
        finally:
            # Even when the write raised: on Neo4j without explicit transactions each
            # delete commits on its own, and a rerun finds nothing left to delete.
            fallback_org = self.data_entities_processor.org_id or None
            for changed_org in {org or fallback_org for org in narrowed_orgs}:
                await notify_connector_permissions_changed(self.connector_id, changed_org)

        if products_open is False:
            # By now who read them through the group holds those Salesforce shows them. Who got no answer for now stays.
            stay = by_group & unknown_products - refused_products
            await self._grant_products(
                [u for u in sf_users if u["Email"].lower() in stay], [person for email, person in unseen.items() if email in stay])

        if task_access is not None and task_access.unclear:
            self._problems.note(task_rules_unclear(list(task_access.unclear)))
        if task_access is not None and task_access.unseen:
            self._problems.note(PEOPLE_UNSEEN)
        self.logger.info(
            "Permission sync complete: %d record edges and %d record group edges written.",
            len(record_edges), len(rg_edges),
        )

    async def _close_what_is_over(self) -> None:
        """Nobody reads any more what the connected account has not seen for as long as access is kept (sight.py). Done as soon
        as it looked, and without a question to Salesforce: where the allowance of the org ends each sync at the questions
        about access, the rewrite that follows them never comes. Once one sync reached its end after that day, the rewrite
        did it. Files have a step of their own, before those questions."""
        sight, permission = self._sight, CollectionNames.PERMISSION.value
        over = {kind for kind in sight.over_by_day - {FILES} if self._last_sync.began_ms < sight.told[kind]}
        if not over or not sight.writes_access:
            return
        records, groups = await stored_nodes(self.data_store_provider, self.connector_id)
        # A private file itself tells who reads it, also of somebody out of sight (``_settle_private_files``).
        records = [record for record in records if kind_of(record) not in (None, FILES)]
        of_products = self._product_record_group().external_group_id if over & {SETUP, PRODUCTS} - sight.one_by_one else None
        closed = {
            CollectionNames.RECORDS.value: [
                record["_key"] for record in records
                if ((kind := kind_of(record)) in over and sight.hides(kind, record.get("externalRecordId")))
                or (kind == PRODUCTS and SETUP in over)
            ],
            CollectionNames.RECORD_GROUPS.value: [
                group["_key"] for group in groups if group.get("externalGroupId") == of_products or (
                    ACCOUNTS in over and group.get("groupType") == RecordGroupType.SALESFORCE_ORG.value
                    and sight.hides(ACCOUNTS, group.get("externalGroupId"))
                )
            ],
        }
        people = [
            person for person in await self.data_entities_processor.get_app_user_links(self.connector_id)
            if sight.hides(USERS, person.source_user_id)
        ] if USERS in over else []
        changed = False
        try:
            for collection, keys in closed.items():
                for start in range(0, len(keys), 1_000):
                    held = await self.data_store_provider.graph_provider.keys_with_edges(
                        collection, keys[start:start + 1_000], match=(EdgeSpec(permission, "in"),),
                    )
                    if held:
                        async with self.data_store_provider.transaction() as tx_store:
                            for key in sorted(held):
                                await tx_store.delete_edges_to(key, collection, permission)
                        changed = True
            for person in people:
                async with self.data_store_provider.transaction() as tx_store:
                    edges = await self._stored_edges_of(
                        tx_store, {person.email}, {person.email: person.id},
                        {record["_key"] for record in records}, {group["_key"] for group in groups},
                    )
                    if edges:
                        await tx_store.batch_delete_edges(edges, collection=permission)
                        changed = True
        finally:
            if changed:
                await notify_connector_permissions_changed(self.connector_id, self.data_entities_processor.org_id or None)

    def _in_sight(self, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Without the records and record groups that the connected account does not see (sight.py). Asked who reads them,
        Salesforce gives it no row for anybody, as if nobody did."""
        seen = [
            node for node in nodes
            if not (self._sight.keeps(ACCOUNTS, node["externalGroupId"]) if "groupType" in node else self._sight.keeps_record(node))
        ]
        self.kept_unread_access |= len(seen) < len(nodes)
        self._left_out_of_sight |= len(seen) < len(nodes)
        return seen

    async def _unseen_people(self, api_version: str, listed: list[dict[str, str]]) -> dict[str, AppUser]:
        """By lower-cased email, the connected people Salesforce does not show to the connected account (sight.py). What
        they may read is not known, so they keep what they had."""
        if not self._sight.now_ms:
            return {}
        seen = {u["Email"].lower() for u in listed}
        people = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        missing = {email: person for person in people if (email := (person.email or "").lower()) and email not in seen}
        if missing:
            await self._confirm_sight(api_version, USERS)
        return {email: person for email, person in missing.items() if self._sight.keeps(USERS, person.source_user_id)}

    @staticmethod
    async def _stored_edges_of(
        tx_store: TransactionStore,
        unknown_users: set,
        email_to_user_id: dict[str, str],
        record_ids: set[str],
        group_ids: set[str],
    ) -> list[dict]:
        """The stored permission edges of ``unknown_users`` to this connector's records and
        record groups, rebuilt to be written back after the rewrite."""
        kept: list[dict] = []
        for email in unknown_users:
            user_id = email_to_user_id.get(email)
            if not user_id:
                continue
            # A read that fails must abort the rewrite: an empty answer would drop their edges.
            edges = await tx_store.get_edges_from_node_with_target_name(
                f"{CollectionNames.USERS.value}/{user_id}", CollectionNames.PERMISSION.value,
                raise_on_error=True,
            )
            for edge in edges or []:
                target = str(edge.get("_to") or edge.get("to") or "")
                collection, _, key = target.partition("/")
                if collection == CollectionNames.RECORDS.value and key in record_ids:
                    pass
                elif collection == CollectionNames.RECORD_GROUPS.value and key in group_ids:
                    pass
                else:
                    continue
                try:
                    perm_type = PermissionType(edge.get("role"))
                except ValueError:
                    continue
                kept.append(Permission(email=email, type=perm_type, entity_type=EntityType.USER).to_arango_permission(
                    from_id=user_id,
                    from_collection=CollectionNames.USERS.value,
                    to_id=key,
                    to_collection=collection,
                ))
        return kept

    async def _sync_product_readers(
        self, eligibility: SalesforceEligibility, sf_users: list[dict[str, str]],
        *, by_group: bool = True, only: set[str] | None = None, stay: Iterable[AppUser] = (), api_version: str = "",
    ) -> set[str] | None:
        """Grant the product group to the users who may read Product2 in Salesforce: an
        exact list that replaces the stored one. When it cannot be read, the stored
        grants stay. So they do with ``by_group`` False, where Salesforce shows each person
        their own products. ``only``: the emails (lower case) that may be among the group's
        readers, where nobody new may. ``stay``: who keeps the group as the connected account does
        not see them (``_unseen_people``). Returns the Salesforce ids of these users, None when they
        cannot be read."""
        if self._sight.ended & {SETUP, PRODUCTS} - self._sight.one_by_one:
            readers, stay = set(), ()
        else:
            readers = await eligibility.product_reader_ids()
        await self._confirm_sight(api_version, SETUP)
        if readers is not None and by_group:
            await self._grant_products([
                u for u in sf_users if u.get("Id") in readers and u.get("UserType") in PRODUCT_READER_USER_TYPES
                and (only is None or u["Email"].lower() in only)
            ], stay)
        return readers

    async def _grant_products(self, sf_users: list[dict[str, str]], stay: Iterable[AppUser] = ()) -> None:
        """Let these users, and nobody else but who is to ``stay``, read products through their group."""
        await self.data_entities_processor.on_new_record_groups([(self._product_record_group(), [
            # The account id lets the processor tell a re-used address's current holder from the earlier account.
            Permission(email=email, external_id=user_id, type=PermissionType.READ, entity_type=EntityType.USER)
            for email, user_id in (
                *((u["Email"], u["Id"]) for u in sf_users), *((person.email, person.source_user_id) for person in stay),
            )
        ])])

    async def _product_group_readers(self, email_to_user_id: dict[str, str]) -> set[str]:
        """The emails of those who read products through their group now: of everybody, where an older version gave it to the
        whole organization."""
        processor, group = self.data_entities_processor, self._product_record_group().external_group_id
        stored = await processor.get_record_group_by_external_id(self.connector_id, group)
        if stored and await processor.org_has_permission_to_node(stored.id, CollectionNames.RECORD_GROUPS.value):
            return set(email_to_user_id)
        readers = (await processor.get_record_group_grantees(self.connector_id, [group])).get(group) or ()
        return {email for email, user_id in email_to_user_id.items() if user_id in readers}

    async def _held_by(self, email: str, user_id: str, groups: set[str]) -> set[str]:
        """The records of this connector, and which of ``groups``, the person holds a grant on now."""
        async with self.data_store_provider.transaction() as tx_store:
            held = {record["id"] for record in await tx_store.get_user_granted_records(self.connector_id, user_id)}
            if groups:
                held |= {edge["to_id"] for edge in await self._stored_edges_of(tx_store, {email}, {email: user_id}, set(), groups)}
        return held

    def _rights(self, api_version: str) -> FieldSecurity:
        """The rights as this sync has read them so far. A list it has not come to is read when it is asked for."""
        if self._field_security is None:
            now = get_epoch_timestamp_in_ms()
            self._field_security = (now, FieldSecurity(lambda soql: self._whole_list(api_version, soql), now))
        return self._field_security[1]

    async def _products_open(self, api_version: str) -> bool | None:
        """Whether everybody with the right to products reads them all. None when Salesforce cannot say now."""
        try:
            return await self._rights(api_version).open_to_all("Product2")
        except Exception as e:
            self._note_unread("sharing defaults", e)
            return None

    async def _task_access(
        self, api_version: str, people: list[str], task_ids: list[str], earlier: TaskAccess | None = None, *, last: bool = False,
    ) -> TaskAccess | None:
        """What the restriction rules leave each of ``people`` of these tasks, None when Salesforce does not say now what the
        rules compare. The ``last`` time a sync asks, what it was told ``earlier`` counts then. Without that, None is the
        answer for ``TASK_RULES_COUNT_FOR_DAYS`` after it was last known. Then only holders of View All Data see tasks."""
        async def describe(sobject: str) -> dict[str, Any] | None:
            return await self._unless_refused(self._describe(api_version, sobject, required=True))

        rules = await self._task_rules(api_version, again=last) if people and task_ids else []
        if rules != [] and self._field_security is not None:
            self._field_security[1].tasks_ruled = True      # deals and cases leave tasks out from now on
        # An archived task comes with queryAll alone.
        access = TaskAccess(
            rules, lambda soql: self._whole_list(api_version, soql, queryAll=" FROM Task " in soql), describe)
        try:
            await access.read(people, task_ids)
        except Exception as e:
            self._note_unread(_COMPARED, e, tell=False)
            if not last:
                return None
            if earlier is None or earlier.rules != rules:
                return await self._while_not_compared(access)
            access = earlier
        if last and self._rules_read:
            await self.records_sync_point.update_sync_point(
                TASK_RULES_SYNC_POINT_KEY, {"followedAt": get_epoch_timestamp_in_ms()})
        return access

    async def _while_not_compared(self, access: TaskAccess) -> TaskAccess | None:
        """``_task_access`` without an answer. The admins hear of it once it lasts, unless they hear that the rules are not
        known either."""
        now, followed_at = get_epoch_timestamp_in_ms(), (await self._last_rules()).get("followedAt") or 0
        until = followed_at + TASK_RULES_COUNT_FOR_DAYS * _DAY_MS
        waits = access.rules is not None and now < until
        if self._rules_notice is None and not (waits and now - followed_at < _DAY_MS):
            self._rules_notice = task_rules_unfollowed(until if waits else None)
        if waits:
            self._problems.note(unreadable_list(_COMPARED))
            return None
        access.close()
        return access

    def _note_unread(self, what: str, error: Exception, *, tell: bool = True) -> None:
        """A list this access step could not read, and that may pass."""
        log_failure(self.logger, "salesforce.access.list_unread", error, level=logging.WARNING, include_error_text=False, what=what)
        if tell:
            self._problems.note(unreadable_list(what))
        self._note_access_check(error)

    async def _task_rules(self, api_version: str, *, again: bool = True, or_fail: bool = False) -> list[TaskRule] | None:
        """The active rules that hide tasks from people: as Salesforce gives them now, or else as it last did. None when
        those do not count any more, or it never did: then only holders of View All Data see tasks. ``again``: ask also when
        this sync has read them. ``or_fail``: raise an answer that may pass instead of None."""
        known = await self._last_rules()
        last_rules = task_rules(json.loads(known.get("rules") or "[]"))
        if self._rules_read and not again:
            return last_rules
        failed: Exception | None = None
        try:
            rows, by_edition = await self._rules_now(api_version, prove=True)
        except Exception as e:
            rows, by_edition, failed = None, False, e
        if rows is not None:
            rules, now = task_rules(rows), get_epoch_timestamp_in_ms()
            await self.records_sync_point.update_sync_point(TASK_RULES_SYNC_POINT_KEY, {
                "rules": json.dumps(rows), "readAt": now, **({"ruledAt": now} if rules else {}),
                **({} if by_edition else {"edition": None, "editionAt": None}),      # who gives rules is in no such edition
            })
            self._rules_read, self._rules_notice = True, None
            replace_action_item(self, TASK_RULES_ITEM, None)
            return rules
        until = self._rules_count_until(known)
        if failed is not None:
            self._note_unread("restriction rules", failed)
            if or_fail and until is None:
                raise failed
        # An answer that may pass is no news for the admins until it lasts.
        if failed is None or until is None or get_epoch_timestamp_in_ms() - known["readAt"] >= _DAY_MS:
            self._ask_for_rules(until)
        return None if until is None else last_rules

    def _rules_count_until(self, known: dict[str, Any]) -> int | None:
        """When the last rules (``_last_rules``) stop to count, None when they do not count now. Those this very sync read
        do, whatever the days are."""
        read_at = known.get("readAt")
        until = read_at + TASK_RULES_COUNT_FOR_DAYS * _DAY_MS if read_at else 0
        return until if read_at and (self._rules_read or get_epoch_timestamp_in_ms() < until) else None

    async def _rules_now(self, api_version: str, *, prove: bool = False) -> tuple[list[dict[str, Any]] | None, bool]:
        """The active rules that hide tasks, as Salesforce writes them, and whether there are none because of the org's
        edition. None when the connected user may not read them. Raises an answer that may pass. ``prove``: believe that there
        are none only where that user may read the field rights, and ask for these where the sync has not come to them."""
        async def ask() -> SalesforceResponse:
            response = await self.data_source.tooling_query(version=api_version, q=RULES_SOQL)
            if not response.success:
                self._raise_failed_request(response, "Tooling query", "RestrictionRule")
            return response

        response = await self._unless_refused(ask())
        if response is None:
            # The user has no right to read them, or the org's edition has none. The refusal need not say which.
            by_edition = await self._edition_without_rules(api_version)
            return ([] if by_edition else None), by_edition
        answer = response.data or {}
        rows = answer.get("records")
        if not isinstance(rows, list) or answer.get("done") is not True:
            return None, False
        if prove and not rows:
            rights = self._rights(api_version)
            if not rights.people_read and not rights.unread:
                await rights.hidden("Task", ("Task.Description",))
            if rights.unread:
                return None, False
        return [row for row in rows if task_rules([row])], False

    async def _edition_without_rules(self, api_version: str) -> bool:
        """Whether the org's edition has no restriction rules, by the name Salesforce gave within the last day or gives now.
        Raises an answer that may pass."""
        known, now = await self._last_rules(), get_epoch_timestamp_in_ms()
        edition = known.get("edition")
        if not edition or now - known["editionAt"] >= _DAY_MS:
            try:
                rows = [row async for page in self._whole_list(api_version, EDITION_SOQL) for row in page]
            except Exception as e:
                if not refused_for_good(e) and not isinstance(e, IncompleteListError):
                    raise
                rows = []
            edition = rows[0].get("OrganizationType") if rows else None
            if edition:
                await self.records_sync_point.update_sync_point(
                    TASK_RULES_SYNC_POINT_KEY, {"edition": edition, "editionAt": now})
        return edition in EDITIONS_WITHOUT_RULES

    async def _last_rules(self) -> dict[str, Any]:
        """What is kept of the last rules Salesforce gave (``TASK_RULES_SYNC_POINT_KEY``). Where people could open this
        connector's records before it asked for any, no rules count as given when it first looks: they keep what they see
        for ``TASK_RULES_COUNT_FOR_DAYS``. A new connector shows tasks once Salesforce has given its rules, and so does one
        that is signed in to another org than before."""
        known = await self.records_sync_point.read_sync_point(TASK_RULES_SYNC_POINT_KEY) or {}
        org, now = await self._signed_in_org(), get_epoch_timestamp_in_ms()
        new: dict[str, Any] = {"org": org} if org and known.get("org") != org else {}
        if not known:
            linked = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
            new |= {"keepOnFullSync": True, **({"readAt": now, "followedAt": now} if linked else {})}
        elif new and known.get("org"):
            new |= dict.fromkeys(("rules", "readAt", "ruledAt", "followedAt", "edition", "editionAt"))
        if new:
            await self.records_sync_point.update_sync_point(TASK_RULES_SYNC_POINT_KEY, new)
        return {**known, **new}

    async def _signed_in_org(self) -> str | None:
        """The Salesforce org the connector is signed in to, by the identity URL that comes with every token
        (``…/id/<org>/<user>``). None while the stored token has none."""
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config", raise_on_error=True)
        identity_url = ((config or {}).get("credentials") or {}).get("id")
        parts = identity_url.rstrip("/").split("/") if isinstance(identity_url, str) else []
        return parts[-2][:15] if parts[-3:-2] == ["id"] else None

    async def _start_rules_clock(self) -> None:
        """Before a sync links anybody to the connector (``_last_rules``)."""
        if not await self.data_entities_processor.skips_permission_writes(self.connector_id):
            await self._last_rules()

    def _ask_for_rules(self, until: int | None) -> None:
        """Ask the admins to let the connected user read the rules. ``until``: as ``_rules_count_until`` gives it."""
        self._rules_notice = notice = task_rules_unread(until)
        replace_action_item(self, TASK_RULES_ITEM, ActionItem(
            code=TASK_RULES_ITEM, severity="warning" if until else "error",
            title="Salesforce restriction rules cannot be read", message=notice.message,
        ))

    async def _check_rules_right(self, api_version: str) -> None:
        """When the connector is set up: whether the connected user may read the rules, so that an admin learns it before
        the first sync. Never raises: the connection works without them."""
        try:
            if await self.data_entities_processor.skips_permission_writes(self.connector_id):
                return
            rows, _ = await self._rules_now(api_version)
            if rows is not None:
                replace_action_item(self, TASK_RULES_ITEM, None)
                return
            self._ask_for_rules(self._rules_count_until(await self._last_rules()))
        except Exception as e:
            log_failure(self.logger, "salesforce.access.list_unread", e, level=logging.WARNING, include_error_text=False,
                        what="restriction rules")

    async def _tasks_withheld(self, api_version: str) -> bool:
        """Whether deals and cases leave out what the tasks on them say: one text serves all its readers, so it cannot
        leave a task out only for those a rule hides it from. Back a day after the last such rule, as each change makes the
        sync read all deals and cases again. Raises an answer that may pass, where the last rules do not count."""
        if await self._task_rules(api_version, or_fail=True) != []:
            return True
        return get_epoch_timestamp_in_ms() - ((await self._last_rules()).get("ruledAt") or 0) < _DAY_MS

    async def _people_of(self, readers: Iterable[frozenset[str] | None]) -> dict[str, tuple[str, str] | None]:
        """Who the ``SalesforceFileLinks.private_readers`` of some files are here (``FilesSeen.people``): whoever has the
        address of that user now. An earlier holder stays linked to the user too, and a person with the address of two users
        to one of them only. Of a user Salesforce does not show, it is the one person linked. Nobody where the user cannot
        sign in, or the processor would refuse the grant (``SourceAccounts.admits``)."""
        people = self._files_seen.people
        new = {user_id for of_file in readers for user_id in of_file or ()} - people.keys()
        if new and not await self.data_entities_processor.skips_permission_writes(self.connector_id):
            linked = [person for person in await self.data_entities_processor.get_all_app_users(
                self.connector_id, raise_on_error=True) if person.source_user_id and person.email]
            address = {person.email.lower(): person.email for person in linked}
            users = await self._eligibility(await self._get_api_version()).users(new)
            frozen = await self._last_frozen()
            found: dict[str, tuple[str, str]] = {}
            for user_id in new:
                if user := users.get(user_id):
                    able = (user.get("IsActive") is not False and user.get("UserType") in READER_USER_TYPES
                            and user["Id"] not in frozen)
                    if able and (email := address.get((user.get("Email") or "").lower())):
                        found[user_id] = (email, user["Id"])
                else:
                    those = [(person.email, person.source_user_id) for person in linked
                             if person.source_user_id[:15] == user_id and person.source_user_id not in frozen]
                    if len(those) == 1:
                        found[user_id] = those[0]
            accounts = self.data_entities_processor.source_accounts(self.connector_id)
            await accounts.ensure_loaded([email for email, _ in found.values()])
            people.update({
                user_id: person if (person := found.get(user_id)) and accounts.admits(*person) else None for user_id in new
            })
        return people

    @staticmethod
    def _private_file_grants(readers: frozenset[str], people: dict[str, tuple[str, str] | None]) -> list[Permission]:
        """A grant for each of ``readers`` who is somebody here (``_people_of``)."""
        return [
            Permission(email=person[0], external_id=person[1], type=PermissionType.READ, entity_type=EntityType.USER)
            for user_id in sorted(readers) if (person := people.get(user_id))
        ]

    async def _takes_access_from_record(self, record_id: str) -> bool:
        """Whether the stored copy of a file takes its access from the record it is on: a private one does not. A failed
        read raises: taken for a private file, an open one would be closed to everybody."""
        async with self.data_store_provider.transaction() as tx_store:
            return bool(await tx_store.get_edges_from_node(
                f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.INHERIT_PERMISSIONS.value,
                raise_on_error=True,
            ))

    async def _taking_access_from_above(self, record_ids: Collection[str]) -> set[str]:
        """Those of these records that take their access from their record or group. A failed read raises."""
        ids = list(record_ids)
        found: set[str] = set()
        for start in range(0, len(ids), 5_000):
            found |= await self.data_store_provider.graph_provider.keys_with_edges(
                CollectionNames.RECORDS.value, ids[start:start + 5_000],
                match=(EdgeSpec(CollectionNames.INHERIT_PERMISSIONS.value, "out"),))
        return found

    async def _grants_on(self, record_ids: list[str]) -> dict[str, int]:
        """How many people have a grant of their own on each of these records. A failed read raises."""
        found: dict[str, int] = {}
        for start in range(0, len(record_ids), 5_000):
            holders = await self.data_store_provider.graph_provider.edge_neighbors(
                CollectionNames.RECORDS.value, record_ids[start:start + 5_000],
                match=EdgeSpec(CollectionNames.PERMISSION.value, "in"))
            found.update((record_id, len(set(those))) for record_id, those in holders.items())
        return found

    async def _write_file_access(self, copy: FileRecord, grants: list[Permission]) -> None:
        """The grants of a stored copy, and whether it takes its access from its record too (``inherit_permissions``)."""
        await self.data_entities_processor.on_updated_record_permissions(copy, grants)

    async def _settle_private_files(
        self, copies: dict[str, tuple[str, frozenset[str] | None]], *, all_of_them: bool = True,
    ) -> None:
        """Write the access of the stored files that is not as it has to be: one was closed or opened, or its owner or shares
        changed, or somebody lost what they held here, or an earlier sync stopped half way. ``copies``: what
        ``SalesforceFileLinks.run`` returned.
        ``all_of_them``: whether each file that had to be closed is among them (``_internal_files_closed``)."""
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return
        before = await self._remembered_private_files()
        inherits = await self._taking_access_from_above(copies)
        granted = await self._grants_on([record_id for record_id, (_, readers) in copies.items() if readers is not None])
        written: dict[str, list[str]] = {}
        todo: dict[str, list[Permission]] = {}
        people = await self._people_of(readers for _, readers in copies.values())
        for record_id, (_, readers) in copies.items():
            grants = [] if readers is None else self._private_file_grants(readers, people)
            emails = [grant.email for grant in grants]
            if (
                (record_id in inherits) != (readers is None)
                or granted.get(record_id, 0) != len(set(emails))
                or emails != before.get(record_id, [])
            ):
                todo[record_id] = grants
        # Forgotten first: if this stops half way and a share is taken back, the old note would be right again.
        await self._remember_private_files({record_id: [] for record_id in todo if record_id in before})
        for record_id, grants in todo.items():
            record = await self.data_entities_processor.get_file_record_by_id(record_id)
            if record is None:
                continue
            record.inherit_permissions = copies[record_id][1] is None
            await self._write_file_access(record, grants)
            written[record_id] = [grant.email for grant in grants]
        await self._remember_private_files(written)
        self._files_settled = all_of_them

    async def _remembered_private_files(self) -> dict[str, list[str]]:
        point = await self.records_sync_point.read_sync_point(PRIVATE_FILES_SYNC_POINT_KEY) or {}
        return json.loads(point.get("readers") or "{}")

    async def _remember_private_files(self, written: dict[str, list[str]]) -> None:
        """Who the stored files have grants for, by record id. After their access was written, never before."""
        if written:
            now = {**await self._remembered_private_files(), **written}
            now = {record_id: emails for record_id, emails in now.items() if emails}
            await self.records_sync_point.update_sync_point(PRIVATE_FILES_SYNC_POINT_KEY, {"readers": json.dumps(now)})

    async def _sync_permissions_for_user(
        self,
        user: Dict[str, str],
        salesforce_external_ids: List[str],
        salesforce_record_group_external_ids: List[str],
        api_version: str,
        semaphore: asyncio.Semaphore,
        incomplete: set | None = None,
        refused: set | None = None,
    ) -> list[tuple[str, str, str, bool]]:
        """
        Collect all permission tuples for one user via the Salesforce UserRecordAccess
        API.  Returns a list of (email, external_id, access_level, is_record_group)
        tuples.  No database writes are performed here — the caller batches them.
        """
        user_id = user.get("Id")
        user_email = user.get("Email")

        if not user_id or not user_email:
            return []

        collected: List[Tuple[str, str, str, bool]] = []
        unread: set = set()
        async with semaphore:
            async for rec_id, email, access_level in self._iter_record_access(
                user_id=user_id,
                user_email=user_email,
                record_ids=salesforce_external_ids,
                api_version=api_version,
                incomplete=unread,
                refused=refused,
            ):
                collected.append((email, rec_id, access_level, False))

            async for rg_id, email, access_level in self._iter_record_access(
                user_id=user_id,
                user_email=user_email,
                record_ids=salesforce_record_group_external_ids,
                api_version=api_version,
                incomplete=unread,
                refused=refused,
            ):
                collected.append((email, rg_id, access_level, True))

        if unread and incomplete is not None:
            incomplete.add(user_email.lower())
        return collected

    async def salesforce_record_group_permissions_sync(
        self,
        connector_id: str,
        record_group_external_id: str,
        users_email: str,
        access_level: PermissionType,
    ) -> None:
        """
        Ensure a user has at least the given permission level on a Salesforce org record group.
        """
        try:
            user = await self.data_entities_processor.get_user_by_email(users_email)
            if not user:
                self.logger.warning(f"No user in the database has the email granted on record group {record_group_external_id}")
                return

            record_group = await self.data_entities_processor.get_record_group_by_external_id(
                connector_id=connector_id,
                external_id=record_group_external_id,
            )
            if not record_group:
                self.logger.warning(
                    f"Record group with external id {record_group_external_id} not found in database"
                )
                return

            if record_group.group_type != RecordGroupType.SALESFORCE_ORG:
                return

            permission = Permission(
                email=users_email,
                type=access_level,
                entity_type=EntityType.USER,
            )
            await self.data_entities_processor.upsert_permission_edge(
                connector_id=self.connector_id,
                from_id=user.id,
                from_collection=CollectionNames.USERS.value,
                to_id=record_group.id,
                to_collection=CollectionNames.RECORD_GROUPS.value,
                permission=permission,
                upgrade_only=True,
            )
        except Exception as e:
            self.logger.error(f"Failed to sync record group permissions: {error_text(e)}", exc_info=True)
            raise

    async def salesforce_permissions_sync(
        self,
        connector_id: str,
        record_external_id: str,
        users_email: str,
        access_level: PermissionType,
    ) -> None:
        """
        Ensure a user has at least the given permission level on a record.
        If they already have that level or higher, return. Otherwise create or upgrade the permission edge.
        """
        try:
            user = await self.data_entities_processor.get_user_by_email(users_email)
            if not user:
                self.logger.warning(f"No user in the database has the email granted on record {record_external_id}")
                return

            record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=connector_id,
                external_record_id=record_external_id,
            )
            if not record:
                self.logger.warning(f"Record with external id {record_external_id} not found in database")
                return

            permission = Permission(
                email=users_email,
                type=access_level,
                entity_type=EntityType.USER,
            )
            await self.data_entities_processor.upsert_permission_edge(
                connector_id=self.connector_id,
                from_id=user.id,
                from_collection=CollectionNames.USERS.value,
                to_id=record.id,
                to_collection=CollectionNames.RECORDS.value,
                permission=permission,
                upgrade_only=True,
            )
            self.logger.debug(
                f"Created/updated permission for user {user.id} on record {record_external_id} to {access_level.value}"
            )
        except Exception as e:
            self.logger.error(f"Failed to sync permissions: {error_text(e)}", exc_info=True)
            raise

    def _flatten_single_group_members(
        self,
        group_id: str,
        group_to_members: Dict[str, List[str]],
        visited: set,
        current_path: set,
    ) -> set:
        """
        Recursively flatten a single group's members to find all actual User IDs.
        Returns:
            Set of User IDs that belong to this group (directly or indirectly)
        """
        if group_id in current_path:
            self.logger.warning(f"Circular reference detected for group {group_id}")
            return set()
        if group_id in visited:
            return set()

        visited.add(group_id)
        current_path.add(group_id)

        user_ids = set()
        immediate_members = group_to_members.get(group_id, [])

        for member_id in immediate_members:
            if member_id in group_to_members:
                nested_user_ids = self._flatten_single_group_members(
                    member_id, group_to_members, visited, current_path.copy()
                )
                user_ids.update(nested_user_ids)
            else:
                user_ids.add(member_id)

        current_path.remove(group_id)
        return user_ids

    async def _flatten_group_members(self, api_version: str) -> Dict[str, Set[tuple]]:
        """
        Fetch all groups and their members, then flatten nested groups to actual User IDs with emails.
        Returns:
            Map of group ID -> set of dicts with {'user_id': str, 'email': str}
        """
        try:
            soql_query = """
                SELECT Id, Name, 
                    (SELECT Id, UserOrGroupId, UserOrGroup.Email 
                    FROM GroupMembers) 
                FROM Group 
                WHERE Type IN ('Regular', 'Queue')
            """
            group_to_members: Dict[str, List[str]] = {}
            user_id_to_email: Dict[str, str] = {}

            async for page in self._soql_query_paginated(api_version=api_version, q=soql_query):
                for group in page:
                    group_id = group.get("Id")
                    if not group_id:
                        continue
                    members = await self._complete_child_list(group.get("GroupMembers"))
                    records = (members or {}).get("records", [])
                    member_ids: List[str] = []
                    for member in records:
                        user_or_group_id = member.get("UserOrGroupId")
                        if not user_or_group_id:
                            continue
                        member_ids.append(user_or_group_id)
                        user_or_group = member.get("UserOrGroup")
                        if user_or_group and user_or_group.get("Email"):
                            user_id_to_email[user_or_group_id] = user_or_group.get("Email")
                    group_to_members[group_id] = member_ids

            if not group_to_members:
                self.logger.warning("No groups found")
                return {}
            
            # Flatten all groups to get actual user IDs
            flattened_result: Dict[str, Set[tuple]] = {}
            
            for group_id in group_to_members:
                visited: set = set()
                current_path: set = set()
                user_ids = self._flatten_single_group_members(
                    group_id, group_to_members, visited, current_path
                )
                
                # Convert user IDs to set of (user_id, email) tuples
                user_set = set()
                for user_id in user_ids:
                    email = user_id_to_email.get(user_id, "")
                    if email:  # Only include users with emails
                        user_set.add((user_id, email))
                
                flattened_result[group_id] = user_set
            
            return flattened_result
            
        except Exception as e:
            self.logger.error(f"Error flattening group members: {error_text(e)}", exc_info=True)
            return {}
