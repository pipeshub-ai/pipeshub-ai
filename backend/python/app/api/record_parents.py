"""A record's parents, source path and source link, as far as the person reading it may see them.

A person may read a file without reading the folders above it (a file shared on its own). The stored record still
names those folders: its parent ids (``parentNodeId`` and the source's ``externalParentId``, the record group ids),
the file's source path, which holds the name of every folder above it, and for some sources the source link. What a
reader is told is a function of their own readable trail (Location: the world where no hidden node ever existed), so
it does not depend on a folder they cannot read, not even on whether one exists:

- the parent is the last record of the reader's trail, with its source id, for every reader; the record groups are
  answered when the reader may read them; every parent field is set (None when not answered), whatever the store
  keeps of a null;
- the source path is rebuilt from the reader's trail (its readable folders, the library ``root`` left out), for every
  reader, unless the source's access is never finer than its containers (``SOURCE_PATH_AS_STORED``) and the reader
  may open the record's containers (its record group and root group): an item can be shared without its folders on
  any source, and the stored path (which some readers open locally) is answered only to a reader of its container;
- the source link is kept only for a record whose app is of a source that keeps its link and whose stored source
  name is that app's (``keeps_source_link``), and that does not hide it (``hideWeburl``); every other record gives
  every reader its own page.

When the check cannot run, every parent goes and the path is withheld: names are lost, never shown unchecked.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.location import (
    resolve_ancestor_trails,
    shown_location,
)
from app.api.connection_limit import (
    _RECORD_PARENT_FIELDS,
    SOURCE_PATH_FIELDS,
)
from app.models.entities import (
    SOURCE_PATH_AS_STORED,
    app_source,
    app_type_of,
    hides_web_url,
    learn_app_types,
    record_page,
)
from app.modules.retrieval.selection_scope import resolve_user_key
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

def _record_id(doc: dict[str, Any]) -> str | None:
    rid = doc.get("id") or doc.get("_key")
    return str(rid) if rid else None


def _connector(doc: dict[str, Any]) -> str | None:
    name = doc.get("connectorName")
    return getattr(name, "value", name)


def _record_holders(value: object) -> Iterable[dict[str, Any]]:
    """Every record document (it names its app) under ``value``, outermost first."""
    if isinstance(value, dict):
        if "connectorId" in value and _record_id(value):
            yield value
            return
        for child in value.values():
            yield from _record_holders(child)
    elif isinstance(value, list):
        for child in value:
            yield from _record_holders(child)


def _set_paths(value: object, path: str | None) -> None:
    """Every source path under ``value`` (its own and its file's): ``path`` for the path, nothing for the others."""
    if isinstance(value, dict):
        for key in SOURCE_PATH_FIELDS:
            if isinstance(value.get(key), str):
                value[key] = path if key == "path" else None
        for child in value.values():
            _set_paths(child, path)
    elif isinstance(value, list):
        for child in value:
            _set_paths(child, path)


def _own_page(doc: dict[str, Any], rid: str) -> None:
    """The record's own page in place of a source link it hides or that may name folders, on the record and its file."""
    for holder in (doc, doc.get("fileRecord"), doc.get("mailRecord"), doc.get("ticketRecord")):
        if isinstance(holder, dict) and holder.get("webUrl"):
            holder["webUrl"] = record_page(rid)
    doc["hideWeburl"] = True


def _trail_path(trail: Sequence[dict[str, Any]]) -> str:
    """A source path from the reader's own trail: the names of the folders and groups above the record."""
    return "/" + "/".join(shown_location([seg for seg in trail if seg.get("type") != "app"]) or [])


def _answer(doc: dict[str, Any], answered: dict[str, Any]) -> None:
    """Every parent field on the record, the answered value or None: which keys a record has never follows the store."""
    for key, source_keys in _RECORD_PARENT_FIELDS.items():
        for field in (key, *source_keys):
            doc[field] = answered.get(field)


def _last_record(trail: Sequence[Mapping[str, Any]]) -> str | None:
    """The record the reader's trail ends at: the record's parent in the world where no hidden node existed."""
    return next((str(seg["id"]) for seg in reversed(trail) if seg.get("type") == "record" and seg.get("id")), None)


async def hide_record_parents_from_reader(
    graph_provider: IGraphDBProvider, org_id: str, user_id: str, payload: object,
    *, containers: Sequence[str] = (),
) -> None:
    """Apply the module's rule to every record document under ``payload``. ``containers`` names keys of ``payload``
    that hold an ``{id, name}`` above the record (a collection, a folder), answered only when the reader may read it.

    The parent (``parentNodeId`` with its source id ``externalParentId``) is the last record of the reader's own
    trail, so it is the same with or without a hidden folder above the record, for every reader; the record groups
    are answered when the reader may read them. Every parent field is set, None when not answered."""
    holder = payload if isinstance(payload, dict) else {}
    records = list(_record_holders(payload))
    await learn_app_types(graph_provider, [doc.get("connectorId") for doc in records])
    for doc in records:
        if hides_web_url(doc.get("hideWeburl"), _connector(doc), doc.get("connectorId")):
            _own_page(doc, _record_id(doc) or "")
    boxed = {key: holder[key].get("id") for key in containers if isinstance(holder.get(key), dict)}
    if not records and not boxed:
        return
    by_id = {rid: doc for doc in records if (rid := _record_id(doc))}
    failed: set[str] = set()
    cut: set[str] = set()
    try:
        user_key = await resolve_user_key(graph_provider, user_id, org_id)
        if not user_key:
            raise LookupError("no user")
        trails = await resolve_ancestor_trails(
            list(by_id), graph_provider=graph_provider, org_id=org_id, user_key=user_key,
            record_docs=by_id, failed_out=failed, cut_out=cut,
        ) if by_id else {}
        parents = {rid: parent for rid in by_id if rid not in failed and (parent := _last_record(trails.get(rid) or ()))}
        sources = {
            str(d.get("id") or d.get("_key")): d.get("externalRecordId")
            for d in (await graph_provider.get_records_by_record_ids(
                sorted(set(parents.values())), org_id, raise_on_error=True,
            ) if parents else [])
        }
        groups = {doc.get(k) for doc in records for k in ("recordGroupId", "rootRecordGroupId") if isinstance(doc.get(k), str) and doc[k]}
        asked = groups | {i for i in boxed.values() if i}
        readable = set((await graph_provider.check_access(user_key, org_id, node_ids=list(asked))).node_ids) if asked else set()
    except Exception as exc:
        log_failure(logger, "record.parents_check_failed", exc, include_error_text=False)
        for doc in records:
            _answer(doc, {})
            _set_paths(doc, None)
        for key in boxed:
            holder[key] = None
        return

    for key, node_id in boxed.items():
        if node_id not in readable:
            holder[key] = None
    for doc in records:      # every copy: a search answers the same record in two places
        rid = _record_id(doc) or ""
        parent = parents.get(rid)
        answered: dict[str, Any] = {"parentNodeId": parent, "externalParentId": sources.get(parent) if parent else None}
        if doc.get("recordGroupId") in readable:
            answered |= {"recordGroupId": doc["recordGroupId"], "externalGroupId": doc.get("externalGroupId")}
        if doc.get("rootRecordGroupId") in readable:
            answered["rootRecordGroupId"] = doc["rootRecordGroupId"]
        # Before _answer: it clears a denied group, which would then drop out of the container check.
        keeps_stored_path = _container_reader(doc, readable, failed=rid in failed)
        _answer(doc, answered)
        if _has_path(doc) and not keeps_stored_path:
            # shortcut: a trail that ran out of readable steps (``max_depth``) before the app answers no path, so a
            # partial trail never reads as a whole one; raise the bound if records nest more than 20 readable folders.
            _set_paths(doc, None if rid in failed or rid in cut else _trail_path(trails.get(rid) or ()))


def _container_reader(doc: dict[str, Any], readable: set[str], *, failed: bool) -> bool:
    """The reader may open every container the record sits in, on a source whose access is never finer than its
    containers: the stored path names nothing they cannot open. Decided by the record's stored groups alone, so a
    hidden folder changes nothing; a record naming no group, or whose app is not of its stored source, keeps nothing.

    shortcut: a folder-level grant inside a readable group is not checked, since these sources have none; a source that
    gains one leaves ``SOURCE_PATH_AS_STORED``."""
    name = _connector(doc)
    # The record's app decides, as for its link: a write can change the source name a record holds, never its app.
    if failed or name not in SOURCE_PATH_AS_STORED or name != app_source(app_type_of(doc.get("connectorId"))):
        return False
    groups = [doc[k] for k in ("recordGroupId", "rootRecordGroupId") if isinstance(doc.get(k), str) and doc[k]]
    return bool(groups) and all(g in readable for g in groups)


def _has_path(value: object) -> bool:
    if isinstance(value, dict):
        # An empty one counts: "" for an item at the top must read the same as one spelling a hidden folder.
        return any(isinstance(value.get(key), str) for key in SOURCE_PATH_FIELDS) or any(
            _has_path(child) for child in value.values()
        )
    if isinstance(value, list):
        return any(_has_path(child) for child in value)
    return False
