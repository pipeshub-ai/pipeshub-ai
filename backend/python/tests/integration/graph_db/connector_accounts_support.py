"""The cases of ``get_connector_accounts`` on a real store, one body for every store.

A people value names a source account; the record query maps a person to their accounts on one connector and an account
back to its person with this read. ``seed`` writes, in one org: two members linked to the connector (one also to another
connector), an outsider stored under the connector's person source key, and the same key and account in another org.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from app.config.constants.arangodb import CollectionNames

USERS, PEOPLE, APPS, LINK = (CollectionNames.USERS.value, CollectionNames.PEOPLE.value, CollectionNames.APPS.value,
                             CollectionNames.USER_APP_RELATION.value)


@dataclass(frozen=True)
class World:
    org: str
    other_org: str
    app: str
    other_app: str
    ann: str
    ben: str
    outsider: str
    foreign: str
    key: str

    @classmethod
    def new(cls, org: str | None = None) -> World:
        run = uuid.uuid4().hex[:10]
        return cls(org=org or f"org-{run}", other_org=f"org-other-{run}", app=f"app-{run}", other_app=f"app2-{run}",
                   ann=f"ann-{run}", ben=f"ben-{run}", outsider=f"out-{run}", foreign=f"foreign-{run}",
                   key=f"atlassian-cloud:acc-out-{run}")


def _edge(f: tuple[str, str], t: tuple[str, str], **doc: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_collection": f[0], "from_id": f[1], "to_collection": t[0], "to_id": t[1], **doc}


async def seed(p: Any, w: World, *, org: str | None = None) -> None:  # noqa: ANN401
    """The world's own org (or ``org``'s rows only, for a store that writes one org per context)."""
    if org in (None, w.org):
        await p.batch_upsert_nodes([{"_key": w.app, "orgId": w.org, "type": "JIRA", "isActive": True},
                                    {"_key": w.other_app, "orgId": w.org, "type": "JIRA", "isActive": True}], APPS)
        await p.batch_upsert_nodes([{"_key": w.ann, "orgId": w.org, "userId": f"uid-{w.ann}", "email": f"{w.ann}@x.com"},
                                    {"_key": w.ben, "orgId": w.org, "userId": f"uid-{w.ben}", "email": f"{w.ben}@x.com"}],
                                   USERS)
        await p.batch_upsert_nodes([{"_key": w.outsider, "orgId": w.org, "sourceKey": w.key, "name": "Out Sider"}], PEOPLE)
        await p.batch_create_edges([
            _edge((USERS, w.ann), (APPS, w.app), sourceUserId="acc-ann"),
            _edge((USERS, w.ann), (APPS, w.other_app), sourceUserId="acc-ann-2"),
            _edge((USERS, w.ben), (APPS, w.other_app), sourceUserId="acc-ben"),
        ], LINK)
    if org in (None, w.other_org):
        await p.batch_upsert_nodes([{"_key": w.foreign, "orgId": w.other_org, "sourceKey": w.key, "name": "Elsewhere"}],
                                   PEOPLE)


def node_keys(w: World) -> dict[str, list[str]]:
    return {APPS: [w.app, w.other_app], USERS: [w.ann, w.ben], PEOPLE: [w.outsider, w.foreign]}


async def check_both_directions(p: Any, w: World) -> None:  # noqa: ANN401
    ann = {"collection": USERS, "id": w.ann, "sourceUserId": "acc-ann"}
    outsider = {"collection": PEOPLE, "id": w.outsider, "sourceKey": w.key}
    # A person to their accounts on this connector: a link to another connector is not one.
    found = await p.get_connector_accounts(w.org, w.app, node_ids=[w.ann, w.ben, w.outsider, "nobody"])
    assert sorted(found, key=lambda r: r["id"]) == sorted([ann, outsider], key=lambda r: r["id"])
    # An account back to its person: by the link's account id, or by the outsider's key in this org only.
    assert await p.get_connector_accounts(w.org, w.app, source_ids=["acc-ann", "acc-ben", "acc-none"]) == [ann]
    assert await p.get_connector_accounts(w.org, w.app, source_keys=[w.key, "atlassian-cloud:none"]) == [outsider]
    both = await p.get_connector_accounts(w.org, w.app, source_ids=["acc-ann"], source_keys=[w.key])
    assert sorted(both, key=lambda r: r["id"]) == sorted([ann, outsider], key=lambda r: r["id"])
    # Nothing asked reads nothing.
    assert await p.get_connector_accounts(w.org, w.app) == []
    assert await p.get_connector_accounts(w.org, w.app, node_ids=[], source_ids=[], source_keys=[]) == []


async def check_another_org_reads_nothing(p: Any, w: World) -> None:  # noqa: ANN401
    assert await p.get_connector_accounts(w.other_org, w.app, node_ids=[w.ann, w.outsider], source_ids=["acc-ann"]) == []
    assert await p.get_connector_accounts(w.org, w.app, node_ids=[w.foreign]) == []
