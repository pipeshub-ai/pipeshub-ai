# pyright: ignore-file

"""
ServiceNow on the simulator – many people, deleted and renamed users, filters, indexing settings and listing faults
===================================================================================================================

  TC-SNSIM-PAR-001   Every ServiceNow user with an e-mail address (active and deactivated, the sync account among them)
                     and an account ServiceNow does not know open exactly what ServiceNow lets them; the connector's
                     creator opens what the sync account reads
  TC-SNSIM-ACC-004   A user deleted in ServiceNow loses access on the next sync [known bug: only within 24 hours]
  TC-SNSIM-ACC-005   A user deleted in ServiceNow loses access on a full sync
  TC-SNSIM-ACC-006   A changed e-mail address: the account with the old address loses access, the new one gains it
  TC-SNSIM-ACC-007   A revoked role, a deactivated group and a cleared company and location take their access away
  TC-SNSIM-SYNC-007  A retired article leaves; published again, it comes back
  TC-SNSIM-FILT-001  A "not in" knowledge base filter syncs everything else
  TC-SNSIM-FILT-002  A category filter ("in", then "not in") with sub-categories
  TC-SNSIM-FILT-003  A modified-date filter keeps only newer articles
  TC-SNSIM-FILT-004  A created-date filter does the same by the version's creation date
  TC-SNSIM-IDX-001   Manual indexing: records are synced and not indexed until one is asked for
  TC-SNSIM-IDX-002   Each indexing toggle (articles, attachments) leaves only its own records unindexed
  TC-SNSIM-FAIL-005  A full sync whose membership listing fails takes nobody's access away
  TC-SNSIM-FAIL-006  A full sync whose article listing fails removes nothing
"""

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from connectors.servicenow.sim_world import ServiceNowWorld, fault, succeeded
from helper.record_access import record_access_status
from helper.second_user import SecondUser, source_user_account
from helper.sim_indexing import MANUAL, UNINDEXED, index_on_demand, indexing_statuses, off

KEEPS_FAILING = 500


def _account(w: ServiceNowWorld, accounts: dict[str, SecondUser], email: str) -> SecondUser:
    email = email.lower()
    accounts[email] = (accounts.get(email) or w.people.get(email)
                       or source_user_account(w.client, email, f"ServiceNow sim {email.split('@')[0]}"))
    return accounts[email]


def _probe(w: ServiceNowWorld, *emails: str) -> None:
    accounts = dict(w.people)
    for email in emails:
        _account(w, accounts, email)
    w.people = accounts


def _row(w: ServiceNowWorld, table: str, query: str, fields: str) -> dict[str, Any]:
    rows = w.sim.table(table, query, fields)
    assert rows, f"the generated instance has no {table} row for {query}"
    return rows[0]


def _membership_ops(w: ServiceNowWorld, change: str) -> list[tuple[dict[str, Any], list[str]]]:
    """Candidate mutations of one kind, each with the users it touches."""
    def set_(table: str, sys_id: str, **fields: Any) -> dict[str, Any]:
        return {"op": "record_set", "args": {"table": table, "sys_id": sys_id, **fields}}

    users = w.sim.table("sys_user", "active=true^emailISNOTEMPTY^user_name!=pipeshub.sync",
                        "sys_id,company,location")
    ids = {u["sys_id"] for u in users}
    if change == "role":
        return [({"op": "record_delete", "args": {"table": "sys_user_has_role", "sys_id": r["sys_id"]}}, [r["user"]])
                for r in w.sim.table("sys_user_has_role", "", "sys_id,user,role") if r["user"] in ids]
    if change == "group":
        members: dict[str, list[str]] = {}
        for m in w.sim.table("sys_user_grmember", "", "user,group"):
            if m["user"] in ids:
                members.setdefault(m["group"], []).append(m["user"])
        return [(set_("sys_user_group", g, active="false"), who) for g, who in sorted(members.items())]
    return [(set_("sys_user", u["sys_id"], **{change: ""}), [u["sys_id"]]) for u in users if u[change]]


def _reads(expected: dict[str, Any], sys_id: str) -> set[str]:
    return {a["number"] for a in expected["articles"] if sys_id in a["readers"]}


async def _articles(w: ServiceNowWorld) -> set[str]:
    return {w.key_of(r) for r in await w.records() if r.get("recordType") != "FILE"}


def _values(**values: Any) -> dict[str, Any]:
    return {"sync": {"values": values}}


def _in(operator: str, ids: list[str]) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": ids}


def _ms(stamp: str) -> int:
    return int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)


@pytest.mark.integration
@pytest.mark.servicenow_sim
@pytest.mark.asyncio(loop_scope="session")
class TestServiceNowSimGaps:

    async def test_tc_snsim_par_001_everyone(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        w.sim.reset()
        users = [u for u in w.sim.oracle()["users"] if u["email"]]
        # A few are deactivated before the connector ever sees them.
        gone = [u for u in sorted(users, key=lambda u: u["email"]) if u["active"] and u["user_name"] != "pipeshub.sync"][:3]
        accounts: dict[str, SecondUser] = {}
        for u in users:
            _account(w, accounts, u["email"])
        _account(w, accounts, "outsider-sn@simcorp.example.com")
        w.client._ensure_access_token()
        w.people = accounts
        assert len(accounts) >= 15
        await w.start(enable=False)  # start() resets the instance, so deactivate afterwards
        w.sim.mutate(*[{"op": "record_set", "args": {"table": "sys_user", "sys_id": u["sys_id"], "active": "false"}}
                       for u in gone])
        assert succeeded(await w.enable())
        await w.assert_matches_source(f"{len(accounts)} people after the first sync")
        # The admin created the connector and ServiceNow does not list them, so they are linked to the account the
        # connector signs in as (TC-SNSIM-SYNC-006), which reads every article.
        w.client._ensure_access_token()
        admin = SecondUser(user_id="", graph_id="", email="the admin", base_url=w.client.base_url,
                           token=w.client._headers()["Authorization"].split(" ", 1)[1],
                           timeout=w.client.timeout_seconds)
        refused = [r["externalRecordId"] for r in await w.records() if record_access_status(admin, r["id"]) != 200]
        assert not refused, f"the connector's creator cannot open {refused[:10]}"

    async def _delete_a_reader(self, w: ServiceNowWorld) -> str:
        """Delete a probed user who reads something; return their e-mail address."""
        expected = w.sim.oracle()
        by_email = {u["email"].lower(): u for u in expected["users"] if u["email"] and u["active"]}
        email = max(sorted(set(w.people) & set(by_email)),
                    key=lambda e: len(_reads(expected, by_email[e]["sys_id"])))
        w.sim.mutate({"op": "record_delete", "args": {"table": "sys_user", "sys_id": by_email[email]["sys_id"]}})
        return email

    @pytest.mark.xfail(strict=True, reason=(
        "A deleted sys_user row leaves nothing for a delta read to see, and stored users are only checked against "
        "the instance once every ServiceNowDefaults.RECONCILE_INTERVAL_SECONDS (24 h) "
        "(servicenow/connector.py, _sync_users), so a deleted user keeps access until then."))
    async def test_tc_snsim_acc_004_deleted_user_next_sync(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        assert succeeded(await w.start())
        await self._delete_a_reader(w)
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a user was deleted")

    async def test_tc_snsim_acc_005_deleted_user_full_sync(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        assert succeeded(await w.start())
        await self._delete_a_reader(w)
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a user was deleted and a full sync")

    @pytest.mark.xfail(strict=True, reason=(
        "After a user's e-mail address changes, the account with the old address still opens every article and the "
        "new one is refused 75 of them (servicenow/connector.py, _sync_users delta path: the stored user of the old "
        "address is not withdrawn); cause not pinned down further."))
    async def test_tc_snsim_acc_006_changed_email(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        await w.start(enable=False)
        expected = w.sim.oracle()
        user = max((u for u in expected["users"] if u["active"] and u["email"].lower() in w.people
                    and u["user_name"] not in ("admin", "pipeshub.sync")),
                   key=lambda u: len(_reads(expected, u["sys_id"])))
        new = f"renamed-{uuid.uuid4().hex[:6]}@simcorp.example.com"
        _probe(w, new)
        assert succeeded(await w.enable())
        w.sim.mutate({"op": "record_set", "args": {"table": "sys_user", "sys_id": user["sys_id"], "email": new}})
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after {user['email']} became {new}")

    @pytest.mark.parametrize("change", ["role", "group", "company", "location"])
    async def test_tc_snsim_acc_007_lost_membership(self, servicenow_world: ServiceNowWorld, change: str) -> None:
        w = servicenow_world
        await w.start(enable=False)
        ops = _membership_ops(w, change)
        before = w.sim.oracle()
        # Try each candidate change in the instance until one costs somebody an article, then replay it after a sync.
        for op, user_ids in ops:
            w.sim.reset()
            w.sim.mutate(op)
            after = w.sim.oracle()
            losers = [u for u in user_ids if _reads(before, u) - _reads(after, u)]
            if losers:
                break
        else:
            pytest.fail(f"no {change} change of the generated instance takes access away: the test proves nothing")
        w.sim.reset()
        _probe(w, next(u["email"] for u in before["users"] if u["sys_id"] == losers[0] and u["email"]))
        assert succeeded(await w.enable())
        await w.assert_matches_source(f"before the {change} change")
        w.sim.mutate(op)
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after the {change} change")

    async def test_tc_snsim_sync_007_retired_and_published_again(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        assert succeeded(await w.start())
        article = sorted(w.sim.oracle()["articles"], key=lambda a: a["number"])[0]
        w.sim.mutate({"op": "article_state", "args": {"sys_id": article["sys_id"], "state": "retired"}})
        assert succeeded(await w.sync())
        assert article["number"] not in await _articles(w)
        await w.assert_matches_source("after an article was retired")
        w.sim.mutate({"op": "article_state", "args": {"sys_id": article["sys_id"], "state": "published"}})
        assert succeeded(await w.sync())
        assert article["number"] in await _articles(w)
        await w.assert_matches_source("after it was published again")

    async def test_tc_snsim_filt_001_knowledge_base_not_in(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        w.sim.reset()
        kbs = sorted({a["kb"] for a in w.sim.oracle()["articles"]})
        assert succeeded(await w.start(filters=_values(knowledge_bases=_in("not_in", [kbs[0]]))))
        await w.assert_matches_source("with one knowledge base left out", kbs_in_scope=set(kbs[1:]))

    async def test_tc_snsim_filt_002_categories(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        w.sim.reset()
        parent = {c["sys_id"]: c["parent_id"] for c in w.sim.table("kb_category", "", "sys_id,parent_id")}
        articles = w.sim.oracle()["articles"]

        def chain(category: str) -> list[str]:
            found = []
            while category in parent:
                found.append(category)
                category = parent[category]
            return found

        # The top category over the most articles, so the filter has sub-categories to follow.
        tops = [chain(a["category"])[-1] for a in articles if chain(a["category"])]
        top = max(sorted(set(tops)), key=tops.count)
        inside = {a["number"] for a in articles if top in chain(a["category"])}
        outside = {a["number"] for a in articles} - inside
        assert inside and outside
        assert succeeded(await w.start(filters=_values(folder_ids=_in("in", [top]))))
        assert await _articles(w) == inside, "category filter: in"
        assert succeeded(await w.restart(filters=_values(folder_ids=_in("not_in", [top]))))
        assert await _articles(w) == outside, "category filter: not in"

    @pytest.mark.parametrize(("name", "column"), [("modified", "sys_updated_on"), ("created", "sys_created_on")])
    async def test_tc_snsim_filt_003_004_date_filters(self, servicenow_world: ServiceNowWorld, name: str,
                                                      column: str) -> None:
        w = servicenow_world
        w.sim.reset()
        stamps = {r["sys_id"]: r[column] for r in w.sim.table("kb_knowledge", "", f"sys_id,{column}")}
        articles = w.sim.oracle()["articles"]
        cutoff = _ms(sorted(stamps[a["sys_id"]] for a in articles)[len(articles) // 2])
        newer = {a["number"] for a in articles if _ms(stamps[a["sys_id"]]) > cutoff + 1000}
        assert newer and len(newer) < len(articles)
        assert succeeded(await w.start())
        everything = await _articles(w)
        after = {name: {"operator": "is_after", "type": "datetime", "value": {"start": cutoff + 1000, "end": None}}}
        assert succeeded(await w.restart(filters=_values(**after)))
        got = await _articles(w)
        assert got == newer, f"{name} filter: extra {sorted(got - newer)}, missing {sorted(newer - got)}"
        assert succeeded(await w.restart(filters=_values()))
        assert await _articles(w) == everything, "clearing the filter"

    async def test_tc_snsim_idx_001_manual_indexing(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        assert succeeded(await w.start(filters=MANUAL))
        rows = await indexing_statuses(w.graph, w.connector_id)
        assert rows and {r["status"] for r in rows} == {UNINDEXED}, rows
        one = sorted((r for r in rows if r["recordType"] != "FILE"), key=lambda r: r["externalRecordId"])[0]
        reader = next(u for u in w.people.values() if record_access_status(u, one["id"]) == 200)
        await index_on_demand(reader, w.graph, w.connector_id, one["id"])
        await w.assert_matches_source("with manual indexing")

    @pytest.mark.parametrize(("toggle", "files"), [("knowledge_base", False), ("attachments", True)])
    async def test_tc_snsim_idx_002_indexing_toggles(self, servicenow_world: ServiceNowWorld, toggle: str,
                                                     files: bool) -> None:
        w = servicenow_world
        assert succeeded(await w.start(filters=off(toggle)))
        rows = await indexing_statuses(w.graph, w.connector_id)
        hit = [r for r in rows if (r["recordType"] == "FILE") is files]
        rest = [r for r in rows if r not in hit]
        assert hit and rest, rows
        wrong = [r for r in hit if r["status"] != UNINDEXED] + [r for r in rest if r["status"] == UNINDEXED]
        assert not wrong, f"with {toggle} off: {[(r['externalRecordId'], r['recordType'], r['status']) for r in wrong]}"

    async def test_tc_snsim_fail_005_membership_listing_fails(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        assert succeeded(await w.start())
        w.faults(fault(r"^/api/now/table/sys_user_grmember", {"type": "status", "code": 503},
                       max_times=KEEPS_FAILING))
        outcome = await w.sync(full=True)
        w.clear_faults()
        assert not succeeded(outcome), "a full sync that could not list group memberships reported success"
        await w.assert_matches_source("after a full sync without group memberships")

    @pytest.mark.xfail(strict=True, reason=(
        "A full sync whose kb_knowledge listing answers 503 throughout keeps every record but is recorded as "
        "succeeded (servicenow/connector.py, article listing, around _iter_table(KB_KNOWLEDGE)); the next sync "
        "is the one that notices."))
    async def test_tc_snsim_fail_006_article_listing_fails(self, servicenow_world: ServiceNowWorld) -> None:
        w = servicenow_world
        assert succeeded(await w.start())
        before = {r["id"] for r in await w.records()}
        w.faults(fault(r"^/api/now/table/kb_knowledge($|\?)", {"type": "status", "code": 503},
                       max_times=KEEPS_FAILING))
        outcome = await w.sync(full=True)
        w.clear_faults()
        assert before <= {r["id"] for r in await w.records()}, "a full sync without an article listing removed records"
        assert not succeeded(outcome), "a full sync that could not list articles reported success"
        await w.assert_matches_source("after a full sync without an article listing")
