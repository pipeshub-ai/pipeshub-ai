"""The world and the checks of the scoped code-path lookup, for every store's real-store test.

``repos`` repos of one code connector each hold ``src/main.py`` with ``function:main``, filed as a code host files them: a repo group named
``acme/repo<i>`` and, under it by its external id, a child group named "Code repository" that holds the record. One user owns every file.
``answers`` asks the neighbour tool the same question under every way a caller names a repo, so the old lookup's answers and the scoped one's
can be compared whole, the ambiguity report included.
"""
from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from app.agents.actions.code_graph import ops
from app.agents.actions.code_graph.neighbours import get_neighbour_impl
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.migrations.code_path_scope_migration import run_code_path_scope_backfill
from app.models.entities import CodeFileRecord, RecordGroup, RecordGroupType, RecordType
from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.parsers.code_parser import CodeFileParser
from app.services.graph_db.common.record_group_stamp import (
    GENERIC_RECORD_WRITERS as _GENERIC_RECORD_WRITERS,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PATH = "src/main.py"
SOURCE = b"def main():\n    return 1\n"


async def write_world(g: IGraphDBProvider, org_id: str, connector_id: str, repos: int) -> dict[str, Any]:
    """Write the repos (in the caller's org context) and return their ids: ``groups`` (repo, code) per repo, ``records``, ``user_id``."""
    run = uuid.uuid4().hex[:8]
    await g.batch_upsert_nodes([{"_key": org_id, "accountType": "enterprise", "isActive": True, "name": "path-scope"}], CollectionNames.ORGS.value)
    tops = [RecordGroup(org_id=org_id, name=f"acme/repo{i}", external_group_id=f"ext-{run}-{i}", group_type=RecordGroupType.REPOSITORY,
                        connector_name=Connectors.GITHUB, connector_id=connector_id) for i in range(repos)]
    codes = [RecordGroup(org_id=org_id, name="Code repository", external_group_id=f"ext-{run}-{i}-code", parent_external_group_id=top.external_group_id,
                         group_type=RecordGroupType.REPOSITORY, connector_name=Connectors.GITHUB, connector_id=connector_id) for i, top in enumerate(tops)]
    await g.batch_upsert_record_groups(tops + codes)
    records = [CodeFileRecord(org_id=org_id, record_name="main.py", record_type=RecordType.CODE_FILE, external_record_id=f"file-{run}-{i}", version=1,
                              origin=OriginTypes.CONNECTOR, connector_name=Connectors.GITHUB, connector_id=connector_id, record_group_id=code.id,
                              mime_type="text/x-python", extension="py", file_path=PATH, file_hash=uuid.uuid4().hex, language="python",
                              indexing_status=ProgressStatus.COMPLETED.value, commit_sha="c0ffee") for i, code in enumerate(codes)]
    await g.batch_upsert_records(records)
    container = CodeFileParser().parse_to_blocks(SOURCE, "main.py", PATH, "python")
    for rec, code in zip(records, codes, strict=True):
        await write_code_file_blocks_to_graph(graph_provider=g, context=BlockProjectionContext(
            org_id=org_id, record_id=rec.id, record_group_id=code.id, connector_id=connector_id, language="python", file_path=PATH), block_containers=container)
    user_id, user_key, now = f"user-{run}", f"u-{run}", get_epoch_timestamp_in_ms()
    await g.batch_upsert_nodes([{"id": user_key, "userId": user_id, "orgId": org_id, "email": f"{user_id}@example.com", "fullName": "Path Tester", "isActive": True,
                                 "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.USERS.value)
    await g.batch_upsert_nodes([{"id": connector_id, "orgId": org_id, "name": "GitHub", "type": "GitHub", "appGroup": "GitHub", "scope": "team", "isActive": True,
                                 "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.APPS.value)

    def edge(to_id: str, to_collection: str, **extra: object) -> dict:
        return {"from_id": user_key, "from_collection": CollectionNames.USERS.value, "to_id": to_id, "to_collection": to_collection,
                "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}
    await g.batch_create_edges([edge(r.id, CollectionNames.RECORDS.value, role="OWNER", type="USER") for r in records], collection=CollectionNames.PERMISSION.value)
    await g.batch_create_edges([edge(connector_id, CollectionNames.APPS.value, syncState="COMPLETED", lastSyncUpdate=now)],
                               collection=CollectionNames.USER_APP_RELATION.value)
    return {"groups": [(t.id, c.id) for t, c in zip(tops, codes, strict=True)], "records": [r.id for r in records], "record_objects": records,
            "user_id": user_id, "user_key": user_key}


async def _add_file(g: IGraphDBProvider, org_id: str, connector_id: str, world: dict[str, Any], repo: int, path: str, commit: str) -> None:
    """One more code file in repo ``repo`` of ``world``, owned by its user (in the caller's org context)."""
    rec = world["record_objects"][repo].model_copy(update={
        "id": str(uuid.uuid4()), "external_record_id": f"x-{uuid.uuid4().hex[:8]}", "file_path": path,
        "record_name": path.rsplit("/", 1)[-1], "file_hash": uuid.uuid4().hex, "commit_sha": commit})
    await g.batch_upsert_records([rec])
    container = CodeFileParser().parse_to_blocks(b"def job():\n    return 2\n", rec.record_name, path, "python")
    await write_code_file_blocks_to_graph(graph_provider=g, context=BlockProjectionContext(
        org_id=org_id, record_id=rec.id, record_group_id=world["groups"][repo][1], connector_id=connector_id, language="python",
        file_path=path), block_containers=container)
    now = get_epoch_timestamp_in_ms()
    await g.batch_create_edges([{"from_id": world["user_key"], "from_collection": CollectionNames.USERS.value, "to_id": rec.id,
                                 "to_collection": CollectionNames.RECORDS.value, "role": "OWNER", "type": "USER",
                                 "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.PERMISSION.value)


async def a_pinned_listing_keeps_to_its_repo(g: IGraphDBProvider, logger: Any, ctx: Any, new_org: Any = None) -> None:  # noqa: ANN401
    """A directory listing pinned to repo 0 of a connector that holds two answers exactly as it does where repo 1 does not exist,
    before and after the scope backfill: none of repo 1's paths, directories, commit or name (``src/main.py`` is in both), and
    the listed file keeps its language. ``ctx(org)`` binds the org as the store's tests do; ``new_org()`` names one where the store
    checks the id's form."""
    from app.agents.actions.code_graph.query import query_code_graph_impl
    other_commit = "feedface"
    worlds = []
    for repos in (2, 1):
        org, connector = new_org() if new_org else f"org-cpl-{uuid.uuid4().hex[:10]}", f"conn-cpl-{uuid.uuid4().hex[:8]}"
        with ctx(org):
            world = await write_world(g, org, connector, repos)
            if repos == 2:      # files and a directory only the other repo holds
                await _add_file(g, org, connector, world, 1, "ops/run.py", other_commit)
                await _add_file(g, org, connector, world, 1, "src/internal/rates.py", other_commit)
        worlds.append((org, connector, world))

    async def listing(org: str, connector: str, world: dict[str, Any], select: str) -> dict[str, Any]:
        with ctx(org):
            out = await query_code_graph_impl(graph_provider=g, org_id=org, user_id=world["user_id"], connector_id=connector,
                                              select=select, repo=world["groups"][0][1])
        out = json.loads(json.dumps(out, default=str))
        out.pop("connector_id", None)
        return out

    for phase in ("before-backfill", "after-backfill"):
        if phase == "after-backfill":
            await backfill(g, logger)
        ops._SCOPED_ORGS.clear()
        for select in ("src/", "ops/", "ops", "src/internal/"):
            got, want = await listing(*worlds[0], select), await listing(*worlds[1], select)
            text = json.dumps(got)
            assert got == want, (phase, select, got, want)
            assert not [t for t in (other_commit, "rates", "ops/run", "internal", "acme/repo1") if t in text and t not in select], (phase, select, got)
        src = await listing(*worlds[0], "src/")
        assert [(f["path"], f["language"]) for f in src["files"]] == [(PATH, "python")], (phase, src)


def repo_names(world: dict[str, Any]) -> list[str | None]:
    """Every way a caller names repo 3 (and none, and one that is not there): full name, bare name, another case, a trailing slash, the code group's id."""
    return ["acme/repo3", "repo3", "ACME/Repo3", "acme/repo3/", world["groups"][3][1], world["groups"][3][0], "nope", None]


async def answers(g: IGraphDBProvider, org_id: str, connector_id: str, world: dict[str, Any]) -> dict[str, Any]:
    """The neighbour tool's whole answer under each repo name (in the caller's org context)."""
    out = {}
    for repo in repo_names(world):
        try:
            out[str(repo)] = await get_neighbour_impl(graph_provider=g, connector_id=connector_id, org_id=org_id, user_id=world["user_id"], repo=repo,
                                                      file_path=PATH, qualified_name="function:main", direction="any", depth=1)
        except Exception as e:          # the ambiguity report is an error the caller shows
            out[str(repo)] = {"raised": type(e).__name__, "text": str(e)}
    return out


class RowCounter:
    """Counts the documents the tool reads by filter or by key (wraps the provider's two generic reads)."""

    def __init__(self, g: IGraphDBProvider) -> None:
        self.g, self.rows = g, 0
        self._filters, self._field_in = g.get_nodes_by_filters, g.get_nodes_by_field_in

    async def _by_filters(self, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        rows = await self._filters(*a, **k)
        self.rows += len(rows or [])
        return rows

    async def _by_field_in(self, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        rows = await self._field_in(*a, **k)
        self.rows += len(rows or [])
        return rows

    def install(self, monkeypatch: Any) -> None:  # noqa: ANN401
        monkeypatch.setattr(self.g, "get_nodes_by_filters", self._by_filters)
        monkeypatch.setattr(self.g, "get_nodes_by_field_in", self._by_field_in)


async def backfill(g: IGraphDBProvider, logger: Any, *, fresh: bool = True) -> int:  # noqa: ANN401
    """The start-up backfill, and forget what this process knew of the marker. ``fresh`` first removes the store-wide "settled" marker, as a
    store that still holds rows written before the scope is not settled; ``fresh=False`` is the next start of the same store."""
    from app.core.org_context import for_org, system
    from app.migrations import code_path_scope_migration as migration
    ops._SCOPED_ORGS.clear()
    if fresh:
        with system("code-path-scope-test"):
            orgs = [str(o.get("_key") or o.get("id")) for o in await g.get_all_orgs(active=False) or [] if o.get("_key") or o.get("id")]
        if orgs:
            with for_org(min(orgs), job="code-path-scope-test"):
                await g.remove_sync_point(migration.settled_key(), CollectionNames.SYNC_POINTS.value)
        for org in orgs:          # an org another test left skipped would keep this store out of a store-wide walk
            with for_org(org, job="code-path-scope-test"):
                await g.remove_sync_point(migration.skipped_key(org), CollectionNames.SYNC_POINTS.value)
    return await run_code_path_scope_backfill(g, logger)


async def records_at(g: IGraphDBProvider, org_id: str, connector_id: str, world: dict[str, Any], repo: str) -> list[str]:
    """The records the tools resolve ``PATH`` to in ``repo`` (in the caller's org context), as resolve_symbol asks."""
    from app.agents.actions.code_graph.ops import (
        RecordAccess,
        _choose_records,
        _records_for_path,
    )
    access = RecordAccess(g, org_id, world["user_id"])
    ids, _ = await _records_for_path(g, org_id, PATH, choose=lambda keys: _choose_records(
        g, org_id, keys, connector_id, file_path=PATH, repo=repo, access=access, ambiguous_ok=True), connector_id=connector_id, repo=repo)
    return sorted(ids)


async def early_zero_backfill(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any) -> None:  # noqa: ANN401
    """A batch that updates nothing while rows remain (writers filled what it picked) must not end the backfill: the runner asks the store
    whether any row is left, and marks the org only when none is. ``strip`` takes the fields off an org's rows, as before the scope existed."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    org, connector = _uuid.uuid4().hex[:24], f"conn-{_uuid.uuid4().hex[:6]}"
    with for_org(org, job="code-path-scope-test"):
        world = await write_world(g, org, connector, 3)
    await strip(org)
    real, calls = g.backfill_code_path_scope, {"n": 0}

    async def first_idle(limit: int = 5000, *, org_id: str | None = None, cursor: object = None) -> int:
        if org_id not in (None, org):
            return await real(limit=limit, org_id=org_id, cursor=cursor)
        calls["n"] += 1
        return 0 if calls["n"] == 1 else await real(limit=limit, org_id=org_id, cursor=cursor)
    monkeypatch.setattr(g, "backfill_code_path_scope", first_idle)
    await backfill(g, logger)
    with for_org(org, job="code-path-scope-test"):
        assert await migration.scope_ready(g, org)
        files = await g.get_nodes_by_field_in(CollectionNames.CODE_FILES.value, "_key", world["records"], raise_on_error=True)
    assert calls["n"] > 1 and all(f.get("connectorId") == connector for f in files), (calls, files)


async def external_org_is_not_walked(g: IGraphDBProvider, logger: Any, strip: Any) -> None:  # noqa: ANN401
    """An external organisation (an account or entity of an org, with ``parentOrgId``) is not a tenant: it is not marked, and its parent is."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    org, connector = _uuid.uuid4().hex[:24], f"conn-{_uuid.uuid4().hex[:6]}"
    external = _uuid.uuid4().hex[:24]
    with for_org(org, job="code-path-scope-test"):
        world = await write_world(g, org, connector, 2)
        await g.batch_upsert_nodes([{"_key": external, "accountType": "enterprise", "isActive": True, "name": "Acme Ltd", "isExternal": True,
                                     "parentOrgId": org}], CollectionNames.ORGS.value)
    await strip(org)
    await backfill(g, logger)
    with for_org(org, job="code-path-scope-test"):
        assert await migration.scope_ready(g, org)
        files = await g.get_nodes_by_field_in(CollectionNames.CODE_FILES.value, "_key", world["records"], raise_on_error=True)
    assert all(f.get("connectorId") == connector for f in files), files
    with for_org(external, job="code-path-scope-test"):          # PostgreSQL keeps a sync point in its own org's partition: look there
        for key in (migration.marker_key(external), migration.skipped_key(external)):
            assert not await g.get_sync_point(key, CollectionNames.SYNC_POINTS.value, raise_on_error=True)


class CallCounter:
    """Counts the backfill's two reads of the code files (each is a scan of them)."""

    def __init__(self, g: IGraphDBProvider, monkeypatch: Any) -> None:  # noqa: ANN401
        self.calls = 0
        self.store_wide = 0          # the calls that name no org: a walk of the whole store
        for name in ("backfill_code_path_scope", "code_path_scope_pending"):
            monkeypatch.setattr(g, name, self._wrap(getattr(g, name)))

    def _wrap(self, real: Any) -> Any:  # noqa: ANN401
        async def counted(*a: Any, **k: Any) -> Any:  # noqa: ANN401
            self.calls += 1
            self.store_wide += k.get("org_id") is None
            return await real(*a, **k)
        return counted


async def many_orgs_with_nothing_pending_cost_one_pass(g: IGraphDBProvider, logger: Any, monkeypatch: Any, orgs: int = 30) -> None:  # noqa: ANN401
    """With every code file scoped, the start-up backfill reads the code files once however many orgs there are (it read them once per org), marks
    the orgs, and the next start reads them not at all."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    await backfill(g, logger)          # settle whatever other tests left in the store
    ids = [_uuid.uuid4().hex[:24] for _ in range(orgs)]
    for org in ids:
        with for_org(org, job="code-path-scope-test"):
            await g.batch_upsert_nodes([{"_key": org, "accountType": "enterprise", "isActive": True, "name": "many"}], CollectionNames.ORGS.value)
    counter = CallCounter(g, monkeypatch)
    await backfill(g, logger)
    # Store-wide reads only: an org the shared store already holds skipped (an earlier scenario left rows nothing can fill) puts the new orgs on the per-org
    # path, which is exercised on its own (``many_orgs_beside_a_skipped_org_cost_no_store_wide_read``); here the walk of a settled-or-clean store reads twice at most.
    assert counter.store_wide <= 2, f"{counter.store_wide} store-wide reads of the code files for {orgs} orgs"
    for org in ids:
        with for_org(org, job="code-path-scope-test"):
            assert await migration.scope_ready(g, org)
    counter.store_wide = counter.calls = 0
    await backfill(g, logger, fresh=False)
    assert counter.store_wide == 0, counter.store_wide


async def many_orgs_beside_a_skipped_org_cost_no_store_wide_read(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any, orgs: int = 30,  # noqa: ANN401
                                                                 count_all: bool = False) -> None:
    """The shared store already holds a skipped org (an earlier scenario, or another run, left rows nothing can fill): the orgs created next are filled and
    marked on their own, so the start makes no store-wide read, whatever the skipped org's rows are. ``count_all`` asserts what the scenario asserted before
    (two reads in all), which a skipped org breaks."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    stuck, connector = _uuid.uuid4().hex[:24], f"conn-{_uuid.uuid4().hex[:6]}"
    with for_org(stuck, job="code-path-scope-test"):
        await write_world(g, stuck, connector, 1)
    await strip(stuck)
    real = g.code_path_scope_pending

    async def stuck_pending(*, org_id: str | None = None) -> bool:
        return True if org_id in (None, stuck) else await real(org_id=org_id)
    monkeypatch.setattr(g, "code_path_scope_pending", stuck_pending)
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    await backfill(g, logger)          # the stuck org is skipped, and the store cannot settle
    with for_org(stuck, job="code-path-scope-test"):
        assert await g.get_sync_point(migration.skipped_key(stuck), CollectionNames.SYNC_POINTS.value, raise_on_error=True)
    ids = [_uuid.uuid4().hex[:24] for _ in range(orgs)]
    for org in ids:
        with for_org(org, job="code-path-scope-test"):
            await g.batch_upsert_nodes([{"_key": org, "accountType": "enterprise", "isActive": True, "name": "beside"}], CollectionNames.ORGS.value)
    counter = CallCounter(g, monkeypatch)
    await backfill(g, logger, fresh=False)
    if count_all:
        assert counter.calls <= 2, f"{counter.calls} reads of the code files for {orgs} orgs"
    assert counter.store_wide == 0, f"{counter.store_wide} store-wide reads beside a skipped org"
    for org in ids:
        with for_org(org, job="code-path-scope-test"):
            assert await migration.scope_ready(g, org)
    # Leave the shared store as found.
    monkeypatch.setattr(g, "code_path_scope_pending", real)
    await backfill(g, logger)


async def several_orgs_are_filled_and_a_second_start_does_nothing(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any) -> None:  # noqa: ANN401
    """Code files of several orgs lack their scope: one run fills every one and marks every org; the next start reads the code files not at all."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    connector = f"conn-{_uuid.uuid4().hex[:6]}"
    worlds = {}
    for org in (_uuid.uuid4().hex[:24] for _ in range(4)):
        with for_org(org, job="code-path-scope-test"):
            worlds[org] = await write_world(g, org, connector, 3)
        await strip(org)
    assert await backfill(g, logger) >= 4 * 3
    for org, world in worlds.items():
        with for_org(org, job="code-path-scope-test"):
            assert await migration.scope_ready(g, org)
            files = await g.get_nodes_by_field_in(CollectionNames.CODE_FILES.value, "_key", world["records"], raise_on_error=True)
        assert {(f.get("connectorId"), f.get("recordGroupId")) for f in files} == {(connector, code) for _, code in world["groups"]}, files
    counter = CallCounter(g, monkeypatch)
    assert await backfill(g, logger, fresh=False) == 0
    assert counter.calls == 0, counter.calls


async def org_with_leftovers_does_not_block_another(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any) -> None:  # noqa: ANN401
    """An org whose rows stay pending (the backfill cannot fill them) stays unmarked, and another org is still filled and marked."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    (good, stuck), connector = (_uuid.uuid4().hex[:24] for _ in range(2)), f"conn-{_uuid.uuid4().hex[:6]}"
    for org in (good, stuck):
        with for_org(org, job="code-path-scope-test"):
            await write_world(g, org, connector, 1)
        await strip(org)
    real = g.code_path_scope_pending

    async def stuck_pending(*, org_id: str | None = None) -> bool:
        # Asked for every org at once, the stuck org's rows are among the answer.
        return True if org_id in (None, stuck) else await real(org_id=org_id)
    monkeypatch.setattr(g, "code_path_scope_pending", stuck_pending)
    monkeypatch.setattr(migration, "_IDLE_PASSES", 3)
    await backfill(g, logger)
    with for_org(good, job="code-path-scope-test"):
        assert await migration.scope_ready(g, good)
    with for_org(stuck, job="code-path-scope-test"):
        assert not await migration.scope_ready(g, stuck)
    # Leave the shared store as found: the rows were fillable (only the check was patched), so the next start fills and marks the stuck org too.
    monkeypatch.setattr(g, "code_path_scope_pending", real)
    await backfill(g, logger)
    with for_org(stuck, job="code-path-scope-test"):
        assert await migration.scope_ready(g, stuck)


async def keyed_walk_reads_each_code_file_once(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any) -> None:  # noqa: ANN401
    """Rows lacking the scope in two orgs are filled by pages that resume after the last key: every batch carries the cursor, the cursor only
    moves forward, and the batches are about rows / batch size (a walk from the start each time would read the filled rows again and again)."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    await backfill(g, logger)          # settle whatever other tests left in the store
    connector, worlds = f"conn-{_uuid.uuid4().hex[:6]}", {}
    for org, repos in ((_uuid.uuid4().hex[:24], 40), (_uuid.uuid4().hex[:24], 20)):
        with for_org(org, job="code-path-scope-test"):
            worlds[org] = await write_world(g, org, connector, repos)
        await strip(org)
    monkeypatch.setattr(migration, "_BATCH", 10)
    real, seen = g.backfill_code_path_scope, []

    async def spy(limit: int = 5000, *, org_id: str | None = None, cursor: Any = None) -> int:  # noqa: ANN401
        seen.append(cursor is not None and not cursor.exhausted)
        before = (cursor.org or "", cursor.after or "") if cursor is not None else None
        updated = await real(limit=limit, org_id=org_id, cursor=cursor)
        if cursor is not None and not cursor.exhausted:
            assert (cursor.org or "", cursor.after or "") > before, (before, cursor)          # forward only
        return updated
    monkeypatch.setattr(g, "backfill_code_path_scope", spy)
    assert await backfill(g, logger) >= 60
    assert all(w is not None for w in seen) and sum(seen) >= 6, seen          # 60 rows in pages of 10
    assert sum(seen) <= 6 + 3, seen
    for org, world in worlds.items():
        with for_org(org, job="code-path-scope-test"):
            assert await migration.scope_ready(g, org)
            files = await g.get_nodes_by_field_in(CollectionNames.CODE_FILES.value, "_key", world["records"], raise_on_error=True)
        assert all(f.get("connectorId") == connector for f in files)


async def unscoped_rows_after_the_settle_are_still_found(g: IGraphDBProvider, logger: Any, strip: Any) -> None:  # noqa: ANN401
    """After the store settled, a build that predates the scope writes code files without it (their records have it), into a marked org and into a
    new one. The scoped path lookup still finds them, in their own connector and repo only."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    marked_org, fresh_org = _uuid.uuid4().hex[:24], _uuid.uuid4().hex[:24]
    connectors = {org: f"conn-{_uuid.uuid4().hex[:6]}" for org in (marked_org, fresh_org)}          # a connector's app node belongs to one org
    with for_org(marked_org, job="code-path-scope-test"):
        await write_world(g, marked_org, connectors[marked_org], 1)
    await backfill(g, logger)
    assert await backfill(g, logger, fresh=False) == 0          # settled
    worlds = {}
    for org in (fresh_org, marked_org):
        with for_org(org, job="code-path-scope-test"):
            worlds[org] = await write_world(g, org, connectors[org], 4)
        await strip(org)          # as a build that predates the scope writes them
    await backfill(g, logger, fresh=False)
    for org, world in worlds.items():
        with for_org(org, job="code-path-scope-test"):
            assert await migration.scope_ready(g, org)
            # Named as a person names a repo ("acme/repo1", "repo2"): the groups have no repoKey in this setup (as a build that predates it writes them).
            found = {i: await records_at(g, org, connectors[org], world, name) for i, name in ((1, "acme/repo1"), (2, "repo2"))}
        assert found == {1: [world["records"][1]], 2: [world["records"][2]]}, (org, found)


# Every way the current build writes a code record into the graph; each must stamp the repoKey of the group it names. A record writer added to the
# provider without the stamp is a path the test below does not drive: add it here (and to the provider's stamp) or say why it writes no code record.
RECORD_WRITE_PATHS = ("batch_upsert_nodes", "batch_update_nodes", "update_node", "batch_upsert_records")
GENERIC_RECORD_WRITERS = _GENERIC_RECORD_WRITERS


async def generic_write(g: Any, how: str, record_id: str, doc: dict, group: str, connector: str) -> None:  # noqa: ANN401
    """Write a record's ``recordGroupId`` through one of the generic writers (they take a collection and a field map)."""
    import uuid as _uuid

    from app.services.graph_db.conditions import EQ, Cond
    fields = {"recordGroupId": group, "connectorId": connector}
    if how == "update_node_fields_if_match":
        await g.update_node_fields_if_match(record_id, "records", fields, {"recordType": "CODE_FILE"})
    elif how == "update_node_fields_if":
        await g.update_node_fields_if(record_id, "records", fields, [Cond("recordType", EQ, "CODE_FILE")])
    elif how == "update_nodes_fields_if_match":
        await g.update_nodes_fields_if_match("records", [(record_id, fields, {"recordType": "CODE_FILE"})])
    elif how == "update_node_if_match":
        await g.update_node_if_match(record_id, "records", {**doc, **fields}, "recordType", "CODE_FILE")
    elif how == "update_node_if_unchanged":
        await g.update_node_if_unchanged(record_id, "records", fields, doc, {"recordType": "CODE_FILE"})
    elif how == "compare_and_set_nodes":
        assert await g.compare_and_set_nodes("records", "recordType", [(record_id, fields, "CODE_FILE")]) == [record_id]
    elif how == "compare_and_set_record_fields":
        await g.batch_update_nodes([{"id": record_id, "contentRev": "rev-1"}], "records")
        await g.compare_and_set_record_fields([record_id], "rev-1", fields)
    elif how == "compare_and_set_nodes":
        await g.compare_and_set_nodes("records", "recordType", [(record_id, fields, "CODE_FILE")])
    else:          # a record of its own, into the group
        new = f"generic-{_uuid.uuid4().hex[:8]}"
        node = {**doc, "_key": new, "id": new, "externalRecordId": new, **fields}
        if how == "ensure_nodes":
            await g.ensure_nodes([node], "records")
        else:
            await g.create_node_if_absent(new, "records", node)


RECORD_WRITERS_THAT_WRITE_NO_CODE_RECORD_GROUP = {
    "upsert_record_under_parent": "Neo4j only; a knowledge-base move, stamped through the same helper",
    # The generic writers (record_group_stamp.GENERIC_RECORD_WRITERS) stamp at runtime and are driven by the generic stamp test; set_record_properties
    # goes through update_node_fields_if with p_<name> fields only.
    "set_record_properties": "writes p_<name> property fields only",
    # Fixed field sets that never include recordGroupId or connectorId.
    "claim_push_record": "push-claim fields only",
    "retag_push_record": "push-claim fields only",
    "write_attempt_start": "attempt and status fields only",
    "compare_and_set_indexing_status": "status fields only",
    "reset_indexing_status_for_connector": "status fields only",
    "records_accept_indexed_copy": "indexed-copy flags only",
    "update_queued_duplicates_status": "status fields only",
    "restore_records": "clears the trash flags; the group is not changed",
    "link_record_to_group": "an edge between a record and a group; the record's recordGroupId is not written",
}
# A method of the provider interface that writes Record nodes matches this; each must be a driven stamp path or have a reason above.
RECORD_WRITER_NAME = (
    r"(batch_)?upsert_records?(_under_parent)?|batch_update_nodes|batch_upsert_nodes|update_node(_if_match|_if_unchanged|_fields_if(_match)?)?|update_nodes_fields_if_match"
    r"|ensure_nodes|create_node_if_absent|restore_records|set_record_properties|claim_push_record|retag_push_record|write_attempt_start|link_record_to_group"
    r"|compare_and_set_(indexing_status|record_fields)|reset_indexing_status_for_connector|records_accept_indexed_copy|update_queued_duplicates_status"
)


async def new_build_write_stamps_the_repo_key_of_an_old_build_group(
    g: IGraphDBProvider, logger: Any, strip: Any, how: str = "batch_upsert_nodes", state: str = "unkeyed",  # noqa: ANN401
) -> None:
    """Groups an older build wrote lack their ``repoKey`` (``unkeyed``), the child keyed under an unkeyed parent (``keyed_child``), or hold the key of a name
    since renamed (``stale_key``). When the current build then writes a code record into one (after the store settled), the same write stamps the key of
    the group and of its parent, so a repo-by-name lookup finds the file: no later backfill is needed."""
    import uuid as _uuid

    from app.core.org_context import for_org
    org, connector = _uuid.uuid4().hex[:24], f"conn-{_uuid.uuid4().hex[:6]}"
    with for_org(org, job="code-path-scope-test"):
        world = await write_world(g, org, connector, 3)
    await backfill(g, logger)
    await strip(org)          # the groups as an older build wrote them: no repoKey (and the code files without their scope)
    top, code_group = world["groups"][1]
    with for_org(org, job="code-path-scope-test"):
        if state == "keyed_child":
            await g.batch_update_nodes([{"id": code_group, "repoKey": "code repository"}], "recordGroups")
        elif state == "stale_key":
            await g.batch_update_nodes([{"id": top, "repoKey": "oldname"}, {"id": code_group, "repoKey": "oldchild"}], "recordGroups")
        doc = await g.get_document(world["records"][1], "records")          # the current build writes the record again
        if how == "batch_update_nodes":
            await g.batch_update_nodes([{"id": world["records"][1], "connectorId": connector, "recordGroupId": code_group}], "records")
        elif how == "update_node":
            await g.update_node(world["records"][1], "records", {"connectorId": connector, "recordGroupId": code_group})
        elif how == "batch_upsert_records":
            await g.batch_upsert_records([world["record_objects"][1]])
        elif how in GENERIC_RECORD_WRITERS:
            await generic_write(g, how, world["records"][1], doc, code_group, connector)
        else:
            await g.batch_upsert_nodes([{**doc, "recordGroupId": code_group}], "records")
        found = {name: await records_at(g, org, connector, world, name) for name in ("acme/repo1", "repo1")}
        groups = {d["_key"]: d for d in await g.get_nodes_by_field_in("recordGroups", "_key", [top, code_group], raise_on_error=True)}
    if how not in ("ensure_nodes", "create_node_if_absent"):          # these create a record of their own: the file of the first record is not the point
        assert found == {"acme/repo1": [world["records"][1]], "repo1": [world["records"][1]]}, found
    assert (groups[top]["repoKey"], groups[code_group]["repoKey"]) == ("repo1", "code repository"), groups


async def marked_org_is_skipped(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any) -> None:  # noqa: ANN401
    """An org already marked is not asked for on its own at the next start (no per-org read of its code files), and an unmarked org next to it is
    filled and marked."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    (marked, unmarked), connector = (_uuid.uuid4().hex[:24] for _ in range(2)), f"conn-{_uuid.uuid4().hex[:6]}"
    for org in (marked, unmarked):
        with for_org(org, job="code-path-scope-test"):
            await write_world(g, org, connector, 2)
        await strip(org)
    with for_org(marked, job="code-path-scope-test"):
        await g.upsert_sync_point(migration.marker_key(marked), {"orgId": marked, "done": True}, CollectionNames.SYNC_POINTS.value)
    real, asked = g.backfill_code_path_scope, []

    async def counting(limit: int = 5000, *, org_id: str | None = None, cursor: Any = None) -> int:  # noqa: ANN401
        asked.append(org_id)
        return await real(limit=limit, org_id=org_id, cursor=cursor)
    monkeypatch.setattr(g, "backfill_code_path_scope", counting)
    await backfill(g, logger)
    assert marked not in asked, asked
    for org in (marked, unmarked):
        with for_org(org, job="code-path-scope-test"):
            assert await migration.scope_ready(g, org)


async def stamp_leaves_another_orgs_group_alone(g: IGraphDBProvider, logger: Any, strip: Any) -> None:  # noqa: ANN401
    """A group of another org that shares the connector id and the external group id of a parent (ids are not unique across orgs) is not stamped
    when a code record of this org is written."""
    import uuid as _uuid

    from app.core.org_context import for_org
    org, other, connector = _uuid.uuid4().hex[:24], _uuid.uuid4().hex[:24], f"conn-{_uuid.uuid4().hex[:6]}"
    with for_org(org, job="code-path-scope-test"):
        world = await write_world(g, org, connector, 2)
        top, code_group = world["groups"][1]
        parent_external = (await g.get_document(top, "recordGroups"))["externalGroupId"]
    await backfill(g, logger)
    await strip(org)
    foreign = f"foreign-{_uuid.uuid4().hex[:8]}"
    with for_org(other, job="code-path-scope-test"):
        await g.batch_upsert_nodes([{"_key": other, "accountType": "enterprise", "isActive": True, "name": "other"}], CollectionNames.ORGS.value)
        await g.batch_upsert_nodes([{"id": foreign, "orgId": other, "groupName": "Someone Else/Repo", "externalGroupId": parent_external, "connectorId": connector,
                                     "groupType": "REPOSITORY", "connectorName": "GITHUB", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], "recordGroups")
    with for_org(org, job="code-path-scope-test"):
        doc = await g.get_document(world["records"][1], "records")
        await g.batch_upsert_nodes([{**doc, "recordGroupId": code_group}], "records")
    with for_org(other, job="code-path-scope-test"):
        after = await g.get_document(foreign, "recordGroups")
    assert after is None or not after.get("repoKey"), after


async def per_org_fill_resumes_by_key(g: IGraphDBProvider, logger: Any, monkeypatch: Any, strip: Any) -> None:  # noqa: ANN401
    """While an org is skipped the store is not walked; a new org's rows are filled on its own, by key pages that only move forward (a batch that restarts
    from the first row reads the filled ones again and again)."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    stuck, fresh = _uuid.uuid4().hex[:24], _uuid.uuid4().hex[:24]
    connector = f"conn-{_uuid.uuid4().hex[:6]}"
    with for_org(stuck, job="code-path-scope-test"):
        await write_world(g, stuck, connector, 1)
    await strip(stuck)
    real_pending = g.code_path_scope_pending

    async def stuck_pending(*, org_id: str | None = None) -> bool:
        return True if org_id in (None, stuck) else await real_pending(org_id=org_id)
    monkeypatch.setattr(g, "code_path_scope_pending", stuck_pending)
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    await backfill(g, logger)          # the stuck org ends up skipped
    with for_org(stuck, job="code-path-scope-test"):
        assert await g.get_sync_point(migration.skipped_key(stuck), CollectionNames.SYNC_POINTS.value, raise_on_error=True)
    with for_org(fresh, job="code-path-scope-test"):
        world = await write_world(g, fresh, connector + "b", 40)
    await strip(fresh)
    monkeypatch.setattr(migration, "_BATCH", 10)
    real, seen = g.backfill_code_path_scope, []

    async def spy(limit: int = 5000, *, org_id: str | None = None, cursor: Any = None) -> int:  # noqa: ANN401
        seen.append((org_id, cursor is not None))
        before = (cursor.org or "", cursor.after or "") if cursor is not None else None
        updated = await real(limit=limit, org_id=org_id, cursor=cursor)
        if cursor is not None and not cursor.exhausted:
            assert (cursor.org or "", cursor.after or "") > before, (before, cursor)          # forward only
        return updated
    monkeypatch.setattr(g, "backfill_code_path_scope", spy)
    await backfill(g, logger, fresh=False)
    assert seen and all(org is not None and keyed for org, keyed in seen), seen          # no store-wide call, every batch keyed
    assert sum(1 for org, _ in seen if org == fresh) <= (40 + 80) // 10 + 6, seen          # 40 code files and 80 groups, in pages of 10
    with for_org(fresh, job="code-path-scope-test"):
        assert await migration.scope_ready(g, fresh)
        files = await g.get_nodes_by_field_in(CollectionNames.CODE_FILES.value, "_key", world["records"], raise_on_error=True)
    assert all(f.get("connectorId") == connector + "b" for f in files)
    # Leave the shared store as found: the stuck org's rows were fillable (only the check was patched).
    monkeypatch.setattr(g, "code_path_scope_pending", real_pending)
    monkeypatch.setattr(g, "backfill_code_path_scope", real)
    await backfill(g, logger)


async def stamp_clears_the_skipped_record(g: IGraphDBProvider, logger: Any, strip: Any) -> None:  # noqa: ANN401
    """The current build writes a code record into an old-build group of an org the backfill skipped: the stamp writes a key there, so the org's wait is
    over (retryAt 0) and it stays skipped: the next start tries it on its own, with no walk of the store."""
    import uuid as _uuid

    from app.core.org_context import for_org
    from app.migrations import code_path_scope_migration as migration
    org, connector = _uuid.uuid4().hex[:24], f"conn-{_uuid.uuid4().hex[:6]}"
    with for_org(org, job="code-path-scope-test"):
        world = await write_world(g, org, connector, 2)
    await backfill(g, logger)
    await strip(org)
    with for_org(org, job="code-path-scope-test"):
        await g.upsert_sync_point(migration.skipped_key(org), {"orgId": org, "done": False, "attempts": 5, "retryAt": 10**15}, CollectionNames.SYNC_POINTS.value)
        doc = await g.get_document(world["records"][1], "records")
        await g.batch_upsert_nodes([{**doc, "recordGroupId": world["groups"][1][1]}], "records")
        left = await g.get_sync_point(migration.skipped_key(org), CollectionNames.SYNC_POINTS.value, raise_on_error=True)
    assert left and left.get("retryAt") == 0 and left.get("attempts") == 5, left          # due, and still skipped (not deleted)
