"""Every Box call acts as the identity it was asked for, whatever runs beside it.

Over a fake Box API with the real Box SDK underneath (``box_behaviour_fakes``): the connector, ``BoxDataSource``
and ``box_sdk_gen`` are real. A request's identity is its As-User header, and none for the app's own service
account. Nothing is shared in these worlds, so the identity each request must carry follows from what it reads:
an item as its owner, the enterprise lists as the service account.
"""

from __future__ import annotations

import asyncio
import gc
import math
import os
import random
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest
import requests
from box_behaviour_fakes import (
    ROOT_ID,
    SERVICE_ACCOUNT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    ready_connector,
    token_age,
)

from app.connectors.sources.box import governor
from app.sources.client.box.box import CALLER_REFUSALS, BoxCCGConfig, BoxClient
from app.sources.external.box.box import ALL_FILES_ANSWERS_FOR, BoxDataSource
from tests.support.settle import settle

if TYPE_CHECKING:
    from box_behaviour_fakes import SeenRequest

    from app.connectors.sources.box.connector import BoxConnector

# The governor's own wait, kept before each test's recorder (conftest's sdk_sleeps) replaces it.
REAL_SLEEP = governor._sleep
# Fixed seeds for the per-PR run; a scheduled run passes fresh ones (BOX_IDENTITY_SEEDS=4099,7919).
SEEDS = tuple(int(seed) for seed in os.environ.get("BOX_IDENTITY_SEEDS", "11,23").split(","))
# Requests checked per seed. Kept small for the per-PR run; the gate run sets BOX_IDENTITY_REQUESTS=25000.
REQUESTS_PER_SEED = int(os.environ.get("BOX_IDENTITY_REQUESTS", "3000"))
STREAMS = 1000
STREAMS_AT_ONCE = 40
ENTERPRISE_PATHS = {"/2.0/users", "/2.0/users/me", "/2.0/groups", "/2.0/events"}


def private_world(api: FakeBoxApi, db: FakeBoxRecordsDb, seed: int, requests: int) -> dict[str, str]:
    """Users, the service account among them, each with a private tree; returns each item's owner.

    Two full walks and STREAMS file opens over it make about ``requests`` requests.
    """
    rng = random.Random(seed)
    owners = [f"u-{n}" for n in range(4 + rng.randrange(5))]
    for user in owners:
        api.add_user(user, f"{user}@acme.test")
    api.add_user(SERVICE_ACCOUNT_ID, "svc@boxdevedition.com", "PipesHub")
    owners.append(SERVICE_ACCOUNT_ID)
    db.active_emails.update(api.users[user]["login"] for user in owners)
    folders = {user: [ROOT_ID] for user in owners}
    owner_of: dict[str, str] = {}
    for n in range(max(60, (requests - STREAMS) // 2)):
        owner = rng.choice(owners)
        parent = rng.choice(folders[owner])
        if rng.random() < 0.15:
            item_id = f"d{n}"
            api.add_folder(item_id, f"Folder {n}", owner, parent)
            folders[owner].append(item_id)
        else:
            item_id = f"f{n}"
            api.add_file(item_id, f"file-{n}.txt", owner, parent)
        owner_of[item_id] = owner
    return owner_of


def identity(owner: str) -> str | None:
    """The As-User header a call acting as ``owner`` carries: none for the app's own service account."""
    return None if owner == SERVICE_ACCOUNT_ID else owner


def wrong_identities(requests: list[SeenRequest], owner_of: dict[str, str]) -> list[tuple[str, str, Any, Any]]:
    """Every request whose As-User differs from the one its path calls for, as (method, path, sent, expected)."""
    wrong = []
    for r in requests:
        parts = r.path.strip("/").split("/")
        if r.path == "/oauth2/token" or r.path in ENTERPRISE_PATHS:
            expected: Any = None
        elif parts[:2] == ["2.0", "folders"] and len(parts) >= 3 and parts[2] == ROOT_ID:
            continue  # a user's own root: counted per user in roots_listed
        elif len(parts) >= 3 and parts[1] in ("files", "folders") and parts[2] in owner_of:
            expected = identity(owner_of[parts[2]])
        else:
            expected = "an unexpected path"
        if r.as_user != expected:
            wrong.append((r.method, r.path, r.as_user, expected))
    return wrong


def roots_listed(requests: list[SeenRequest]) -> Counter[Any]:
    return Counter((r.path, r.as_user) for r in requests if r.path in (f"/2.0/folders/{ROOT_ID}", f"/2.0/folders/{ROOT_ID}/items"))


def roots_expected(api: FakeBoxApi, owner_of: dict[str, str], walks: int) -> Counter[Any]:
    owners = set(owner_of.values()) | set(api.users)
    expected: Counter[Any] = Counter()
    for owner in owners:
        top = sum(1 for item_id, o in owner_of.items() if o == owner and api.items[item_id]["parent"] == ROOT_ID)
        expected[(f"/2.0/folders/{ROOT_ID}", identity(owner))] += walks
        expected[(f"/2.0/folders/{ROOT_ID}/items", identity(owner))] += walks * max(1, math.ceil(top / api.max_page))
    return expected


async def open_files_during(connector: BoxConnector, walk: asyncio.Task[None], files: list[Any], walk_size: int,
                            api: FakeBoxApi) -> tuple[int, int, list[str]]:
    """Opens STREAMS files, at most STREAMS_AT_ONCE at a time, spread over the walk.

    Returns (opened, opened during the walk, the failures). A failed open is counted, not raised, so a build whose
    opens fail still reports how many requests went out as the wrong identity.
    """
    start = len(api.requests)
    gate = asyncio.Semaphore(STREAMS_AT_ONCE)
    opened = during = 0
    failed: list[str] = []

    async def open_one(record: object) -> None:
        nonlocal opened
        async with gate:
            try:
                await connector.stream_record(record)
            except Exception as error:  # counted: the identity check decides
                failed.append(type(error).__name__)
                return
        opened += 1

    tasks: list[asyncio.Task[None]] = []
    while len(tasks) < STREAMS:
        due = STREAMS if walk.done() else STREAMS * (len(api.requests) - start) // max(walk_size, 1) + STREAMS_AT_ONCE
        while len(tasks) < min(due, STREAMS):
            tasks.append(asyncio.create_task(open_one(files[len(tasks) % len(files)])))
            during += 0 if walk.done() else 1
        await asyncio.sleep(0.001)
    await asyncio.gather(*tasks)
    return opened, during, failed


class TestIdentityPerCall:
    @pytest.mark.timeout(600)
    @pytest.mark.parametrize("seed", SEEDS)
    async def test_previews_during_walk_keep_identity(self, box_api, db, checkpoints, seed) -> None:
        owner_of = private_world(box_api, db, seed, REQUESTS_PER_SEED)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        first_walk = len(box_api.requests)
        files = [db.records[i] for i in sorted(owner_of) if i.startswith("f") and i in db.records]

        # A second full walk, with the files of every owner opened while it runs.
        checkpoints.sync_points.clear()
        walk = asyncio.create_task(connector.run_sync())
        opened, during, failed = await open_files_during(connector, walk, files, first_walk, box_api)
        await walk

        sent = box_api.requests
        wrong = wrong_identities(sent, owner_of)
        print(f"seed={seed} requests_checked={len(sent)} opens={opened} opens_failed={len(failed)} "
              f"opens_during_walk={during} wrong={len(wrong)}")
        assert wrong == []
        assert set(db.records) == set(owner_of)
        assert roots_listed(sent) == roots_expected(box_api, owner_of, walks=2)
        assert failed == [] and opened == STREAMS and during >= STREAMS // 2
        assert len(sent) >= 0.8 * REQUESTS_PER_SEED
        # Every item stays in its owner's drive, and no one else's.
        assert {i: r.external_record_group_id for i, r in db.records.items()} == owner_of

    @pytest.mark.timeout(600)
    @pytest.mark.parametrize("seed", SEEDS)
    async def test_walk_reindex_and_opens_at_once_keep_identity(self, box_api, db, checkpoints, seed) -> None:
        """A full walk, a reindex of every record (each owner's batch gathered at once) and 400 file opens, all at
        the same time, in an order the seed decides."""
        owner_of = private_world(box_api, db, seed, requests=3000)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        records = [db.records[i] for i in sorted(owner_of) if i in db.records]
        files = [r for r in records if r.external_record_id.startswith("f")]
        rng = random.Random(seed)
        rng.shuffle(records)
        start = len(box_api.requests)
        checkpoints.sync_points.clear()
        gate = asyncio.Semaphore(STREAMS_AT_ONCE)

        async def open_one(record: object) -> None:
            async with gate:
                await connector.stream_record(record)

        opens = [open_one(rng.choice(files)) for _ in range(400)]
        await asyncio.gather(connector.run_sync(), connector.reindex_records(records), *opens)

        assert wrong_identities(box_api.requests[start:], owner_of) == []

    async def test_for_user_edges_through_the_sdk(self, box_api) -> None:
        """None is the app; blanks are refused; the app's own id sends no As-User, looked up first if not known."""
        box_api.add_user("u-alice", "alice@acme.test")
        box_api.add_file("f-app", "app.txt", SERVICE_ACCOUNT_ID)
        box_api.add_file("f-alice", "alice.txt", "u-alice")
        source = await data_source(pool=4)

        own = await source.for_user(SERVICE_ACCOUNT_ID).files_get_file_by_id("f-app")
        app = await source.for_user(None).files_get_file_by_id("f-app")
        alice = await source.for_user("u-alice").files_get_file_by_id("f-alice")
        for blank in ("", " ", "\t"):
            with pytest.raises(ValueError):
                source.for_user(blank)

        assert own.success and app.success and alice.success
        assert [(r.path, r.as_user) for r in box_api.requests if r.path != "/oauth2/token"] == [
            ("/2.0/users/me", None), ("/2.0/files/f-app", None), ("/2.0/files/f-app", None),
            ("/2.0/files/f-alice", "u-alice"),
        ]

    async def test_own_id_lookup_while_box_throttles(self, box_api, db, checkpoints) -> None:
        """Forty opens on a connector that has not looked up its own id, while Box answers 429 to that lookup:
        no call goes out as someone else; the app's own files keep the header Box may refuse."""
        box_api.add_user("u-alice", "alice@acme.test")
        box_api.add_user(SERVICE_ACCOUNT_ID, "svc@boxdevedition.com", "PipesHub")
        db.active_emails.update({"alice@acme.test", "svc@boxdevedition.com"})
        for n in range(40):
            box_api.add_file(f"f{n}", f"file-{n}.txt", "u-alice" if n % 2 else SERVICE_ACCOUNT_ID)
        await (await ready_connector(db, checkpoints)).run_sync()
        fresh = await ready_connector(db, checkpoints)
        box_api.fail("GET", "/2.0/users/me", 429, times=10_000, headers={"Retry-After": "1"})
        before = len(box_api.requests)

        await asyncio.gather(*(fresh.stream_record(db.records[f"f{n}"]) for n in range(40)), return_exceptions=True)

        sent = box_api.requests[before:]
        assert {r.as_user for r in sent} <= {None, "u-alice", SERVICE_ACCOUNT_ID}
        alice_reads = [r for r in sent if r.path.startswith("/2.0/files/f") and int(r.path.split("/")[3][1:]) % 2 == 1]
        assert alice_reads and {r.as_user for r in alice_reads} == {"u-alice"}


class TestOnePoolPerConnector:
    async def test_box_calls_share_one_pool_sized_to_box_s_threads(self, box_api, db, checkpoints) -> None:
        box_api.add_user("u-alice", "alice@acme.test")
        db.active_emails.add("alice@acme.test")
        box_api.add_file("f1", "a.txt", "u-alice")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        workers = connector.MAX_CONCURRENCY + 4
        assert box_api.pool_settings == [{"pool_connections": 4, "pool_maxsize": workers}]
        assert connector._executor._max_workers == workers
        assert {t.name.rsplit("_", 1)[0] for t in threading.enumerate() if t.name.startswith("box-")} >= {f"box-{connector.connector_id}"}
        # Timeouts are Box's documented ones, set rather than left to the SDK version: 10 s to connect, 60 s to read.
        assert {r.timeout for r in box_api.requests} == {(10.0, 60.0)}

    async def test_a_dropped_connection_is_tried_twice_more(self, box_api, sdk_sleeps) -> None:
        box_api.add_file("f1", "a.txt", SERVICE_ACCOUNT_ID)
        source = await data_source(pool=2)
        box_api.drop("/2.0/files/f1", times=2)

        assert (await source.files_get_file_by_id("f1")).success
        box_api.drop("/2.0/files/f1", times=3)
        failed = await source.files_get_file_by_id("f1")

        assert not failed.success and failed.status is None
        assert len(box_api.calls("GET", "/2.0/files/f1")) == 3 + 3
        assert len(sdk_sleeps) == 4

    async def test_cleanup_shuts_the_pool_and_closes_the_session(self, box_api, db, checkpoints) -> None:
        box_api.add_user("u-alice", "alice@acme.test")
        db.active_emails.add("alice@acme.test")
        box_api.add_file("f1", "a.txt", "u-alice")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        pool, view = connector._executor, connector.data_source.for_user("u-alice")
        assert box_api.closed == 0

        await connector.cleanup()

        with pytest.raises(RuntimeError):
            pool.submit(time.sleep, 0)
        assert box_api.closed == 1
        # A caller still holding a view fails rather than waiting on a pool that is gone (settle ends a hang).
        assert not (await settle(view.files_get_file_by_id("f1"))).success

    async def test_no_thread_left_after_connectors_come_and_go(self, box_api, db, checkpoints) -> None:
        box_api.add_user("u-alice", "alice@acme.test")
        db.active_emails.add("alice@acme.test")
        for n in range(30):
            box_api.add_file(f"f{n}", f"file-{n}.txt", "u-alice")
        left = []
        for _ in range(3):
            connector = await ready_connector(db, checkpoints)
            await connector.run_sync()
            await asyncio.gather(*(connector.stream_record(db.records[f"f{n}"]) for n in range(30)))
            # This connector's own threads: other tests' connectors share its id, so not every thread of that name.
            threads = set(connector._executor._threads)
            assert threads and all(t.name.startswith(f"box-{connector.connector_id}_") for t in threads)
            await connector.cleanup()
            for _ in range(100):  # idle threads end within a few polls of the pool shutting down
                if not any(t.is_alive() for t in threads):
                    break
                await asyncio.sleep(0.05)
            left.append(sum(t.is_alive() for t in threads))
        assert left == [0, 0, 0]

    async def test_a_connector_dropped_without_cleanup_frees_its_threads(self, box_api, db, checkpoints) -> None:
        """Nothing the connector hands its data source refers back to the connector, so a dropped one ends its
        pool's threads at once, not whenever the garbage collector next runs."""
        box_api.add_user("u-alice", "alice@acme.test")
        db.active_emails.add("alice@acme.test")
        box_api.add_file("f1", "a.txt", "u-alice")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        threads = set(connector._executor._threads)
        assert threads
        gc.disable()
        try:
            del connector
            for _ in range(100):
                if not any(t.is_alive() for t in threads):
                    break
                await asyncio.sleep(0.05)
        finally:
            gc.enable()
        assert not any(t.is_alive() for t in threads)


async def data_source(pool: int, **options: Any) -> BoxDataSource:  # noqa: ANN401
    """A data source whose governor lets ``pool`` calls be at Box at once, unpaced: these tests are about the SDK and
    its threads under concurrency (test_box_governor.py and test_box_budget_behaviour.py test the governor's limits)."""
    client = await BoxClient.build_with_config(BoxCCGConfig("cid", "csecret", "ent-1", pool_size=pool))
    await client.get_client().create_client()
    options.setdefault("governor", governor.RateGovernor(
        1e9, 1e9, max_concurrency=pool, default_class=governor.CallClass.INCREMENTAL,
    ))
    return BoxDataSource(client, ThreadPoolExecutor(max_workers=pool, thread_name_prefix="box-test"), **options)


def files_of_two(api: FakeBoxApi, count: int = 20) -> None:
    """``count`` files, every other one the app's own, the rest a user's."""
    api.add_user("u-alice", "alice@acme.test")
    for n in range(count):
        api.add_file(f"f{n}", f"file-{n}.txt", "u-alice" if n % 2 else SERVICE_ACCOUNT_ID)


def twenty_files(api: FakeBoxApi) -> None:
    files_of_two(api, 20)


async def read_files(source: BoxDataSource, count: int = 20) -> list[Any]:
    """All at once, half as the app and half as a user."""
    return list(await asyncio.gather(*(
        (source.for_user("u-alice") if n % 2 else source).files_get_file_by_id(f"f{n}") for n in range(count)
    )))


async def read_twenty(source: BoxDataSource) -> list[Any]:
    return await read_files(source, 20)


def token_requests(api: FakeBoxApi) -> list[SeenRequest]:
    return [r for r in api.requests if r.path == "/oauth2/token"]


# What requests raises when a TLS session is dropped mid-request; the SDK then re-authenticates on its own.
TLS_EOF = "EOF occurred in violation of protocol (_ssl.c:2427)"


class TestTokens:
    @pytest.mark.parametrize("calls", [20, 200])
    async def test_single_flight_refresh(self, box_api, monkeypatch, calls) -> None:
        files_of_two(box_api, calls)
        source = await data_source(pool=calls)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        # Box drops a ten-minute-old token while the calls are on their way with it.
        token_age(monkeypatch, 600)
        box_api.expire("tok-1")
        box_api.gate(calls)

        answers = await read_files(source, calls)

        assert all(a.success for a in answers), [a.error for a in answers if not a.success][:3]
        rejected = [r for r in box_api.requests if r.path.startswith("/2.0/files/") and r.token == "tok-1"]
        assert len(rejected) == calls
        # The rejections cost one token request, made as the app and not as any user.
        assert [r.as_user for r in token_requests(box_api)] == [None, None]

    async def test_reauthentication_after_a_dropped_tls_session_is_single_flight(self, box_api) -> None:
        """Twelve calls lose their TLS session together; the SDK re-authenticates each on its own retry."""
        box_api.add_user("u-alice", "alice@acme.test")
        for n in range(12):
            box_api.add_file(f"f{n}", f"file-{n}.txt", "u-alice")
        source = await data_source(pool=12)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        before = len(token_requests(box_api))
        box_api.fail_first_with(requests.exceptions.SSLError(TLS_EOF), "/2.0/files/", together=12)

        answers = await asyncio.gather(*(source.for_user("u-alice").files_get_file_by_id(f"f{n}") for n in range(12)))

        assert all(a.success for a in answers)
        renewed = token_requests(box_api)[before:]
        assert len(renewed) <= 1 and all(r.as_user is None for r in renewed)

    async def test_every_token_request_is_the_apps(self, box_api, monkeypatch) -> None:
        """A refresh started from a user's view never sends that user's As-User to Box's token URL."""
        files_of_two(box_api, 20)
        source = await data_source(pool=8)
        view = source.for_user("u-alice")
        # The first call is a view's: the token, and the own-id lookup, are fetched as the app.
        assert (await view.files_get_file_by_id("f1")).success
        # A token due for renewal while a view calls.
        token_age(monkeypatch, 56 * 60)
        assert (await view.files_get_file_by_id("f3")).success
        # 401s on views together, for a ten-minute-old token Box drops.
        token_age(monkeypatch, 66 * 60)
        box_api.expire(f"tok-{len(box_api.token_forms)}")
        box_api.gate(8)
        assert all(a.success for a in await asyncio.gather(*(view.files_get_file_by_id(f"f{2 * n + 1}") for n in range(8))))
        # The SDK's own re-authentication after a dropped TLS session, on a view.
        box_api.fail_first_with(requests.exceptions.SSLError(TLS_EOF), "/2.0/files/f5")
        assert (await view.files_get_file_by_id("f5")).success

        tokens = token_requests(box_api)
        assert len(tokens) >= 3 and all(r.as_user is None for r in tokens)

    @pytest.mark.parametrize("status", [503, 429, 400])
    async def test_a_refresh_that_fails(self, box_api, monkeypatch, sdk_sleeps, status) -> None:
        """Box's token URL fails while 20 calls need a new token: every call fails with the token URL's answer
        (a refused one as 401), none reads as a deactivated user, and no token request carries As-User."""
        twenty_files(box_api)
        source = await data_source(pool=20)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        token_age(monkeypatch, 600)
        box_api.expire("tok-1")
        box_api.fail("POST", "/oauth2/token", status, times=10_000, headers={"Retry-After": "1"} if status == 429 else None)
        box_api.gate(20)

        answers = await read_twenty(source)

        assert not any(a.success or a.identity_unusable for a in answers)
        assert {a.status for a in answers} == {401 if status == 400 else status}
        renewals = token_requests(box_api)[1:]
        assert all(r.as_user is None for r in renewals) and len(renewals) <= 20 * 5

    async def test_token_url_unreachable(self, box_api, monkeypatch, sdk_sleeps) -> None:
        twenty_files(box_api)
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        token_age(monkeypatch, 600)
        box_api.expire("tok-1")
        box_api.drop("/oauth2/token", times=10_000)

        answer = await source.for_user("u-alice").files_get_file_by_id("f1")

        assert not answer.success and answer.status is None and not answer.identity_unusable

    @pytest.mark.parametrize(("lifetime", "age_minutes", "renewed"), [
        (3600, 53.9, False), (3600, 54.1, True),      # 90 % of an hour
        (4 * 3600, 54.9, False), (4 * 3600, 55.1, True),  # never later than 55 minutes
        (300, 4.4, False), (300, 4.6, True),          # 90 % of five minutes
    ])
    async def test_renewal_point(self, box_api, monkeypatch, lifetime, age_minutes, renewed) -> None:
        box_api.token_lifetime = lifetime
        twenty_files(box_api)
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        token_age(monkeypatch, age_minutes * 60)

        assert (await source.for_user("u-alice").files_get_file_by_id("f1")).success

        assert len(box_api.token_forms) == (2 if renewed else 1)
        assert all(r.as_user is None for r in token_requests(box_api))

    async def test_a_short_lived_token_is_not_fetched_per_call(self, box_api) -> None:
        box_api.token_lifetime = 300
        twenty_files(box_api)
        source = await data_source(pool=4)

        for n in range(10):
            assert (await source.files_get_file_by_id(f"f{2 * n}")).success

        assert len(box_api.token_forms) == 1

    @pytest.mark.parametrize(("age_seconds", "expected"), [
        (0, [("/2.0/folders/0/items", "u-gone")]),
        (55, [("/2.0/folders/0/items", "u-gone")]),
        (61, [("/2.0/folders/0/items", "u-gone"), ("/oauth2/token", None), ("/2.0/folders/0/items", "u-gone")]),
    ])
    async def test_a_deactivated_user_by_token_age(self, box_api, monkeypatch, age_seconds, expected) -> None:
        box_api.add_user("u-gone", "gone@acme.test", status="inactive")
        box_api.deactivate("u-gone")
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        token_age(monkeypatch, age_seconds)
        before = len(box_api.requests)

        answer = await source.for_user("u-gone").folders_get_folder_items("0")

        assert answer.identity_unusable and answer.status == 401
        assert [(r.path, r.as_user) for r in box_api.requests[before:]] == expected

    async def test_an_expired_token_under_as_user_is_renewed(self, box_api, monkeypatch) -> None:
        twenty_files(box_api)
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        token_age(monkeypatch, 600)
        box_api.expire("tok-1")

        answer = await source.for_user("u-alice").files_get_file_by_id("f1")

        assert answer.success and not answer.identity_unusable
        assert [(r.path, r.as_user) for r in box_api.requests if r.path in ("/2.0/files/f1", "/oauth2/token")][-3:] == [
            ("/2.0/files/f1", "u-alice"), ("/oauth2/token", None), ("/2.0/files/f1", "u-alice")]

    async def test_a_token_revoked_within_a_minute_reads_as_the_users(self, box_api) -> None:
        """The rule's known limit: Box drops a token it issued seconds ago, so a view's 401 is taken for the user's.
        The app's next call renews it, and the view works again."""
        twenty_files(box_api)
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        box_api.expire("tok-1")

        first = await source.for_user("u-alice").files_get_file_by_id("f1")
        app = await source.files_get_file_by_id("f0")
        again = await source.for_user("u-alice").files_get_file_by_id("f1")

        assert first.identity_unusable and app.success and again.success

    async def test_the_apps_own_401_with_a_fresh_token_renews_once(self, box_api) -> None:
        twenty_files(box_api)
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        box_api.expire("tok-1")

        assert (await source.files_get_file_by_id("f0")).success
        assert len(box_api.token_forms) == 2

    async def test_token_is_renewed_before_it_expires(self, box_api, monkeypatch) -> None:
        twenty_files(box_api)
        source = await data_source(pool=20)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        token_age(monkeypatch, 56 * 60)
        box_api.gate(20)

        answers = await read_twenty(source)

        assert all(a.success for a in answers)
        # One new token, fetched before any call was sent with the old one, so Box rejected nothing.
        assert len(box_api.token_forms) == 2
        assert {r.token for r in box_api.requests if r.path.startswith("/2.0/files/")} == {"tok-2"}

    async def test_as_user_deactivated_is_not_token_expiry(self, box_api, monkeypatch) -> None:
        box_api.add_user("u-gone", "gone@acme.test", status="inactive")
        box_api.deactivate("u-gone")
        source = await data_source(pool=4)
        assert await source.service_account_id() == SERVICE_ACCOUNT_ID
        before = len(box_api.requests)

        answer = await source.for_user("u-gone").folders_get_folder_items("0")

        assert answer.identity_unusable and answer.status == 401 and not answer.success
        assert [(r.path, r.as_user) for r in box_api.requests[before:]] == [("/2.0/folders/0/items", "u-gone")]

        # With a token Box issued ten minutes ago, one new token tells a deactivated user from an expired token.
        token_age(monkeypatch, 600)
        before = len(box_api.requests)

        answer = await source.for_user("u-gone").folders_get_folder_items("0")

        assert answer.identity_unusable and answer.status == 401
        assert [(r.path, r.as_user) for r in box_api.requests[before:]] == [
            ("/2.0/folders/0/items", "u-gone"), ("/oauth2/token", None), ("/2.0/folders/0/items", "u-gone"),
        ]


class TestKeptOwnId:
    """The app's own id kept from an earlier run: used without asking Box, checked once when Box refuses As-User."""

    async def test_a_kept_id_is_used_without_asking_box(self, box_api) -> None:
        files_of_two(box_api)
        source = await data_source(pool=20, service_account_id=SERVICE_ACCOUNT_ID)

        answers = await asyncio.gather(*(source.for_user(SERVICE_ACCOUNT_ID if n % 2 == 0 else "u-alice")
                                         .files_get_file_by_id(f"f{n}") for n in range(20)))

        assert all(a.success for a in answers)
        assert box_api.calls("GET", "/2.0/users/me") == []
        assert {r.as_user for r in box_api.requests if r.path.startswith("/2.0/files/")} == {None, "u-alice"}

    async def test_the_id_box_gives_is_handed_on_once(self, box_api) -> None:
        files_of_two(box_api)
        kept: list[str] = []

        async def keep(user_id: str) -> None:
            kept.append(user_id)

        source = await data_source(pool=20, keep_service_account_id=keep)
        assert all(a.success for a in await read_files(source))
        assert all(a.success for a in await read_files(source))

        assert kept == [SERVICE_ACCOUNT_ID]
        assert len(box_api.calls("GET", "/2.0/users/me")) == 1

    async def test_a_store_that_cannot_keep_it_fails_no_call(self, box_api) -> None:
        files_of_two(box_api)

        async def keep(user_id: str) -> None:
            raise RuntimeError("store unavailable")

        source = await data_source(pool=4, keep_service_account_id=keep)

        assert (await source.for_user(SERVICE_ACCOUNT_ID).files_get_file_by_id("f0")).success
        assert (await source.for_user("u-alice").files_get_file_by_id("f1")).success
        assert len(box_api.calls("GET", "/2.0/users/me")) == 1

    async def test_box_s_403s_to_a_user_check_the_kept_id_once_and_stay_box_s_answer(self, box_api) -> None:
        box_api.add_user("u-alice", "alice@acme.test")
        for n in range(20):
            box_api.add_file(f"f{n}", f"file-{n}.txt", "u-alice")
            box_api.fail("GET", f"/2.0/files/f{n}", 403, times=2, as_user="u-alice")
        source = await data_source(pool=20, service_account_id=SERVICE_ACCOUNT_ID)
        view = source.for_user("u-alice")
        box_api.gate(20)

        first = await asyncio.gather(*(view.files_get_file_by_id(f"f{n}") for n in range(20)))
        again = await asyncio.gather(*(view.files_get_file_by_id(f"f{n}") for n in range(20)))

        assert {(a.success, a.status) for a in first + again} == {(False, 403)}
        assert len(box_api.calls("GET", "/2.0/users/me")) == 1

    async def test_a_refusal_of_the_app_s_own_id_settles_nothing_and_its_next_calls_go_as_the_app(self, box_api) -> None:
        box_api.add_file("f-app", "app.txt", SERVICE_ACCOUNT_ID)
        kept: list[str] = []

        async def keep(user_id: str) -> None:
            kept.append(user_id)

        source = await data_source(pool=4, service_account_id="svc-old", keep_service_account_id=keep)
        view = source.for_user(SERVICE_ACCOUNT_ID)

        refused = await view.files_get_file_by_id("f-app")
        later = [await view.files_get_file_by_id("f-app"), await source.for_user(SERVICE_ACCOUNT_ID).files_get_file_by_id("f-app")]

        assert not refused.success and refused.status is None and not refused.identity_unusable
        assert all(a.success for a in later)
        assert kept == [SERVICE_ACCOUNT_ID]
        assert [(r.path, r.as_user) for r in box_api.requests if r.path != "/oauth2/token"] == [
            ("/2.0/files/f-app", SERVICE_ACCOUNT_ID), ("/2.0/users/me", None),
            ("/2.0/files/f-app", None), ("/2.0/files/f-app", None),
        ]

    async def test_a_refusal_box_cannot_explain_settles_nothing(self, box_api) -> None:
        box_api.add_user("u-alice", "alice@acme.test")
        box_api.add_file("f1", "a.txt", "u-alice")
        box_api.fail("GET", "/2.0/files/f1", 403, times=3, as_user="u-alice")
        box_api.fail("GET", "/2.0/users/me", 503, times=100)
        source = await data_source(pool=4, service_account_id=SERVICE_ACCOUNT_ID)

        answers = [await source.for_user("u-alice").files_get_file_by_id("f1") for _ in range(3)]

        assert [(a.success, a.status) for a in answers] == [(False, None)] * 3
        assert len(box_api.calls("GET", "/2.0/users/me")) == 1


    async def test_a_403_while_another_check_waits_on_box_waits_for_its_answer(self, box_api) -> None:
        """Alice's first 403 starts a check, whose /users/me Box holds; her second 403 arrives meanwhile. It waits for
        that check's answer, so both stay Box's 403, and Box is asked once."""
        box_api.add_user("u-alice", "alice@acme.test")
        for n in range(2):
            box_api.add_file(f"f{n}", f"file-{n}.txt", "u-alice")
            box_api.fail("GET", f"/2.0/files/f{n}", 403, times=1, as_user="u-alice")
        source = await data_source(pool=4, service_account_id=SERVICE_ACCOUNT_ID)
        view = source.for_user("u-alice")
        reached, release = box_api.hold("GET", "/2.0/users/me")
        first = asyncio.create_task(view.files_get_file_by_id("f0"))
        assert await asyncio.to_thread(reached.wait, 10)
        second = asyncio.create_task(view.files_get_file_by_id("f1"))
        for _ in range(500):
            if box_api.calls("GET", "/2.0/files/f1"):
                break
            await asyncio.sleep(0.01)
        # Box has refused the second call. Had it not waited for the check, it would be over before Box answers it.
        await asyncio.wait({second}, timeout=1)
        release.set()
        answers = [await first, await second]

        assert [(a.success, a.status) for a in answers] == [(False, 403), (False, 403)]
        assert len(box_api.calls("GET", "/2.0/users/me")) == 1

    async def test_a_new_run_checks_again_after_a_check_box_could_not_answer(self, box_api) -> None:
        """A connector outlives its runs: start_run() lets a refusal in the next run be checked with Box again, for
        views made before it too."""
        box_api.add_user("u-alice", "alice@acme.test")
        box_api.add_file("f1", "a.txt", "u-alice")
        box_api.fail("GET", "/2.0/files/f1", 403, times=3, as_user="u-alice")
        box_api.fail("GET", "/2.0/users/me", 503, times=1)
        source = await data_source(pool=4, service_account_id=SERVICE_ACCOUNT_ID)
        view = source.for_user("u-alice")

        unsettled = [await view.files_get_file_by_id("f1") for _ in range(2)]
        source.start_run()
        settled = await view.files_get_file_by_id("f1")

        assert [(a.success, a.status) for a in unsettled] == [(False, None)] * 2
        assert (settled.success, settled.status) == (False, 403)
        assert len(box_api.calls("GET", "/2.0/users/me")) == 2


class TestWhomARefusalIsAbout:
    """A refused read of content is told apart (``BoxResponse.about_caller``): by Box's code, or, since one code stands for
    an item someone lost and for a token without the right scope alike, by asking for the same account's All Files."""

    ALICE = "u-alice"
    LOST = "access_denied_insufficient_permissions"

    async def source(self, api: FakeBoxApi, **options: Any) -> BoxDataSource:  # noqa: ANN401
        files_of_two(api)
        api.add_folder("d1", "Folder", self.ALICE)
        return await data_source(pool=4, service_account_id=SERVICE_ACCOUNT_ID, judge_refusals=True, **options)

    @staticmethod
    def paths(api: FakeBoxApi) -> list[str]:
        return [r.path for r in api.requests if r.path not in ("/oauth2/token", "/2.0/users/me")]

    @pytest.mark.parametrize("status", [400, 403])
    @pytest.mark.parametrize("code", sorted(CALLER_REFUSALS))
    async def test_a_code_about_the_caller_says_so_with_no_more_calls(self, box_api, code, status) -> None:
        view = (await self.source(box_api)).for_user(self.ALICE)
        box_api.fail("GET", "/2.0/files/f1", status, code=code)

        answer = await view.files_get_file_by_id("f1")

        assert (answer.status, answer.code, answer.about_caller) == (status, code, True)
        assert self.paths(box_api) == ["/2.0/files/f1"]

    async def test_a_429_with_such_a_code_is_only_a_429(self, box_api) -> None:
        view = (await self.source(box_api)).for_user(self.ALICE)
        box_api.fail("GET", "/2.0/files/f1", 429, times=100, headers={"Retry-After": "1"}, code="rate_limit_exceeded")

        answer = await view.files_get_file_by_id("f1")

        assert (answer.status, answer.about_caller) == (429, False) and set(self.paths(box_api)) == {"/2.0/files/f1"}

    @pytest.mark.parametrize("read", ["file", "folder", "listing", "file's collaborators", "folder's collaborators"])
    @pytest.mark.parametrize("app_refused", [False, True], ids=["the item is lost", "the app is refused"])
    async def test_the_account_s_all_files_tell_the_ambiguous_code(self, box_api, read, app_refused) -> None:
        view = (await self.source(box_api)).for_user(self.ALICE)
        call, path = {
            "file": (lambda: view.files_get_file_by_id("f1"), "/2.0/files/f1"),
            "folder": (lambda: view.folders_get_folder_by_id("d1"), "/2.0/folders/d1"),
            "listing": (lambda: view.folders_get_folder_items("d1"), "/2.0/folders/d1/items"),
            "file's collaborators": (lambda: view.collaborations_get_file_collaborations("f1"), "/2.0/files/f1/collaborations"),
            "folder's collaborators": (
                lambda: view.collaborations_get_folder_collaborations("d1"), "/2.0/folders/d1/collaborations"),
        }[read]
        if app_refused:
            box_api.refuse_content(self.LOST)
        else:
            box_api.fail("GET", path, 403, code=self.LOST)

        answer = await call()

        assert (answer.success, answer.status, answer.code, answer.about_caller) == (False, 403, self.LOST, app_refused)
        assert self.paths(box_api) == [path, f"/2.0/folders/{ROOT_ID}"]
        assert {r.as_user for r in box_api.requests if r.path in (path, f"/2.0/folders/{ROOT_ID}")} == {self.ALICE}

    @pytest.mark.parametrize("path", [f"/2.0/folders/{ROOT_ID}", f"/2.0/folders/{ROOT_ID}/items"])
    async def test_an_account_refused_its_own_all_files_is_refused(self, box_api, path) -> None:
        view = (await self.source(box_api)).for_user(self.ALICE)
        box_api.fail("GET", path, 403, code=self.LOST)

        answer = await (view.folders_get_folder_items(ROOT_ID) if path.endswith("items") else view.folders_get_folder_by_id(ROOT_ID))

        assert answer.about_caller and self.paths(box_api) == [path]

    async def test_when_all_files_fail_too_nobody_knows(self, box_api) -> None:
        """The failure of the second read is the answer: it may pass, where the 403 would have settled the item."""
        view = (await self.source(box_api)).for_user(self.ALICE)
        box_api.fail("GET", "/2.0/files/f1", 403, times=2, code=self.LOST)
        box_api.fail("GET", f"/2.0/folders/{ROOT_ID}", 503, times=100, code="unavailable")
        failed = await view.files_get_file_by_id("f1")
        box_api.faults.pop()
        box_api.refuse_as_user.add(self.ALICE)
        shut_out = await view.files_get_file_by_id("f1")

        assert (failed.status, failed.code, failed.about_caller) == (503, "unavailable", False)
        assert (shut_out.status, shut_out.identity_unusable) == (401, True)

    async def test_the_question_comes_after_each_refusal_of_an_item(self, box_api) -> None:
        """An answer from before the refusal says nothing: Box may have begun to refuse the app since."""
        view = (await self.source(box_api)).for_user(self.ALICE)
        for n in (1, 3):
            box_api.fail("GET", f"/2.0/files/f{n}", 403, code=self.LOST)
        first = await view.files_get_file_by_id("f1")
        box_api.refuse_content(self.LOST)

        second = await view.files_get_file_by_id("f3")

        assert (first.about_caller, second.about_caller) == (False, True)

    async def test_one_answer_a_minute_serves_an_account_s_refused_collaborator_lists(self, box_api) -> None:
        clock = governor.default_clock()
        source = await self.source(box_api, governor=governor.RateGovernor(
            1e9, 1e9, max_concurrency=4, default_class=governor.CallClass.INCREMENTAL, clock=clock,
        ))
        alice, app = source.for_user(self.ALICE), source.for_user(None)
        for n in range(20):
            box_api.fail("GET", f"/2.0/files/f{n}/collaborations", 403, times=100, code=self.LOST)

        async def asked() -> int:
            before = len(box_api.requests)
            for n in range(20):
                view = alice if n % 2 else app
                assert not (await view.collaborations_get_file_collaborations(f"f{n}")).about_caller
            return [r.path for r in box_api.requests[before:]].count(f"/2.0/folders/{ROOT_ID}")

        assert [await asked(), await asked()] == [2, 0]                  # one for each account
        clock.now += ALL_FILES_ANSWERS_FOR
        assert await asked() == 2

    async def test_lists_that_are_the_app_s_own_are_not_judged(self, box_api) -> None:
        """Users, groups, their members and events: Box answers those to the app, and each has its own scope."""
        source = await self.source(box_api)
        for path in ("/2.0/users", "/2.0/groups", "/2.0/groups/g/memberships", "/2.0/events"):
            box_api.fail("GET", path, 403, code="insufficient_scope")

        answers = [await source.users_get_users(), await source.groups_get_groups(),
                   await source.groups_get_group_memberships("g"), await source.events_get_events()]

        assert [(a.status, a.about_caller) for a in answers] == [(403, False)] * 4

    async def test_a_data_source_not_asked_to_judge_makes_no_more_calls(self, box_api) -> None:
        files_of_two(box_api)
        view = (await data_source(pool=4, service_account_id=SERVICE_ACCOUNT_ID)).for_user(self.ALICE)
        for n, code in ((1, self.LOST), (3, "insufficient_scope")):
            box_api.fail("GET", f"/2.0/files/f{n}", 403, code=code)

        answers = [await view.files_get_file_by_id("f1"), await view.files_get_file_by_id("f3")]

        assert [a.about_caller for a in answers] == [False, False]
        assert self.paths(box_api) == ["/2.0/files/f1", "/2.0/files/f3"]


class TestRetryAfter:
    @pytest.mark.parametrize(("headers", "waited"), [
        ({"retry-after": "7"}, 7.0), ({"Retry-After": "7"}, 7.0), ({"RETRY-AFTER": "7"}, 7.0),
        ({}, None), ({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, None), ({"retry-after": "60"}, 60.0),
    ])
    async def test_box_s_retry_after_is_waited_out(self, box_api, sdk_sleeps, headers, waited) -> None:
        """Read from the error the SDK builds, in whatever case Box sends; without a number, the backoff."""
        box_api.add_file("f1", "a.txt", SERVICE_ACCOUNT_ID)
        source = await data_source(pool=2, governor=None)
        box_api.fail("GET", "/2.0/files/f1", 429, times=1, headers=headers)
        before = len(sdk_sleeps)

        assert (await source.files_get_file_by_id("f1")).success

        waits = sdk_sleeps[before:]
        assert waits == [waited] if waited is not None else (len(waits) == 1 and 0 < waits[0] < 10)

    @pytest.mark.parametrize("retry_after", ["61", "1e9"])
    async def test_a_retry_after_over_the_ceiling_is_handed_back(self, box_api, sdk_sleeps, retry_after) -> None:
        """A wait over 60 s is not waited out: one call, and the caller gets Box's 429 and its Retry-After."""
        box_api.add_file("f1", "a.txt", SERVICE_ACCOUNT_ID)
        source = await data_source(pool=2, governor=None)
        box_api.fail("GET", "/2.0/files/f1", 429, times=1, headers={"retry-after": retry_after})
        before = len(sdk_sleeps)

        answer = await source.files_get_file_by_id("f1")

        assert (answer.success, answer.status, answer.retry_after) == (False, 429, float(retry_after))
        assert len(box_api.calls("GET", "/2.0/files/f1")) == 1 and sdk_sleeps[before:] == []

    @pytest.mark.parametrize("status", [429, 503])
    @pytest.mark.parametrize("retry_after", ["nan", "inf", "-inf", "1e400", "-1", "soon"])
    async def test_a_retry_after_that_is_no_wait_gets_the_backoff_and_holds_up_nothing(
        self, box_api, monkeypatch, status, retry_after
    ) -> None:
        """Not a finite, non-negative number of seconds: the default pause (a 429) or the backoff (a 5xx) is waited
        instead, on the real event loop and the real clock. A nan once passed the 60 s ceiling, and waiting it out never
        ended and held back every other timer on the loop. The waits are scaled down to 0.1 s to fit the window."""
        waited: list[float] = []

        async def wait(clock: object, seconds: float, why: str) -> None:
            if why != "pace":
                waited.append(seconds)
            await REAL_SLEEP(clock, seconds, why)

        monkeypatch.setattr(governor, "_sleep", wait)
        monkeypatch.setattr(governor, "default_clock", governor.SystemClock)
        monkeypatch.setattr(governor, "DEFAULT_RETRY_AFTER", 0.1)
        monkeypatch.setattr(governor, "SERVER_BACKOFF", (0.1, 0.4, 1.6))
        box_api.add_file("f1", "a.txt", SERVICE_ACCOUNT_ID)
        source = await data_source(pool=2, governor=None)
        box_api.fail("GET", "/2.0/files/f1", status, times=1, headers={"Retry-After": retry_after})
        loop = asyncio.get_running_loop()
        # A full garbage collection of this process can hold the loop for about a second; keep it out of the window.
        gc.collect()
        gc.freeze()
        call = asyncio.create_task(source.files_get_file_by_id("f1"))
        late, started = [], loop.time()
        try:
            while not call.done() and loop.time() - started < 10:
                due = loop.time() + 0.02
                await asyncio.sleep(0.02)
                late.append(loop.time() - due)
            assert call.done(), f"still waiting after 10 s; Box asked {len(box_api.calls('GET', '/2.0/files/f1'))} time(s)"
        finally:
            gc.unfreeze()
            call.cancel()

        assert call.result().success
        # What is left of the 0.1 s pause or backoff when the call comes back for its turn, on the real clock.
        assert waited == [pytest.approx(0.1, abs=0.01)]
        assert len(box_api.calls("GET", "/2.0/files/f1")) == 2
        # Another task's 20 ms timer ran on time all along.
        # wall-clock-ok: a pause or backoff slept on the loop thread holds it for 0.1-1.6 s; 1 s is fifty timer periods
        assert late and max(late) < 1.0

    async def test_an_exhausted_429_keeps_status_and_retry_after(self, box_api, sdk_sleeps) -> None:
        box_api.add_file("f1", "a.txt", SERVICE_ACCOUNT_ID)
        source = await data_source(pool=2, governor=None)
        box_api.fail("GET", "/2.0/files/f1", 429, times=50, headers={"retry-after": "30"})

        answer = await source.files_get_file_by_id("f1")

        assert (answer.success, answer.status, answer.retry_after) == (False, 429, 30.0)
        assert len(box_api.calls("GET", "/2.0/files/f1")) == 5 and sdk_sleeps[-4:] == [30.0] * 4


def p95(samples: list[float]) -> float:
    return statistics.quantiles(samples, n=20)[-1]


class CountingPool(ThreadPoolExecutor):
    """The event loop's default thread pool, at asyncio's default size, counting the work it is given."""

    def __init__(self) -> None:
        super().__init__(max_workers=min(32, (os.cpu_count() or 1) + 4))
        self.given = 0

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self.given += 1
        return super().submit(fn, *args, **kwargs)


async def probe(stop: asyncio.Event, samples: list[float]) -> None:
    """What another connector's blocking call waits for on the event loop's default thread pool."""
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        started = time.perf_counter()
        await loop.run_in_executor(None, time.sleep, 0)
        samples.append(time.perf_counter() - started)
        await asyncio.sleep(0.1)


async def probe_for(seconds: float) -> list[float]:
    stop, samples = asyncio.Event(), []
    probing = asyncio.create_task(probe(stop, samples))
    await asyncio.sleep(seconds)
    stop.set()
    await probing
    return samples


# The throttled calls wake together each Retry-After, and scheduling them holds the event loop for a few tens of
# milliseconds (more on a busy CI runner). That is the loop's work, which pacing in front of Box spreads out. What
# must not happen is a probe waiting on the default pool, which took seconds while the SDK slept in its threads; a
# quarter of the Retry-After tells the two apart.
RETRY_AFTER_SECONDS = 1.0
LOOP_ALLOWANCE_SECONDS = RETRY_AFTER_SECONDS / 4


class TestThrottlingStaysInBoxsPool:
    @pytest.fixture(autouse=True)
    def sdk_sleeps(self) -> list[float]:
        """Waits are slept for real (the governor moves to the real clock before the storm): what is measured is
        whether a wait holds a thread."""
        return []

    @pytest.mark.timeout(300)
    async def test_box_throttling_does_not_block_default_executor(self, box_api, db, checkpoints) -> None:
        default_pool = CountingPool()
        asyncio.get_running_loop().set_default_executor(default_pool)
        owner_of = private_world(box_api, db, seed=5, requests=STREAMS + 2 * 700)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        files = [db.records[i] for i in sorted(owner_of) if i.startswith("f")]
        assert len(files) >= 540
        # The sync above ran on the test clock; the storm runs on the real one, with Box's pauses really waited.
        connector.governor.clock = governor.SystemClock()
        baseline = await probe_for(2.0)

        box_api.throttle(3.0, retry_after=str(int(RETRY_AFTER_SECONDS)))
        storm_at, storm_start, given = time.monotonic(), len(box_api.requests), default_pool.given
        stop, during = asyncio.Event(), []
        probing = asyncio.create_task(probe(stop, during))
        opens = [connector.stream_record(record) for record in files[:40]]
        results = await asyncio.wait_for(
            # A reindex of 100: the governor paces Box at its rate now, owner by owner, so 500 took minutes.
            asyncio.gather(*opens, connector.reindex_records(files[40:140]), return_exceptions=True), timeout=240,
        )
        stop.set()
        await probing

        # Before any call could wait out its first Retry-After, the calls Box was asked: the storm caught some, and no
        # more than the governor lets be at Box at once (without that bound all 540 would go and each sleep).
        in_flight = {r.path for r in box_api.requests[storm_start:] if r.at - storm_at < 0.9 and r.path != "/oauth2/token"}
        print(f"baseline_p95={p95(baseline):.6f}s storm_p95={p95(during):.6f}s samples={len(baseline)}/{len(during)} "
              f"calls_in_flight={len(in_flight)} default_pool_tasks={default_pool.given - given}")
        assert 1 <= len(in_flight) <= connector.governor.max_concurrency + governor.INTERACTIVE_SLOTS
        assert len(during) >= 20
        # Nothing but the probe ran on the default pool while Box throttled.
        assert default_pool.given - given == len(during)
        assert p95(during) <= p95(baseline) * 1.10 + LOOP_ALLOWANCE_SECONDS, (p95(baseline), p95(during))
        # Every call waited out the storm and went through: the files opened and the reindex wrote all 100.
        assert not [r for r in results if isinstance(r, BaseException)]
        assert len(db.record_batches[-1]) == 100
