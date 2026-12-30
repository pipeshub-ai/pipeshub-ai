"""Which credential may push to which source, and who may set that."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app import edition_services
from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.custom_source import busy, contract, credentials
from app.connectors.sources.custom_source.model import IngestContext

APPS, ORGS = CollectionNames.APPS.value, CollectionNames.ORGS.value
CLIENT = "ingest-aaaa"
OTHER_CLIENT = "ingest-bbbb"


def source(**over: object) -> dict:
    return {
        "type": "Custom Source", "orgId": "org-1", "ingestMode": "push", "isActive": True,
        "ingestCredentials": [CLIENT], **over,
    }


class Graph:
    def __init__(self, apps: dict[str, dict] | None = None) -> None:
        self.apps = apps if apps is not None else {"src": source()}
        self.orgs = {"org-1": {"isActive": True}, "org-2": {"isActive": True}}
        self.writes: list[tuple[str, dict]] = []

    async def get_document(self, key: str, collection: str, **_: object) -> dict | None:
        table = {APPS: self.apps, ORGS: self.orgs}[collection]
        return copy.deepcopy(table.get(key))

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict, **_: object) -> bool:
        assert collection == APPS and expected
        if key not in self.apps or any(self.apps[key].get(f) != v for f, v in expected.items()):
            return False
        self.writes.append((key, updates))
        self.apps[key].update(updates)
        return True


def app_token(**over: object) -> dict:
    return {
        "orgId": "org-1", "userId": "sa-1", "isOAuth": True, "principalKind": "app",
        "oauthScopes": ["connector:ingest"], "oauthClientId": CLIENT, **over,
    }


def request(user: dict, graph: Graph) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(user=user), headers={"x-request-id": "req-1"},
        app=SimpleNamespace(state=SimpleNamespace(graph_provider=graph)),
    )


async def refusal(user: dict, graph: Graph, connector_id: str = "src") -> tuple[str, str]:
    with pytest.raises(credentials.Refused) as refused:
        await credentials.bind(request(user, graph), connector_id)
    assert refused.value.code in contract.REQUEST_CODES
    return refused.value.code, str(refused.value)


async def test_the_bound_credential_of_an_active_source_gets_the_context() -> None:
    context = await credentials.bind(request(app_token(), Graph()), "src")

    assert context == IngestContext(
        org_id="org-1", connector_id="src", actor="sa-1", client_id=CLIENT, request_id="req-1",
        capabilities=await edition_services.custom_source_edition().capabilities("org-1"),
    )


@pytest.mark.parametrize(
    "user",
    [
        {"orgId": "org-1", "userId": "admin", "principalKind": "human", "role": "admin"},
        app_token(principalKind="human"),  # a personal token, or an app acting for a person
        app_token(principalKind="service"),
        app_token(isOAuth=False),
        app_token(oauthScopes=["connector:write", "kb:write"]),
        app_token(oauthScopes=None),
        app_token(oauthScopes=["connector:ingest", "connector:write"]),
        app_token(oauthClientId="cli-1"),  # an ordinary app, however it came by the scope
        app_token(oauthClientId="pat-org-1"),
        app_token(oauthClientId=None),
    ],
    ids=[
        "session", "personal-token", "service-token", "not-oauth", "other-scopes", "no-scopes", "scope-and-more",
        "ordinary-client", "personal-token-client", "no-client",
    ],
)
async def test_only_a_push_client_is_a_pusher(user: dict) -> None:
    # Bound, so that nothing but what the caller is can refuse it.
    graph = Graph({"src": source(ingestCredentials=[CLIENT, "cli-1", "pat-org-1"])})

    assert (await refusal(user, graph))[0] == "wrong_credential"


async def test_another_org_a_sibling_a_missing_and_a_removed_source_are_refused_alike() -> None:
    graph = Graph({
        # Same credential listed on it, so only the org check can refuse.
        "other-org": source(orgId="org-2"),
        "sibling": source(ingestCredentials=[OTHER_CLIENT]),
    })

    answers = {
        await refusal(app_token(), graph, connector_id)
        for connector_id in ("other-org", "sibling", "missing", "removed")
    }

    assert len(answers) == 1 and next(iter(answers))[0] == "not_found"


@pytest.mark.parametrize(
    "over",
    [
        {"type": "Drive"},
        {"ingestMode": None},
        {"ingestMode": "pull"},
        {"orgId": None},
        {"ingestCredentials": None},
        {"isActive": None},
    ],
    ids=["other-type", "no-mode", "unknown-mode", "no-org", "no-credential", "unknown-if-paused"],
)
async def test_an_unknown_state_is_closed(over: dict) -> None:
    assert (await refusal(app_token(), Graph({"src": source(**over)})))[0] == "not_found"


@pytest.mark.parametrize("org", [None, {"isActive": False}, {}], ids=["gone", "inactive", "unknown"])
async def test_an_org_that_is_not_active_is_closed(org: dict | None) -> None:
    graph = Graph()
    if org is None:
        del graph.orgs["org-1"]
    else:
        graph.orgs["org-1"] = org

    assert (await refusal(app_token(), graph))[0] == "not_found"


async def test_a_source_being_removed_says_so_to_its_own_credential_only() -> None:
    graph = Graph({"src": source(status="DELETING")})

    assert (await refusal(app_token(), graph))[0] == "source_deleting"
    assert (await refusal(app_token(oauthClientId=OTHER_CLIENT), graph))[0] == "not_found"


@pytest.mark.parametrize("over", [{"accessLimit": "NONE", "accessCheckPending": True}, {}, None],
                         ids=["marked-in-store", "marked-here-only", "sources-not-listed-yet"])
async def test_a_source_whose_start_up_check_has_not_succeeded_takes_no_push(
    over: dict | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if over is None:
        monkeypatch.setattr(credentials, "sources_listed", False)
    elif not over:
        monkeypatch.setattr(credentials, "unconfirmed", {"src"})
    graph = Graph()
    graph.apps["src"].update(over or {})

    assert (await refusal(app_token(), graph))[0] == "server_busy"
    assert (await refusal(app_token(oauthClientId="ingest-other"), graph))[0] == "not_found"


async def test_a_paused_source_still_binds_and_the_routes_refuse_what_writes() -> None:
    context = await credentials.bind(request(app_token(), Graph({"src": source(isActive=False)})), "src")

    assert context.connector_id == "src"


async def test_a_store_that_cannot_be_read_is_not_answered_as_a_missing_source() -> None:
    class Down(Graph):
        async def get_document(self, key: str, collection: str, **kwargs: object) -> dict | None:
            assert kwargs.get("raise_on_error") is True
            raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        await credentials.bind(request(app_token(), Down()), "src")


# -- the admin's side ---------------------------------------------------------------------------

ADMIN = {"orgId": "org-1", "userId": "admin", "principalKind": "human"}


async def test_in_open_source_a_new_credential_ends_the_one_before() -> None:
    graph = Graph()

    replaced = await credentials.attach(graph, ADMIN, "src", OTHER_CLIENT, is_admin=True)

    assert replaced == [CLIENT]
    assert await credentials.listed(graph, ADMIN, "src", is_admin=True) == [OTHER_CLIENT]
    assert (await refusal(app_token(), graph))[0] == "not_found"
    await credentials.bind(request(app_token(oauthClientId=OTHER_CLIENT), graph), "src")


async def test_a_revoked_credential_is_refused_from_then_on_and_revoking_again_is_fine() -> None:
    graph = Graph()

    await credentials.detach(graph, ADMIN, "src", CLIENT, is_admin=True)
    await credentials.detach(graph, ADMIN, "src", CLIENT, is_admin=True)

    assert graph.apps["src"]["ingestCredentials"] == []
    assert (await refusal(app_token(), graph))[0] == "not_found"


ADMIN_CALLS = {
    "list": lambda graph, user, cid, admin: credentials.listed(graph, user, cid, is_admin=admin),
    "attach": lambda graph, user, cid, admin: credentials.attach(graph, user, cid, OTHER_CLIENT, is_admin=admin),
    "detach": lambda graph, user, cid, admin: credentials.detach(graph, user, cid, CLIENT, is_admin=admin),
}


@pytest.mark.parametrize("call", ADMIN_CALLS.values(), ids=ADMIN_CALLS.keys())
async def test_no_token_of_any_kind_manages_credentials(call) -> None:
    for user in (app_token(), app_token(principalKind="human"), {**ADMIN, "isOAuth": True}, {**ADMIN, "principalKind": "service"}):
        graph = Graph()
        with pytest.raises(credentials.Refused) as refused:
            await call(graph, user, "src", True)
        assert refused.value.code == "wrong_credential"
        assert not graph.writes


@pytest.mark.parametrize("call", ADMIN_CALLS.values(), ids=ADMIN_CALLS.keys())
async def test_a_member_another_org_another_type_and_a_missing_source_are_refused_alike(call) -> None:
    graph = Graph({"src": source(), "other-org": source(orgId="org-2"), "drive": source(type="Drive")})

    answers = set()
    for cid, admin in (("src", False), ("other-org", True), ("drive", True), ("missing", True)):
        with pytest.raises(credentials.Refused) as refused:
            await call(graph, ADMIN, cid, admin)
        answers.add((refused.value.code, str(refused.value)))

    assert len(answers) == 1 and next(iter(answers))[0] == "not_found"
    assert not graph.writes


async def test_a_source_being_removed_takes_no_new_credential_but_its_old_one_can_be_revoked() -> None:
    graph = Graph({"src": source(status="DELETING")})

    with pytest.raises(credentials.Refused) as refused:
        await credentials.attach(graph, ADMIN, "src", OTHER_CLIENT, is_admin=True)
    assert refused.value.code == "source_deleting"
    await credentials.detach(graph, ADMIN, "src", CLIENT, is_admin=True)
    assert graph.apps["src"]["ingestCredentials"] == []


@pytest.mark.parametrize("client_id", ["", "cli-1", "pat-1"])
async def test_only_a_push_client_can_be_bound(client_id: str) -> None:
    graph = Graph()

    with pytest.raises(credentials.Refused) as refused:
        await credentials.attach(graph, ADMIN, "src", client_id, is_admin=True)

    assert refused.value.code == "invalid_request"
    assert not graph.writes


class Raced(Graph):
    """Another writer changes the source between this one's read and its write."""

    def __init__(self, change) -> None:
        super().__init__()
        self.change = change

    async def update_node_fields_if_match(self, *args: object, **kwargs: object) -> bool:
        if self.change:
            change, self.change = self.change, None
            change(self.apps)
        return await super().update_node_fields_if_match(*args, **kwargs)


async def test_an_attach_that_lost_the_race_replaces_what_the_winner_bound() -> None:
    graph = Raced(lambda apps: apps["src"].update(ingestCredentials=["ingest-winner"]))

    replaced = await credentials.attach(graph, ADMIN, "src", OTHER_CLIENT, is_admin=True)

    assert replaced == ["ingest-winner"]
    assert graph.apps["src"]["ingestCredentials"] == [OTHER_CLIENT]


async def test_a_detach_is_not_undone_by_a_write_that_read_before_it() -> None:
    graph = Raced(lambda apps: apps["src"].update(ingestCredentials=[CLIENT, "ingest-other"]))

    await credentials.detach(graph, ADMIN, "src", CLIENT, is_admin=True)

    assert graph.apps["src"]["ingestCredentials"] == ["ingest-other"]


async def test_nothing_is_bound_to_a_source_whose_removal_started_meanwhile() -> None:
    graph = Raced(lambda apps: apps["src"].update(status="DELETING"))

    with pytest.raises(credentials.Refused) as refused:
        await credentials.attach(graph, ADMIN, "src", OTHER_CLIENT, is_admin=True)

    assert refused.value.code == "source_deleting"
    assert graph.apps["src"]["ingestCredentials"] == [CLIENT]


async def test_a_source_removed_while_its_credential_was_saved_is_not_found() -> None:
    graph = Raced(lambda apps: apps.pop("src"))

    with pytest.raises(credentials.Refused) as refused:
        await credentials.attach(graph, ADMIN, "src", OTHER_CLIENT, is_admin=True)

    assert refused.value.code == "not_found"


async def test_a_write_that_never_wins_gives_up_and_says_to_send_again() -> None:
    class Busy(Graph):
        async def update_node_fields_if_match(self, *_: object, **__: object) -> bool:
            return False

    with pytest.raises(credentials.Refused) as refused:
        await credentials.attach(Busy(), ADMIN, "src", OTHER_CLIENT, is_admin=True)

    assert refused.value.code == "server_busy"


class LockTimeout(Exception):
    """The row was held for longer than a write may wait."""


class Held(Graph):
    """The source's row is held by pushes for the first ``times`` writes."""

    def __init__(self, times: int, error: type[Exception] = LockTimeout) -> None:
        super().__init__()
        self.times, self.error, self.asked = times, error, 0

    def is_write_conflict(self, error: BaseException) -> bool:
        return isinstance(error, LockTimeout)

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return self.is_write_conflict(error)

    async def update_node_fields_if_match(self, *args: object, **more: object) -> bool:
        self.asked += 1
        if self.asked <= self.times:
            raise self.error
        return await super().update_node_fields_if_match(*args, **more)


@pytest.mark.parametrize("change", [credentials.attach, credentials.detach])
async def test_an_admins_change_waits_for_a_source_that_is_being_pushed_to(change) -> None:
    graph = Held(2)
    await change(graph, ADMIN, "src", CLIENT if change is credentials.detach else OTHER_CLIENT, is_admin=True)
    assert graph.asked == 3
    assert graph.apps["src"]["ingestCredentials"] == ([] if change is credentials.detach else [OTHER_CLIENT])


@pytest.mark.parametrize("change", [credentials.attach, credentials.detach])
async def test_a_source_that_stays_busy_is_said_so_and_keeps_its_credential(change, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(busy, "SECONDS", 0.3)
    graph = Held(10**6)
    with pytest.raises(credentials.Refused) as refused:
        await change(graph, ADMIN, "src", CLIENT if change is credentials.detach else OTHER_CLIENT, is_admin=True)
    assert (refused.value.code, str(refused.value)) == ("server_busy", "The source is busy. Try again.")
    assert contract.REQUEST_CODES["server_busy"] == (503, True)
    assert graph.asked > 1
    assert graph.apps["src"]["ingestCredentials"] == [CLIENT]


async def test_a_fault_that_is_not_a_lost_turn_is_not_tried_again() -> None:
    graph = Held(10**6, ValueError)
    with pytest.raises(ValueError):
        await credentials.attach(graph, ADMIN, "src", OTHER_CLIENT, is_admin=True)
    assert graph.asked == 1
