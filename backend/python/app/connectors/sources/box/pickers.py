"""The options the Box folder and owner filters offer (``BoxConnector.get_filter_options``).

**Owners** are the users this connector has synced, from the graph (``people_options``): no Box call.

**Folders**, in order:

1. What was typed names one folder: its ID, its link (``app.box.com/folder/<ID>``) or ``<owner login>:/<path>``. The
   ID is read as its owner (the one a synced record names, else the one a walk met: an excluded folder has no record),
   then as the admin who set up the connector, then as the app's service account; the path is walked from the owner's
   All Files as that owner. It answers that folder alone, or nothing when no read finds it.
   Search lags new folders, so this is how a folder made a minute ago is picked.
2. Otherwise Box search, folders only: the enterprise's content when the app may search it, else what the admin who
   set up the connector can see (their Box account, found by login among the synced users), else the service
   account's own.

Every option is labelled with the folder's path and its owner's login, e.g. ``Finance / 2026 — ann@acme.com``, and
its value is the folder ID, which is what the filter matches. Each call is INTERACTIVE for the governor: a picker
waits on it, and it never spends the monthly bulk cap. A Box failure that is not "not there" raises
``PickerCallFailed``, which the filter options route answers with Box's status.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from app.connectors.core.registry.filters import FilterOption, FilterOptionsResponse
from app.connectors.core.registry.people_options import (
    people_filter_options,
    people_labels,
)
from app.connectors.sources.box.governor import CallClass, call_class
from app.connectors.sources.box.scope import ROOT_ID, box_folder_id
from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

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
TYPE_MORE = "Type a folder name, its ID, its link, or owner@company.com:/path/to/folder."
PATH_CUT = "A folder on that path holds too many items to look through here. Type the folder's ID or link instead."
# Box answers a search at an offset of at most this many results.
_MAX_SEARCH_OFFSET = 10_000
SEARCH_CUT = "Box lists no more matches for this search. Type more of the folder's name, its ID or its link."
SCOPE_CHANGED = "Box changed where this search looks while it was paged. Search again to see the results from the start."


class _PathCut(Exception):
    """A folder on a typed path was not listed to its end: the folder may be there, so "no match" would be wrong."""


class PickerCallFailed(Exception):
    """A Box call a picker needs failed for a reason other than "not there". ``status`` and ``retry_after_seconds``
    are Box's, so the route answers what Box did (429, 502, ...)."""

    def __init__(self, response: BoxResponse) -> None:
        super().__init__("A Box call for filter options failed")
        self.status = response.status
        self.retry_after_seconds = response.retry_after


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
    if entry.get("type") != "folder" or box_folder_id(folder_id) != folder_id or entry.get("item_status") == "trashed":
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


class BoxFilterPickers:
    def __init__(self, connector: BoxConnector) -> None:
        self.c = connector
        self._enterprise_refused_at: float | None = None

    @property
    def _ds(self) -> BoxDataSource:
        if self.c.data_source is None:
            raise RuntimeError("The Box connector is not initialized")
        return self.c.data_source

    async def owners(self, page: int, limit: int, search: str | None) -> FilterOptionsResponse:
        return await people_filter_options(self.c.data_entities_processor, self.c.connector_id, page, limit, search)

    async def folders(self, page: int, limit: int, search: str | None) -> FilterOptionsResponse:
        text = (search or "").strip()
        with call_class(CallClass.INTERACTIVE):
            try:
                typed = await self._typed(text)
            except _PathCut:
                return FilterOptionsResponse(
                    success=True, options=[], page=1, limit=limit, has_more=False, message=PATH_CUT,
                )
            if typed is not None:
                return FilterOptionsResponse(success=True, options=typed, page=1, limit=limit, has_more=False)
            if not text:
                return FilterOptionsResponse(
                    success=True, options=[], page=1, limit=limit, has_more=False, message=TYPE_MORE,
                )
            return await self._search(text, max(page, 1), max(limit, 1))

    async def owner_labels(self, values: list[str]) -> list[FilterOption]:
        users = await self.c.data_entities_processor.get_all_app_users(self.c.connector_id, raise_on_error=True)
        return people_labels(users, values)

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
        if folder_id is not None:
            met = await self.c.folder_filter_owners(fresh=True)
            entry = await self._read_by_id(folder_id, met, _Once(self._admin_box_id))
            if entry is None and folder_id == text:
                return None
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
        the service account. None only when every one answers that it is not there (or Box says it is trashed)."""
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
        return await self._folder(self._ds.for_user(None), folder_id)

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
        users = await self.c.data_entities_processor.get_all_app_users(self.c.connector_id, raise_on_error=True)
        wanted = login.strip().lower()
        return next((u.source_user_id for u in users if (u.email or "").strip().lower() == wanted), None)

    async def _folder(self, view: BoxDataSource, folder_id: str) -> dict[str, Any] | None:
        """The folder (a trashed one too, which ``folder_option`` drops), or None when this identity cannot see it."""
        response = await view.folders_get_folder_by_id(folder_id, fields=FOLDER_FIELDS)
        if response.success:
            return self.c._to_dict(response.data)
        if response.code == "trashed":
            # Box names the trash to everyone: no other reader would find the folder either.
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

    async def _searchers(self, *, first_page: bool) -> AsyncIterator[tuple[str, str | None]]:
        """(scope, As-User) to try in order: the enterprise, the admin who set up the connector, the app itself. The
        admin is looked up only once the enterprise search is not to be had, so a graph that cannot answer then does
        not stop a search that needs nothing from it. A later page keeps away from the enterprise once it was refused,
        as the first page was: one result list is paged in one scope."""
        refused_at = self._enterprise_refused_at
        if refused_at is None or (first_page and time.monotonic() - refused_at > _SCOPE_RETRY_SECONDS):
            yield ENTERPRISE_SCOPE, None
        creator_id = await self._admin_box_id()
        if creator_id and self.c._may_act_as(creator_id):
            yield USER_SCOPE, creator_id
        yield USER_SCOPE, None

    async def _search(self, text: str, page: int, limit: int) -> FilterOptionsResponse:
        offset = (page - 1) * limit
        if offset > _MAX_SEARCH_OFFSET:
            return FilterOptionsResponse(
                success=True, options=[], page=page, limit=limit, has_more=False, message=SEARCH_CUT,
            )
        async for scope, reader in self._searchers(first_page=page == 1):
            response = await self._ds.for_user(reader).search_search_for_content(
                query=text, type="folder", scope=scope, limit=limit, offset=offset, fields=FOLDER_FIELDS,
            )
            if response.success:
                if scope == ENTERPRISE_SCOPE:
                    # The enterprise answers again: the next pages ask it too, as this one did.
                    self._enterprise_refused_at = None
                found = self.c._to_dict(response.data)
                entries = found.get("entries") or []
                total = found.get("total_count")
                options = [o for o in (folder_option(self.c._to_dict(e)) for e in entries) if o is not None]
                has_more = (offset + len(entries) < total) if isinstance(total, int) else len(entries) >= limit
                has_more = bool(entries) and has_more
                if has_more and offset + limit > _MAX_SEARCH_OFFSET:
                    # Box refuses the next page's offset: say so instead of offering it.
                    return FilterOptionsResponse(
                        success=True, options=options, page=page, limit=limit, has_more=False, message=SEARCH_CUT,
                    )
                return FilterOptionsResponse(
                    success=True, options=options, page=page, limit=limit, has_more=has_more,
                )
            if scope == ENTERPRISE_SCOPE and _enterprise_search_refused(response):
                self._enterprise_refused_at = time.monotonic()
                if page > 1:
                    # The pages before came from the enterprise search: another scope at this offset would skip and
                    # repeat folders without a word.
                    return FilterOptionsResponse(
                        success=True, options=[], page=page, limit=limit, has_more=False, message=SCOPE_CHANGED,
                    )
                continue
            if reader is not None and _not_there(response):
                continue
            raise PickerCallFailed(response)
        return FilterOptionsResponse(success=True, options=[], page=page, limit=limit, has_more=False)
