"""Users, orgs, the people behind an app, user groups and roles, and the links between a user and a source account.

Conventions: the org is the ambient one (``current_org_id()``); an ``org_id`` argument is only checked against it (a different org reads as
"nothing", and a write refuses it), never used to reach another org's rows. The whole graph of one org lives in one partition, so "the user
belongs to the org" is the partition, not an edge, except where the interface asks for the edge: a user linked to an app without an org edge
(a guest, an external collaborator) is still listed for the app. Every statement is set-based (no per-row queries).
"""
from __future__ import annotations

import contextlib
import copy
import functools
import json
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import FOLDER_MIME_TYPES, CollectionNames, Connectors
from app.config.constants.service_accounts import SERVICE_ACCOUNT_EMAIL_DOMAIN
from app.core.org_context import (
    MissingOrgContext,
    OrgMismatch,
    SystemContextNotAllowed,
    current_or_system,
    current_org_id,
    org_optional,
    require_system,
)
from app.models.entities import AppRole, AppUser, AppUserGroup, Person, User
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.common.utils import (
    EMAIL_NODES_MAX,
    agent_refs_by_id,
    agent_update_document,
    agents_using_by_id,
    decode_agent_json_fields,
    dedupe_agents_by_id,
    is_full_address,
    linked_people_args,
)
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres.base import (
    NotImplementedInPostgres,
    PgBase,
    _arango,
    _doc,
    _ekey,
    _j,
    _timeout_ms,
)
from app.services.graph_db.user_email_identity import (
    PERMISSION_ROLE_RANK,
    STUB_EDGE_COLLECTIONS,
    GraphUserEmailConflictError,
    classify_email_peer,
    connector_ids_of_users,
    graph_user_key,
    lock_stub,
    reads_changed_peers_again,
    release_addresses,
    split_stub_peers,
)
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.turn_memo import memo_if

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from app.core.db.uow import Tx


_KB = Connectors.KNOWLEDGE_BASE.value
_PRINCIPALS_PAGE = 5000      # the LIMIT of each branch of graph.principals_by_email
_ORG_FIELD = "orgId"  # the org property of a graph document, not a claim


def _js(v: Any) -> Any:  # noqa: ANN401
    return json.loads(v) if isinstance(v, str) else v


_SERVICE_SUFFIX = f"@{SERVICE_ACCOUNT_EMAIL_DOMAIN}"
_AGENT_CAN = {"can_edit": ("OWNER", "WRITER", "ORGANIZER"), "can_delete": ("OWNER",), "can_share": ("OWNER", "ORGANIZER")}


def _stub_app(connector_id: str, app_type: Any = None) -> dict:  # noqa: ANN401
    """The app node made when a link needs one that is not there yet: every field the apps schema requires, with the connector id as its name
    (and as its type when the caller does not know it); the connector's own registration fills in the rest."""
    kind = getattr(app_type, "value", app_type) or connector_id
    now = get_epoch_timestamp_in_ms()
    # An app the caller could not name is as bare as Neo4j's ``MERGE (a:App {id})``: not active, so ``get_org_apps(active_only=True)`` skips it.
    return {"id": connector_id, "name": connector_id, "type": kind, "appGroup": kind, "scope": "team", "isActive": bool(app_type),
            "createdAtTimestamp": now, "updatedAtTimestamp": now}


def _limit_keeps(user_id: str, org: str) -> str:
    """Whether app ``n`` is kept for the user whose userId is ``user_id``: it is not limited, or it is of the request's org and its limit
    names the user. Both lists already require the org's
    edge to ``n``, so an orgId the backfill left blank is the org's here; one naming another org is not. The user is their own row in this
    org only (its orgId names it), as on the other stores. ``org`` is the statement's parameter for ``n.org_id``: a subquery that names the
    parameter is planned in the org's partition only, one that names ``n.org_id`` in all of them (planning then cost 10x the read)."""
    own = f"FROM graph.nodes u WHERE u.org_id = {org} AND u.coll = 'users' AND u.doc->>'userId' = {user_id} AND u.doc->>'orgId' = {org} LIMIT 1"
    creator, user_key = f"(SELECT u.doc->>'userId' {own})", f"(SELECT u.id {own})"
    return f"(({access_sql.app_unlimited('n', org, user_key)}) OR (coalesce(n.doc->>'orgId', '') IN ('', {org}) AND {access_sql.limit_admits('n', org, creator, user_key)}))"


def _door_keeps(user_id: str, org: str) -> str:
    """``access.door`` on app ``n`` for the user whose userId is ``user_id``, on their own row of this org."""
    own = f"(SELECT u.id FROM graph.nodes u WHERE u.org_id = {org} AND u.coll = 'users' AND u.doc->>'userId' = {user_id} AND u.doc->>'orgId' = {org} LIMIT 1)"
    return access_sql.door("n", org, own)


def _soft(default: Any, *, flag: bool = False) -> Any:  # noqa: ANN401
    """Neo4j swallows a failed read of these methods and answers a default (``flag``: unless ``raise_on_error``). A missing org never is."""
    def deco(fn: Any) -> Any:  # noqa: ANN401
        @functools.wraps(fn)
        async def wrapper(self: Any, *a: Any, **k: Any) -> Any:  # noqa: ANN401
            try:
                return await fn(self, *a, **k)
            except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch, SchemaValidationError):    # a rejected payload is never a default
                raise
            except Exception as e:
                if flag and k.get("raise_on_error"):  # raised before logging: the caller that handles it logs it once
                    raise
                error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op=fn.__name__)
                return default() if callable(default) else default
        return wrapper
    return deco




def _far(coll: str, incoming: bool, e: dict) -> tuple:  # noqa: FBT001
    """The identity of an edge of a user: the node at its other end and its key. A user holds one grant on a node whatever its type, as a MERGE does, so a
    permission is keyed by the node alone."""
    key = "" if coll == "permission" else _ekey(coll, e)
    return (e["from_collection"], e["from_id"], key) if incoming else (e["to_collection"], e["to_id"], key)


_PRINCIPALS_BY_EMAIL = "/* pipeshub:graph.principals_by_email */ SELECT coll, node_id, doc FROM graph.principals_by_email($1::text[], $2::text[])"


def _in_vetted_bounds(emails: list[str]) -> bool:
    """Whether graph.principals_by_email answers for ``emails``."""
    return bool(emails) and len(emails) <= 1000 and all(isinstance(e, str) and 0 < len(e) <= 1000 for e in emails)


async def _own_principals_by_email_in(tx: Tx, org: str, colls: list[str], emails: list[str]) -> list | None:
    """``IdentityMixin._principals_by_email`` in ``tx``, of the nodes whose own orgId names ``org`` too."""
    if not _in_vetted_bounds(emails):
        return None
    rows = await tx.fetch("""/* pipeshub:graph.get_person_nodes_by_email_vetted */ SELECT p.coll, p.node_id, p.doc, p.doc->>'orgId' AS own_org
        FROM graph.principals_by_email($1::text[], $2::text[]) p""", colls, emails)
    return [r for r in rows if r["own_org"] == org] if len(rows) < _PRINCIPALS_PAGE else None      # the page is counted before the others are left out


async def _user_doc_row(read: Callable[..., Awaitable[Any]], org: str, user_id: str) -> Any:  # noqa: ANN401
    """The user's doc, by ``read`` (one row): only the user's own row in this org (its orgId names it, graph_0031), so another org's user gets nothing
    here, as on the other stores."""
    if isinstance(user_id, str) and 0 < len(user_id) <= 200:      # the vetted read of graph_0004
        return await read("/* pipeshub:graph.user_by_user_id */ SELECT node_id, doc FROM graph.user_by_user_id($1)", user_id)
    return await read("/* pipeshub:graph.get_user_by_user_id */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND doc->>'userId' = $2"
                      " AND doc->>'orgId' = $1 LIMIT 1", org, user_id)


async def user_doc_in(tx: Tx, org: str, user_id: str) -> dict | None:
    """The user's doc read in ``tx``, or None (``_user_doc_row``)."""
    r = await _user_doc_row(tx.fetchrow, org, user_id)
    return _doc(r["doc"]) if r else None


class IdentityMixin(PgBase):
    # ---- helpers -------------------------------------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def _atomic(self, transaction: str | None) -> AsyncIterator[str]:
        """The caller's transaction, or one of our own that commits at the end of the block."""
        if transaction:
            yield transaction
            return
        tid = await self.begin_transaction([], [])
        try:
            yield tid
        except BaseException:
            await self.rollback_transaction(tid)
            raise
        await self.commit_transaction(tid)

    @staticmethod
    def _mine(org_id: str | None) -> bool:
        """An explicit org argument is only ever the ambient org; any other reads nothing."""
        return not org_id or org_id == current_org_id()

    @staticmethod
    def _named_org(org_id: str | None) -> bool:
        """For a method whose org argument is required: no org (None or empty) is an error, never the ambient org by default;
        another org reads nothing. A missing or system context raises first, as for every read."""
        org = current_org_id()
        if not org_id:
            raise MissingOrgContext("the org argument is required")
        return org_id == org

    @staticmethod
    def _require_org(org_id: str | None) -> None:
        """A write names the ambient org or none: it is refused, not skipped, for any other."""
        if not IdentityMixin._mine(org_id):
            raise OrgMismatch("the org argument differs from the ambient org")

    async def _id_rows(self, sql: str, args: list[Any], transaction: str | None, *, write: bool = False, **unit: bool) -> list:
        """``unit``: more of ``_q``'s options (``generic_plan``)."""
        return await self._q(lambda tx: tx.fetch(sql, *args), transaction, write=write, **unit)

    async def _principals_by_email(self, colls: list[str], emails: list[str], transaction: str | None) -> list | None:
        """The vetted read of graph_0006: ``(coll, node_id, doc)`` of the users, groups and persons (as ``colls`` names them) whose lower-cased email is one of
        ``emails``. None when it cannot answer for the arguments (out of its bounds) or a page may not be all of the matches: the caller reads with its statement."""
        current_org_id()      # no org is an error here, as for the statement: the function would answer nothing
        if not _in_vetted_bounds(emails):
            return None
        rows = await self._id_rows(_PRINCIPALS_BY_EMAIL, [colls, emails], transaction)
        return rows if len(rows) < _PRINCIPALS_PAGE else None

    async def _users_by_email_rows(self, org: str, emails: list[str], transaction: str | None) -> list:
        """``(email, id, active)`` of the users whose lower-cased email is one of the lower-cased ``emails``: the vetted read of graph_0006 for up to its bound of
        addresses, or the statement for more, for an address out of its bounds or a page that may not be all of the matches. One read either way: chunks would each
        see their own snapshot, and a login moving between two of them would be missed by both (the batch would then create a duplicate user)."""
        if emails and len(emails) <= 1000 and all(0 < len(e) <= 1000 for e in emails):
            rows = await self._id_rows("""/* pipeshub:graph.users_by_email_vetted */ SELECT lower(p.doc->>'email') AS email, p.node_id AS id,
                   coalesce((p.doc->>'isActive')::boolean, false) AS active FROM graph.principals_by_email(ARRAY['users'], $1::text[]) p ORDER BY p.node_id""", [emails], transaction)
            if len(rows) < _PRINCIPALS_PAGE:
                return rows
        return await self._id_rows("""/* pipeshub:graph.users_by_email */ SELECT lower(doc->>'email') AS email, id, coalesce((doc->>'isActive')::boolean, false) AS active
                   FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND lower(doc->>'email') = ANY($2::text[]) ORDER BY id""", [org, emails], transaction)

    async def _verified_email_peers(self, org: str, email: str, transaction: str | None) -> list:
        """The users whose lower-cased email is ``email``'s, by id: the vetted read of graph_0006, or the statement for an address out of its bounds."""
        if 0 < len(email) <= 1000:
            rows = await self._id_rows("/* pipeshub:graph.verified_email_peers_vetted */ SELECT p.doc FROM graph.principals_by_email(ARRAY['users'], ARRAY[$1]::text[]) p ORDER BY p.node_id",
                                       [email], transaction)
            if len(rows) < _PRINCIPALS_PAGE:
                return rows
        return await self._id_rows("/* pipeshub:graph.verified_email_peers */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND lower(doc->>'email') = lower($2) ORDER BY id",
                                   [org, email], transaction)

    async def _by_external(self, coll: str, connector_id: str, external_id: str, transaction: str | None) -> list:
        """The group, record group or role (``coll``) of the connector with this external id: the vetted read of graph_0008, or the statement for a value out of its bounds."""
        org = current_org_id()
        if isinstance(connector_id, str) and isinstance(external_id, str) and 0 < len(connector_id) <= 200 and 0 < len(external_id) <= 2000:
            return await self._id_rows("/* pipeshub:graph.node_by_external */ SELECT node_id, doc FROM graph.node_by_external($1, $2, $3)", [coll, connector_id, external_id], transaction)
        key = "externalRoleId" if coll == "roles" else "externalGroupId"
        return await self._id_rows("/* pipeshub:graph.node_by_external_plain */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND doc->>$3 = $4 AND doc->>'connectorId' = $5 LIMIT 1",
                                   [org, coll, key, external_id, connector_id], transaction)

    async def _enrich_created_by(self, entities: list[dict], transaction: str | None = None) -> None:
        """createdByUser (graph id, userId, name, email) from the createdBy graph keys, one query for all of them."""
        keys = list({e["createdBy"] for e in entities if e and e.get("createdBy") and e["createdBy"] != "system"})
        users: dict[str, dict] = {}
        if keys:
            rows = await self._id_rows("/* pipeshub:graph.created_by_users */ SELECT id, doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = ANY($2::text[])",
                                    [current_org_id(), keys], transaction)
            users = {r["id"]: _doc(r["doc"]) for r in rows}
        for e in entities:
            if not e:
                continue
            key = e.pop("createdBy", None)
            u = users.get(key) if key and key != "system" else None
            e["createdByUser"] = ({"id": key, "userId": u["userId"], "name": u.get("fullName") or "", "email": u.get("email") or ""}
                                  if u and u.get("userId") else None)

    # ---- users and orgs ------------------------------------------------------------------------------------------
    @org_optional
    @_soft(None, flag=True)
    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False,
                                  org_id: str | None = None, transaction: str | None = None) -> dict | None:
        if org_id == "" or not self._mine(org_id):      # an empty org matches no user, as on the other stores
            return None
        org = current_org_id()
        # Read once per chat turn (app.utils.turn_memo), as on Neo4j, each caller with a copy of its own. It names the user; what they may read is still decided from the
        # graph by every check. A user who is not there is not remembered: the caller may be about to have them written (user_lookup.get_caller_user).
        # In a caller's transaction it is read there: a shared answer would wait on a connection of its own.
        d = await _user_doc_row(functools.partial(self._one, transaction=transaction), org, user_id) if transaction else \
            await memo_if(("user_by_user_id", org, user_id), lambda: _user_doc_row(self._one, org, user_id), bool)
        return _arango(copy.deepcopy(d), "users") if d else None

    async def close_push_doors(self, org_id: str, user_ids: list[str]) -> int:
        if not self._named_org(org_id):
            raise ValueError("the doors of another organisation cannot be closed")
        rows = await self._id_rows("""/* pipeshub:graph.close_push_doors */ UPDATE graph.nodes SET doc = doc - ARRAY['pushOpenFor', 'pushCheck', 'pushOwnerAccount', 'pushOwnerLife', 'pushAddresses']
            WHERE org_id = $1 AND coll = 'users' AND doc->>'orgId' = $1
              AND (doc->>'userId' = ANY($2::text[]) OR doc->>'pushOpenFor' = ANY($2::text[]) OR split_part(doc->>'pushCheck', ':', 1) = ANY($2::text[]))
            RETURNING id""", [current_org_id(), user_ids], None, write=True)
        return len(rows)

    @_soft(None, flag=True)
    async def get_user_by_email(self, email: str, transaction: str | None = None, *, raise_on_error: bool = False,
                                org_id: str) -> User | None:
        if not self._named_org(org_id):
            return None
        rows = await self._principals_by_email(["users"], [email], transaction)
        if rows is not None:
            # Only a user whose own orgId names the org, as on the other stores: the partition alone does not make a row this org's user.
            d = next((doc for r in rows if (doc := _doc(r["doc"])).get("orgId") == org_id), None)
        else:
            d = await self._one("/* pipeshub:graph.get_user_by_email */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND lower(doc->>'email') = lower($2)"
                                " AND doc->>'orgId' = $1 LIMIT 1",
                                current_org_id(), email, transaction=transaction)
        return User.from_arango_user(_arango(d, "users")) if d else None

    @_soft(dict, flag=True)
    async def get_users_by_emails(self, emails: list[str], transaction: str | None = None, *, raise_on_error: bool = False,
                                  org_id: str) -> dict[str, User]:
        org = current_org_id()
        wanted = list(dict.fromkeys(e.lower() for e in emails if e))
        if not wanted or not self._mine(org_id):
            return {}
        # lower(doc->>'email') is the expression index nodes_user_email (org_id, lower(doc->>'email')), which the vetted read reaches.
        rows = await self._principals_by_email(["users"], wanted, transaction)
        if rows is None:
            rows = await self._id_rows("/* pipeshub:graph.get_users_by_emails */ SELECT id, doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND lower(doc->>'email') = ANY($2::text[])",
                                       [org, wanted], transaction)
        out: dict[str, User] = {}
        for r in rows:
            d = _arango(_doc(r["doc"]), "users")
            if org_id is not None and d.get("orgId") != org:      # asked for an org's users: only rows whose own orgId names it, as on the other stores
                continue
            out.setdefault(d["email"].lower(), User.from_arango_user(d))
        return out

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, transaction: str | None = None, raise_on_error: bool = False) -> list[dict]:
        # One org under an org context; every org under a system context, through the vetted ``graph.system_orgs`` (pages of 1,000).
        ctx = current_or_system()
        if ctx.kind == "system":
            out: list[dict] = []
            after, after_id = "", ""
            while True:
                rows = await self._system_read(lambda tx, a=after, i=after_id: tx.fetch(
                    "/* pipeshub:graph.system_orgs */ SELECT org_id, node_id, node_json FROM graph.system_orgs($1, $2, $3, $4, 1000)", not active, is_external, a, i))
                out += [_arango(_doc(json.loads(r["node_json"])), "organizations") for r in rows]
                if len(rows) < 1000:
                    return out
                after, after_id = rows[-1][0], rows[-1][1]       # the (org, id) of the last row: an org may hold more than one organization document
        org = ctx.org_id
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_all_orgs */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'organizations'
            AND (NOT $2 OR coalesce((doc->>'isActive')::boolean, false)) AND coalesce((doc->>'isExternal')::boolean, false) = $3""",
                                                  org, active, is_external), transaction)
        return [_arango(_doc(r["doc"]), "organizations") for r in rows]

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, app_type: str | None = None, raise_on_error: bool = False,
                           app_ids: list[str] | None = None, transaction: str | None = None) -> list[dict]:
        if not self._mine(org_id):    # never another org's apps, and not under a system context (current_org_id refuses it)
            return []
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_org_apps */ SELECT a.doc FROM graph.edges e JOIN graph.nodes a
            ON a.org_id = e.org_id AND a.coll = 'apps' AND a.id = e.to_id WHERE e.org_id = $1 AND e.coll = 'orgAppRelation' AND e.from_id = $1
            AND (NOT $2 OR coalesce((a.doc->>'isActive')::boolean, false)) AND ($3::text IS NULL OR a.doc->>'type' = $3)
            AND ($4::text[] IS NULL OR a.id = ANY($4::text[]))
            AND __OF_NO_OTHER_ORG__""".replace("__OF_NO_OTHER_ORG__", access_sql.app_of_no_other_org("a", "$1")),
                                                  current_org_id(), active_only, app_type, app_ids), transaction)
        return [_arango(_doc(r["doc"]), "apps") for r in rows]

    async def batch_upsert_orgs(self, orgs: list[dict], transaction: str | None = None) -> None:
        if orgs:
            await self.batch_upsert_nodes(orgs, CollectionNames.ORGS.value, transaction)

    @_soft(None)
    async def get_account_type(self, org_id: str, is_external: bool = False,  # noqa: FBT001, FBT002
                               transaction: str | None = None) -> str | None:
        if not self._mine(org_id):
            return None
        return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.get_account_type */ SELECT doc->>'accountType' FROM graph.nodes
            WHERE org_id = $1 AND coll = 'organizations' AND id = $2 AND coalesce((doc->>'isExternal')::boolean, false) = $3 LIMIT 1""",
                                                   current_org_id(), org_id, is_external), transaction)

    @_soft(list, flag=True)
    async def get_users(self, org_id: str, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        return await self._org_users(None, active=active) if self._mine(org_id) else []

    async def _org_users(self, tid: str | None, *, active: bool) -> list[dict]:
        rows = await self._id_rows("""/* pipeshub:graph.get_users */ SELECT u.doc FROM graph.edges b JOIN graph.nodes u ON u.org_id = b.org_id AND u.coll = 'users' AND u.id = b.from_id
            WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'users' AND b.to_coll = 'organizations' AND b.to_id = $1 AND b.doc->>'entityType' = 'ORGANIZATION'
              AND (NOT $2 OR coalesce((u.doc->>'isActive')::boolean, false))""", [current_org_id(), active], tid)
        return [_arango(_doc(r["doc"]), "users") for r in rows]

    @_soft(lambda: ([], 0), flag=True)
    async def get_organization_users(self, org_id: str, search: str | None = None, page: int = 1, limit: int = 100,
                                     transaction: str | None = None, *, include_service_accounts: bool = False,
                                     raise_on_error: bool = False, match_email: bool = True) -> tuple[list[dict], int]:
        if not self._mine(org_id):
            return [], 0
        org = current_org_id()
        # the search, whether it reads the email, the service-account filter and the page are bound parameters of one fixed statement
        rows = await self._id_rows("""/* pipeshub:graph.get_organization_users */ WITH m AS (SELECT u.id, u.doc FROM graph.edges b
              JOIN graph.nodes u ON u.org_id = b.org_id AND u.coll = 'users' AND u.id = b.from_id
              WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'users' AND b.to_coll = 'organizations' AND b.to_id = $1 AND b.doc->>'entityType' = 'ORGANIZATION'
                AND coalesce((u.doc->>'isActive')::boolean, false)
                AND ($2::text IS NULL
                     OR (position(lower($2) in lower(coalesce(u.doc->>'fullName', ''))) > 0 AND ($7::boolean OR position('@' in coalesce(u.doc->>'fullName', '')) = 0))
                     OR ($7::boolean AND position(lower($2) in lower(coalesce(u.doc->>'email', ''))) > 0))
                AND ($3::boolean OR (coalesce(u.doc->>'kind', '') <> 'service' AND right(lower(coalesce(u.doc->>'email', '')), length($4::text)) <> $4::text))),
            cnt AS (SELECT count(DISTINCT id) AS total FROM m)
            SELECT cnt.total, p.doc FROM cnt LEFT JOIN LATERAL (SELECT DISTINCT ON (id) id, doc FROM m ORDER BY id) p ON false
            UNION ALL
            SELECT cnt.total, p.doc FROM cnt, LATERAL (SELECT doc FROM (SELECT DISTINCT ON (id) id, doc FROM m ORDER BY id) d
              ORDER BY doc->>'fullName' COLLATE "C" ASC NULLS LAST, id OFFSET $5 LIMIT $6) p""",
                                  [org, search or None, include_service_accounts, _SERVICE_SUFFIX, (page - 1) * limit, limit, match_email], transaction)
        total = rows[0]["total"] if rows else 0
        out = []
        for r in rows:
            if r["doc"] is None:
                continue
            d = _doc(r["doc"])
            out.append(_arango({"id": d["id"], "userId": d.get("userId"), "name": d.get("fullName"), "email": d.get("email"), "isActive": d.get("isActive"),
                                "createdAtTimestamp": d.get("createdAtTimestamp"), "updatedAtTimestamp": d.get("updatedAtTimestamp")}, "users"))
        return out, total

    async def find_users(
        self, org_id: str, query: str, *, limit: int = 10, match_email: bool = True,
    ) -> list[dict[str, Any]]:
        # lower(), not casefold(): the stored side is lower() too, which keeps "ß". Not _soft: a failed read raises, as the interface says.
        # Lowered by the database, once, so that the stored side and the asked side are lowered by the same function.
        wanted_raw = " ".join((query or "").split())
        if not org_id or not wanted_raw or not self._mine(org_id):
            return []
        wanted = await self._q(lambda tx: tx.fetchval("/* pipeshub:graph.lower */ SELECT lower($1::text)", wanted_raw), None)
        if "@" in wanted and not match_email:
            return []
        if "@" in wanted:    # an email names one person: all their nodes, no name normalising
            rows = await self._id_rows("""/* pipeshub:graph.find_users_by_email */ SELECT u.id, u.doc->>'fullName' AS "fullName", u.doc->>'email' AS email FROM graph.nodes u
                WHERE u.org_id = $1 AND u.coll = 'users' AND lower(u.doc->>'email') = $2 ORDER BY u.id COLLATE "C" """, [current_org_id(), wanted], None)
            return [dict(r) for r in rows]
        # a name's words are cut at single spaces and rejoined, so runs of spaces compare equal
        rows = await self._id_rows("""/* pipeshub:graph.find_users */ WITH u AS (
              SELECT x.id, x.doc, lower(coalesce(x.doc->>'email', '')) AS email, array_to_string(array_remove(string_to_array(lower(coalesce(x.doc->>'fullName', '')), ' '), ''), ' ') AS name,
                     array_to_string(array_remove(string_to_array(lower(coalesce(x.doc->>'firstName', '') || ' ' || coalesce(x.doc->>'lastName', '')), ' '), ''), ' ') AS parts
              FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = 'users'),
            hits AS (
              SELECT id, name, (($4 AND email = $2) OR name = $2 OR parts = $2) AS exact, CASE WHEN email <> '' THEN email ELSE 'id:' || id END AS person FROM u
              WHERE ($4 AND email = $2) OR name = $2 OR parts = $2 OR (length($2) >= 3 AND (starts_with(name, $2) OR ($4 AND starts_with(split_part(email, '@', 1), $2))
                OR EXISTS (SELECT 1 FROM unnest(string_to_array(name, ' ')) w WHERE starts_with(w, $2))))),
            cands AS (SELECT * FROM hits WHERE exact OR NOT EXISTS (SELECT 1 FROM hits WHERE exact)),
            people AS (SELECT person FROM (SELECT DISTINCT ON (person) person, name, id FROM cands ORDER BY person, name COLLATE "C", id COLLATE "C") d
                       ORDER BY name COLLATE "C", id COLLATE "C" LIMIT $3)
            SELECT o.id, o.doc->>'fullName' AS "fullName", o.doc->>'email' AS email FROM u o
            WHERE lower(o.doc->>'email') IN (SELECT person FROM people) OR 'id:' || o.id IN (SELECT person FROM people)
            ORDER BY lower(coalesce(o.doc->>'fullName', o.doc->>'email', '')) COLLATE "C", o.id COLLATE "C" """, [current_org_id(), wanted, max(1, limit), match_email], None)
        return [dict(r) for r in rows]

    async def find_people(self, org_id: str, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        # Not _soft: a failed read raises. An email matches only as one whole address, never a fragment.
        wanted_raw = " ".join((query or "").split())
        if not org_id or not wanted_raw or not self._mine(org_id):
            return []
        wanted = await self._q(lambda tx: tx.fetchval("/* pipeshub:graph.lower */ SELECT lower($1::text)", wanted_raw), None)
        if "@" in wanted:
            if not is_full_address(wanted):
                return []
            found = await self._principals_by_email(["person"], [wanted], None)
            if found is not None:      # by id in byte order, as COLLATE "C": a str compares by code point, which is the UTF-8 byte order
                return [{"id": r["node_id"], "fullName": (d := _doc(r["doc"])).get("fullName"), "email": d.get("email")}
                        for r in sorted(found, key=lambda r: r["node_id"])[:max(1, limit)]]
            rows = await self._id_rows("""/* pipeshub:graph.find_people_by_email */ SELECT p.id, p.doc->>'fullName' AS "fullName", p.doc->>'email' AS email FROM graph.nodes p
                WHERE p.org_id = $1 AND p.coll = 'person' AND lower(p.doc->>'email') = $2 ORDER BY p.id COLLATE "C" LIMIT $3""", [current_org_id(), wanted, max(1, limit)], None)
            return [dict(r) for r in rows]
        if len(wanted) <= 400 and limit <= 1000:      # the vetted read of graph_0006, which narrows and orders as the statement below does, by the indexes of the person's name
            rows = await self._id_rows("/* pipeshub:graph.people_by_name */ SELECT node_id AS id, doc FROM graph.people_by_name($1, $2)", [wanted, max(1, limit)], None)
            return [{"id": r["id"], "fullName": (d := _doc(r["doc"])).get("fullName"), "email": d.get("email")} for r in rows]
        rows = await self._id_rows("""/* pipeshub:graph.find_people */ WITH u AS (
              SELECT x.id, x.doc, array_to_string(array_remove(string_to_array(lower(coalesce(x.doc->>'fullName', '')), ' '), ''), ' ') AS name,
                     array_to_string(array_remove(string_to_array(lower(coalesce(x.doc->>'firstName', '') || ' ' || coalesce(x.doc->>'lastName', '')), ' '), ''), ' ') AS parts
              FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = 'person'),
            hits AS (
              SELECT id, doc, name, (name = $2 OR parts = $2) AS exact FROM u
              WHERE name = $2 OR parts = $2 OR (length($2) >= 3 AND (starts_with(name, $2) OR EXISTS (SELECT 1 FROM unnest(string_to_array(name, ' ')) w WHERE starts_with(w, $2)))))
            SELECT id, doc->>'fullName' AS "fullName", doc->>'email' AS email FROM hits WHERE exact OR NOT EXISTS (SELECT 1 FROM hits WHERE exact)
            ORDER BY name COLLATE "C", id COLLATE "C" LIMIT $3""", [current_org_id(), wanted, max(1, limit)], None)
        return [dict(r) for r in rows]

    async def find_named_nodes(self, org_id: str, fragment: str, *, limit: int,
                               after: tuple[str, str] | None = None) -> list[dict[str, Any]]:
        # Not _soft: a failed read raises. The text match is find_people_linked_to_records's, without the records.
        wanted = (fragment or "").lower()
        if not org_id or not wanted:
            return []
        if org_id != current_org_id():
            # current_org_id() raises when no org is bound; another org is a caller fault, never "no one".
            raise OrgMismatch("the org of this people read differs from the bound one")
        after_coll, after_id = after if after else ("", "")
        rows = await self._id_rows("""/* pipeshub:graph.find_named_nodes */ SELECT x.coll AS collection, x.id,
                   x.doc->>'fullName' AS "fullName", x.doc->>'firstName' AS "firstName",
                   x.doc->>'lastName' AS "lastName", x.doc->>'email' AS email
            FROM graph.nodes x
            WHERE x.org_id = $1 AND x.coll IN ('users', 'person') AND x.doc->>'orgId' = $1
              AND (position($2::text in lower(coalesce(x.doc->>'fullName', ''))) > 0
                OR position($2::text in lower(coalesce(x.doc->>'firstName', '') || ' ' || coalesce(x.doc->>'lastName', ''))) > 0
                OR position($2::text in lower(coalesce(x.doc->>'email', ''))) > 0)
              AND (x.coll COLLATE "C", x.id COLLATE "C") > ($3::text COLLATE "C", $4::text COLLATE "C")
            ORDER BY x.coll COLLATE "C", x.id COLLATE "C" LIMIT $5""",
            [current_org_id(), wanted, after_coll, after_id, max(1, limit)], None)
        return [dict(r) for r in rows]

    async def find_nodes_by_emails(self, org_id: str, emails: Sequence[str], *, limit: int | None = None,
                                   after: tuple[str, str] | None = None) -> list[dict[str, Any]]:
        # Not _soft: a failed read raises.
        wanted = sorted({e for e in emails or () if e})
        if not org_id or not wanted:
            return []
        if org_id != current_org_id():
            # current_org_id() raises when no org is bound; another org is a caller fault, never "no one".
            raise OrgMismatch("the org of this people read differs from the bound one")
        after_coll, after_id = after if after else ("", "")
        rows = await self._id_rows("""/* pipeshub:graph.find_nodes_by_emails */ SELECT x.coll AS collection, x.id,
                   x.doc->>'fullName' AS "fullName", x.doc->>'firstName' AS "firstName",
                   x.doc->>'lastName' AS "lastName", x.doc->>'email' AS email
            FROM graph.nodes x
            WHERE x.org_id = $1 AND x.coll IN ('users', 'person') AND x.doc->>'orgId' = $1
              AND lower(btrim(coalesce(x.doc->>'email', ''))) = ANY($2::text[])
              AND (x.coll COLLATE "C", x.id COLLATE "C") > ($3::text COLLATE "C", $4::text COLLATE "C")
            ORDER BY x.coll COLLATE "C", x.id COLLATE "C" LIMIT $5""",
            [current_org_id(), wanted, after_coll, after_id, max(1, EMAIL_NODES_MAX if limit is None else limit)], None)
        return [dict(r) for r in rows]

    async def find_people_linked_to_records(self, org_id: str, fragment: str, *, record_ids: Sequence[str],
                                            edge_types: Sequence[str]) -> list[dict[str, Any]]:
        # Not _soft: a failed read raises. Starts at the readable records, so no node is read that no record of theirs links.
        args = linked_people_args(org_id, fragment, record_ids, edge_types)
        if args is None:
            return []
        if org_id != current_org_id():
            # current_org_id() raises when no org is bound; another org is a caller fault, never "no one".
            raise OrgMismatch("the org of this people read differs from the bound one")
        ids, out_types, in_types, fragment = args
        rows = await self._id_rows("""/* pipeshub:graph.find_people_linked_to_records */ WITH r AS (
              SELECT x.id FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = 'records' AND x.id = ANY($2::text[]) AND x.doc->>'orgId' = $1),
            linked AS (
              SELECT e.to_coll AS coll, e.to_id AS id FROM r JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'entityRelations'
                AND e.from_coll = 'records' AND e.from_id = r.id
              WHERE e.to_coll IN ('users', 'person') AND e.doc->>'edgeType' = ANY($3::text[])
              UNION
              SELECT e.from_coll, e.from_id FROM r JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'entityRelations'
                AND e.to_coll = 'records' AND e.to_id = r.id
              WHERE e.from_coll IN ('users', 'person') AND e.doc->>'edgeType' = ANY($4::text[]))
            SELECT l.coll AS collection, p.id, p.doc->>'fullName' AS "fullName", p.doc->>'firstName' AS "firstName",
                   p.doc->>'lastName' AS "lastName", p.doc->>'email' AS email
            FROM linked l JOIN graph.nodes p ON p.org_id = $1 AND p.coll = l.coll AND p.id = l.id
            WHERE p.doc->>'orgId' = $1 AND ($5::text = ''
                OR position(lower($5::text) in lower(coalesce(p.doc->>'fullName', ''))) > 0
                OR position(lower($5::text) in lower(coalesce(p.doc->>'firstName', '') || ' ' || coalesce(p.doc->>'lastName', ''))) > 0
                OR position(lower($5::text) in lower(coalesce(p.doc->>'email', ''))) > 0)
            ORDER BY l.coll COLLATE "C", p.id COLLATE "C" """, [current_org_id(), ids, out_types, in_types, fragment], None)
        return [dict(r) for r in rows]

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        # Not _soft: a failed read raises. Two reads: the asked nodes by key, then their email mates through the vetted read of graph_0006,
        # since row-level security keeps a plain statement from the email indexes; the plain statement only past the function's bounds.
        wanted = list(dict.fromkeys(str(i) for i in ids or [] if i))
        if not org_id or not wanted or not self._mine(org_id):
            return []
        # Every statement asks for the node's own orgId as well: a node of another org names no one, wherever its email or id matched.
        org = current_org_id()

        async def read(tx: Tx) -> dict[tuple[str, str], dict]:
            asked = await tx.fetch("""/* pipeshub:graph.get_person_nodes */ SELECT coll, id, doc, lower(doc->>'email') AS email FROM graph.nodes
                WHERE org_id = $1 AND coll = ANY(ARRAY['users', 'person']) AND id = ANY($2::text[]) AND doc->>'orgId' = $1""", org, wanted)
            found = {(r["coll"], r["id"]): _doc(r["doc"]) for r in asked}
            emails = sorted({r["email"] for r in asked if r["email"]})
            if not emails:
                return found
            mates = await _own_principals_by_email_in(tx, org, ["users", "person"], emails)
            if mates is None:
                mates = await tx.fetch("""/* pipeshub:graph.get_person_nodes_by_email */ SELECT coll, id AS node_id, doc FROM graph.nodes
                    WHERE org_id = $1 AND coll = ANY(ARRAY['users', 'person']) AND lower(doc->>'email') = ANY($2::text[]) AND doc->>'orgId' = $1""", org, emails)
            for r in mates:
                if ((d := _doc(r["doc"])).get(_ORG_FIELD) or org) == org:
                    found.setdefault((r["coll"], r["node_id"]), d)
            return found

        # One snapshot for both reads: an email moving between them would join two people into one.
        found = await self._q(read, None, isolation="repeatable_read")
        # By id then collection in byte order, as COLLATE "C" and the other stores' ordering.
        nodes = sorted(found.items(), key=lambda kv: (kv[0][1], kv[0][0]))[:max(1, limit)]
        return [{"id": i, "collection": c, "name": d.get("fullName"), "email": d.get("email")} for (c, i), d in nodes]

    async def get_graph_user_keys_by_mongo_user_ids_all_orgs(self, user_ids: list[str], *, chunk_size: int) -> dict[str, str]:
        """Every active org in turn, each bound by ``for_org`` from this enumeration (the database filters on the bound org); the answers are joined."""
        from app.core.org_context import for_org, peek, system

        ctx = peek()
        if ctx is None or ctx.kind != "system":
            raise PermissionError("get_graph_user_keys_by_mongo_user_ids_all_orgs requires an explicit system context")
        if not user_ids:
            return {}
        with system("graph_user_keys_all_orgs"):
            org_docs = await self.get_all_orgs(active=True)
        found: dict[str, str] = {}
        for doc in org_docs:
            org_id = str(doc.get("_key") or doc.get("id") or "")
            todo = [u for u in user_ids if u not in found]
            if not org_id or not todo:
                continue
            with for_org(org_id, job="graph_user_keys_all_orgs"):
                found.update(await self.get_graph_user_keys_by_mongo_user_ids(todo, org_id, chunk_size=chunk_size, allow_missing=True))
        return found

    async def get_graph_user_keys_by_mongo_user_ids(self, user_ids: list[str], org_id: str | None = None, *, chunk_size: int, allow_missing: bool = False) -> dict[str, str]:
        if not user_ids:
            return {}
        if not org_id:
            # Fail closed: without an org the lookup would match a user of any organisation.
            raise ValueError("org_id is required to look up graph users by Mongo user id")
        rows = await self._id_rows("/* pipeshub:graph.user_keys_by_user_ids */ SELECT doc->>'userId' AS uid, id FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND doc->>'userId' = ANY($2::text[])"
                                " AND doc->>'orgId' = $3", [current_org_id(), list(user_ids), org_id], None)
        found = {r["uid"]: r["id"] for r in rows if r["uid"] and r["id"]}
        missing = [u for u in user_ids if u not in found]
        if missing and not allow_missing:
            raise ValueError(f"Users not found in graph: {missing}")
        return found

    @_soft(None, flag=True)
    async def get_user_by_source_id(self, source_user_id: str, connector_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> User | None:
        rows = await self._id_rows("""/* pipeshub:graph.get_user_by_source_id */ SELECT u.doc FROM graph.edges e JOIN graph.nodes u ON u.org_id = e.org_id AND u.coll = 'users' AND u.id = e.from_id
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'apps' AND a.id = e.to_id
            WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.from_coll = 'users' AND e.to_coll = 'apps' AND e.to_id = $2 AND e.ekey = ''
              AND e.doc->>'sourceUserId' = $3 LIMIT 1""",
                                [current_org_id(), connector_id, source_user_id], transaction)
        return User.from_arango_user(_arango(_doc(rows[0]["doc"]), "users")) if rows else None

    @_soft(None)
    async def get_app_creator_user(self, connector_id: str, transaction: str | None = None) -> User | None:
        app = await self.get_document(connector_id, CollectionNames.APPS.value, transaction=transaction)
        created_by = (app or {}).get("createdBy")
        # A blank orgId (an app the backfill has not reached) reads in the bound org, the partition the app was read from.
        user = await self.get_user_by_user_id(user_id=created_by, org_id=app.get("orgId") or None, transaction=transaction) if created_by else None
        return User.from_arango_user(user) if user else None

    async def get_app_users(self, org_id: str, connector_id: str, *, raise_on_error: bool = False) -> list[dict]:
        """Every member of the org linked to the app (a guest or an external collaborator, who is no member, is not listed). A link the source names
        no user for has no ``sourceUserId`` (None here, never an error), and an app without a type has an empty ``appName``."""
        try:
            if not self._mine(org_id):
                return []
            rows = await self._id_rows("""/* pipeshub:graph.get_app_users */ SELECT u.doc, r.doc->>'sourceUserId' AS sid, a.doc->>'type' AS app
                FROM graph.edges r JOIN graph.nodes u ON u.org_id = r.org_id AND u.coll = 'users' AND u.id = r.from_id
                JOIN graph.nodes a ON a.org_id = r.org_id AND a.coll = 'apps' AND a.id = r.to_id
                WHERE r.org_id = $1 AND r.coll = 'userAppRelation' AND r.from_coll = 'users' AND r.to_id = $2 AND r.ekey = ''
                  AND EXISTS (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'users' AND b.from_id = u.id
                              AND b.to_coll = 'organizations' AND b.to_id = $1 AND b.doc->>'entityType' = 'ORGANIZATION')""", [current_org_id(), connector_id], None)
            return [{**_arango(_doc(r["doc"]), "users"), "sourceUserId": r["sid"], "appName": (r["app"] or "").upper()} for r in rows]
        except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch):
            raise
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_app_users")
            return []

    async def get_app_user_links(self, org_id: str, connector_id: str, transaction: str | None = None) -> list[dict]:
        """Every user of the org linked to the app with a source user id, guests included; a failed read raises."""
        if not self._mine(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_app_user_links */ SELECT r.from_id AS id, r.doc->>'sourceUserId' AS sid, u.doc->>'email' AS email
            FROM graph.edges r JOIN graph.nodes u ON u.org_id = r.org_id AND u.coll = 'users' AND u.id = r.from_id
            WHERE r.org_id = $1 AND r.coll = 'userAppRelation' AND r.from_coll = 'users' AND r.to_id = $2 AND r.ekey = ''
              AND r.doc->>'sourceUserId' IS NOT NULL""", [current_org_id(), connector_id], transaction)
        return [{"id": r["id"], "sourceUserId": r["sid"], "email": r["email"]} for r in rows]

    async def batch_upsert_app_users(self, users: list, transaction: str | None = None, *, org_id: str) -> None:
        if not users:
            return
        if not self._named_org(org_id):     # the connector's org is the ambient one
            raise OrgMismatch("the org argument differs from the ambient org")
        org = current_org_id()
        connector_id = users[0].connector_id
        now = get_epoch_timestamp_in_ms()
        # The whole batch is checked before the first statement, whether or not the caller's transaction is open: a user that already exists is not
        # written, but one that is not is checked as a create (the org is the ambient one, which is the org node).
        for u in users:
            self._validator.validate_node(CollectionNames.USERS.value, {**u.to_arango_base_user(), "id": u.id, "orgId": org, "isActive": False})
            if not u.is_guest:
                self._validator.validate_edge(CollectionNames.BELONGS_TO.value, {"createdAtTimestamp": u.created_at, "updatedAtTimestamp": u.updated_at, "entityType": "ORGANIZATION"})
            self._validator.validate_edge(CollectionNames.USER_APP_RELATION.value, {"sourceUserId": u.source_user_id, "isExternalUser": False, "syncState": "NOT_STARTED",
                                                                                "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now})
        orgs = await self.get_all_orgs(transaction=transaction)
        if not orgs:
            raise Exception("No organizations found in the database")
        org_node = orgs[0].get("id") or orgs[0].get("_key")
        async with self._atomic(transaction) as tx:
            # A missing app is never created here: a sync that outlives its connector's delete would bring it back. The share lock holds a delete
            # of the app off until this unit commits.
            if not await self._q(lambda t: t.fetchval("""/* pipeshub:graph.app_users_app */ SELECT 1 FROM graph.nodes
                WHERE org_id = $1 AND coll = 'apps' AND id = $2 FOR SHARE""", org, connector_id), tx):
                raise Exception(f"App {connector_id} not found: app users are written for an existing connector only")
            # the database lowers an address, as it lowers the stored ones: Python's lower() may disagree on non-ASCII letters
            low = {r["raw"]: r["low"] for r in await self._id_rows("/* pipeshub:graph.lower_emails */ SELECT e AS raw, lower(e) AS low FROM unnest($1::text[]) e",
                                                                   [list({u.email for u in users})], tx)}
            have: dict[str, tuple[str, bool]] = {}
            shared: dict[str, list[tuple[str, bool]]] = {}
            for r in await self._users_by_email_rows(org, sorted(set(low.values())), tx):      # by id, either read: users sharing an address resolve to the first
                have.setdefault(r["email"], (r["id"], bool(r["active"])))
                shared.setdefault(r["email"], []).append((r["id"], bool(r["active"])))
            # Users sharing an address: a source account already linked to one of them keeps that link, so a sync never links it to a second user
            # (both would then hold what the source account may read). Only an account with no link takes the first by id.
            linked: dict[tuple[str, str], tuple[str, bool]] = {}
            if ids := [i for c in shared.values() if len(c) > 1 for i, _ in c]:
                active = {i: a for c in shared.values() for i, a in c}
                for r in await self._id_rows("""/* pipeshub:graph.app_links_of_shared_addresses */ SELECT from_id AS id, doc->>'sourceUserId' AS sid FROM graph.edges
                        WHERE org_id = $1 AND coll = 'userAppRelation' AND from_coll = 'users' AND to_coll = 'apps' AND to_id = $2 AND from_id = ANY($3::text[])
                        ORDER BY from_id""", [org, connector_id, ids], tx):
                    if r["sid"]:
                        linked.setdefault((r["sid"], r["id"]), (r["id"], active[r["id"]]))
            new: dict[str, Any] = {}
            for u in users:
                if low[u.email] not in have and low[u.email] not in new:
                    new[low[u.email]] = u
            if new:
                nodes = []
                for u in new.values():
                    d = u.to_arango_base_user()
                    d.update({"id": u.id, "orgId": org_node, "isActive": False, "connectorStub": True})      # a node only a connector wrote, for the orphan sweep
                    d.pop("_key", None)
                    nodes.append(d)
                await self.batch_upsert_nodes(nodes, CollectionNames.USERS.value, tx)
                for u in new.values():
                    have[low[u.email]] = (u.id, False)
                    try:  # the address may already be a Person from an external share; one contact must not fail a sync
                        await self.migrate_person_to_user(u.email, u.id, org_node, transaction=tx)
                    except NotImplementedInPostgres:
                        pass
                    except Exception as e:
                        error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                                op="batch_upsert_app_users", step="person_adoption")
                member_edges = [{"from_id": u.id, "from_collection": "users", "to_id": org_node, "to_collection": "organizations", "createdAtTimestamp": u.created_at,
                                 "updatedAtTimestamp": u.updated_at, "entityType": "ORGANIZATION"} for u in new.values() if not u.is_guest]
                await self.batch_create_edges(member_edges, CollectionNames.BELONGS_TO.value, tx)
            def pick(u: AppUser) -> tuple[str, bool]:      # the user a source account resolves to: its existing link, else the first by id
                return next((linked[(u.source_user_id, i)] for i, _ in shared.get(low[u.email], []) if (u.source_user_id, i) in linked), have[low[u.email]])

            # a guest an earlier sync made an org member loses it, unless an admin invite made them active
            heal = list({pick(u)[0] for u in users if u.is_guest and low[u.email] not in new and not pick(u)[1]})
            if heal:
                await self._q(lambda t: t.execute("""/* pipeshub:graph.guest_org_edge_heal */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'belongsTo'
                    AND from_coll = 'users' AND from_id = ANY($2::text[]) AND to_coll = 'organizations' AND to_id = $3""", org, heal, org_node), tx, write=True)
            links = {}
            for u in users:
                key = pick(u)[0]
                links[key] = {"from_id": key, "from_collection": "users", "to_id": connector_id, "to_collection": "apps", "sourceUserId": u.source_user_id,
                              "isExternalUser": False, "syncState": "NOT_STARTED", "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}
            await self.batch_create_edges(list(links.values()), CollectionNames.USER_APP_RELATION.value, tx)

    async def batch_create_user_app_edges(self, edges: list[dict]) -> int:
        if not edges:
            return 0
        await self.batch_create_edges(edges, CollectionNames.USER_APP_RELATION.value)
        return len(edges)

    # ---- groups and roles ----------------------------------------------------------------------------------------
    @_soft(None, flag=True)
    async def get_user_group_by_external_id(self, connector_id: str, external_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> AppUserGroup | None:
        rows = await self._by_external("groups", connector_id, external_id, transaction)
        return AppUserGroup.from_arango_base_user_group(_arango(_doc(rows[0]["doc"]), "groups")) if rows else None

    @_soft(list, flag=True)
    async def get_user_groups(self, connector_id: str, org_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> list[AppUserGroup]:
        if not self._mine(org_id):
            return []
        rows = await self._id_rows("/* pipeshub:graph.get_user_groups */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'groups' AND doc->>'connectorId' = $2",
                                [current_org_id(), connector_id], transaction)
        return [AppUserGroup.from_arango_base_user_group(_arango(_doc(r["doc"]), "groups")) for r in rows]

    async def get_user_directory_groups(self, user_id: str, org_id: str, app_names: Sequence[str] | None = None, limit: int = 1000) -> list[dict[str, str]]:
        """The groups of a PipesHub user as synced by connectors: the user's own, and those of each source account it signed a connector in as
        (only that connector's groups). ``{id, externalId, name, connectorId, appName}`` rows, by ``externalId``."""
        if not self._mine(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_user_directory_groups */ WITH u AS (SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND doc->>'userId' = $2 LIMIT 1),
            gid AS (
              SELECT p.to_id AS id FROM u JOIN graph.edges p ON p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = u.id
                AND p.to_coll = 'groups' AND p.doc->>'type' = 'USER'
              UNION
              SELECT p.to_id FROM u JOIN graph.edges l ON l.org_id = $1 AND l.coll = 'authenticatedAs' AND l.from_coll = 'users' AND l.from_id = u.id
                AND l.to_coll IN ('users', 'sourceAccounts')
                AND NOT EXISTS (SELECT 1 FROM graph.nodes s WHERE s.org_id = $1 AND s.coll = l.to_coll AND s.id = l.to_id AND s.doc->>'state' = 'withdrawn')
                JOIN graph.edges p ON p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = l.to_coll AND p.from_id = l.to_id AND p.to_coll = 'groups' AND p.doc->>'type' = 'USER'
                JOIN graph.nodes sg ON sg.org_id = $1 AND sg.coll = 'groups' AND sg.id = p.to_id AND sg.doc->>'connectorId' = l.doc->>'connectorId')
            SELECT g.id AS "id", coalesce(g.doc->>'externalGroupId', '') AS "externalId", coalesce(g.doc->>'name', '') AS "name",
                   coalesce(g.doc->>'connectorId', '') AS "connectorId", coalesce(g.doc->>'connectorName', '') AS "appName"
            FROM gid JOIN graph.nodes g ON g.org_id = $1 AND g.coll = 'groups' AND g.id = gid.id
            WHERE $3::text[] IS NULL OR g.doc->>'connectorName' = ANY($3::text[])
            ORDER BY 2, 1 LIMIT $4""", [current_org_id(), user_id, list(app_names) if app_names is not None else None, max(1, int(limit))], None)
        return [dict(r) for r in rows]

    @_soft(None, flag=True)
    async def get_app_role_by_external_id(self, connector_id: str, external_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> AppRole | None:
        rows = await self._by_external("roles", connector_id, external_id, transaction)
        return AppRole.from_arango_base_role(_arango(_doc(rows[0]["doc"]), "roles")) if rows else None

    async def batch_upsert_user_groups(self, user_groups: list, transaction: str | None = None) -> None:
        org = current_org_id()
        nodes = [{**g.to_arango_base_user_group(), "orgId": org} for g in user_groups]  # the org is the ambient one, whatever the model says
        await self.batch_upsert_nodes(nodes, CollectionNames.GROUPS.value, transaction)

    async def batch_upsert_app_roles(self, app_roles: list, transaction: str | None = None) -> None:
        org = current_org_id()
        nodes = [{**r.to_arango_base_role(), "orgId": org} for r in app_roles]
        await self.batch_upsert_nodes(nodes, CollectionNames.ROLES.value, transaction)

    async def delete_edges_to_groups(self, from_id: str, from_collection: str, collection: str, transaction: str | None = None) -> int:
        org = current_org_id()
        return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_edges_to_groups */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1 AND coll = $2
            AND from_coll = $3 AND from_id = $4 AND to_coll = 'groups' RETURNING 1) SELECT count(*) FROM d""", org, collection, from_collection, from_id),
                          transaction, write=True)

    # ---- account links and app membership ------------------------------------------------------------------------
    async def ensure_app_membership(self, principal_id: str, principal_collection: str, connector_id: str, *, is_external: bool,
                                    source_user_id: str | None = None, transaction: str | None = None) -> None:
        """Create-only: an existing edge keeps its document, so a member is never downgraded to an external collaborator. It is still written, without a
        reaper's mark (the membership is wanted again, so the reaper's clock starts over): the row lock makes a reaper that is deciding on this edge wait
        for this transaction, and see the grant written before it (``reap_stale_external_app_relations``)."""
        now = get_epoch_timestamp_in_ms()
        props = {"isExternalUser": is_external, "syncState": "NOT_STARTED", "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}
        if source_user_id is not None:
            props["sourceUserId"] = source_user_id
        org = current_org_id()
        self._validator.validate_edge(CollectionNames.USER_APP_RELATION.value, props)
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.ensure_app_membership */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, 'userAppRelation', $2, p.id, 'apps', a.id, '', $5::jsonb FROM graph.nodes p, graph.nodes a
            WHERE p.org_id = $1 AND p.coll = $2 AND p.id = $3 AND a.org_id = $1 AND a.coll = 'apps' AND a.id = $4
            ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = graph.edges.doc - 'reapMarkXid' - 'reapMarkedAt'""",
            org, principal_collection, principal_id, connector_id, _j(props)), transaction, write=True)      # the write clears a reaper's mark: still wanted

    async def lock_external_app_memberships(self, grants: list[tuple[str, str, str, str]],
                                            transaction: str | None = None, *, lock: bool = True) -> list[tuple[str, str, str]]:
        """Row-locks, until the transaction ends, the flagged (external-collaborator) app memberships that the grants ``(holder collection, holder,
        target collection, target)`` would keep: the lock the reaper takes before it decides (``reap_stale_external_app_relations``). Returns them as
        ``(principal collection, principal, app)``; nothing is locked or written for a principal without one."""
        org = current_org_id()      # first: no org bound raises, whatever the grants
        if not grants:
            return []
        cols = list(zip(*grants, strict=True))
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.lock_external_app_memberships */ WITH g AS (
                SELECT * FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) AS g(hc, hi, tc, ti)),
              a AS (SELECT g.hc, g.hi, t.doc->>'connectorId' AS app FROM g JOIN graph.nodes t ON t.org_id = $1 AND t.coll = g.tc AND t.id = g.ti
                    WHERE g.tc IN ('records', 'recordGroups')),
              k AS (SELECT a.hc AS c, a.hi AS i, a.app FROM a WHERE a.hc IN ('users', 'person') AND a.app IS NOT NULL      -- NULL marks every app: the membership hop only
                UNION SELECT m.from_coll, m.from_id, a.app FROM a
                  JOIN graph.edges f ON f.org_id = $1 AND f.coll = 'userAppRelation' AND f.to_id = a.app AND f.to_coll = 'apps' AND f.doc->>'isExternalUser' = 'true'
                  JOIN graph.edges m ON m.org_id = $1 AND m.coll = 'permission' AND m.from_coll = f.from_coll AND m.from_id = f.from_id
                    AND m.to_coll = a.hc AND m.to_id = a.hi AND m.doc->>'type' = 'USER'
                  WHERE a.hc IN ('groups', 'roles', 'teams')
                UNION SELECT g.hc, g.hi, NULL FROM g WHERE g.hc IN ('users', 'person') AND g.tc IN ('groups', 'roles', 'teams')),
              locked AS (SELECT u.from_coll, u.from_id, u.to_id FROM graph.edges u JOIN k ON u.from_coll = k.c AND u.from_id = k.i AND (k.app IS NULL OR u.to_id = k.app)
                WHERE $6::boolean AND u.org_id = $1 AND u.coll = 'userAppRelation' AND u.to_coll = 'apps' AND u.doc->>'isExternalUser' = 'true'
                ORDER BY 1, 2, 3 FOR UPDATE OF u),
              seen AS (SELECT u.from_coll, u.from_id, u.to_id FROM graph.edges u JOIN k ON u.from_coll = k.c AND u.from_id = k.i AND (k.app IS NULL OR u.to_id = k.app)
                WHERE NOT $6::boolean AND u.org_id = $1 AND u.coll = 'userAppRelation' AND u.to_coll = 'apps' AND u.doc->>'isExternalUser' = 'true')
            SELECT * FROM locked UNION ALL SELECT * FROM seen""", org, *(list(c) for c in cols), lock), transaction, write=True)
        return sorted({(r["from_coll"], r["from_id"], r["to_id"]) for r in rows})

    async def external_memberships_kept(self, memberships: list[tuple[str, str, str]], transaction: str | None = None) -> list[tuple[str, str, str]]:
        org = current_org_id()
        if not memberships:
            return []
        cols = list(zip(*memberships, strict=True))
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.external_memberships_kept */ SELECT x.pc, x.pid, x.app
            FROM unnest($2::text[], $3::text[], $4::text[]) AS x(pc, pid, app)
            WHERE EXISTS (SELECT 1 FROM graph.edges g JOIN graph.nodes t ON t.org_id = g.org_id AND t.coll = g.to_coll AND t.id = g.to_id
                          WHERE g.org_id = $1 AND g.coll = 'permission' AND g.from_coll = x.pc AND g.from_id = x.pid AND g.doc->>'type' = 'USER'
                            AND g.to_coll IN ('records', 'recordGroups') AND t.doc->>'connectorId' = x.app AND t.doc->>'isDeleted' IS DISTINCT FROM 'true')
               OR EXISTS (SELECT 1 FROM graph.edges m JOIN graph.edges g ON g.org_id = m.org_id AND g.coll = 'permission' AND g.from_coll = m.to_coll AND g.from_id = m.to_id
                            AND g.to_coll IN ('records', 'recordGroups')
                          JOIN graph.nodes t ON t.org_id = g.org_id AND t.coll = g.to_coll AND t.id = g.to_id
                          JOIN graph.nodes mg ON mg.org_id = m.org_id AND mg.coll = m.to_coll AND mg.id = m.to_id
                          WHERE m.org_id = $1 AND m.coll = 'permission' AND m.from_coll = x.pc AND m.from_id = x.pid AND m.doc->>'type' = 'USER'
                            AND m.to_coll IN ('groups', 'roles', 'teams') AND t.doc->>'connectorId' = x.app AND t.doc->>'isDeleted' IS DISTINCT FROM 'true')
            ORDER BY 1, 2, 3""", org, *(list(c) for c in cols)), transaction, write=True)
        return [(r["pc"], r["pid"], r["app"]) for r in rows]

    async def stash_external_memberships(self, record_ids: list[str], transaction: str | None = None) -> int:
        org = current_org_id()
        if not record_ids:
            return 0
        return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.stash_external_memberships */ WITH e AS (
                SELECT p.from_coll, p.from_id, p.to_id, p.ekey, p.doc->>'type' AS type, t.doc->>'connectorId' AS app FROM graph.edges p
                JOIN graph.nodes t ON t.org_id = p.org_id AND t.coll = 'records' AND t.id = p.to_id
                WHERE p.org_id = $1 AND p.coll = 'permission' AND p.to_coll = 'records' AND p.to_id = ANY($2::text[])),
              k AS (SELECT e.from_coll, e.from_id, e.to_id, e.ekey, e.from_coll || '/' || e.from_id AS kept FROM e
                  JOIN graph.edges u ON u.org_id = $1 AND u.coll = 'userAppRelation' AND u.from_coll = e.from_coll AND u.from_id = e.from_id
                    AND u.to_coll = 'apps' AND u.to_id = e.app AND u.doc->>'isExternalUser' = 'true'
                  WHERE e.from_coll IN ('users', 'person') AND e.type = 'USER'
                UNION SELECT e.from_coll, e.from_id, e.to_id, e.ekey, m.from_coll || '/' || m.from_id FROM e
                  JOIN graph.edges m ON m.org_id = $1 AND m.coll = 'permission' AND m.to_coll = e.from_coll AND m.to_id = e.from_id AND m.doc->>'type' = 'USER'
                  JOIN graph.nodes mg ON mg.org_id = $1 AND mg.coll = e.from_coll AND mg.id = e.from_id
                  JOIN graph.edges u ON u.org_id = $1 AND u.coll = 'userAppRelation' AND u.from_coll = m.from_coll AND u.from_id = m.from_id
                    AND u.to_coll = 'apps' AND u.to_id = e.app AND u.doc->>'isExternalUser' = 'true'
                  WHERE e.from_coll IN ('groups', 'roles', 'teams')),
              s AS (SELECT from_coll, from_id, to_id, ekey, jsonb_agg(DISTINCT kept) AS kept FROM k GROUP BY 1, 2, 3, 4),
              w AS (UPDATE graph.edges p SET doc = p.doc || jsonb_build_object('keptExternal', s.kept) FROM s
                WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = s.from_coll AND p.from_id = s.from_id AND p.to_coll = 'records'
                  AND p.to_id = s.to_id AND p.ekey = s.ekey RETURNING 1)
            SELECT count(*) FROM w""", org, list(record_ids)), transaction, write=True)

    async def restore_external_memberships(self, record_ids: list[str], transaction: str | None = None) -> list[tuple[str, str, str]]:
        org = current_org_id()
        if not record_ids:
            return []
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.restore_external_memberships */ WITH e AS (
                SELECT p.from_coll, p.from_id, p.to_id, p.ekey, p.doc->'keptExternal' AS kept, t.doc->>'connectorId' AS app FROM graph.edges p
                JOIN graph.nodes t ON t.org_id = p.org_id AND t.coll = 'records' AND t.id = p.to_id
                WHERE p.org_id = $1 AND p.coll = 'permission' AND p.to_coll = 'records' AND p.to_id = ANY($2::text[]) AND p.doc ? 'keptExternal'),
              c AS (UPDATE graph.edges p SET doc = p.doc - 'keptExternal' FROM e
                WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = e.from_coll AND p.from_id = e.from_id AND p.to_coll = 'records'
                  AND p.to_id = e.to_id AND p.ekey = e.ekey RETURNING 1),
              x AS (SELECT e.from_coll, e.from_id, e.app, split_part(k.v, '/', 1) AS pc, substr(k.v, strpos(k.v, '/') + 1) AS pid
                FROM e CROSS JOIN LATERAL jsonb_array_elements_text(e.kept) AS k(v) WHERE e.app IS NOT NULL)
            SELECT DISTINCT x.pc, x.pid, x.app FROM x
            WHERE (x.pc = x.from_coll AND x.pid = x.from_id)
               OR EXISTS (SELECT 1 FROM graph.edges m JOIN graph.nodes mg ON mg.org_id = m.org_id AND mg.coll = m.to_coll AND mg.id = m.to_id
                          WHERE m.org_id = $1 AND m.coll = 'permission' AND m.from_coll = x.pc AND m.from_id = x.pid
                            AND m.to_coll = x.from_coll AND m.to_id = x.from_id AND m.doc->>'type' = 'USER')
            ORDER BY 1, 2, 3""", org, list(record_ids)), transaction, write=True)
        return [(r["pc"], r["pid"], r["app"]) for r in rows]

    async def ensure_team_app_edge(self, connector_id: str, org_id: str, transaction: str | None = None) -> None:
        """The org's "All" team gets an edge to the app (the app is created bare when missing, as MERGE does). Idempotent."""
        if not self._mine(org_id):
            return
        org, team, ts = current_org_id(), f"all_{org_id}", get_epoch_timestamp_in_ms()
        props = {"sourceUserId": team, "syncState": "NOT_STARTED", "lastSyncUpdate": ts, "createdAtTimestamp": ts, "updatedAtTimestamp": ts}
        stub = _stub_app(connector_id)
        self._validator.validate_edge(CollectionNames.USER_APP_RELATION.value, props)
        self._validator.validate_node(CollectionNames.APPS.value, stub)

        async def go(tx: Any) -> None:  # noqa: ANN401
            if not await tx.fetchval("/* pipeshub:graph.team_exists */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'teams' AND id = $2", org, team):
                return
            await tx.execute("/* pipeshub:graph.ensure_bare_app */ INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'apps', $2, $3::jsonb) ON CONFLICT DO NOTHING",
                             org, connector_id, _j(stub))
            await tx.execute("""/* pipeshub:graph.ensure_team_app_edge */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                VALUES ($1, 'userAppRelation', 'teams', $2, 'apps', $3, '', $4::jsonb) ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING""", org, team, connector_id, _j(props))
        await self._q(go, transaction, write=True)

    async def upsert_authenticated_as(self, creator_key: str, source_user_key: str, connector_id: str, org_id: str, transaction: str | None = None, *,
                                      target_collection: str = CollectionNames.USERS.value) -> None:
        """One link per connector: a stale one (other ends) is dropped, the right one is created or touched. A link to a source account carries
        ``via: authenticator`` (its own edge key, apart from a directory link of the same pair); the connector's directory links are left alone."""
        self._require_org(org_id)
        org, ts = current_org_id(), get_epoch_timestamp_in_ms()
        to_account = target_collection == CollectionNames.SOURCE_ACCOUNTS.value
        link = {"connectorId": connector_id, "orgId": org, "createdAtTimestamp": ts, "updatedAtTimestamp": ts, **({"via": "authenticator"} if to_account else {})}
        self._validator.validate_edge(CollectionNames.AUTHENTICATED_AS.value, link)
        ekey = _ekey(CollectionNames.AUTHENTICATED_AS.value, link)

        async def go(tx: Any) -> None:  # noqa: ANN401
            # locked as a delete writes it: a deactivated user (isActive false; a missing field is a live user) keeps no authenticator link
            if await tx.fetchval("""/* pipeshub:graph.authenticated_as_creator */ SELECT doc->>'isActive' = 'false' FROM graph.nodes
                WHERE org_id = $1 AND coll = 'users' AND id = $2 FOR UPDATE""", org, creator_key):
                await tx.execute("""/* pipeshub:graph.authenticated_as_drop_deactivated */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs'
                    AND doc->>'connectorId' = $2 AND coalesce(doc->>'via', 'authenticator') = 'authenticator'""", org, connector_id)
                return
            if await tx.fetchval("""/* pipeshub:graph.authenticated_as_ends */ SELECT count(*) FROM graph.nodes WHERE org_id = $1
                AND ((coll = 'users' AND id = $2) OR (coll = $4 AND id = $3))""", org, creator_key, source_user_key, target_collection) < len({("users", creator_key), (target_collection, source_user_key)}):
                self.logger.warning("Connector %s: the authenticated-as link is not written, its user or its %s node is not stored", connector_id, target_collection)
                return
            await tx.execute("""/* pipeshub:graph.authenticated_as_drop_stale */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs'
                AND doc->>'connectorId' = $2 AND coalesce(doc->>'via', 'authenticator') = 'authenticator'
                AND NOT (from_id = $3 AND to_coll = $5 AND to_id = $4 AND ekey = $6)""", org, connector_id, creator_key, source_user_key, target_collection, ekey)
            await tx.execute("""/* pipeshub:graph.authenticated_as_upsert */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                VALUES ($1, 'authenticatedAs', 'users', $2, $7, $3, $6, $4::jsonb)
                ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = graph.edges.doc || jsonb_build_object('orgId', $1::text, 'updatedAtTimestamp', $5::bigint)""",
                             org, creator_key, source_user_key,
                             _j(link), ts, ekey, target_collection)
        await self._q(go, transaction, write=True)

    async def set_directory_link(self, user_key: str, connector_id: str, email: str, org_id: str, transaction: str | None = None) -> None:
        """Directory links only (``via: directory``, their own edge key): an authenticator link of the same pair is another edge and stays. The
        accounts with the address and the user are locked (``FOR UPDATE``) before the choice, as a withdrawal or a delete writes them."""
        self._require_org(org_id)
        org, ts = current_org_id(), get_epoch_timestamp_in_ms()
        link = {"connectorId": connector_id, "orgId": org, "via": "directory", "createdAtTimestamp": ts, "updatedAtTimestamp": ts}
        self._validator.validate_edge(CollectionNames.AUTHENTICATED_AS.value, link)
        ekey = _ekey(CollectionNames.AUTHENTICATED_AS.value, link)

        async def go(tx: Any) -> None:  # noqa: ANN401
            user = await tx.fetchrow("""/* pipeshub:graph.directory_link_user */ SELECT doc->>'isActive' AS active, lower(doc->>'email') = lower($3) AS holds
                FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = $2 FOR UPDATE""", org, user_key, email)
            if user is not None and not user["holds"]:
                return      # the address changed since the caller read it: the relink of the new address decides
            live = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.directory_link_accounts */ SELECT id, doc->>'state' AS state FROM graph.nodes
                WHERE org_id = $1 AND coll = 'sourceAccounts' AND doc->>'connectorId' = $2 AND doc->>'email' = $3 ORDER BY id FOR UPDATE""",
                                                    org, connector_id, email) if r["state"] != "withdrawn"]
            want = live[0] if user is not None and user["active"] != "false" and len(live) == 1 else None
            await tx.execute("""/* pipeshub:graph.directory_link_drop */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs'
                AND from_coll = 'users' AND from_id = $2 AND ekey = $3 AND NOT (to_coll = 'sourceAccounts' AND to_id IS NOT DISTINCT FROM $4)""",
                             org, user_key, ekey, want)
            if want is None:
                return
            await tx.execute("""/* pipeshub:graph.directory_link_upsert */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                VALUES ($1, 'authenticatedAs', 'users', $2, 'sourceAccounts', $3, $4, $5::jsonb)
                ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = graph.edges.doc || jsonb_build_object('updatedAtTimestamp', $6::bigint)""",
                             org, user_key, want, ekey, _j(link), ts)
        await self._q(go, transaction, write=True)

    async def remove_authenticated_as(self, connector_id: str, transaction: str | None = None) -> bool:
        org = current_org_id()
        n = await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.remove_authenticated_as */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs'
            AND doc->>'connectorId' = $2 AND coalesce(doc->>'via', 'authenticator') = 'authenticator' RETURNING 1) SELECT count(*) FROM d""", org, connector_id), transaction, write=True)
        return bool(n)

    async def remove_listed_authenticator_links(self, app_types: list[str]) -> tuple[list[dict], list[str]]:
        """Org by org, because every statement is bound to one org (RLS): one statement per org removes the links of the connector
        instances of those app types. Inactive orgs are covered too. An extracted (external) organization is not walked: it is a
        node in its org's partition, whose statement already covers it. A failing org is reported and the others still run; the
        links already removed are answered either way, so the caller drops their caches."""
        require_system("remove_listed_authenticator_links")
        from app.core.org_context import for_org

        orgs: dict[str, None] = {}
        for org in await self.get_all_orgs(active=False, is_external=False, raise_on_error=True):
            if org_id := org.get("_key") or org.get("id"):
                orgs[str(org_id)] = None
        removed: list[dict] = []
        failed: list[str] = []
        for org_id in orgs:
            try:
                with for_org(org_id, job="remove_listed_authenticator_links"):
                    rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.remove_listed_authenticator_links */ DELETE FROM graph.edges e
                        USING graph.nodes a WHERE e.org_id = $1 AND e.coll = 'authenticatedAs' AND a.org_id = e.org_id AND a.coll = 'apps'
                        AND a.id = e.doc->>'connectorId' AND a.doc->>'type' = ANY($2::text[]) AND coalesce(e.doc->>'via', 'authenticator') = 'authenticator'
                        AND (e.from_id = e.to_id OR EXISTS (SELECT 1 FROM graph.edges r WHERE r.org_id = e.org_id AND r.coll = 'userAppRelation'
                            AND r.from_id = e.from_id AND r.to_id = a.id AND coalesce(r.doc->>'sourceUserId', '') <> ''
                            AND coalesce((r.doc->>'isExternalUser')::boolean, false) = false))
                        RETURNING e.doc->>'connectorId' AS connector_id, e.from_id AS user_key, e.from_id = e.to_id AS self_link""",
                                                             current_org_id(), list(app_types)), None, write=True)
                removed.extend({"connectorId": r["connector_id"], "org": org_id, "user": r["user_key"], "selfLink": r["self_link"]}
                               for r in rows)
            except Exception as exc:
                failed.append(org_id)
                error_class.log_failure(self.logger, "graph.provider.step_failed", exc, include_error_text=False,
                                        op="remove_listed_authenticator_links", step="org", org=org_id)
        return removed, failed

    # ---- apps and connector instances ----------------------------------------------------------------------------
    async def get_user_apps(self, user_id: str, transaction: str | None = None) -> list:
        """The apps this user passes the connector gate for (the access check's gate, in the user's own org)."""
        org = current_org_id()
        gated = (await self.get_knowledge_hub_access_context_v2(user_id, org, transaction=transaction))["gated_app_ids"]      # the gate alone: no grant is read
        if not gated:
            return []
        rows = await self._id_rows("/* pipeshub:graph.get_user_apps */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[])", [org, gated], transaction)
        return [_arango(_doc(r["doc"]), "apps") for r in rows]

    # ---- connector instances -------------------------------------------------------------------------------------
    @_soft(list, flag=True)
    async def get_user_connector_instances(self, collection: str, user_id: str, org_id: str, team_scope: str, personal_scope: str, transaction: str | None = None, *,
                                           raise_on_error: bool = False, apply_access_limit: bool = False) -> list[dict]:
        if not self._mine(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_user_connector_instances */ SELECT n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2
            AND EXISTS (SELECT 1 FROM graph.edges o WHERE o.org_id = $1 AND o.coll = 'orgAppRelation' AND o.from_coll = 'organizations' AND o.from_id = $1 AND o.to_id = n.id)
            AND __OF_NO_OTHER_ORG__
            AND (n.doc->>'scope' = $3 OR (n.doc->>'scope' = $4 AND n.doc->>'createdBy' = $5))
            AND CASE WHEN $6::boolean THEN __LIMIT_KEEPS__ ELSE __DOOR_KEEPS__ END""".replace(
                "__LIMIT_KEEPS__", _limit_keeps("$5", "$1")).replace("__DOOR_KEEPS__", _door_keeps("$5", "$1")).replace(
                "__OF_NO_OTHER_ORG__", access_sql.app_of_no_other_org("n", "$1")),
                                [current_org_id(), collection, team_scope, personal_scope, user_id, apply_access_limit], transaction)
        return [_arango(_doc(r["doc"]), collection) for r in rows]

    @_soft(lambda: ([], 0), flag=True)
    async def get_filtered_connector_instances(self, collection: str, edge_collection: str, org_id: str, user_id: str, scope: str | None = None,
                                               search: str | None = None, skip: int = 0, limit: int = 20, *, exclude_kb: bool = True,
                                               kb_connector_type: str | None = None, is_admin: bool = False, is_authenticated: bool | None = None,
                                               is_active: bool | None = None, connector_type_filter: str | None = None, is_configured: bool | None = None,
                                               is_agent_active: bool | None = None, allowed_connector_types: list[str] | None = None,
                                               transaction: str | None = None, raise_on_error: bool = False, apply_access_limit: bool = False) -> tuple[list[dict], int]:
        if not org_id or not self._mine(org_id):
            return [], 0
        # The org edge and an orgId that names no other org are the tenant boundary of an instance, on every arm and for an admin too; only the
        # creator sees a personal one, admins included. Every filter is a bound parameter of one fixed statement (NULL: not asked).
        # With no scope a member's list hides a limited team connector its limit does not name, linked or not (the creator still manages it); an
        # unlimited one stays. The team list follows the gate (PermissionsMixin._gate): the links to one limited to its creator count for the creator alone.
        # One plan per server connection: planned each time, it cost 7 ms against 0.4 ms to run.
        rows = await self._id_rows("""/* pipeshub:graph.get_filtered_connector_instances */ WITH f AS (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2
              AND EXISTS (SELECT 1 FROM graph.edges o WHERE o.org_id = $1 AND o.coll = $3 AND o.from_coll = 'organizations' AND o.from_id = $1 AND o.to_id = n.id)
              AND __OF_NO_OTHER_ORG__
              AND (n.doc->>'scope' = 'team' OR n.doc->>'createdBy' = $4)
              AND ($5::text IS NULL OR n.doc->>'type' <> $5)
              AND (NOT $6::boolean OR (n.doc->>'scope' = 'personal' AND n.doc->>'createdBy' = $4))
              AND (NOT $7::boolean OR (n.doc->>'scope' = 'team' AND ($8::boolean OR __ORG_LIMIT_ADMITS__
                OR (__LINKS_COUNT__ AND n.id IN (
                    SELECT e.to_id FROM graph.nodes u JOIN graph.edges e ON e.org_id = u.org_id AND e.coll = 'userAppRelation' AND e.from_coll = 'users' AND e.from_id = u.id
                    WHERE u.org_id = $1 AND u.coll = 'users' AND u.doc->>'userId' = $4 AND u.doc->>'orgId' = $1
                    UNION SELECT t.to_id FROM graph.nodes u JOIN graph.edges p ON p.org_id = u.org_id AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = u.id AND p.to_coll = 'teams' AND p.doc->>'type' = 'USER'
                    JOIN graph.nodes tm ON tm.org_id = p.org_id AND tm.coll = 'teams' AND tm.id = p.to_id
                    JOIN graph.edges t ON t.org_id = p.org_id AND t.coll = 'userAppRelation' AND t.from_coll = 'teams' AND t.from_id = tm.id
                    WHERE u.org_id = $1 AND u.coll = 'users' AND u.doc->>'userId' = $4 AND u.doc->>'orgId' = $1)))))
              AND ($6::boolean OR $7::boolean OR $8::boolean OR n.doc->>'scope' <> 'team' OR __LIMIT_KEEPS__)
              AND ($9::text IS NULL OR position(lower($9) in lower(coalesce(n.doc->>'name', ''))) > 0 OR position(lower($9) in lower(coalesce(n.doc->>'type', ''))) > 0
                   OR position(lower($9) in lower(coalesce(n.doc->>'appGroup', ''))) > 0)
              AND ($10::boolean IS NULL OR n.doc->'isAuthenticated' = to_jsonb($10::boolean))
              AND ($11::boolean IS NULL OR n.doc->'isActive' = to_jsonb($11::boolean))
              AND ($12::text IS NULL OR n.doc->>'type' = $12)
              AND ($13::boolean IS NULL OR coalesce((n.doc->>'isConfigured')::boolean, false) = $13)
              AND ($14::boolean IS NULL OR coalesce((n.doc->>'isAgentActive')::boolean, false) = $14)
              AND ($15::text[] IS NULL OR n.doc->>'type' = ANY($15))
              AND (NOT $18::boolean OR __LIMIT_KEEPS__)), cnt AS (SELECT count(*) AS total FROM f)
            SELECT cnt.total, p.doc FROM cnt LEFT JOIN LATERAL (SELECT doc FROM f ORDER BY doc->'createdAtTimestamp' DESC, id OFFSET $16 LIMIT $17) p ON true""".replace(
                "__LINKS_COUNT__", access_sql.links_count(
                    "n", "$1", "$4",
                    "(SELECT u.id FROM graph.nodes u WHERE u.org_id = $1 AND u.coll = 'users' AND u.doc->>'userId' = $4 AND u.doc->>'orgId' = $1 LIMIT 1)")).replace(
                "__ORG_LIMIT_ADMITS__", access_sql.org_limit_admits(
                    "n", "$1",
                    # the user's own row in this org only (its orgId names it): a row of another org's user gets nothing, as on the other stores
                    "(SELECT u.id FROM graph.nodes u WHERE u.org_id = $1 AND u.coll = 'users' AND u.doc->>'userId' = $4 AND u.doc->>'orgId' = $1 LIMIT 1)")
            ).replace("__LIMIT_KEEPS__", _limit_keeps("$4", "$1")).replace("__OF_NO_OTHER_ORG__", access_sql.app_of_no_other_org("n", "$1")),
                                  [current_org_id(), collection, edge_collection, user_id, kb_connector_type if exclude_kb and kb_connector_type else None,
                scope == "personal", scope == "team", is_admin, search or None, is_authenticated, is_active, connector_type_filter or None,
                is_configured, is_agent_active, list(allowed_connector_types) if allowed_connector_types is not None else None,
                max(skip, 0), max(limit, 0), apply_access_limit], transaction, generic_plan=True)
        return [_arango(_doc(r["doc"]), collection) for r in rows if r["doc"] is not None], (rows[0]["total"] if rows else 0)

    @_soft(False)
    async def check_connector_name_exists(self, collection: str, instance_name: str, scope: str, org_id: str | None = None, user_id: str | None = None,
                                          transaction: str | None = None, exclude_connector_id: str | None = None) -> bool:
        if org_id and not self._mine(org_id):
            return False
        if scope != "personal" and not org_id:      # a team connector is looked up under an org
            return False
        rows = await self._id_rows("""/* pipeshub:graph.check_connector_name_exists */ SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2
              AND n.doc->>'scope' = $4 AND lower(regexp_replace(n.doc->>'name', '^\\s+|\\s+$', '', 'g')) = lower(regexp_replace($3, '^\\s+|\\s+$', '', 'g'))
              AND (($5::boolean AND n.doc->>'createdBy' = $6) OR (NOT $5::boolean AND EXISTS (SELECT 1 FROM graph.edges o WHERE o.org_id = n.org_id AND o.coll = 'orgAppRelation'
                    AND o.from_coll = 'organizations' AND o.from_id = n.org_id AND o.to_id = n.id) AND __OF_NO_OTHER_ORG__))
              AND ($7::text IS NULL OR n.id <> $7) AND coalesce(n.doc->>'status', '') <> 'DELETING' LIMIT 1""".replace(
                  "__OF_NO_OTHER_ORG__", access_sql.app_of_no_other_org("n", "$1")),
                                  [current_org_id(), collection, instance_name, scope, scope == "personal", user_id, exclude_connector_id or None],
                                  transaction)
        return bool(rows)

    @_soft(0)
    async def batch_update_connector_status(self, collection: str, connector_keys: list[str], *, is_active: bool, is_agent_active: bool, transaction: str | None = None) -> int:
        org = current_org_id()
        if not connector_keys:
            return 0
        self._validator.validate_node_update(collection, {"isActive": is_active, "isAgentActive": is_agent_active})
        return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.batch_update_connector_status */ WITH u AS (UPDATE graph.nodes SET doc = doc || jsonb_build_object('isActive', $4::boolean, 'isAgentActive', $5::boolean)
            WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[]) RETURNING 1) SELECT count(*) FROM u""", org, collection, list(connector_keys), is_active, is_agent_active),
                             transaction, write=True)

    async def check_connector_in_use(self, connector_id: str, transaction: str | None = None) -> list[dict[str, Any]]:
        """The live agents whose knowledge names the connector (distinct agents with the same name count apart)."""
        rows = await self._id_rows("""/* pipeshub:graph.check_connector_in_use */ SELECT DISTINCT a.id AS "agentId", a.doc->>'name' AS "agentName", a.doc->>'createdBy' AS "createdBy",
              (a.doc->>'isServiceAccount')::boolean AS "isServiceAccount", a.doc->>'serviceAccountUserId' AS "serviceAccountUserId" FROM graph.nodes k
            JOIN graph.edges e ON e.org_id = k.org_id AND e.coll = 'agentHasKnowledge' AND e.to_coll = 'agentKnowledge' AND e.to_id = k.id
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'agentInstances' AND a.id = e.from_id AND coalesce((a.doc->>'isDeleted')::boolean, false) = false
            WHERE k.org_id = $1 AND k.coll = 'agentKnowledge' AND k.doc->>'connectorId' = $2""", [current_org_id(), connector_id], transaction)
        return agents_using_by_id([dict(r) for r in rows])

    # ---- teams ---------------------------------------------------------------------------------------------------
    @staticmethod
    def _team_dict(t: dict, cur_role: str | None, members: list, count: int, *, is_org_admin: bool = False) -> dict:
        owner = is_org_admin or cur_role == "OWNER"
        org = t.get(_ORG_FIELD)
        return {"id": t.get("id"), "name": t.get("name"), "description": t.get("description"), "createdBy": t.get("createdBy"), "orgId": org,
                "createdAtTimestamp": t.get("createdAtTimestamp"), "updatedAtTimestamp": t.get("updatedAtTimestamp"), "members": members, "memberCount": count,
                "canEdit": owner, "canDelete": owner and org is not None and t.get("id") != f"all_{org}", "canManageMembers": owner}

    @_soft(lambda: ([], 0), flag=True)
    async def get_user_teams(self, user_key: str, search: str | None = None, page: int = 1, limit: int = 100, created_by: str | None = None,
                             created_after: int | None = None, created_before: int | None = None, transaction: str | None = None, *,
                             include_service_accounts: bool = False, org_id: str | None = None, is_org_admin: bool = False,
                             raise_on_error: bool = False) -> tuple[list[dict], int]:
        """The user's teams; for an organisation administrator (with ``org_id``), every team of the organisation."""
        everyone = bool(is_org_admin and org_id)
        if everyone and not self._mine(org_id):
            return [], 0
        # one fixed statement: the source (every team of the organisation, or the user's), the filters, the page and the service-account switch are bound
        rows = await self._id_rows("""/* pipeshub:graph.get_user_teams */ WITH s AS (
              SELECT t.org_id, t.id, t.doc, NULL::text AS cur FROM graph.nodes t WHERE $4::boolean AND t.org_id = $1 AND t.coll = 'teams' AND t.doc->>'orgId' = $2
              UNION ALL
              SELECT t.org_id, t.id, t.doc, p.doc->>'role' AS cur FROM graph.edges p
              JOIN graph.nodes t ON t.org_id = p.org_id AND t.coll = 'teams' AND t.id = p.to_id
              WHERE NOT $4::boolean AND p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = $3 AND p.to_coll = 'teams'),
            t AS (SELECT * FROM s t WHERE ($5::text IS NULL OR position(lower($5) in lower(coalesce(t.doc->>'name', ''))) > 0
                                          OR position(lower($5) in lower(coalesce(t.doc->>'description', ''))) > 0)
                AND ($6::text IS NULL OR t.doc->>'createdBy' = $6)
                AND ($7::numeric IS NULL OR (t.doc->>'createdAtTimestamp')::numeric >= $7)
                AND ($8::numeric IS NULL OR (t.doc->>'createdAtTimestamp')::numeric <= $8)),
            cnt AS (SELECT count(DISTINCT id) AS total FROM t)
            SELECT cnt.total, pg.doc, pg.cur, pg.members FROM cnt LEFT JOIN LATERAL (SELECT t.doc, t.cur, (SELECT coalesce(jsonb_agg(jsonb_build_object('id', mu.id, 'userId', mu.doc->'userId', 'userName', mu.doc->'fullName', 'userEmail', mu.doc->'email',
              'role', mp.doc->'role', 'joinedAt', mp.doc->'createdAtTimestamp', 'isOwner', coalesce(mp.doc->>'role' = 'OWNER', false)) ORDER BY mu.id), '[]'::jsonb)
          FROM graph.edges mp JOIN graph.nodes mu ON mu.org_id = mp.org_id AND mu.coll = 'users' AND mu.id = mp.from_id
          WHERE mp.org_id = t.org_id AND mp.coll = 'permission' AND mp.from_coll = 'users' AND mp.to_coll = 'teams' AND mp.to_id = t.id
            AND coalesce((mu.doc->>'isActive')::boolean, false) AND ($9::boolean OR (coalesce(mu.doc->>'kind', '') <> 'service' AND right(lower(coalesce(mu.doc->>'email', '')), length($10::text)) <> $10::text))) AS members
              FROM t ORDER BY t.doc->'createdAtTimestamp' DESC, t.id OFFSET $11 LIMIT $12) pg ON true""",
                                  [current_org_id(), org_id, user_key, everyone, search or None, created_by or None, created_after, created_before,
                                   include_service_accounts, _SERVICE_SUFFIX, (page - 1) * limit, limit], transaction)
        teams = []
        for r in rows:
            if r["doc"] is None:
                continue
            m = _js(r["members"])
            teams.append(self._team_dict(_doc(r["doc"]), r["cur"], m, len(m), is_org_admin=everyone))
        await self._enrich_created_by(teams, transaction)
        return teams, (rows[0]["total"] if rows else 0)

    async def get_user_team_roles(self, user_key: str, org_id: str, transaction: str | None = None) -> list[dict]:
        """The user's teams of the org with their role, by team key. Not soft: an unreadable membership raises, never reads as none."""
        if not self._named_org(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_user_team_roles */ SELECT t.id AS "teamId", p.doc->>'role' AS role FROM graph.edges p
            JOIN graph.nodes t ON t.org_id = p.org_id AND t.coll = 'teams' AND t.id = p.to_id AND t.doc->>'orgId' = $2
            WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = $3 AND p.to_coll = 'teams' ORDER BY t.id""",
                                   [current_org_id(), org_id, user_key], transaction)
        return [dict(r) for r in rows]

    async def _team_view(self, team_id: str, org_id: str, user_key: str, search: str | None, offset: int | None, limit: int | None,
                         transaction: str | None, *, include_service_accounts: bool = False, is_org_admin: bool = False) -> dict | None:
        if not self._mine(org_id):
            return None
        rows = await self._id_rows("""/* pipeshub:graph.team_view */ SELECT t.doc, (SELECT cp.doc->>'role' FROM graph.edges cp WHERE cp.org_id = t.org_id AND cp.coll = 'permission'
              AND cp.from_coll = 'users' AND cp.from_id = $3 AND cp.to_coll = 'teams' AND cp.to_id = t.id LIMIT 1) AS cur, (SELECT coalesce(jsonb_agg(jsonb_build_object('id', mu.id, 'userId', mu.doc->'userId', 'userName', mu.doc->'fullName', 'userEmail', mu.doc->'email',
              'role', mp.doc->'role', 'joinedAt', mp.doc->'createdAtTimestamp', 'isOwner', coalesce(mp.doc->>'role' = 'OWNER', false)) ORDER BY mu.id), '[]'::jsonb)
          FROM graph.edges mp JOIN graph.nodes mu ON mu.org_id = mp.org_id AND mu.coll = 'users' AND mu.id = mp.from_id
          WHERE mp.org_id = t.org_id AND mp.coll = 'permission' AND mp.from_coll = 'users' AND mp.to_coll = 'teams' AND mp.to_id = t.id
            AND coalesce((mu.doc->>'isActive')::boolean, false) AND ($5::boolean OR (coalesce(mu.doc->>'kind', '') <> 'service' AND right(lower(coalesce(mu.doc->>'email', '')), length($6::text)) <> $6::text))
            AND ($7::text IS NULL OR position(lower($7) in lower(coalesce(mu.doc->>'fullName', ''))) > 0 OR position(lower($7) in lower(coalesce(mu.doc->>'email', ''))) > 0)) AS members
            FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = 'teams' AND t.id = $2 AND t.doc->>'orgId' = $4""",
                                  [current_org_id(), team_id, user_key, current_org_id(), include_service_accounts, _SERVICE_SUFFIX, search or None], transaction)
        if not rows:
            return None
        members = _js(rows[0]["members"])
        shown = members if offset is None else members[offset:offset + (limit or 0)]
        team = self._team_dict(_doc(rows[0]["doc"]), rows[0]["cur"], shown, len(members), is_org_admin=is_org_admin)
        await self._enrich_created_by([team], transaction)
        return team

    @_soft(None)
    async def get_team_with_users(self, team_id: str, org_id: str, user_key: str, transaction: str | None = None, *,
                                  include_service_accounts: bool = False, is_org_admin: bool = False) -> dict | None:
        return await self._team_view(team_id, org_id, user_key, None, None, None, transaction,
                                     include_service_accounts=include_service_accounts, is_org_admin=is_org_admin)

    async def find_team_by_name(self, org_id: str, name: str, exclude_team_id: str | None = None, transaction: str | None = None) -> dict | None:
        """The first team of the organisation with this name, ignoring case and surrounding whitespace (``{"id", "name"}``)."""
        if not self._mine(org_id):
            return None
        r = await self._q(lambda tx: tx.fetchrow("""/* pipeshub:graph.find_team_by_name */ SELECT t.id, t.doc->>'name' AS name FROM graph.nodes t
            WHERE t.org_id = $1 AND t.coll = 'teams' AND t.doc->>'orgId' = $2 AND jsonb_typeof(t.doc->'name') = 'string'
              AND lower(btrim(t.doc->>'name')) = lower(btrim($3)) AND t.id <> $4 ORDER BY t.id LIMIT 1""",
                                                 current_org_id(), org_id, name, exclude_team_id or ""), transaction)
        return {"id": r["id"], "name": r["name"]} if r else None

    @_soft(None)
    async def get_team_users(self, team_id: str, org_id: str, user_key: str, search: str | None = None, page: int = 1, limit: int = 100,
                             transaction: str | None = None, *, include_service_accounts: bool = False) -> dict | None:
        return await self._team_view(team_id, org_id, user_key, search, (page - 1) * limit, limit, transaction,
                                     include_service_accounts=include_service_accounts)

    async def delete_team_member_edges(self, team_id: str, user_ids: list[str], transaction: str | None = None) -> list[dict]:
        rows = await self._id_rows("""/* pipeshub:graph.delete_team_member_edges */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'permission' AND from_coll = 'users'
            AND from_id = ANY($2::text[]) AND to_coll = 'teams' AND to_id = $3 RETURNING doc, from_id, to_id""", [current_org_id(), list(user_ids), team_id], transaction, write=True)
        out = []
        for r in rows:
            e = {**_doc(r["doc"]), "from_id": r["from_id"], "to_id": r["to_id"], "from_collection": "users", "to_collection": "teams"}
            e["_from"], e["_to"] = f"users/{r['from_id']}", f"teams/{r['to_id']}"
            if "id" in e:
                e.setdefault("_key", e["id"])
            out.append(e)
        return out

    async def get_team_owner_removal_info(self, team_id: str, user_ids: list[str], transaction: str | None = None) -> dict[str, Any]:
        rows = await self._id_rows("""/* pipeshub:graph.get_team_owner_removal_info */ SELECT array_agg(DISTINCT u.id) FILTER (WHERE u.id = ANY($3::text[])) AS removing,
              array_agg(DISTINCT u.id) FILTER (WHERE u.id = ANY($3::text[]) AND NOT (u.doc->>'isActive' IS DISTINCT FROM 'false' AND u.doc->>'isDisabled' IS DISTINCT FROM 'true')) AS inactive, count(DISTINCT u.id) FILTER (WHERE (u.doc->>'isActive' IS DISTINCT FROM 'false' AND u.doc->>'isDisabled' IS DISTINCT FROM 'true')) AS total
              FROM graph.edges p JOIN graph.nodes u ON u.org_id = p.org_id AND u.coll = 'users' AND u.id = p.from_id
              WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'users' AND p.to_coll = 'teams' AND p.to_id = $2 AND p.doc->>'role' = 'OWNER'""",
                                [current_org_id(), team_id, list(user_ids)], transaction)
        return {"owners_being_removed": list(rows[0]["removing"] or []), "total_owner_count": rows[0]["total"],
                "inactive_owners": list(rows[0]["inactive"] or [])}

    # ---- knowledge bases: the collection itself ------------------------------------------------------------------
    async def get_knowledge_base(self, kb_id: str, user_id: str, transaction: str | None = None) -> dict | None:
        """The collection with the user's role and its folders; None when it does not exist or the user holds no role on it."""
        role = await self.get_user_kb_permission(kb_id, user_id, transaction)
        rows = await self._id_rows("""/* pipeshub:graph.get_knowledge_base */ SELECT kb.doc, (SELECT coalesce(jsonb_agg(jsonb_build_object('id', f.id, 'name', f.doc->'recordName',
              'createdAtTimestamp', f.doc->'createdAtTimestamp', 'updatedAtTimestamp', f.doc->'updatedAtTimestamp', 'webUrl', f.doc->'webUrl', 'mimeType', f.doc->'mimeType')
              ORDER BY f.doc->>'recordName', f.id), '[]'::jsonb) FROM graph.edges b JOIN graph.nodes f ON f.org_id = b.org_id AND f.coll = 'records' AND f.id = b.from_id
              WHERE b.org_id = kb.org_id AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.to_id = kb.id AND f.doc->>'mimeType' = ANY($3::text[])
                AND coalesce((f.doc->>'isDeleted')::boolean, false) = false) AS folders
            FROM graph.nodes kb WHERE kb.org_id = $1 AND kb.coll = 'apps' AND kb.id = $2 AND kb.doc->>'type' = $4""", [current_org_id(), kb_id, FOLDER_MIME_TYPES, _KB], transaction)
        if not rows or not role:
            return None
        d = _doc(rows[0]["doc"])
        return {"id": d.get("id"), "name": d.get("name") if d.get("name") is not None else "Untitled", "description": d.get("description"),
                "createdAtTimestamp": d.get("createdAtTimestamp"), "updatedAtTimestamp": d.get("updatedAtTimestamp"), "createdBy": d.get("createdBy"),
                "userRole": role, "status": d.get("status"), "folders": _js(rows[0]["folders"])}

    async def update_knowledge_base(self, kb_id: str, updates: dict, transaction: str | None = None) -> dict | None:
        org = current_org_id()
        clean = {k: v for k, v in updates.items() if k not in ("id", "_key")}
        self._validator.validate_node_update(CollectionNames.APPS.value, clean)
        rows = await self._id_rows("""/* pipeshub:graph.update_knowledge_base */ UPDATE graph.nodes SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(doc || $3::jsonb) AS _nv
                WHERE _nv.value <> 'null'::jsonb)
            WHERE org_id = $1 AND coll = 'apps' AND id = $2 AND doc->>'type' = $4 RETURNING doc""", [org, kb_id, _j(clean), _KB], transaction, write=True)
        return _arango(_doc(rows[0]["doc"]), "apps") if rows else None

    async def _get_kb_context_for_record(self, record_id: str, transaction: str | None = None, *,
                                         raise_on_error: bool = False) -> dict | None:
        """``raise_on_error`` changes nothing here: a failed read always raises."""
        rows = await self._id_rows("""/* pipeshub:graph.get_kb_context_for_record */ SELECT kb.id, kb.doc->>'name' AS name, kb.doc->>'orgId' AS org FROM graph.edges b
            JOIN graph.nodes kb ON kb.org_id = b.org_id AND kb.coll = 'apps' AND kb.id = b.to_id AND kb.doc->>'type' = $3
            WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = $2 ORDER BY kb.id LIMIT 1""", [current_org_id(), record_id, _KB], transaction)
        return {"kb_id": rows[0]["id"], "kb_name": rows[0]["name"], "org_id": rows[0]["org"]} if rows else None


    # ---- organizations, people, and the email of a login user ---------------------------------------------------------------------
    @_soft(False)
    async def organization_exists(self, organization_name: str, is_external: bool = False) -> bool:  # noqa: FBT001, FBT002
        """Whether the ambient org holds an organization of this name (an external one when asked); another org's are out of reach."""
        rows = await self._id_rows("""/* pipeshub:graph.organization_exists */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'organizations' AND doc->>'name' = $2
            AND coalesce((doc->>'isExternal')::boolean, false) = $3 LIMIT 1""", [current_org_id(), organization_name, is_external], None)
        return bool(rows)

    @_soft(None)
    async def get_app_user_by_email(self, email: str, connector_id: str, transaction: str | None = None) -> AppUser | None:
        rows = await self._id_rows("""/* pipeshub:graph.get_app_user_by_email */ SELECT u.doc, r.doc->>'sourceUserId' AS sid FROM graph.edges r
            JOIN graph.nodes u ON u.org_id = r.org_id AND u.coll = 'users' AND u.id = r.from_id
            WHERE r.org_id = $1 AND r.coll = 'userAppRelation' AND r.from_coll = 'users' AND r.to_coll = 'apps' AND r.to_id = $2 AND r.ekey = ''
              AND lower(u.doc->>'email') = lower($3) ORDER BY u.id LIMIT 1""", [current_org_id(), connector_id, email], transaction)
        return AppUser.from_arango_user({**_arango(_doc(rows[0]["doc"]), "users"), "sourceUserId": rows[0]["sid"]}) if rows else None

    @_soft(None, flag=True)
    async def get_person_by_email(self, email: str, org_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> Person | None:
        """The person of this org with this email (stored lowercase). Persons are looked up by a document field: there is no index for it."""
        if not self._mine(org_id):
            return None
        d = await self._one("/* pipeshub:graph.get_person_by_email */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND doc->>'email' = $2 ORDER BY id LIMIT 1",
                            current_org_id(), email.lower(), transaction=transaction)
        return Person.from_arango_person(_arango(d, "person")) if d else None

    @_soft(None, flag=True)
    async def upsert_person_by_email(self, person: Person, transaction: str | None = None, *, raise_on_error: bool = False) -> str | None:
        """The id of the person of this org with this email, created when there is none; an existing one is never changed (it may hold names a
        connector that knows only an email would blank). Two creators of one email are serialised by a lock on it. A person of another org is refused."""
        org = current_org_id()
        node = person.to_arango_person()
        self._require_org(person.org_id)
        async with self._atomic(transaction) as tid:
            await self._id_rows("/* pipeshub:graph.upsert_person_lock */ SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [f"person:{org}:{node['email']}"], tid, write=True)
            rows = await self._id_rows("/* pipeshub:graph.upsert_person_find */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND doc->>'email' = $2 ORDER BY id LIMIT 1",
                                       [org, node["email"]], tid)
            if rows:
                return rows[0]["id"]
            return node["_key"] if await self.create_node_if_absent(node["_key"], "person", node, tid) else None

    @reads_changed_peers_again
    async def apply_verified_user_email(self, user_id: str, org_id: str, email: str) -> dict | None:
        """Sets the login user's email and merges into them the connector stubs that hold it: their edges move over (the stronger permission role wins,
        edges between the two and ones the login has are left as they are) and the stubs go, all in one transaction. A second real login with the
        email is a conflict. None when the login user is not there."""
        self._require_org(org_id)
        org = current_org_id()
        async with self._atomic(None) as tid:
            # Two verifications of one address are serialised: the second reads what the first committed, and finds its login user there as a conflict.
            await self._id_rows("/* pipeshub:graph.verified_email_lock */ SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [f"verified_email:{org}:{email.lower()}"], tid, write=True)
            found = await self._id_rows("/* pipeshub:graph.verified_email_login */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND doc->>'userId' = $2 LIMIT 1",
                                        [org, user_id], tid)
            keep_key = graph_user_key(_arango(_doc(found[0]["doc"]), "users")) if found else None
            if not keep_key:
                return None
            peers = [_arango(_doc(r["doc"]), "users") for r in await self._verified_email_peers(org, email, tid)]
            stub_peers: list[dict] = []
            for peer in peers:
                kind = classify_email_peer(user_id, keep_key, peer)
                if kind == "login":
                    raise GraphUserEmailConflictError("Email already belongs to another login user in the graph", conflicting_user_id=str(peer.get("userId") or ""))
                if kind == "stub":
                    stub_peers.append(peer)
            stubs, released = await split_stub_peers(self, org, stub_peers, tid)
            connector_ids = await connector_ids_of_users(self, stubs, transaction=tid)
            await release_addresses(self, stub_peers, released, tid)
            for stub in stubs:
                await lock_stub(self, org, stub, tid)
            for stub in stubs:
                await self._absorb_user_stub(keep_key, stub, tid)
            await self.batch_upsert_nodes([{"id": keep_key, "userId": user_id, "orgId": org, "email": email, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}], "users", tid)
        return {"email": email, "mergedStubKeys": stubs, "connectorIds": connector_ids}

    async def _absorb_user_stub(self, keep_key: str, stub_key: str, tid: str) -> None:
        """Moves the stub's edges to the login user, then removes the stub. Edges between the two are dropped with the stub; an edge the login already has (same other end and
        key) stays, except that a stronger permission role replaces it. A grant of a custom source is for the earlier holder of the address: it goes with the stub."""
        def rank(e: dict) -> int:
            return PERMISSION_ROLE_RANK.get(str(e.get("role") or "").upper(), 0)

        for coll in STUB_EDGE_COLLECTIONS:
            moved: list[dict] = []
            for incoming in (False, True):
                read = self.get_edges_to_node if incoming else self.get_edges_from_node

                held = {_far(coll, incoming, e): e for e in await read(f"users/{keep_key}", coll, tid, raise_on_error=True)}
                for e in await read(f"users/{stub_key}", coll, tid, raise_on_error=True):
                    if coll == "permission" and e.get("pushAddress") is not None:
                        continue
                    k = _far(coll, incoming, e)
                    have = held.get(k)
                    if k[1] in (stub_key, keep_key) or (have is not None and not (coll == "permission" and rank(e) > rank(have))):
                        continue
                    props = {k2: v for k2, v in {**(have or {}), **e}.items() if k2 not in ("_from", "_to", "_key", "from_id", "to_id", "from_collection", "to_collection")}
                    ends = {"from_collection": k[0], "from_id": k[1], "to_collection": "users", "to_id": keep_key} if incoming else {
                        "from_collection": "users", "from_id": keep_key, "to_collection": k[0], "to_id": k[1]}
                    moved.append({**props, **ends})
            if moved:      # a moved grant is a grant of its app like any other: written under the app's lock (common.grant_locks)
                await self.batch_create_edges(moved, coll, tid, lock_grants=[
                    (e["from_collection"], e["from_id"], e["to_collection"], e["to_id"]) for e in moved] if coll == "permission" else ())
        await self.delete_nodes([stub_key], "users", tid)


    # ---- the "All" team, which holds every member of the org ----------------------------------------------------------------------
    async def _all_team(self, org_id: str, tid: str) -> str:
        """The id of the org's "All" team, created when it is not there. Callers hold the team's lock, so two of them never both see it empty."""
        team_id, now = f"all_{org_id}", get_epoch_timestamp_in_ms()
        await self._id_rows("/* pipeshub:graph.all_team_lock */ SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [f"all_team:{current_org_id()}:{team_id}"], tid, write=True)
        await self.create_node_if_absent(team_id, "teams", {"id": team_id, "name": "All", "description": "All organization members", "createdBy": "system", "orgId": org_id,
                                                           "createdAtTimestamp": now, "updatedAtTimestamp": now}, tid)
        return team_id

    async def _join_all_team(self, team_id: str, user_keys: list[str], *, owner_if_empty: bool, tid: str) -> None:
        """Gives each user without an edge to the team a READER one; when the team has no member the first gets OWNER and becomes its creator. The team is locked."""
        now = get_epoch_timestamp_in_ms()
        held = {r["from_id"] for r in await self._id_rows("""/* pipeshub:graph.all_team_members */ SELECT p.from_id FROM graph.edges p WHERE p.org_id = $1 AND p.coll = 'permission'
            AND p.to_coll = 'teams' AND p.to_id = $2""", [current_org_id(), team_id], tid)}
        edges = []
        for key in user_keys:
            if key in held:
                continue
            role = "OWNER" if owner_if_empty and not held else "READER"
            held.add(key)
            if role == "OWNER":
                await self.update_node(team_id, "teams", {"createdBy": key, "updatedAtTimestamp": now}, tid)
            edges.append({"from_id": key, "from_collection": "users", "to_id": team_id, "to_collection": "teams", "type": "USER", "role": role,
                          "createdAtTimestamp": now, "updatedAtTimestamp": now})
        if edges:
            await self.batch_create_edges(edges, "permission", tid, lock_grants=[(e["from_collection"], e["from_id"], e["to_collection"], e["to_id"]) for e in edges])      # a team membership: under the org's lock

    async def add_user_to_all_team(self, org_id: str, user_key: str) -> None:
        """Adds the user to the org's "All" team (made when missing): OWNER if nobody is in it, else READER. Idempotent. A user who is not in the graph is not added."""
        self._require_org(org_id)
        async with self._atomic(None) as tid:
            team_id = await self._all_team(org_id, tid)
            # a read that raises, not check_collection_has_document: a lookup that failed is not "the user is not in the graph"
            if await self._id_rows("/* pipeshub:graph.all_team_user_exists */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = $2", [current_org_id(), user_key], tid):
                await self._join_all_team(team_id, [user_key], owner_if_empty=True, tid=tid)

    async def ensure_all_team_with_users(self, org_id: str) -> None:
        """Makes sure every active user of the org is in its "All" team: the oldest becomes OWNER if the team was empty, the rest READER. Idempotent."""
        self._require_org(org_id)
        async with self._atomic(None) as tid:
            team_id = await self._all_team(org_id, tid)
            # the raising read, not get_users: a failed read must not fill the team with nobody and report success
            users = sorted(await self._org_users(tid, active=True), key=lambda u: u.get("createdAtTimestamp", 0))
            await self._join_all_team(team_id, [k for u in users if (k := u.get("id"))], owner_if_empty=True, tid=tid)

    # ---- what an agent still uses, and counts of connector instances ----------------------------------------------------------------
    async def count_active_apps_by_type(self) -> dict[str, int]:
        """Active connector instances per type (``unknown`` without one): the ambient org's, or every org's under a system context, one count per org."""
        counts: Counter[str] = Counter()
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                rows = await self._q(lambda tx, org=current_org_id(): tx.fetch("""/* pipeshub:graph.count_active_apps_by_type */
                    SELECT coalesce(nullif(doc->>'type', ''), 'unknown') AS type, count(*) AS n FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'apps' AND coalesce((doc->>'isActive')::boolean, false) GROUP BY 1""", org), None)
                counts.update({r["type"]: r["n"] for r in rows})
        self._raise_failed(errors)
        return dict(counts)

    async def count_records_by_indexing_status(self, *, timeout: float | None = None) -> dict[str, int]:
        """Records per indexing status (``unknown`` without one): the ambient org's, or every org's under a system context. No index holds every
        status (graph.stats_counts counts a record once per app that holds it, and leaves deleted and internal ones out), so each org's records are read:
        a scan of the org's whole hash partition, which every org hashed to it shares."""
        counts: Counter[str] = Counter()
        errors: list[tuple[str, Exception]] = []
        timeout_ms = _timeout_ms(timeout)
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                rows = await self._q(lambda tx, org=current_org_id(): tx.fetch("""/* pipeshub:graph.count_records_by_indexing_status */
                    SELECT coalesce(doc->>'indexingStatus', 'unknown') AS status, count(*) AS n FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'records' GROUP BY 1""", org), None, timeout_ms=timeout_ms)
                counts.update({r["status"]: r["n"] for r in rows})
        self._raise_failed(errors)
        return dict(counts)

    async def check_api_toolset_in_use(self, instance_id: str, transaction: str | None = None) -> list[str]:
        """Names of the live agents with an operation of this API toolset attached (an entry of ``apiToolsetTools`` starting ``<instance>:``)."""
        rows = await self._id_rows("""/* pipeshub:graph.check_api_toolset_in_use */ SELECT DISTINCT a.id AS "agentId", a.doc->>'name' AS "agentName" FROM graph.nodes a
            WHERE a.org_id = $1 AND a.coll = 'agentInstances' AND coalesce((a.doc->>'isDeleted')::boolean, false) = false AND jsonb_typeof(a.doc->'apiToolsetTools') = 'array'
              AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(a.doc->'apiToolsetTools') t WHERE left(t, length($2)) = $2)""", [current_org_id(), f"{instance_id}:"], transaction)
        return dedupe_agents_by_id([dict(r) for r in rows])

    async def check_mcp_instance_in_use(self, instance_id: str, transaction: str | None = None) -> list[str]:
        """Names of the live agents with this MCP server instance attached."""
        rows = await self._id_rows("""/* pipeshub:graph.check_mcp_instance_in_use */ SELECT DISTINCT a.id AS "agentId", a.doc->>'name' AS "agentName" FROM graph.nodes s
            JOIN graph.edges e ON e.org_id = s.org_id AND e.coll = 'agentHasMcpServer' AND e.to_coll = 'agentMcpServers' AND e.to_id = s.id
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'agentInstances' AND a.id = e.from_id AND coalesce((a.doc->>'isDeleted')::boolean, false) = false
            WHERE s.org_id = $1 AND s.coll = 'agentMcpServers' AND s.doc->>'instanceId' = $2""", [current_org_id(), instance_id], transaction)
        return dedupe_agents_by_id([dict(r) for r in rows])

    async def get_agents_using_mcp_instance(self, instance_id: str, org_id: str, transaction: str | None = None) -> list[dict[str, str]]:
        """The live agents of ``org_id`` with this MCP server instance attached, as ``{"id", "name"}``, one per agent. Another org reads nothing."""
        if not self._named_org(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_agents_using_mcp_instance */ SELECT DISTINCT a.id AS "agentId", a.doc->>'name' AS "agentName" FROM graph.nodes s
            JOIN graph.edges e ON e.org_id = s.org_id AND e.coll = 'agentHasMcpServer' AND e.to_coll = 'agentMcpServers' AND e.to_id = s.id
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'agentInstances' AND a.id = e.from_id AND coalesce((a.doc->>'isDeleted')::boolean, false) = false
            WHERE s.org_id = $1 AND s.coll = 'agentMcpServers' AND s.doc->>'instanceId' = $2 ORDER BY a.id""", [org_id, instance_id], transaction)
        return agent_refs_by_id([dict(r) for r in rows])

    async def check_toolset_instance_in_use(self, instance_id: str, transaction: str | None = None) -> list[str]:
        """Names of the live agents using a toolset of this instance; two agents with one name count apart."""
        rows = await self._id_rows("""/* pipeshub:graph.check_toolset_instance_in_use */ SELECT DISTINCT a.id AS "agentId", a.doc->>'name' AS "agentName" FROM graph.nodes s
            JOIN graph.edges e ON e.org_id = s.org_id AND e.coll = 'agentHasToolset' AND e.to_coll = 'agentToolsets' AND e.to_id = s.id
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'agentInstances' AND a.id = e.from_id AND coalesce((a.doc->>'isDeleted')::boolean, false) = false
            WHERE s.org_id = $1 AND s.coll = 'agentToolsets' AND s.doc->>'instanceId' = $2""", [current_org_id(), instance_id], transaction)
        return dedupe_agents_by_id([dict(r) for r in rows])

    async def check_connector_name_uniqueness(self, instance_name: str, scope: str, org_id: str, user_id: str, collection: str, edge_collection: str | None = None,
                                              transaction: str | None = None) -> bool:
        """Whether no other instance of the scope holds this name (without case or surrounding space): the user's own for a personal one, the org's for a team one.
        A check that cannot be made lets the name through, as on the other stores."""
        # edge_collection is ignored: orgAppRelation is the only relation an org holds its instances by
        try:
            return not await self.check_connector_name_exists(collection, instance_name, scope, org_id, user_id, transaction)
        except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch):
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="check_connector_name_uniqueness")
            return True

    @_soft(0)
    async def count_connector_instances_by_scope(self, collection: str, scope: str, user_id: str | None = None, *, is_admin: bool = False, transaction: str | None = None) -> int:
        """How many configured instances of the scope there are (a personal scope narrowed to the user's own when one is given)."""
        rows = await self._id_rows("""/* pipeshub:graph.count_connector_instances_by_scope */ SELECT count(*) AS n FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2
            AND n.doc->>'scope' = $3 AND n.doc->>'isConfigured' = 'true' AND ($3 <> 'personal' OR $4::text IS NULL OR n.doc->>'createdBy' = $4)""",
                                  [current_org_id(), collection, scope, user_id or None], transaction)
        return rows[0]["n"]


    # ---- agents: the document with what hangs off it, and the agents that use a model or a web search provider ---------------------------------------
    async def _agent_targets(self, agent_ids: list[str], edge: str, node_coll: str, transaction: str | None) -> dict[str, list[dict]]:
        """The documents ``agent_ids`` point at over ``edge``, per agent, by id: edges by their source, nodes by key."""
        if not agent_ids:
            return {}
        org = current_org_id()
        rows = await self._id_rows("""/* pipeshub:graph.agent_targets */ SELECT e.from_id AS agent, t.doc FROM graph.edges e
            JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
            WHERE e.org_id = $1 AND e.coll = $2 AND e.from_coll = 'agentInstances' AND e.from_id = ANY($3::text[]) AND e.to_coll = $4 ORDER BY t.id""",
                                   [org, edge, agent_ids, node_coll], transaction)
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["agent"], []).append(_doc(r["doc"]))
        return out

    async def _tools_of(self, owners: list[dict], edge: str, fields: tuple[str, ...], transaction: str | None) -> dict[str, list[dict]]:
        """The tools of each toolset or MCP server document in ``owners``, as ``{_key, <fields>}``."""
        if not owners:
            return {}
        rows = await self._id_rows("""/* pipeshub:graph.agent_tools */ SELECT e.from_id AS owner, t.doc FROM graph.edges e
            JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = 'agentTools' AND t.id = e.to_id
            WHERE e.org_id = $1 AND e.coll = $2 AND e.from_id = ANY($3::text[]) AND e.to_coll = 'agentTools' ORDER BY t.id""",
                                   [current_org_id(), edge, [o["id"] for o in owners]], transaction)
        out: dict[str, list[dict]] = {}
        for r in rows:
            d = _doc(r["doc"])
            out.setdefault(r["owner"], []).append({"_key": d["id"], **{f: d.get(f) for f in fields}})
        return out

    async def _project_agents_toolsets_and_knowledge(self, agent_ids: list[str], transaction: str | None = None) -> dict[str, dict[str, list[dict]]]:
        """For each agent its toolsets with their tools and its knowledge (a connector, with its filters read and the app's name); every id asked is present."""
        out: dict[str, dict[str, list[dict]]] = {i: {"toolsets": [], "knowledge": []} for i in agent_ids}
        sets = await self._agent_targets(agent_ids, "agentHasToolset", "agentToolsets", transaction)
        tools = await self._tools_of([t for ts in sets.values() for t in ts], "toolsetHasTool", ("name", "fullName", "toolsetName", "description"), transaction)
        for aid, docs in sets.items():
            out[aid]["toolsets"] = [{"_key": t["id"], **{f: t.get(f) for f in ("name", "displayName", "type", "instanceId", "instanceName", "selectedTools")}, "tools": tools.get(t["id"], [])}
                                    for t in docs]
        know = await self._agent_targets(agent_ids, "agentHasKnowledge", "agentKnowledge", transaction)
        ids = sorted({k.get("connectorId") for ks in know.values() for k in ks if k.get("connectorId")})
        apps = {r["id"]: _doc(r["doc"]) for r in await self._id_rows(
            "/* pipeshub:graph.agent_knowledge_apps */ SELECT id, doc FROM graph.nodes a WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[]) AND __OF_NO_OTHER_ORG__".replace(
                "__OF_NO_OTHER_ORG__", access_sql.app_of_no_other_org("a", "$1")), [current_org_id(), ids], transaction)} if ids else {}
        for aid, ks in know.items():
            for k in ks:
                raw, cid = k.get("filters"), k.get("connectorId")
                parsed = {} if raw is None else raw      # a value that is neither null nor a string passes through, as on Neo4j
                if isinstance(raw, str):
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        parsed = {}
                app = apps.get(cid)
                out[aid]["knowledge"].append({"_key": k["id"], "connectorId": cid, "filters": raw, "filtersParsed": parsed, "name": app.get("name", "") if app else cid,
                                              "type": app.get("type", "APP") if app else "UNKNOWN", "displayName": app.get("name", "") if app else cid,
                                              "accessLimit": app.get("accessLimit") if app else None})
        return out

    async def _project_agents_mcp_servers(self, agent_ids: list[str], transaction: str | None = None) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {i: [] for i in agent_ids}
        servers = await self._agent_targets(agent_ids, "agentHasMcpServer", "agentMcpServers", transaction)
        tools = await self._tools_of([s for ss in servers.values() for s in ss], "mcpServerHasTool", ("name", "fullName", "description"), transaction)
        for aid, docs in servers.items():
            out[aid] = [{"_key": s["id"], **{f: s.get(f) for f in ("name", "displayName", "typeId", "instanceId")}, "allTools": s.get("allTools") or False, "tools": tools.get(s["id"], [])}
                        for s in docs]
        return out

    async def _project_agent_skills(self, agent_id: str, transaction: str | None = None) -> list[dict]:
        fields = ("name", "description", "category", "subcategory", "version", "status", "deprecatedReason", "replacedBy")
        return [{f: d.get(f) for f in fields} for d in (await self._agent_targets([agent_id], "agentHasSkill", "agentSkills", transaction)).get(agent_id, [])]

    async def get_agent(self, agent_id: str, org_id: str | None = None, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        """The live agent with its toolsets, knowledge, skills, MCP servers and ``shareWithOrg``; None when it is not there. No permission is checked: callers
        call ``check_agent_permission`` first. An MCP read that fails leaves the list empty and marks ``mcpServersUnavailable``, so a save cannot detach every server."""
        org = current_org_id()
        if not self._mine(org_id):
            return None
        try:
            rows = await self._id_rows("""/* pipeshub:graph.get_agent */ SELECT doc, EXISTS (SELECT 1 FROM graph.edges o WHERE o.org_id = $1 AND o.coll = 'permission' AND o.from_coll = 'organizations'
                  AND ($3::text IS NULL OR o.from_id = $3) AND o.to_coll = 'agentInstances' AND o.to_id = a.id) AS shared FROM graph.nodes a WHERE a.org_id = $1 AND a.coll = 'agentInstances'
                AND a.id = $2 AND coalesce((a.doc->>'isDeleted')::boolean, false) = false""", [org, agent_id, org_id or None], transaction)
            if not rows:
                return None
            agent = _arango(_doc(rows[0]["doc"]), "agentInstances")
            proj = (await self._project_agents_toolsets_and_knowledge([agent_id], transaction))[agent_id]
            agent["toolsets"], agent["knowledge"] = proj["toolsets"], proj["knowledge"]
            agent["skills"] = await self._project_agent_skills(agent_id, transaction)
            try:
                mcp = await self._project_agents_mcp_servers([agent_id], transaction)
            except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch):
                raise
            except Exception as e:
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                        op="get_agent", step="mcp_server_enrichment", agent_id=agent_id)
                mcp, agent["mcpServersUnavailable"] = {}, True
            agent["mcpServers"] = mcp.get(agent_id, [])
            agent["shareWithOrg"] = bool(rows[0]["shared"])
            return decode_agent_json_fields(agent)
        except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch):
            raise
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_agent")
            return None

    async def get_agents_by_model_key(self, org_id: str, model_key: str) -> list[dict]:
        """The live agents of the org that use the model (its key, or a key that starts ``<key>_``): those a user of the org owns and those shared with the org.
        A failed read raises: a delete is refused on this answer. Another org than the ambient one reads nothing; that is a caller bug, not a failed read."""
        if not self._mine(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_agents_by_model_key */ WITH x AS (
              SELECT p.to_id AS agent FROM graph.edges b JOIN graph.nodes u ON u.org_id = b.org_id AND u.coll = 'users' AND u.id = b.from_id
                JOIN graph.edges p ON p.org_id = b.org_id AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = u.id AND p.to_coll = 'agentInstances'
                  AND p.doc->>'type' = 'USER' AND p.doc->>'role' = 'OWNER'
              WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'users' AND b.to_coll = 'organizations' AND b.to_id = $2
              UNION SELECT p.to_id FROM graph.edges p WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'organizations' AND p.from_id = $2
                AND p.to_coll = 'agentInstances' AND p.doc->>'type' = 'ORG')
            SELECT a.doc->>'name' AS name, a.id AS "_key", coalesce(c.doc->>'fullName', c.doc->>'name') AS "creatorName" FROM x
            CROSS JOIN LATERAL (SELECT y.id, y.doc, y.doc->>'createdBy' AS created_by FROM graph.nodes y
              WHERE y.org_id = $1 AND y.coll = 'agentInstances' AND y.id = x.agent AND coalesce((y.doc->>'isDeleted')::boolean, false) = false
              AND jsonb_typeof(y.doc->'models') = 'array' AND EXISTS (SELECT 1 FROM jsonb_array_elements(y.doc->'models') e, LATERAL (SELECT e #>> '{}' AS m) q
                WHERE jsonb_typeof(e) = 'string' AND (q.m = $3 OR left(q.m, length($3) + 1) = $3 || '_')) LIMIT 1) a
            LEFT JOIN graph.nodes c ON c.org_id = $1 AND c.coll = 'users' AND c.id = a.created_by ORDER BY a.id""", [current_org_id(), org_id, model_key], None)
        return [dict(r) for r in rows]

    async def get_agents_by_web_search_provider(self, org_id: str, provider: str) -> list[dict]:
        """The live agents of the org that use the web search provider: those a user of the org owns and those shared with the org.
        A failed read raises: a delete is refused on this answer. Another org than the ambient one reads nothing; that is a caller bug, not a failed read."""
        if not self._mine(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_agents_by_web_search_provider */ WITH x AS (
              SELECT p.to_id AS agent FROM graph.edges b JOIN graph.nodes u ON u.org_id = b.org_id AND u.coll = 'users' AND u.id = b.from_id
                JOIN graph.edges p ON p.org_id = b.org_id AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = u.id AND p.to_coll = 'agentInstances'
                  AND p.doc->>'type' = 'USER' AND p.doc->>'role' = 'OWNER'
              WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'users' AND b.to_coll = 'organizations' AND b.to_id = $2
              UNION SELECT p.to_id FROM graph.edges p WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'organizations' AND p.from_id = $2
                AND p.to_coll = 'agentInstances' AND p.doc->>'type' = 'ORG')
            SELECT a.doc->>'name' AS name, a.id AS "_key", coalesce(c.doc->>'fullName', c.doc->>'name') AS "creatorName" FROM x
            CROSS JOIN LATERAL (SELECT y.id, y.doc, y.doc->>'createdBy' AS created_by FROM graph.nodes y
              WHERE y.org_id = $1 AND y.coll = 'agentInstances' AND y.id = x.agent AND coalesce((y.doc->>'isDeleted')::boolean, false) = false
              AND y.doc->>'webSearch' = $3 LIMIT 1) a
            LEFT JOIN graph.nodes c ON c.org_id = $1 AND c.coll = 'users' AND c.id = a.created_by ORDER BY a.id""", [current_org_id(), org_id, provider], None)
        return [dict(r) for r in rows]

    @_soft(list, flag=True)
    async def get_all_agents(self, user_id: str, org_id: str, page: int | None = None, limit: int | None = None, search: str | None = None,
                             sort_by: str | None = None, sort_order: str | None = None, is_deleted: bool = False,  # noqa: FBT001, FBT002
                             transaction: str | None = None, *, raise_on_error: bool = False) -> list[dict] | dict[str, Any]:
        """The agents the user holds a grant on, or that the org shares, with the user's access (their own grant first) and ``shareWithOrg``; only deleted ones
        with ``is_deleted``. ``search`` matches name, description or a tag, without case. Sorted on ``sort_by`` (newest first by default); with ``page`` and
        ``limit`` that page as ``{agents, totalItems}``, else a list. Only the agents returned carry their toolsets, knowledge and MCP servers."""
        if not self._mine(org_id):
            return []
        q = search.strip().lower() if search and search.strip() else None
        # shortcut: reads every agent the user reaches to sort and count them here, as Neo4j does; move the order and the window into SQL if a user reaches thousands
        rows = await self._id_rows("""/* pipeshub:graph.get_all_agents */ SELECT DISTINCT ON (a.id) a.doc, p.doc->>'role' AS role, p.doc->>'type' AS kind,
              EXISTS (SELECT 1 FROM graph.edges o WHERE o.org_id = $1 AND o.coll = 'permission' AND o.from_coll = 'organizations' AND o.from_id = $3
                AND o.to_coll = 'agentInstances' AND o.to_id = a.id AND o.doc->>'type' = 'ORG') AS shared
            FROM graph.nodes a
            JOIN graph.edges p ON p.org_id = $1 AND p.coll = 'permission' AND p.to_coll = 'agentInstances' AND p.to_id = a.id
              AND ((p.from_coll = 'users' AND p.from_id = $2 AND p.doc->>'type' = 'USER') OR (p.from_coll = 'organizations' AND p.from_id = $3 AND p.doc->>'type' = 'ORG'))
            JOIN graph.nodes g ON g.org_id = $1 AND g.coll = p.from_coll AND g.id = p.from_id
            WHERE a.org_id = $1 AND a.coll = 'agentInstances' AND coalesce(a.doc->>'isDeleted' = 'true', false) = $4
              AND EXISTS (SELECT 1 FROM graph.nodes u WHERE u.org_id = $1 AND u.coll = 'users' AND u.id = $2)
              AND ($5::text IS NULL OR strpos(lower(a.doc->>'name'), $5) > 0 OR strpos(lower(a.doc->>'description'), $5) > 0
                OR (jsonb_typeof(a.doc->'tags') = 'array' AND EXISTS (SELECT 1 FROM jsonb_array_elements(a.doc->'tags') t WHERE strpos(lower(t #>> '{}'), $5) > 0)))
            ORDER BY a.id, (p.doc->>'type' = 'USER') DESC""", [current_org_id(), user_id, org_id or None, bool(is_deleted), q], transaction)
        agents = []
        for r in rows:
            role = r["role"]
            agents.append({**_arango(_doc(r["doc"]), "agentInstances"), "access_type": "INDIVIDUAL" if r["kind"] == "USER" else "ORG", "user_role": role,
                           **{k: role in v for k, v in _AGENT_CAN.items()}, "can_view": True, "shareWithOrg": bool(r["shared"])})
        field = sort_by or "updatedAtTimestamp"

        def sort_key(d: dict) -> tuple:
            v = d.get(field)
            if v is None and field != "updatedAtTimestamp":
                v = d.get("updatedAtTimestamp")
            return (d.get("createdAtTimestamp") if v is None else v,)
        with contextlib.suppress(TypeError):      # values that do not compare leave the id order, as Neo4j leaves its own
            agents.sort(key=sort_key, reverse=(sort_order or "desc").lower() != "asc")
        paged = page is not None and limit is not None
        window = agents[max((page - 1) * limit, 0):][:limit] if paged else agents
        ids = [a["_key"] for a in window]
        try:
            proj = await self._project_agents_toolsets_and_knowledge(ids, transaction)
        except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch):
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                    op="get_all_agents", step="agent_enrichment")
            proj = {}
        try:
            mcp, mcp_failed = await self._project_agents_mcp_servers(ids, transaction), False
        except (MissingOrgContext, SystemContextNotAllowed, OrgMismatch):
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                    op="get_all_agents", step="mcp_server_enrichment")
            mcp, mcp_failed = {}, True
        for a in window:
            got = proj.get(a["_key"], {"toolsets": [], "knowledge": []})
            a.update(toolsets=got["toolsets"], knowledge=got["knowledge"], mcpServers=mcp.get(a["_key"], []))
            if mcp_failed:
                a["mcpServersUnavailable"] = True      # the empty list is not the agent's: a builder that saved it would detach every server
        return {"agents": window, "totalItems": len(agents)} if paged else window

    @_soft(False)
    async def update_agent(self, agent_id: str, agent_updates: dict[str, Any], user_id: str, org_id: str, transaction: str | None = None) -> bool | None:
        """Write the allowed fields of the update (``models`` as de-duplicated keys) when the user may edit the live agent; False when not."""
        perm = await self.check_agent_permission(agent_id, user_id, org_id, transaction)
        if not perm or not perm["can_edit"]:
            self.logger.warning("User %s may not edit agent %s", user_id, agent_id)
            return False
        # One builder for every backend: the harness settings are kept, as JSON text where the other backends store them so.
        data = agent_update_document(agent_updates, user_id, get_epoch_timestamp_in_ms())
        return await self.update_node(agent_id, "agentInstances", data, transaction=transaction)

    @_soft(False)
    async def delete_agent(self, agent_id: str, user_id: str, org_id: str, transaction: str | None = None) -> bool | None:
        """Mark the live agent deleted when the user owns it (its edges stay); False when not."""
        perm = await self.check_agent_permission(agent_id, user_id, org_id, transaction)
        if not perm or not perm["can_delete"]:
            self.logger.warning("User %s may not delete agent %s", user_id, agent_id)
            return False
        return await self.update_node(agent_id, "agentInstances", {"isDeleted": True, "deletedAtTimestamp": get_epoch_timestamp_in_ms(), "deletedByUserId": user_id},
                                      transaction=transaction)
