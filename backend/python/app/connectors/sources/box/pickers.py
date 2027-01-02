"""The options the Box folder and owner filters offer (``BoxConnector.get_filter_options``).

**Owners** are the enterprise's managed users, listed from Box (``filter_term`` matches the start of a name or login),
so the picker offers who is in Box now, before the first sync too.

**Folders**, in order:

1. What was typed names one folder: its ID, its link (``app.box.com/folder/<ID>``) or ``<owner login>:/<path>``. The
   ID is read as its owner (the one a synced record names, else the one a walk met: an excluded folder has no record),
   then as the admin who set up the connector, then as the app's service account; the path is walked from the owner's
   All Files as that owner. It answers that folder alone, or nothing when no read finds it.
   Search lags new folders, so this is how a folder made a minute ago is picked.
2. Nothing typed: the folders at the top of every active user's All Files, read as each user the way the sync reads
   Box (the connector's admin first, at most 50 users), so the picker opens on the whole enterprise.
3. Otherwise Box search, folders only: the enterprise's content when the app may search it and Box shows matches;
   else the same search as every active user (as in 2), merged. Box often answers an app that is not an admin
   nothing at all, so this is what finds another user's folder by name.

Every option is labelled with the folder's path and its owner's login, e.g. ``Finance / 2026 — ann@acme.com``, and
its value is the folder ID, which is what the filter matches. The owner Box names for each folder offered by a listing
or a search is kept (``BoxConnector.remember_browsed_owners``), so a sync reads a chosen folder it has not stored as
that owner alone. Each call is INTERACTIVE for the governor: a picker
waits on it, and it never spends the monthly bulk cap. A Box failure that is not "not there" raises
``PickerCallFailed``, which the filter options route answers with Box's status.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.connectors.core.registry.filters import FilterOption, FilterOptionsResponse
from app.connectors.sources.box.governor import CallClass, call_class
from app.connectors.sources.box.scope import ROOT_ID, box_folder_id
from app.connectors.sources.box.trash import in_trash, is_gone
from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable

    from app.connectors.sources.box.connector import BoxConnector
    from app.sources.client.box.box import BoxResponse
    from app.sources.external.box.box import BoxDataSource

FOLDER_FIELDS = "id,type,name,path_collection,owned_by,item_status"
# ``ann@acme.com:/Finance/2026``: the login, then the path from that user's All Files.
_PATH_FORM = re.compile(r"\s*([^@\s:/]+@[^@\s:/]+)\s*:\s*(/.*)")
_MAX_PATH_DEPTH = 50
_LISTING_PAGE = 1000
_MAX_LISTING_PAGES = 20
_LABEL_READS_AT_ONCE = 4
ENTERPRISE_SCOPE = "enterprise_content"
USER_SCOPE = "user_content"
# Asked again this long after Box refused the app a search of the whole enterprise.
_SCOPE_RETRY_SECONDS = 3600.0
TYPE_MORE = "Type a folder name, or paste its ID or link."
NOT_FOUND = "No folder found for that ID, link or path, or the app cannot open it."
NOT_A_FOLDER_LINK = "Paste a Box folder link (app.box.com/folder/…) or a shared link (app.box.com/s/…)."
QUERY_REFUSED = "Box could not search for that text. Try other words."
PATH_CUT = "A folder on that path holds too many items to look through here. Type the folder's ID or link instead."
# Box answers a search at an offset of at most this many results.
_MAX_SEARCH_OFFSET = 10_000
SEARCH_CUT = "Box lists no more matches for this search. Type more of the folder's name, its ID or its link."
SCOPE_CHANGED = "Box changed where this search looks while it was paged. Search again to see the results from the start."
# A Box shared link: ``app.box.com/s/<hash>``, or a custom one, ``<company>.app.box.com/v/<name>``.
_SHARED_LINK = re.compile(r"\s*((?:https?://)?[^\s/]*box\.com/[sv]/[^\s/?#]+)\S*\s*", re.IGNORECASE)
_URL = re.compile(r"\s*(https?://|[^\s/]*box\.com/)", re.IGNORECASE)
# Box reads these words as search operators (only in capitals); a name typed with them means the words.
_OPERATORS = re.compile(r"\b(AND|OR|NOT)\b")
_USER_FIELDS = "id,name,login"
# Without the enterprise search, the folder picker reads Box as each active user in turn, a few at once, and pages on
# through every user with a cursor (which user, and how far into what Box answers them).
_READS_AT_ONCE = 8
# Users read for one page at most: a search that matches little stops here and hands back a cursor, so no request
# reads the whole enterprise; the browser asks again with it.
_READERS_PER_PAGE = 64
_USERS_PAGE = 1000
_SEARCH_PAGE = 200  # the most Box answers a search at once
# How long the list of the enterprise's users is reused between pages.
_DIRECTORY_SECONDS = 300.0


class PickerCallFailed(Exception):
    """A Box call a picker needs failed for a reason other than "not there". ``status`` and ``retry_after_seconds``
    are Box's, so the route answers what Box did (429, 502, ...)."""

    def __init__(self, response: BoxResponse) -> None:
        super().__init__("A Box call for filter options failed")
        self.status = response.status
        self.retry_after_seconds = response.retry_after


class _PathCut(Exception):
    """A folder on a typed path was not listed to its end: the folder may be there, so "no match" would be wrong."""


class _QueryRefused(Exception):
    """Box refused the search text itself (a 400 for the query), so no reader would be answered."""


def _not_found_message(text: str) -> str:
    """Why a typed ID, link or path offers nothing: not found, or a link to something that is not a Box folder."""
    if box_folder_id(text) is not None or _SHARED_LINK.fullmatch(text) or _PATH_FORM.fullmatch(text):
        return NOT_FOUND
    return NOT_A_FOLDER_LINK


def shared_link_of(text: str) -> str | None:
    """The shared link (``app.box.com/s/…``) the text is, with its scheme; None for other text."""
    found = _SHARED_LINK.fullmatch(text)
    if found is None:
        return None
    return found[1] if found[1].lower().startswith(("http://", "https://")) else f"https://{found[1]}"


def is_link(text: str) -> bool:
    return _URL.match(text) is not None


def _box_query(text: str) -> str:
    return _OPERATORS.sub(lambda m: m.group(1).lower(), text)


def folder_label(entry: dict[str, Any]) -> str:
    """``Finance / 2026 — ann@acme.com``: the folder's path under All Files, and its owner's login."""
    above = ((entry.get("path_collection") or {}).get("entries")) or []
    names = [str(p.get("name") or "") for p in above if str(p.get("id")) != ROOT_ID]
    names.append(str(entry.get("name") or entry.get("id")))
    path = " / ".join(n for n in names if n)
    owner = (entry.get("owned_by") or {}).get("login")
    return f"{path} — {owner}" if owner else path


def folder_option(entry: dict[str, Any]) -> FilterOption | None:
    folder_id = str(entry.get("id") or "")
    if entry.get("type") != "folder" or box_folder_id(folder_id) != folder_id or is_gone(entry):
        return None
    return FilterOption(id=folder_id, label=folder_label(entry))


def _enterprise_search_refused(response: BoxResponse) -> bool:
    """Box's answer that the app may not search the whole enterprise: a 403, or a 400 that names the scope. Other 400s
    (an offset past what Box pages to, say) are about this request alone."""
    if response.status == 403:
        return True
    if response.status != 400:
        return False
    said = f"{response.code or ''} {response.message or ''} {response.error or ''}".lower()
    return "scope" in said or "enterprise" in said


class _Once:
    """An awaitable made on first use and shared by every later await (one graph read for a whole lookup)."""

    def __init__(self, make: Callable[[], Coroutine[Any, Any, str | None]]) -> None:
        self._make = make
        self._task: asyncio.Future[str | None] | None = None

    async def __call__(self) -> str | None:
        if self._task is None:
            # Request-scoped: one shared read inside this lookup, in the caller's org context.
            self._task = spawn_in_request(self._make())
        return await self._task


def _not_there(response: BoxResponse) -> bool:
    """Box's answer that this identity cannot see it (or cannot be acted as), as opposed to a failure."""
    return response.status in (403, 404) or response.identity_unusable


@dataclass(frozen=True)
class _Chunk:
    """What Box answered one reader: the folders, each with its position in the answer, how many items the answer
    held (folders and files), and whether Box has more for this reader after them."""

    entries: list[tuple[int, dict[str, Any]]]
    size: int
    more: bool


@dataclass(frozen=True)
class _Directory:
    readers: list[str]  # active managed users the app may act as, in a fixed order
    reader_set: frozenset[str]
    service_id: str
    read_at: float


def _owner_of(entry: dict[str, Any]) -> str:
    owned_by = entry.get("owned_by")
    return str(owned_by.get("id") or "") if isinstance(owned_by, dict) else ""


def _owned_here(entry: dict[str, Any], reader: str | None, directory: _Directory) -> bool:
    """Whether this reader offers the folder: its owner does, so each folder is offered once. The service account
    offers its own. A folder whose owner is no reader (someone outside the enterprise, or a user who is inactive or
    cannot be acted as) is offered by each reader who sees it, and the browser drops repeats."""
    owner = _owner_of(entry)
    if reader is None:
        return not owner or owner == directory.service_id
    return owner == reader or (owner not in directory.reader_set and owner != directory.service_id)


def _scan_mode(text: str) -> str:
    """Ties a cursor to what it pages, so a cursor from another search starts over instead of skipping."""
    return hashlib.sha256(f"folders:{text.casefold()}".encode()).hexdigest()[:12]


def _encode_cursor(mode: str, at: int, offset: int) -> str:
    raw = json.dumps({"m": mode, "a": at, "o": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str, mode: str) -> tuple[int, int]:
    """(reader, offset) the cursor names; (0, 0), the start, for one that is not ours or pages something else."""
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        at, offset = raw["a"], raw["o"]
        if raw.get("m") == mode and isinstance(at, int) and isinstance(offset, int) and at >= 0 and offset >= 0:
            return at, offset
    except (binascii.Error, ValueError, TypeError, KeyError):
        pass
    return 0, 0


def _encode_users_cursor(term: str, *, marker: str | None = None, offset: int = 0) -> str:
    raw = {"t": _scan_mode(f"users:{term}"), "m": marker, "o": offset}
    return base64.urlsafe_b64encode(json.dumps(raw, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_users_cursor(cursor: str | None, term: str) -> tuple[str | None, int]:
    """(Box marker, offset) a users cursor names; the start for none, or one that is not ours or pages another
    search."""
    if not cursor:
        return None, 0
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        marker, offset = raw.get("m"), raw.get("o")
        if (
            raw.get("t") == _scan_mode(f"users:{term}") and (marker is None or isinstance(marker, str))
            and isinstance(offset, int) and offset >= 0
        ):
            return marker, offset
    except (binascii.Error, ValueError, TypeError, AttributeError):
        pass
    return None, 0


def _scan_page(options: list[FilterOption], limit: int, cursor: str | None, *, searched: bool) -> FilterOptionsResponse:
    """A page of a scan. An empty listing (nothing typed) asks for a name, ID or link; an empty search has no message,
    so the picker shows that nothing matched."""
    return FilterOptionsResponse(
        success=True, options=options, page=1, limit=limit, has_more=cursor is not None, cursor=cursor,
        message=TYPE_MORE if not options and cursor is None and not searched else None,
    )


class BoxFilterPickers:
    def __init__(self, connector: BoxConnector) -> None:
        self.c = connector
        self._enterprise_refused_at: float | None = None
        self._directory_cache: _Directory | None = None

    @property
    def _ds(self) -> BoxDataSource:
        if self.c.data_source is None:
            raise RuntimeError("The Box connector is not initialized")
        return self.c.data_source

    async def owners(
        self, page: int, limit: int, search: str | None, cursor: str | None = None,
    ) -> FilterOptionsResponse:
        """The enterprise's managed users whose name or login starts with ``search``, read from Box now. The whole
        list pages by Box's marker, which has no 10,000 limit as offsets do. A search pages by offset: Box hands back
        the same marker forever when ``filter_term`` is set, and a search matches few users."""
        limit = max(1, min(limit, _USERS_PAGE))
        term = (search or "").strip()
        marker, offset = _decode_users_cursor(cursor, term)
        with call_class(CallClass.INTERACTIVE):
            if term:
                response = await self._ds.for_user(None).users_get_users(
                    limit=limit, offset=offset, user_type="managed", fields=_USER_FIELDS, filter_term=term,
                )
            else:
                response = await self._ds.for_user(None).users_get_users(
                    limit=limit, usemarker=True, marker=marker, user_type="managed", fields=_USER_FIELDS,
                )
        if not response.success:
            raise PickerCallFailed(response)
        found = self.c._to_dict(response.data)
        entries = [self.c._to_dict(e) for e in found.get("entries") or []]
        options = [FilterOption(id=str(e["id"]), label=_person(e)) for e in entries if e.get("id")]
        if term:
            total = found.get("total_count")
            after = offset + len(entries)
            more = bool(entries) and ((after < total) if isinstance(total, int) else len(entries) >= limit)
            following = _encode_users_cursor(term, offset=after) if more else None
        else:
            next_marker = found.get("next_marker") or None
            # Box names a next marker on the last page too; a short page is the last.
            more = len(entries) >= limit and next_marker is not None and next_marker != marker
            following = _encode_users_cursor(term, marker=next_marker) if more else None
        return FilterOptionsResponse(
            success=True, options=options, page=max(page, 1), limit=limit, has_more=following is not None,
            cursor=following,
        )

    async def folders(
        self, page: int, limit: int, search: str | None, cursor: str | None = None,
    ) -> FilterOptionsResponse:
        text = (search or "").strip()
        limit = max(1, min(limit, _SEARCH_PAGE))
        with call_class(CallClass.INTERACTIVE):
            try:
                if cursor:
                    return await self._scan(text, limit, cursor)
                typed = await self._typed(text)
                if typed is not None:
                    return FilterOptionsResponse(
                        success=True, options=typed, page=1, limit=limit, has_more=False,
                        message=None if typed else _not_found_message(text),
                    )
                if text:
                    found = await self._enterprise_search(text, max(page, 1), limit)
                    if found is not None:
                        return found
                return await self._scan(text, limit, None)
            except _QueryRefused:
                return FilterOptionsResponse(
                    success=True, options=[], page=1, limit=limit, has_more=False, message=QUERY_REFUSED,
                )
            except _PathCut:
                return FilterOptionsResponse(
                    success=True, options=[], page=1, limit=limit, has_more=False, message=PATH_CUT,
                )

    async def owner_labels(self, values: list[str]) -> list[FilterOption]:
        """Each saved owner (a Box user ID, or a login typed before the filter had a picker) that names a Box user
        today, labelled as Box names them now; the others are left out, so they show as not found."""
        labels = []
        with call_class(CallClass.INTERACTIVE):
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    continue
                entry = await self._box_user(value.strip())
                if entry is not None:
                    labels.append(FilterOption(id=value, label=_person(entry)))
        return labels

    async def _box_user(self, value: str) -> dict[str, Any] | None:
        if not value.isdigit():
            return await self._box_user_by_login(value)
        response = await self._ds.for_user(None).users_get_user_by_id(value, fields=_USER_FIELDS)
        if response.success:
            return self.c._to_dict(response.data)
        if _not_there(response):
            return None
        raise PickerCallFailed(response)

    async def _box_user_by_login(self, login: str) -> dict[str, Any] | None:
        wanted = login.strip().lower()
        if not wanted:
            return None
        response = await self._ds.for_user(None).users_get_users(
            limit=20, user_type="managed", fields=_USER_FIELDS, filter_term=wanted,
        )
        if not response.success:
            raise PickerCallFailed(response)
        entries = [self.c._to_dict(e) for e in self.c._to_dict(response.data).get("entries") or []]
        return next((e for e in entries if str(e.get("login") or "").strip().lower() == wanted), None)

    async def folder_labels(self, values: list[str]) -> list[FilterOption]:
        """Each saved folder value (ID or link) that still names a folder, labelled with its path today: a renamed or
        moved folder keeps its ID, so its label follows it."""
        gate = asyncio.Semaphore(_LABEL_READS_AT_ONCE)

        with call_class(CallClass.INTERACTIVE):
            met = await self.c.folder_filter_owners(fresh=True)
            admin = _Once(self._admin_box_id)

            async def label(value: str) -> FilterOption | None:
                folder_id = box_folder_id(value)
                if folder_id is None:
                    return None
                async with gate:
                    entry = await self._read_by_id(folder_id, met, admin)
                option = folder_option(entry) if entry else None
                return FilterOption(id=value, label=option.label) if option else None

            found = await asyncio.gather(*(label(v) for v in values))
        return [option for option in found if option is not None]

    # ---- one folder, named by what was typed ------------------------------------------------------------------

    async def _typed(self, text: str) -> list[FilterOption] | None:
        """The folder the text names, as the only option ([] when no read finds it); None for other text, and for a
        bare number no folder has as its ID, which may be a name ("2026")."""
        folder_id = box_folder_id(text)
        shared = shared_link_of(text)
        if folder_id is not None:
            met = await self.c.folder_filter_owners(fresh=True)
            entry = await self._read_by_id(folder_id, met, _Once(self._admin_box_id))
            if entry is None and folder_id == text:
                return None
        elif shared is not None:
            entry = await self._read_shared_link(shared)
        elif is_link(text):
            return []  # a link to something else: its words are not a folder's name
        else:
            path_form = _PATH_FORM.fullmatch(text)
            if path_form is None:
                return None
            entry = await self._read_by_path(path_form[1], path_form[2])
        option = folder_option(entry) if entry else None
        return [option] if option else []

    async def _read_by_id(
        self, folder_id: str, met: dict[str, str], admin: _Once,
    ) -> dict[str, Any] | None:
        """The folder as the first reader that sees it: its stored owner, the owner a walk met, the connector's admin,
        the service account, then every other active user (a few at once), as the picker's own listing reads Box. So
        a private folder of a user no sync has met yet (one picked from that user's listing, or its ID pasted) is
        found. None only when every one answers that it is not there (or Box says it is trashed)."""
        record = await self.c.data_entities_processor.get_record_by_external_id(
            self.c.connector_id, folder_id, raise_on_error=True,
        )
        tried: list[str | None] = []
        for candidate in (record.external_record_group_id if record is not None else None, met.get(folder_id), None):
            if candidate and candidate not in tried and self.c._may_act_as(candidate):
                tried.append(candidate)
                if (entry := await self._folder(self._ds.for_user(candidate), folder_id)) is not None:
                    return entry
        admin_id = await admin()
        if (
            admin_id and admin_id not in tried and self.c._may_act_as(admin_id)
            and (entry := await self._folder(self._ds.for_user(admin_id), folder_id)) is not None
        ):
            return entry
        if admin_id:
            tried.append(admin_id)
        if (entry := await self._folder(self._ds.for_user(None), folder_id)) is not None:
            return entry
        others = [r for r in (await self._directory()).readers if r not in tried]
        for start in range(0, len(others), _READS_AT_ONCE):
            batch = others[start:start + _READS_AT_ONCE]
            found = await asyncio.gather(*(self._folder(self._ds.for_user(r), folder_id) for r in batch))
            for reader, entry in zip(batch, found, strict=True):
                if entry is None:
                    continue
                if str((entry.get("owned_by") or {}).get("id") or "") == reader:
                    # Read as its owner: a sync that is to find it reads it as them too.
                    await self.c.remember_picked_owner(folder_id, reader)
                return entry
        return None

    async def _read_shared_link(self, link: str) -> dict[str, Any] | None:
        """The folder a shared link names, as the first reader Box answers for it: the service account (an open or
        company link), then each active user (a link for collaborators only), a few at once. None when no one can
        open it, or it names a file."""

        async def open_as(reader: str | None) -> dict[str, Any] | None:
            response = await self._ds.for_user(reader).shared_links_find_folder(link, fields=FOLDER_FIELDS)
            if response.success:
                return self.c._to_dict(response.data)
            if _not_there(response) or response.status == 400:
                return None
            raise PickerCallFailed(response)

        if (entry := await open_as(None)) is not None:
            return entry
        readers = (await self._directory()).readers
        for start in range(0, len(readers), _READS_AT_ONCE):
            found = await asyncio.gather(*(open_as(r) for r in readers[start:start + _READS_AT_ONCE]))
            if (entry := next((e for e in found if e is not None), None)) is not None:
                return entry
        return None

    async def _read_by_path(self, login: str, path: str) -> dict[str, Any] | None:
        names = [n.strip() for n in path.split("/") if n.strip()]
        if not names or len(names) > _MAX_PATH_DEPTH:
            return None
        owner_id = await self._box_id_of(login)
        if owner_id is None or not self.c._may_act_as(owner_id):
            return None
        view = self._ds.for_user(owner_id)
        folder_id: str | None = ROOT_ID
        for name in names:
            folder_id = await self._child_folder(view, folder_id, name, owner_id)
            if folder_id is None:
                return None
        entry = await self._folder(view, folder_id)
        if entry is not None and str((entry.get("owned_by") or {}).get("id") or "") == owner_id:
            # Read as its owner: a sync that is to find it reads it as them too.
            await self.c.remember_picked_owner(folder_id, owner_id)
        return entry

    async def _admin_box_id(self) -> str | None:
        """The Box account of the PipesHub user who set up the connector, found by login among the synced users."""
        creator = await self.c.data_entities_processor.get_app_creator_user(self.c.connector_id)
        return await self._box_id_of(creator.email) if creator is not None and creator.email else None

    async def _box_id_of(self, login: str) -> str | None:
        """The Box account with this login, asked of Box."""
        entry = await self._box_user_by_login(login)
        return str(entry["id"]) if entry and entry.get("id") else None

    async def _folder(self, view: BoxDataSource, folder_id: str) -> dict[str, Any] | None:
        """The folder (a trashed one too, which ``folder_option`` drops), or None when this identity cannot see it."""
        response = await view.folders_get_folder_by_id(folder_id, fields=FOLDER_FIELDS)
        if response.success:
            return self.c._to_dict(response.data)
        if response.status == 404 and await in_trash(view, folder_id, is_folder=True, to_dict=self.c._to_dict):
            return {"id": folder_id, "type": "folder", "item_status": "trashed"}
        if _not_there(response):
            return None
        raise PickerCallFailed(response)

    async def _child_folder(self, view: BoxDataSource, parent_id: str, name: str, owner_id: str) -> str | None:
        """The folder named ``name`` (as Box compares names, ignoring case) right under ``parent_id``. Where the owner
        keeps one of their own and also sees one shared with them under that name (in their All Files), their own;
        a folder shared with them is still found by the path they see it at, and its label names its owner. Raises
        ``_PathCut`` when the listing ends before its last page with no folder of the owner's own found."""
        wanted = name.casefold()
        shared: str | None = None
        marker = None
        for _ in range(_MAX_LISTING_PAGES):
            response = await view.folders_get_folder_items(
                parent_id, limit=_LISTING_PAGE, fields="id,type,name,owned_by", usemarker=True, marker=marker,
            )
            if not response.success:
                if _not_there(response):
                    return None
                raise PickerCallFailed(response)
            page = self.c._to_dict(response.data)
            for entry in page.get("entries") or []:
                if entry.get("type") == "folder" and str(entry.get("name") or "").casefold() == wanted:
                    if str((entry.get("owned_by") or {}).get("id") or "") == owner_id:
                        return str(entry.get("id"))
                    shared = shared or str(entry.get("id"))
            marker = page.get("next_marker")
            if not marker:
                return shared
        raise _PathCut

    # ---- search ------------------------------------------------------------------------------------------------

    async def _enterprise_search(self, text: str, page: int, limit: int) -> FilterOptionsResponse | None:
        """The enterprise's search, paged by offset, when the app may use it and Box shows it matches; None when it
        cannot answer (refused, or Box counted matches it would not show, or showed none), so the caller reads Box as
        each user instead. Box often answers an app that is not an admin nothing at all."""
        refused_at = self._enterprise_refused_at
        if refused_at is not None and (page > 1 or time.monotonic() - refused_at <= _SCOPE_RETRY_SECONDS):
            # A later page keeps to the scope the first one used: the user-by-user search pages by cursor.
            return None if page == 1 else _scope_changed(page, limit)
        offset = (page - 1) * limit
        if offset > _MAX_SEARCH_OFFSET:
            return FilterOptionsResponse(
                success=True, options=[], page=page, limit=limit, has_more=False, message=SEARCH_CUT,
            )
        response = await self._ds.for_user(None).search_search_for_content(
            query=_box_query(text), type="folder", scope=ENTERPRISE_SCOPE, limit=limit, offset=offset,
            fields=FOLDER_FIELDS,
        )
        if not response.success:
            if _enterprise_search_refused(response):
                self._enterprise_refused_at = time.monotonic()
                # Pages before came from the enterprise search: another scope at this offset would skip and repeat.
                return None if page == 1 else _scope_changed(page, limit)
            if response.status == 400:
                raise _QueryRefused
            raise PickerCallFailed(response)
        self._enterprise_refused_at = None
        found = self.c._to_dict(response.data)
        entries = found.get("entries") or []
        total = found.get("total_count")
        if not entries:
            if isinstance(total, int) and total > offset:
                self._enterprise_refused_at = time.monotonic()  # counted, not shown: the app cannot read them
            if page == 1:
                return None
            if isinstance(total, int) and total > offset:
                return _scope_changed(page, limit)
        offered = [(o, entry) for entry in map(self.c._to_dict, entries) if (o := folder_option(entry)) is not None]
        options = [o for o, _ in offered]
        await self._remember_owners((o.id, _owner_of(entry)) for o, entry in offered)
        has_more = (offset + len(entries) < total) if isinstance(total, int) else len(entries) >= limit
        has_more = bool(entries) and has_more
        if has_more and offset + limit > _MAX_SEARCH_OFFSET:
            # Box refuses the next page's offset: say so instead of offering it.
            return FilterOptionsResponse(
                success=True, options=options, page=page, limit=limit, has_more=False, message=SEARCH_CUT,
            )
        return FilterOptionsResponse(success=True, options=options, page=page, limit=limit, has_more=has_more)

    async def _scan(self, text: str, limit: int, cursor: str | None) -> FilterOptionsResponse:
        """One page of folders found by reading Box as each active user in turn (then as the service account), the
        way the sync reads Box: the folders at the top of their All Files with nothing typed, else their search.
        Each folder is offered once, by the reader who owns it (a shared folder sits in many users' All Files);
        one owned outside the enterprise is offered by every member who sees it, and the browser drops repeats.
        The cursor says where the next page starts; a page stops early after ``_READERS_PER_PAGE`` users, so it
        can be short, or empty with a cursor, and the browser asks again."""
        directory = await self._directory()
        readers: list[str | None] = [*directory.readers, None]
        mode = _scan_mode(text)
        at, offset = _decode_cursor(cursor, mode) if cursor else (0, 0)
        options: list[FilterOption] = []
        seen: set[str] = set()
        owners: dict[str, str] = {}
        read = 0
        while at < len(readers) and len(options) < limit and read < _READERS_PER_PAGE:
            batch = readers[at:at + _READS_AT_ONCE]
            chunks = await self._read_each(text, batch, offset)
            read += len(batch)
            for index, (reader, chunk) in enumerate(zip(batch, chunks, strict=True)):
                start = offset if index == 0 else 0
                for position, entry in chunk.entries:
                    if not _owned_here(entry, reader, directory):
                        continue
                    option = folder_option(entry)
                    if option is None or option.id in seen:
                        continue
                    if len(options) == limit:
                        await self._remember_owners(owners.items())
                        return _scan_page(options, limit, _encode_cursor(mode, at + index, start + position), searched=bool(text))
                    seen.add(option.id)
                    options.append(option)
                    if reader is not None and _owner_of(entry) == reader:
                        owners[option.id] = reader
                if chunk.more:
                    # This reader has more than one answer held: carry on with them, past the rest of the batch.
                    at, offset = at + index, start + chunk.size
                    break
            else:
                at, offset = at + len(batch), 0
        done = at >= len(readers)
        await self._remember_owners(owners.items())
        return _scan_page(options, limit, None if done else _encode_cursor(mode, at, offset), searched=bool(text))

    async def _remember_owners(self, offered: Iterable[tuple[str, str]]) -> None:
        """The owner of each folder offered, where Box named one the app may act as: a sync that does not find a chosen
        folder otherwise reads it as that owner alone (``BoxConnector.remember_browsed_owners``). Not the service account:
        no walk reads its own content, and kept as an owner, a sync would tell its folder as waiting for it to sign in to
        PipesHub, which it never does. None while Box does not say who the service account is: any owner may be it."""
        owners = {folder_id: owner for folder_id, owner in offered if owner and self.c._may_act_as(owner)}
        if not owners:
            return
        service_id = await self._ds.service_account_id()
        if not service_id:
            return
        await self.c.remember_browsed_owners({
            folder_id: owner for folder_id, owner in owners.items() if owner != service_id
        })

    async def _read_each(self, text: str, readers: list[str | None], first_offset: int) -> list[_Chunk]:
        gate = asyncio.Semaphore(_READS_AT_ONCE)

        async def one(index: int, reader: str | None) -> _Chunk:
            async with gate:
                return await self._read_as(text, reader, first_offset if index == 0 else 0)

        return list(await asyncio.gather(*(one(i, r) for i, r in enumerate(readers))))

    async def _read_as(self, text: str, reader: str | None, offset: int) -> _Chunk:
        """What Box answers this reader from ``offset``: the items at the top of their All Files, or their folder
        search. Each entry keeps its position from ``offset``, so a page can stop inside the answer."""
        view = self._ds.for_user(reader)
        if text:
            # Box refuses a search whose offset is not a multiple of its limit: ask from the page that holds
            # ``offset`` and drop what comes before it.
            base = offset - offset % _SEARCH_PAGE
            response = await view.search_search_for_content(
                query=_box_query(text), type="folder", scope=USER_SCOPE, limit=_SEARCH_PAGE, offset=base,
                fields=FOLDER_FIELDS,
            )
        else:
            base = offset
            response = await view.folders_get_folder_items(
                ROOT_ID, limit=_LISTING_PAGE, offset=offset, fields=FOLDER_FIELDS,
            )
        if not response.success:
            if _not_there(response):
                return _Chunk([], 0, more=False)
            if text and response.status == 400:
                raise _QueryRefused
            raise PickerCallFailed(response)
        found = self.c._to_dict(response.data)
        answered = [self.c._to_dict(e) for e in found.get("entries") or []]
        entries = answered[offset - base:]
        total = found.get("total_count")
        more = (base + len(answered) < total) if isinstance(total, int) else False
        if text and base + _SEARCH_PAGE > _MAX_SEARCH_OFFSET:
            more = False  # Box answers no search past this offset
        if not text and any(e.get("type") != "folder" for e in entries):
            more = False  # Box lists folders before files: past a file there is no folder left
        folders = [(i, e) for i, e in enumerate(entries) if e.get("type") == "folder"]
        return _Chunk(folders, len(entries), more=more and bool(answered))

    async def _directory(self) -> _Directory:
        """The enterprise's managed users (every page, by marker), kept a few minutes so that paging does not list
        them again for every page; and the app's service account."""
        cached = self._directory_cache
        if cached is not None and time.monotonic() - cached.read_at <= _DIRECTORY_SECONDS:
            return cached
        active: list[str] = []
        marker: str | None = None
        while True:
            response = await self._ds.for_user(None).users_get_users(
                limit=_USERS_PAGE, usemarker=True, marker=marker, user_type="managed", fields="id,status",
            )
            if not response.success:
                raise PickerCallFailed(response)
            found = self.c._to_dict(response.data)
            for entry in (self.c._to_dict(e) for e in found.get("entries") or []):
                user_id = str(entry.get("id") or "")
                if not user_id:
                    continue
                if str(entry.get("status") or "active").lower() == "active" and self.c._may_act_as(user_id):
                    active.append(user_id)
            following = found.get("next_marker") or None
            if not following or following == marker:
                break
            marker = following
        me = await self._ds.for_user(None).users_get_user_me()
        if not me.success:
            raise PickerCallFailed(me)
        service_id = str(self.c._to_dict(me.data).get("id") or "")
        readers = sorted(set(active), key=lambda u: (len(u), u))
        directory = _Directory(readers=readers, reader_set=frozenset(readers), service_id=service_id,
                               read_at=time.monotonic())
        self._directory_cache = directory
        return directory


def _person(entry: dict[str, Any]) -> str:
    name = str(entry.get("name") or "").strip()
    login = str(entry.get("login") or "").strip()
    if name and login and name.lower() != login.lower():
        return f"{name} ({login})"
    return login or name or str(entry.get("id") or "")


def _scope_changed(page: int, limit: int) -> FilterOptionsResponse:
    return FilterOptionsResponse(
        success=True, options=[], page=page, limit=limit, has_more=False, message=SCOPE_CHANGED,
    )
