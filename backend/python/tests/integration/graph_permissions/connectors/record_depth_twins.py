"""Hidden-existence twins in deep folder chains, written the way a connector sync writes them (``build_processor``).

A store reads a record's parents a bounded number of hierarchy hops up, hidden folders included. So in a deep chain,
folders a reader cannot read could push readable ones past that bound and change what the reader is told. Each world
is a drive holding ``report.pdf`` under a chain of folders. Cal reads the drive, every ``Shared-*`` folder and the
file; the ``Private-*`` folders are Ana's alone. Two twins hold the same readable folders, one with private folders
among them and one without: Cal must be told byte-identical things on every surface (record API ``path``, ``/search``,
the model's header and Location, Knowledge Hub breadcrumbs), and none of the private folders.

Shared by ``test_record_depth_twins.py`` (Neo4j, ArangoDB) and ``graph_db/postgres/test_record_depth_twins_pg.py``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.config.constants.arangodb import OriginTypes
from app.models.entities import (
    AppUser,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import PermissionType

from ..processor_harness import build_processor
from ..write_path_support import _seed_app, _suffix
from . import record_parent_twins as twins

#: (readable folders, positions of the private folders): readable folder ``i`` has a private folder right above it for
#: each ``i`` listed (the number of readable folders: right above the file). Total depths around the stores' read
#: bound of 20 hops. The file's own parent is readable in every case: a private parent right above the file is
#: ``DIRECT_PARENT``.
CASES = {
    "20-at-bound": (19, [18]),
    "21-hidden-near-file": (20, [19]),
    "21-hidden-in-middle": (18, [9, 9, 9]),
    "25-hidden-run": (10, [5] * 15),
    "40-hidden-top-and-middle": (5, [0] * 5 + [3] * 30),
    "30-more-readable-than-a-trail": (25, [12] * 5),
}
#: A private folder right above the file, at no depth: the file's parent is the last record of Cal's trail, so she is
#: told the readable folder above it in both twins.
DIRECT_PARENT = {"3-private-parent-of-the-file": (2, [2])}


def chain(readable: int, private_at: list[int]) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    for i in range(readable + 1):
        out += [(f"Private-{i}-{k}", False) for k in range(private_at.count(i))]
        if i < readable:
            out.append((f"Shared-{i:02d}", True))
    return out


async def build_deep_world(backend: Any, org_id: str, shape_name: str, folders: list[tuple[str, bool]]) -> twins.World:  # noqa: ANN401
    """A drive of ``shape_name`` with ``folders`` (top first, ``(name, Cal reads it)``) above ``report.pdf``. The
    library ``root`` of OneDrive and SharePoint is the top folder, readable by Cal. Roles: ``file``, ``root``, each
    folder by its name."""
    shape = twins.SHAPES[shape_name]
    provider = backend.provider
    processor, _ = build_processor(provider, org_id)
    connector_id = f"conn-{_suffix()}"
    await _seed_app(backend, connector_id, name=shape.app_group, app_type=shape.app_type, app_group=shape.app_group)
    emails = {p: f"{p}-{_suffix()}@acme.com" for p in ("ana", "cal")}
    w = twins.World(org_id=org_id, connector_id=connector_id, drive=f"drive-{_suffix()}")
    w.users = {p: await twins._user(provider, org_id, e) for p, e in emails.items()}
    await processor.on_new_app_users([
        AppUser(app_name=shape.connector, connector_id=connector_id, source_user_id=f"u-{p}", email=e, full_name=p, is_active=True)
        for p, e in emails.items()
    ])
    ana, cal = twins.grant(emails["ana"], PermissionType.OWNER), twins.grant(emails["cal"])
    await processor.on_new_record_groups([(RecordGroup(
        org_id=org_id, name="Ops Drive", external_group_id=w.drive, connector_name=shape.connector, connector_id=connector_id,
        group_type=RecordGroupType.DRIVE, inherit_permissions=False), [ana, cal])])

    def record(name: str, parent: FileRecord | None, names: list[str], *, folder: bool) -> FileRecord:
        rid = str(uuid.uuid4())
        return FileRecord(
            id=rid, org_id=org_id, record_name=name, record_type=RecordType.FILE,
            record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=w.drive,
            external_record_id=f"ext-{_suffix()}", version=0, origin=OriginTypes.CONNECTOR.value,
            connector_name=shape.connector, connector_id=connector_id, is_file=not folder,
            extension=None if folder else "pdf", mime_type="text/directory" if folder else "application/pdf",
            parent_external_record_id=parent.external_record_id if parent else None,
            parent_record_type=RecordType.FILE if parent else None,
            inherit_permissions=False, rewrite_permissions=True,
            path=shape.path(names, name, is_file=not folder), weburl=shape.link(names, name, rid),
        )

    batch: list[tuple[FileRecord, list]] = []
    names: list[str] = []
    parent: FileRecord | None = None
    if shape.has_root:
        parent = w.records["root"] = record(twins.ROOT, None, [], folder=True)
        batch.append((parent, [ana, cal]))
    for name, readable in folders:
        parent = w.records[name] = record(name, parent, names, folder=True)
        batch.append((parent, [ana, cal] if readable else [ana]))
        names = [*names, name]
    w.records["file"] = record(twins.FILE, parent, names, folder=False)
    batch.append((w.records["file"], [ana, cal]))
    await processor.on_new_records(batch)
    return w


async def breadcrumbs(provider: Any, w: twins.World, person: str) -> list:  # noqa: ANN401
    """The Knowledge Hub's breadcrumbs of the file, for the person."""
    return await provider.get_knowledge_hub_breadcrumbs(w.file.id, w.users[person][0], w.org_id)


async def cal_view(reader: Any, w: twins.World) -> dict[str, Any]:  # noqa: ANN401
    return {
        "record api": await twins.record_api(reader, w, "cal"),
        "search": await twins.search_api(reader, w, "cal"),
        "model": await twins.model_view(reader, w, "cal"),
        "breadcrumbs": await breadcrumbs(reader, w, "cal"),
    }


def private_told(w: twins.World, told: object) -> list[str]:
    text = json.dumps(told, default=str).lower()
    return sorted(role for role, rec in w.records.items() if role.startswith("Private-")
                  and any(mark.lower() in text for mark in (rec.record_name, rec.id, rec.external_record_id)))


async def case_depth_twins(writer: Any, reader: Any, org_id: str, shape: str, case: str) -> None:  # noqa: ANN401
    readable, private_at = {**CASES, **DIRECT_PARENT}[case]
    seen, leaks = [], {}
    for variant in ("without", "with"):
        w = await build_deep_world(writer, org_id, shape, chain(readable, private_at if variant == "with" else []))
        told = await cal_view(reader, w)
        leaks |= {f"{surface} ({variant})": found for surface, value in told.items() if (found := private_told(w, value))}
        seen.append({surface: w.neutral(value) for surface, value in told.items()})
    assert not leaks, f"Cal is told private folders: {leaks}"
    differ = [s for s in seen[0] if seen[0][s] != seen[1][s]]
    assert not differ, f"the twins differ on {differ}: {[(seen[0][s][:3000], seen[1][s][:3000]) for s in differ]}"


async def case_deep_chain_without_private_folders(writer: Any, reader: Any, org_id: str) -> None:  # noqa: ANN401
    """25 readable folders and nothing private: Cal's Location names the 20 readable folders nearest the file, after
    the app; the path, which would have to start at the top, is not answered from a cut trail; the breadcrumbs name
    every folder."""
    w = await build_deep_world(writer, org_id, "box", chain(25, []))
    told = await cal_view(reader, w)
    near = [f"Shared-{i:02d}" for i in range(5, 25)]
    location = told["model"]["location"] or ""
    assert all(name in location for name in near) and "Shared-04" not in location and "Ops Drive" not in location, location
    record = twins._record(told["record api"])
    assert (record.get("fileRecord") or {}).get("path") is None, record.get("fileRecord")
    crumbs = [c.get("name") for c in told["breadcrumbs"]]
    assert crumbs[-26:] == [*(f"Shared-{i:02d}" for i in range(25)), twins.FILE], crumbs
