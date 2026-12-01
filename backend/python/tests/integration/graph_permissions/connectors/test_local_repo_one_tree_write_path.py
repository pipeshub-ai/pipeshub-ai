"""One repository browses as one tree, through the REAL Folder connector sync and the REAL processor on a live graph.

Runs on Neo4j and ArangoDB (the graph_permissions/connectors ``backend`` fixture). Three ways the graph gets its state:
  new      - a sync of today's connector (repository group access_only, top-level code file also in the root group)
  migrated - a sync as the connector wrote it before the change, then ``migrate_org`` (the one-time backfill)
Then, for both: the owner's hub listing from the App, from the root group and from the folder; a second user of the same
org who is an app member but has no grant sees nothing; the listing state / children order stamps are not stale (Neo4j);
the code graph still finds the repository group by its suffix.
The upgrade order matters: a sync that runs before the backfill flags the repository group itself and skips unchanged files, so the
backfill must list the top-level code files whether or not the group is already flagged (the last test).
"""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.local_folder import connector as folder_mod
from app.migrations.local_repo_browse_migration import migrate_org
from app.models.entities import AppUser

from ..processor_harness import build_processor
from ..write_path_support import ORG, _seed_app, _seed_user, _suffix

pytestmark = pytest.mark.integration


class _Point:
    def __init__(self) -> None:
        self.doc: dict = {}

    async def read_sync_point(self, key) -> dict:
        return dict(self.doc)

    async def update_sync_point(self, key, data, encrypt_fields=None) -> None:
        self.doc.update(data)


class _Rooted(folder_mod.FolderConnector):
    def _resolve_root(self, sync_cfg) -> Path:
        return Path(sync_cfg["root"]).resolve()


def _tree(root: Path) -> None:
    for rel, text in {
        ".git/HEAD": "ref: refs/heads/main\n", "setup.py": "print(1)\n", "README.md": "# hi\n",
        "pkg/a.py": "def a():\n    return 1\n", "pkg/notes.md": "notes\n", "pkg/sub/b.py": "x = 2\n",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


async def _sync(backend, tmp_path: Path, *, old: bool) -> tuple[str, str, str, object]:
    processor, producer = build_processor(backend.provider, ORG)
    connector_id = f"lr-{_suffix()}"
    await _seed_app(backend, connector_id, name="repo", app_type=Connectors.LOCAL_REPO.value, app_group="Local Storage")
    owner = await _seed_user(backend, f"owner-{_suffix()}@example.com")
    other = await _seed_user(backend, f"other-{_suffix()}@example.com")
    for key in (owner, other):   # the connector is created by a userId (the account id), not the graph key
        await backend.provider.batch_upsert_nodes([{"_key": key, "userId": f"uid-{key}"}], CollectionNames.USERS.value)
    root = tmp_path / f"r-{_suffix()}"
    _tree(root)
    cfg = MagicMock()
    cfg.get_config = AsyncMock(side_effect=lambda path, *a, **k: {"sync": {"root": str(root)}})
    c = _Rooted(logging.getLogger("local-repo-one-tree"), processor, MagicMock(), cfg, connector_id, "personal", f"uid-{owner}")
    c.record_sync_point = _Point()
    if old:
        # what the connector wrote before this change: the repository group is a browse row, no file is also in the root group
        real_groups, real_file = processor.on_new_record_groups, c._file_record

        async def groups(batch) -> object:
            for g, _ in batch:
                g.access_only = False
            return await real_groups(batch)

        def file_record(*a, **k) -> object:
            rec = real_file(*a, **k)
            if rec is not None:
                rec.shared_with_me_record_group_ids, rec.shared_groups_complete = [], False
            return rec

        processor.on_new_record_groups = groups
        c._file_record = file_record
    await c.run_sync()
    # the second user is a member of the same app (worst case for an over-admit: an app user with no grant)
    other_user = await backend.provider.get_document(other, CollectionNames.USERS.value)
    await processor.on_new_app_users([AppUser(app_name=Connectors.LOCAL_REPO, connector_id=connector_id, source_user_id=other,
                                              org_id=ORG, email=other_user["email"], full_name="Other", is_active=True)])
    return connector_id, owner, other, producer


async def _rows(provider, user: str, connector_id: str, start_id: str, start_type: str, *, flatten: bool = False) -> dict[str, str]:
    access = await provider.get_knowledge_hub_access_v3(user_key=user, org_id=ORG)
    page = await provider.get_knowledge_hub_connector_page_v3(
        app_id=connector_id, org_id=ORG, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"],
        grants_by_connector=access["by_connector"], limit=500, flatten=flatten, sort_field="name", sort_dir="ASC",
        include_total=True, start_id=start_id, start_type=start_type,
    )
    names = [r.get("name") for r in page["rows"]]
    assert len(names) == len(set(names)), f"a name listed twice: {names}"
    return {r.get("name"): r.get("nodeType") or r.get("type") for r in page["rows"]}


async def _groups(provider, connector_id: str) -> dict[str, dict]:
    rows = await provider.get_nodes_by_filters(CollectionNames.RECORD_GROUPS.value, {"connectorId": connector_id}) or []
    return {r["externalGroupId"]: r for r in rows}


async def _record(provider, connector_id: str, path: str) -> dict:
    return await provider.get_record_by_external_id(connector_id, folder_mod.external_id(path))


async def _check_one_tree(backend, connector_id: str, owner: str, other: str) -> None:
    p = backend.provider
    groups = await _groups(p, connector_id)
    root_g, repo_g = groups[f"folder:{connector_id}"], groups[f"folder:{connector_id}:.-code-repository"]
    assert repo_g.get("accessOnly") is True and not root_g.get("accessOnly")
    app_rows = await _rows(p, owner, connector_id, connector_id, "app")
    assert list(app_rows) == [root_g.get("groupName")], app_rows           # ONE group under the App
    in_root = await _rows(p, owner, connector_id, root_g.get("_key") or root_g.get("id"), "recordGroup")
    assert set(in_root) == {"pkg", "README.md", "setup.py"}, in_root      # the top-level code file is listed in the root group
    pkg = await _record(p, connector_id, "pkg")
    in_pkg = await _rows(p, owner, connector_id, pkg.id, "record")
    assert set(in_pkg) == {"a.py", "notes.md", "sub"}, in_pkg
    flat = await _rows(p, owner, connector_id, connector_id, "app", flatten=True)
    assert {"setup.py", "a.py", "b.py", "README.md", "notes.md"} <= set(flat), flat
    # a second app user with no grant sees nothing anywhere
    for start, kind in ((connector_id, "app"), (root_g.get("_key") or root_g.get("id"), "recordGroup"), (pkg.id, "record")):
        assert await _rows(p, other, connector_id, start, kind) == {}, (start, kind)
    assert await _rows(p, other, connector_id, connector_id, "app", flatten=True) == {}
    # the code graph still groups the repository's code: every code file is filed in the repository group
    for path in ("setup.py", "pkg/a.py", "pkg/sub/b.py"):
        rec = await _record(p, connector_id, path)
        assert rec.record_group_id == (repo_g.get("_key") or repo_g.get("id")), path
    # what the code-graph tools read a repository's files by (repos.py _readable / get_records_by_record_group, depth 0)
    in_repo = await p.get_records_by_record_group(record_group_id=repo_g.get("_key") or repo_g.get("id"), connector_id=connector_id,
                                                  org_id=ORG, depth=0, limit=100) or []
    assert {getattr(r, "record_name", None) for r in in_repo} >= {"setup.py", "a.py", "b.py"}, [getattr(r, "record_name", None) for r in in_repo]
    if backend.name == "neo4j":
        assert await p.count_stale_kh_listing_state() == 0
        assert await p.count_stale_kh_children_order() == 0


async def test_a_new_sync_browses_as_one_tree(backend, tmp_path) -> None:
    connector_id, owner, other, _ = await _sync(backend, tmp_path, old=False)
    await _check_one_tree(backend, connector_id, owner, other)


async def test_an_old_sync_after_the_backfill_browses_as_one_tree(backend, tmp_path) -> None:
    connector_id, owner, other, _ = await _sync(backend, tmp_path, old=True)
    p = backend.provider
    groups = await _groups(p, connector_id)
    assert groups[f"folder:{connector_id}:.-code-repository"].get("accessOnly") is not True   # premise: the old shape
    with pytest.raises(AssertionError, match="a name listed twice"):                       # premise: two same-named rows
        await _rows(p, owner, connector_id, connector_id, "app")
    published: list[dict] = []

    async def publish(events) -> None:
        published.extend(events)

    counts = await migrate_org(p, ORG, logging.getLogger("local-repo-one-tree"), publish=publish)
    assert counts["groups"] >= 1 and counts["listed"] >= 1, counts
    await _check_one_tree(backend, connector_id, owner, other)


async def _grant_root_only(backend, connector_id: str, user: str) -> str:
    """A READER grant on the connector's root group alone (never on the repository group)."""
    root = (await _groups(backend.provider, connector_id))[f"folder:{connector_id}"]
    root_key = root.get("_key") or root.get("id")
    await backend.provider.batch_create_edges([{
        "from_id": user, "from_collection": CollectionNames.USERS.value, "to_id": root_key,
        "to_collection": CollectionNames.RECORD_GROUPS.value, "type": "USER", "role": "READER",
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }], CollectionNames.PERMISSION.value)
    return root_key


async def _what_other_reads(backend, connector_id: str, other: str, root_key: str) -> tuple[set[str], set[str]]:
    p = backend.provider
    recs = {path: await _record(p, connector_id, path) for path in ("setup.py", "README.md", "pkg", "pkg/a.py")}
    found = await p.check_access(other, ORG, node_ids=[r.id for r in recs.values()])
    readable = {path for path, r in recs.items() if r.id in (found.node_ids - found.placeholder_ids)}
    listed = set(await _rows(p, other, connector_id, root_key, "recordGroup"))
    return readable, listed


@pytest.mark.parametrize("shape", ["new", "migrated"])
async def test_a_grant_on_the_root_group_alone_reads_no_code_file_it_did_not_read_before(backend, tmp_path, shape) -> None:
    """Over-admit probe: a user granted the root group but not the repository group. Before the change such a user read the
    root group's folders and non-code files, never a code file (code files inherit from the repository group). The top-level
    code file is now also a member of, and listed under, the root group: it must still not be readable or listed to that user."""
    old_cid, _, old_other, _ = await _sync(backend, tmp_path, old=True)
    old_root = await _grant_root_only(backend, old_cid, old_other)
    before = await _what_other_reads(backend, old_cid, old_other, old_root)
    assert "setup.py" not in before[0] and "pkg/a.py" not in before[0], before
    if shape == "migrated":
        async def publish(events) -> None:
            return None
        await migrate_org(backend.provider, ORG, logging.getLogger("local-repo-one-tree"), publish=publish)
        after = await _what_other_reads(backend, old_cid, old_other, old_root)
    else:
        cid, _, other, _ = await _sync(backend, tmp_path, old=False)
        root = await _grant_root_only(backend, cid, other)
        after = await _what_other_reads(backend, cid, other, root)
    assert "setup.py" not in after[0] and "setup.py" not in after[1], (before, after)
    assert after[0] <= before[0], (before, after)


async def test_the_listing_after_the_backfill_equals_the_walk(backend, tmp_path, monkeypatch) -> None:
    """Neo4j scope listing (labs): a connector stamped before the backfill must not be served stale after it. ArangoDB has no scope
    listing, so there the walk alone is checked (the same test on both stores: a skip would fail the conformance job)."""
    connector_id, owner, _, _ = await _sync(backend, tmp_path, old=True)
    if backend.name == "neo4j":
        from app.services.graph_db.neo4j import kh_scope

        await kh_scope.stamp(backend.provider.client, connector_id, logging.getLogger("local-repo-one-tree"))

    async def publish(events: list) -> None:
        return None
    await migrate_org(backend.provider, ORG, logging.getLogger("local-repo-one-tree"), publish=publish)
    got = {}
    for mode in ("on", "off") if backend.name == "neo4j" else ("off",):
        monkeypatch.setenv("KH_SCOPE_MODE", mode)
        got[mode] = await _rows(backend.provider, owner, connector_id, connector_id, "app", flatten=True)
    assert len({tuple(sorted(v.items())) for v in got.values()}) == 1, got
    # one group row (the root; _rows refuses a name listed twice, and both groups carry the same name), the top file listed
    walk = got["off"]
    assert "setup.py" in walk and list(walk.values()).count("recordGroup") == 1, walk


async def test_a_sync_that_runs_before_the_backfill_does_not_leave_the_top_file_unlisted(backend, tmp_path) -> None:
    """Upgrade race: the first sync after the upgrade marks the repository group access-only at its start and skips every
    unchanged file; the backfill (a background step at startup, behind longer migrations) then finds the group already flagged.
    The top-level code file must still end up listed under the root group."""
    processor, _ = build_processor(backend.provider, ORG)
    connector_id = f"lr-{_suffix()}"
    await _seed_app(backend, connector_id, name="repo", app_type=Connectors.LOCAL_REPO.value, app_group="Local Storage")
    owner = await _seed_user(backend, f"owner-{_suffix()}@example.com")
    other = await _seed_user(backend, f"other-{_suffix()}@example.com")
    for key in (owner, other):
        await backend.provider.batch_upsert_nodes([{"_key": key, "userId": f"uid-{key}"}], CollectionNames.USERS.value)
    root = tmp_path / f"r-{_suffix()}"
    _tree(root)
    cfg = MagicMock()
    cfg.get_config = AsyncMock(side_effect=lambda path, *a, **k: {"sync": {"root": str(root)}})
    point = _Point()

    def connector() -> _Rooted:
        c = _Rooted(logging.getLogger("local-repo-one-tree"), processor, MagicMock(), cfg, connector_id, "personal", f"uid-{owner}")
        c.record_sync_point = point
        return c

    # before the upgrade
    old = connector()
    real_groups, real_file = processor.on_new_record_groups, old._file_record

    async def groups(batch) -> object:
        for g, _ in batch:
            g.access_only = False
        return await real_groups(batch)

    def file_record(*a, **k) -> object:
        rec = real_file(*a, **k)
        if rec is not None:
            rec.shared_with_me_record_group_ids, rec.shared_groups_complete = [], False
        return rec
    processor.on_new_record_groups = groups
    old._file_record = file_record
    await old.run_sync()
    processor.on_new_record_groups = real_groups
    # after the upgrade: a scheduled sync first (nothing changed on disk), then the backfill
    await connector().run_sync()

    async def publish(events) -> None:
        return None
    await migrate_org(backend.provider, ORG, logging.getLogger("local-repo-one-tree"), publish=publish)
    await _check_one_tree(backend, connector_id, owner, other)
