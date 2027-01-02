import json
import re
from datetime import datetime, timedelta
from typing import Any, AsyncGenerator, Dict, List, Literal, Optional, Union
from urllib.parse import quote, urlparse

import httpx
from app.config.constants.http_status_code import HttpStatusCode
from app.sources.client.confluence.confluence import ConfluenceClient
from app.sources.client.http.http_request import HTTPRequest
from app.sources.client.http.http_response import HTTPResponse

# ---------------------------------------------------------------------------
# CQL helpers — centralised so the many search builders don't drift apart.
# ---------------------------------------------------------------------------

def _escape_cql_literal(value: str) -> str:
    """Escape backslashes and double quotes for a CQL string literal.

    Use anywhere a user-supplied string is interpolated inside
    ``... ~ "<value>"`` or ``... = "<value>"`` (free-text terms, label names,
    space keys, page titles, user-search inputs). Returns an empty string for
    empty / None inputs so call sites can guard on the result with a simple
    ``if escaped: ...`` check.
    """
    if not value:
        return ''
    return str(value).replace('\\', '\\\\').replace('"', '\\"')


# Authorship validation — `contributor` / `creator` / `mention` / `last_modifier`
# CQL clauses accept exactly two value shapes: the function call ``currentUser()``
# (no surrounding quotes) or a double-quoted accountId. A bare name, an email,
# or an unquoted accountId is silently treated as a string literal by Confluence
# and matches no records, which is how the user-search bug ("the LLM passed an
# email as the contributor value") surfaces as a clean-looking "0 results"
# response. Validating up front converts that silent failure into an actionable
# error the planner can recover from.

_CURRENT_USER_FUNC_RE = re.compile(r'^\s*currentUser\s*\(\s*\)\s*$', re.IGNORECASE)
_QUOTED_ACCOUNTID_RE = re.compile(r'^"[^"]+"$')


def _validate_authorship_value(field: str, value: str) -> str:
    """Return the authorship value (trimmed) when it's a valid CQL expression.

    Valid forms:
        ``currentUser()``     — current authenticated user (function call, no quotes)
        ``"<accountId>"``     — another user, by Atlassian accountId, double-quoted

    Anything else raises ``ValueError``. The field name is included in the
    error so the planner LLM gets actionable feedback.
    """
    v = (value or '').strip()
    if _CURRENT_USER_FUNC_RE.match(v) or _QUOTED_ACCOUNTID_RE.match(v):
        return v
    raise ValueError(
        f"`{field}` value {value!r} is not a valid CQL authorship expression. "
        f"Pass `currentUser()` (literal, no quotes) for the current user, or "
        f'`"<accountId>"` (with double quotes) for another user — resolve '
        f"names / emails to accountIds via `confluence.search_users` first. "
        f"Names, emails, and unquoted accountIds are silently treated as "
        f"string literals by CQL and match no records."
    )


def _matched_by_something_else(user: dict[str, Any], email: str) -> bool:
    """Whether a Jira user search for ``email`` could have found this user by name, or found someone else.

    The search also matches display names, which users set themselves, by word prefix.
    """
    query = email.lower()
    shown = (user.get("emailAddress") or "").lower()
    if shown and shown != query:
        return True
    # Substring, not word prefix: "(alice@acme.com)" as a display name must not pass.
    return query in str(user.get("displayName") or "").lower()


class ConfluenceDataSource:
    def __init__(self, client: ConfluenceClient) -> None:
        """Default init for the connector-specific data source."""
        self._client = client.get_client()
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        try:
            self.base_url = self._client.get_base_url().rstrip('/') # type: ignore [valid method]
        except AttributeError as exc:
            raise ValueError('HTTP client does not have get_base_url method') from exc
        self._space_id_to_key: Dict[str, str] = {}

    def get_data_source(self) -> 'ConfluenceDataSource':
        return self

    async def _resolve_space_id_to_key(self, space_id: str) -> Optional[str]:
        """Resolve a numeric v2 space ID to a space key for CQL queries.

        CQL (used by the v1 REST search API) does not support ``space.id``;
        it requires ``space.key="KEY"``. This helper calls the v2 ``GET /spaces/{id}``
        endpoint once and caches the result for the lifetime of the data-source
        instance so repeated searches in the same space don't pay the round-trip.

        Returns the space key, or ``None`` if the lookup fails.
        """
        cached = self._space_id_to_key.get(space_id)
        if cached:
            return cached
        try:
            resp = await self.get_space_by_id(id=int(space_id))
            if resp.status == 200:
                key = resp.json().get("key")
                if key:
                    self._space_id_to_key[space_id] = key
                    return key
        except Exception:
            pass
        return None

    async def _cql_space_clause(self, space_id: str) -> str:
        """Build the CQL space-filter clause from a space ID or key.

        Numeric IDs are resolved to keys via ``_resolve_space_id_to_key``
        because the v1 CQL grammar only supports ``space.key``, not ``space.id``.
        """
        try:
            int(space_id)
            key = await self._resolve_space_id_to_key(space_id)
            if key:
                return f'space.key="{_escape_cql_literal(key)}"'
            # Fallback: try the raw numeric value as a key (unlikely to work,
            # but better than silently dropping the filter).
            return f'space.key="{_escape_cql_literal(space_id)}"'
        except ValueError:
            return f'space.key="{_escape_cql_literal(space_id)}"'

    def _resolve_attachment_download_url(self, download_path: str) -> str:
        """Resolve an attachment ``_links.download`` path to a full URL.

        Data Center returns paths like ``/download/attachments/{pageId}/{file}``
        relative to the site's base address, which keeps any context path the
        site is served under (``https://host/confluence``), not to the bare host.
        """
        if download_path.startswith("http://") or download_path.startswith("https://"):
            return download_path
        site_root = self._v1_rest_api_base()[: -len("/rest/api")]
        parsed = urlparse(site_root)
        if parsed.path and download_path.startswith(f"{parsed.path}/"):
            return f"{parsed.scheme}://{parsed.netloc}{download_path}"
        return f"{site_root}/{download_path.lstrip('/')}"

    async def _stream_download_url(
        self,
        download_url: str,
        chunk_size: int = 8192,
    ) -> AsyncGenerator[bytes, None]:
        """Stream bytes from a download URL using the configured client auth headers."""
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        
        # Reuse the existing httpx client to avoid creating new connections for each download
        httpx_client = await self._client._ensure_client()
        
        async with httpx_client.stream(
            "GET",
            download_url,
            headers=self._client.headers,
            follow_redirects=True,
            timeout=httpx.Timeout(connect=30.0, read=600.0, write=30.0, pool=30.0),
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(chunk_size=chunk_size):
                yield chunk

    async def download_attachment(
        self,
        parent_page_id: str,
        attachment_id: str,
        chunk_size: int = 8192
    ) -> AsyncGenerator[bytes, None]:
        """
        Stream attachment file content from Confluence Cloud.

        Downloads attachment by constructing download URL from parent page and attachment IDs.
        Uses httpx for streaming to handle large files efficiently.

        Args:
            parent_page_id: The ID of the parent page containing the attachment
            attachment_id: The ID of the attachment to download
            chunk_size: Size of chunks to yield (default 8KB)

        Yields:
            bytes: File content in chunks

        Raises:
            Exception: If download fails or attachment not found
        """
        # Cloud: GET /rest/api/content/{pageId}/child/attachment/{attachmentId}/download
        download_url = (
            f"{self._v1_rest_api_base()}/content/{parent_page_id}"
            f"/child/attachment/{attachment_id}/download"
        )
        async for chunk in self._stream_download_url(download_url, chunk_size=chunk_size):
            yield chunk

    async def download_attachment_from_link(
        self,
        download_path: str,
        chunk_size: int = 8192,
    ) -> AsyncGenerator[bytes, None]:
        """Stream attachment bytes from a Data Center ``_links.download`` path.

        Args:
            download_path: Relative or absolute URL from attachment metadata
                (e.g. ``/download/attachments/131100/file.png?version=1&...``)
            chunk_size: Size of chunks to yield (default 8KB)
        """
        download_url = self._resolve_attachment_download_url(download_path)
        async for chunk in self._stream_download_url(download_url, chunk_size=chunk_size):
            yield chunk

    async def fetch_authenticated_binary(
        self,
        url: str,
        *,
        max_bytes: int = 10_485_760,  # 10 MiB
        timeout: float = 30.0,
    ) -> tuple[bytes, str] | None:
        """Fetch binary content from a URL using authenticated client headers.

        Used for inline image embedding in streamed HTML content.
        Reuses the existing httpx client connection pool for efficiency.

        Args:
            url: Absolute URL to fetch (must be same-origin as Confluence instance)
            max_bytes: Maximum allowed response size in bytes (default 10 MiB)
            timeout: Request timeout in seconds (default 30s)

        Returns:
            Tuple of (binary_content, content_type) on success, None on failure.
            content_type is the raw Content-Type header value stripped of parameters.

        Note:
            Does not raise on HTTP errors - returns None to allow caller to handle
            per-image failures gracefully without interrupting the overall stream.
        """
        if self._client is None:
            return None
        
        # Reuse the existing httpx client to avoid creating new connections for each image
        httpx_client = await self._client._ensure_client()
        
        try:
            async with httpx_client.stream(
                "GET",
                url,
                headers=self._client.headers,
                follow_redirects=True,
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                
                # Get content type before reading body
                content_type_header = response.headers.get('content-type', '')
                content_type = content_type_header.split(';')[0].strip()
                
                # Read with size cap
                chunks: list[bytes] = []
                total_bytes = 0
                
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        # Exceeded limit, abort
                        return None
                    chunks.append(chunk)
                
                content = b''.join(chunks)
                return (content, content_type)
                
        except httpx.HTTPStatusError:
            # HTTP error (4xx, 5xx) - log handled by caller
            return None
        except httpx.TimeoutException:
            # Timeout - log handled by caller
            return None
        except Exception:
            # Other network errors - log handled by caller
            return None

    # -------------------------------------------------------------------------
    # Confluence REST v1 helpers (Cloud + Data Center path; see TODO-DC in docstrings)
    # -------------------------------------------------------------------------

    def _v1_rest_api_base(self) -> str:
        """Return base URL for Confluence v1 REST APIs.
        
        Appends /rest/api to the base context path, handling v2 fallbacks.
        Preserves any context path (Cloud /wiki, DC /docs, /confluence, etc).
        
        Examples:
        - https://x.atlassian.net/wiki/api/v2 → .../wiki/rest/api
        - https://x.atlassian.net/wiki → .../wiki/rest/api
        - https://confluence.company.com → .../rest/api
        - https://wiki.company.com → .../rest/api
        - https://company.com/docs → .../docs/rest/api
        - https://company.com/confluence → .../confluence/rest/api
        """
        parsed = urlparse(self.base_url)
        path = parsed.path.rstrip('/')
        
        # Case 1: User provided a v2 API base URL -> convert to v1
        if path.endswith('/api/v2'):
            # Strip the '/api/v2' (7 chars) and append v1 suffix
            path = path[:-7] + '/rest/api'
            
        # Case 2: User provided a URL that already has the v1 suffix (Idempotency)
        elif path.endswith('/rest/api'):
            pass
            
        # Case 3: Standard base URL (Cloud /wiki, DC root, or DC custom context path)
        else:
            path = path + '/rest/api'
            
        return f"{parsed.scheme}://{parsed.netloc}{path}"

    async def upload_content_attachment(
        self,
        content_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        comment: str | None = None,
    ) -> HTTPResponse:
        """Add one new attachment to a page: POST /rest/api/content/{id}/child/attachment (v1).

        The v2 API has no upload endpoint, so Cloud and Data Center both go through v1. POST (not
        PUT) so an existing attachment with the same name is never given a new version: Confluence
        answers 400 instead, and the caller picks another name. Without
        ``X-Atlassian-Token: nocheck`` the request is rejected as an XSRF attempt.
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        url = f"{self._v1_rest_api_base()}/content/{quote(str(content_id), safe='')}/child/attachment"
        form: dict[str, Any] = {"minorEdit": "true"}
        if comment:
            form["comment"] = comment
        req = HTTPRequest(
            method='POST',
            url=url,
            headers={'X-Atlassian-Token': 'nocheck', 'Accept': 'application/json'},
            body=form,
            files=[('file', (filename, content, mime_type))],
        )
        return await self._client.execute(
            req, timeout=httpx.Timeout(connect=30.0, read=120.0, write=120.0, pool=30.0),
        )

    async def get_spaces_v1(
        self,
        keys: Optional[list[str]] = None,
        space_type: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        expand: str = "permissions,history",
        start: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """Single-page ``GET /wiki/rest/api/space`` (Confluence REST v1)."""
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/space"
        _headers: Dict[str, Any] = dict(headers or {})
        # DC/Server + Cloud v1: filter by key(s) with repeated ``spaceKey`` query
        # params (e.g. ?spaceKey=ds&spaceKey=SD). A single comma-joined
        # ``spaceKey=ds,SD`` value is not valid on either platform.
        _query_params: list[tuple[str, str]] = []
        if keys:
            for key in keys:
                _query_params.append(("spaceKey", key))
        if space_type is not None:
            _query_params.append(("type", str(space_type)))
        if status is not None:
            _query_params.append(("status", str(status)))
        if limit is not None:
            _query_params.append(("limit", str(limit)))
        if expand:
            _query_params.append(("expand", expand))
        if start is not None:
            _query_params.append(("start", str(start)))

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_query_params,
            body=None,
        )
        return await self._client.execute(req)

    async def get_space_permissions_v1(
        self,
        space_key: str,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """Fetch space permissions via Confluence REST v1.

        ``GET /wiki/rest/api/space/{spaceKey}/permissions``

        Works on both Confluence Cloud (v1 path) and Confluence Data Center.
        Returns a flat JSON **array** (not wrapped in ``results``) — no pagination
        needed; the endpoint returns all permission entries in one shot.

        Response shape:
          Cloud v1 / DC v1 (>= 9.1):
            [
              {
                "subjects": {
                  "user":  { "results": [{ "accountId": "...",  ... }] },  # Cloud
                  # DC:     { "results": [{ "userKey": "...", "username": "...", ... }] }
                  "group": { "results": [{ "id": "...", "name": "...", "type": "group" }] }
                },
                "operation": {
                  "operation":  "read",   # NOTE: key is "operation", not "key" (differs from v2)
                  "targetType": "space"
                },
                "anonymousAccess": false,
                "unlicensedAccess": false
              },
              ...
            ]

        v2 differences (for reference — NOT used here):
          v2 has { "principal": { "type": ..., "id": ... }, "operation": { "key": ..., "targetType": ... } }
          with cursor-based pagination via /wiki/api/v2/spaces/{id}/permissions.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/space/{quote(str(space_key), safe='')}/permissions"
        _headers: Dict[str, Any] = dict(headers or {})

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query={},
            body=None,
        )
        return await self._client.execute(req)

    async def get_content_v1(
        self,
        content_id: str,
        expand: str = "body.storage,body.export_view,version,history.lastUpdated,space",
        status: Optional[str] = None,
        version: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/content/{id}`` — unified page / blogpost / attachment metadata (v1)."""
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/content/{quote(str(content_id), safe='')}"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}
        if expand:
            _query["expand"] = expand
        if status is not None:
            _query["status"] = status
        if version is not None:
            _query["version"] = version

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def list_space_content_v1(
        self,
        space_key: str,
        content_type: str,
        status: str = "current",
        start: int | None = None,
        limit: int = 100,
        expand: str | None = None,
        headers: dict[str, Any] | None = None,
    ) -> HTTPResponse:
        """``GET /rest/api/content?spaceKey=&type=&status=`` — a space's pages or blog posts from the database.

        Unlike ``/content/search`` it does not go through the search index, so it
        is what exists, as far as the caller's account can see.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        url = f"{self._v1_rest_api_base()}/content"
        _query: dict[str, Any] = {"spaceKey": space_key, "type": content_type, "status": status, "limit": limit}
        if start is not None:
            _query["start"] = start
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(dict(headers or {})),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_content_comments_v1(
        self,
        content_id: str,
        expand: str = "body.storage,version,history.lastUpdated,extensions.inlineProperties",
        start: int = 0,
        limit: int = 100,
        depth: str = "all",
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/content/{id}/child/comment`` — v1 comments (footer + inline)."""
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/content/{quote(str(content_id), safe='')}/child/comment"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {
            "expand": expand,
            "start": start,
            "limit": limit,
        }
        if depth:
            _query["depth"] = depth

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_content_attachments_v1(
        self,
        content_id: str,
        expand: str = "version,history,container",
        start: int = 0,
        limit: int = 100,
        filename: Optional[str] = None,
        media_type: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/content/{id}/child/attachment`` — v1 attachment listing."""
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/content/{quote(str(content_id), safe='')}/child/attachment"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {
            "expand": expand,
            "start": start,
            "limit": limit,
        }
        if filename:
            _query["filename"] = filename
        if media_type:
            _query["mediaType"] = media_type

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_child_pages_v1(
        self,
        content_id: str,
        expand: str = "version,space",
        start: int = 0,
        limit: int = 25,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/content/{id}/child/page`` — direct child pages of a page (v1).

        Server / Data Center analogue of the Cloud v2 ``GET /pages/{id}/children``.
        Offset-paged (``start``/``limit``); response is ``{results:[...], size, _links}``.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/content/{quote(str(content_id), safe='')}/child/page"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {"start": start, "limit": limit}
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_content_versions_v1(
        self,
        content_id: str,
        expand: str = "",
        start: int = 0,
        limit: int = 25,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /rest/experimental/content/{id}/version`` — version history of a page.

        Server / Data Center analogue of the Cloud v2 ``GET /pages/{id}/versions``.
        The content-version **collection** is exposed under ``/rest/experimental`` on
        Server/DC, NOT ``/rest/api`` (which 404s — the ``/rest/api`` content resource
        only carries the single current version inline). Each entry:
        ``{by, when, number, minorEdit, message}``; offset-paged.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        if base.endswith("/rest/api"):
            base = base[: -len("/rest/api")] + "/rest/experimental"
        url = f"{base}/content/{quote(str(content_id), safe='')}/version"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {"start": start, "limit": limit}
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def create_content_v1(
        self,
        body: Dict[str, Any],
        expand: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``POST /wiki/rest/api/content`` — create a page/comment (Confluence REST v1, DC/Server).

        The v1 ``content`` resource is the Server/Data Center analogue of the Cloud v2
        ``POST /pages`` + ``POST /footer-comments`` endpoints (which DC does not expose).
        The caller supplies the full v1 body, e.g. for a page::

            {"type": "page", "title": "...", "space": {"key": "DS"},
             "body": {"storage": {"value": "<p>..</p>", "representation": "storage"}},
             "ancestors": [{"id": "123"}]}

        and for a comment::

            {"type": "comment", "container": {"id": "123", "type": "page"},
             "body": {"storage": {"value": "<p>..</p>", "representation": "storage"}}}
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/content"
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault("Content-Type", "application/json")
        _query: Dict[str, Any] = {}
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="POST",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=body,
        )
        return await self._client.execute(req)

    async def update_content_v1(
        self,
        content_id: str,
        body: Dict[str, Any],
        expand: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``PUT /wiki/rest/api/content/{id}`` — update a page's title/body/status (Confluence REST v1, DC/Server).

        The Server/Data Center analogue of the Cloud v2 ``PUT /pages/{id}``. The caller
        supplies the full v1 body including the bumped ``version.number``, e.g.::

            {"type": "page", "title": "...", "version": {"number": 4},
             "body": {"storage": {"value": "<p>..</p>", "representation": "storage"}}}
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/content/{quote(str(content_id), safe='')}"
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault("Content-Type", "application/json")
        _query: Dict[str, Any] = {}
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="PUT",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=body,
        )
        return await self._client.execute(req)

    async def create_comment_v1(
        self,
        page_id: str,
        body_value: str,
        parent_comment_id: Optional[str] = None,
        representation: str = "storage",
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """Add a footer comment to a page via Confluence REST v1 (DC/Server).

        Wraps ``create_content_v1`` with the ``type=comment`` container payload — the
        Server analogue of the Cloud v2 ``POST /footer-comments``. Pass
        ``parent_comment_id`` to reply to an existing comment.
        """
        comment_body: Dict[str, Any] = {
            "type": "comment",
            "container": {"id": str(page_id), "type": "page"},
            "body": {representation: {"value": body_value, "representation": representation}},
        }
        if parent_comment_id:
            comment_body["ancestors"] = [{"id": str(parent_comment_id)}]
        return await self.create_content_v1(body=comment_body, headers=headers)

    async def get_current_user_v1(
        self,
        expand: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/user/current`` — the current authenticated user (Confluence REST v1).

        On Data Center / Server the identity is ``username`` / ``userKey`` (no ``accountId``).
        Used for connection validation and "who am I".
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/user/current"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_user_list_v1(
        self,
        start: int = 0,
        limit: int = 200,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/user/list`` — list all users (Data Center / Server v1).

        This endpoint is the reliable way to fetch all users on DC/Server. Unlike
        ``/search/user``, it returns a complete user list without truncation bugs.

        Confluence Data Center / Server only. Cloud uses ``/search/user`` with CQL.

        Args:
            start: Pagination offset (0-based)
            limit: Number of users per page (default: 200)
            headers: Additional HTTP headers

        Returns:
            HTTPResponse with shape:
              {
                "results": [
                  {"userKey": "...", "username": "...", "displayName": "...", "email": "..."},
                  ...
                ],
                "start": 0,
                "limit": 200,
                "size": <actual results count>,
                "_links": {"next": "..."}
              }
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/user/list"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {
            "start": start,
            "limit": limit,
        }

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_global_permissions_v1(self, headers: dict[str, Any] | None = None) -> HTTPResponse:
        """``GET /rest/api/permissions`` (Data Center 9.2.5+): every global permission, as a list of
        ``{operation: {targetType, operationKey}, subject}``; "Can use" is ``application`` / ``use``."""
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        req = HTTPRequest(
            method="GET",
            url=f"{self._v1_rest_api_base()}/permissions",
            headers=_as_str_dict(dict(headers or {})),
            path={},
            query={},
            body=None,
        )
        return await self._client.execute(req)

    async def get_active_users_v1(
        self,
        start: int = 0,
        limit: int = 200,
        headers: dict[str, Any] | None = None,
    ) -> HTTPResponse:
        """``GET /rest/api/admin/users/list/active`` — the users who count into license usage (Data Center 9.3+).

        Same page shape as ``get_user_list_v1``, without deactivated, unlicensed, externally deleted, shadowed
        and anonymous users.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        req = HTTPRequest(
            method="GET",
            url=f"{self._v1_rest_api_base()}/admin/users/list/active",
            headers=_as_str_dict(dict(headers or {})),
            path={},
            query=_as_str_dict({"start": start, "limit": limit}),
            body=None,
        )
        return await self._client.execute(req)

    async def search_users_v1(
        self,
        query: str,
        limit: int = 25,
        start: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """Search users by name via the general CQL search endpoint (Data Center / Server).

        ``GET /rest/api/search?cql=type=user AND user.fullname ~ "<query>*"``

        Confluence Cloud's ``/rest/api/search/user`` returns **404** on Data Center;
        DC exposes user search only through the general ``/search`` endpoint with a
        ``type=user`` clause. Each hit is wrapped as ``{"user": {...}, "url": "/display/~name"}``
        (``userKey``/``username``, no ``accountId``; email is not returned here).
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        escaped = _escape_cql_literal(query.strip()).rstrip("*")
        cql = f'type=user AND user.fullname ~ "{escaped}*"'
        _query: Dict[str, Any] = {"cql": cql, "limit": limit}
        if start is not None:
            _query["start"] = start

        url = f"{self._v1_rest_api_base()}/search"
        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(dict(headers or {})),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_user_v1(
        self,
        username: Optional[str] = None,
        account_id: Optional[str] = None,
        expand: str = "details",
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/user`` — resolve a user by ``username`` or ``accountId`` (v1).

        TODO-DC: Confirm parameter names on Data Center (may differ from Cloud).
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/user"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}
        if expand:
            _query["expand"] = expand
        if username:
            _query["username"] = username
        if account_id:
            _query["accountId"] = account_id

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_server_information(
        self,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/server-information`` — get Confluence version and build info.

        Available on both Cloud and Data Center. Used to probe server version
        before calling version-dependent endpoints (e.g. DC space permissions require 9.1+).

        Returns:
            HTTPResponse with shape (fields vary by deployment/version):
              {
                "baseUrl": "https://...",
                "version": "10.2.13",
                "versionNumbers": [9, 1, 0],  # optional; absent on some DC 10.x builds
                "deploymentType": "Server" | "Cloud",  # optional on DC
                "buildNumber": 12345,
                "buildDate": "...",
                ...
              }
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/server-information"
        _headers: Dict[str, Any] = dict(headers or {})

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query={},
            body=None,
        )
        return await self._client.execute(req)

    async def get_group_by_name_v1(
        self,
        name: str,
        expand: str = "users",
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /wiki/rest/api/group/by-name`` — resolve group id from display name (v1).

        TODO-DC: Validate on Data Center; some versions use different group endpoints.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")

        base = self._v1_rest_api_base()
        url = f"{base}/group/by-name"
        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {"name": name}
        if expand:
            _query["expand"] = expand

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_admin_key(
        self,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get Admin Key\n\nHTTP GET /admin-key"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/admin-key'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def enable_admin_key(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Enable Admin Key\n\nHTTP POST /admin-key\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/admin-key'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def disable_admin_key(
        self,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Disable Admin Key\n\nHTTP DELETE /admin-key"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/admin-key'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachments(
        self,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        status: Optional[list[str]] = None,
        mediaType: Optional[str] = None,
        filename: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachments\n\nHTTP GET /attachments\nQuery params:\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - status (list[str], optional)\n  - mediaType (str, optional)\n  - filename (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if status is not None:
            _query['status'] = status
        if mediaType is not None:
            _query['mediaType'] = mediaType
        if filename is not None:
            _query['filename'] = filename
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/attachments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_by_id(
        self,
        id: str,
        version: Optional[int] = None,
        include_labels: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_versions: Optional[bool] = None,
        include_version: Optional[bool] = None,
        include_collaborators: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachment by id\n\nHTTP GET /attachments/{id}\nPath params:\n  - id (str)\nQuery params:\n  - version (int, optional)\n  - include-labels (bool, optional)\n  - include-properties (bool, optional)\n  - include-operations (bool, optional)\n  - include-versions (bool, optional)\n  - include-version (bool, optional)\n  - include-collaborators (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if version is not None:
            _query['version'] = version
        if include_labels is not None:
            _query['include-labels'] = include_labels
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_versions is not None:
            _query['include-versions'] = include_versions
        if include_version is not None:
            _query['include-version'] = include_version
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        _body = None
        rel_path = '/attachments/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_attachment(
        self,
        id: int,
        purge: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete attachment\n\nHTTP DELETE /attachments/{id}\nPath params:\n  - id (int)\nQuery params:\n  - purge (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if purge is not None:
            _query['purge'] = purge
        _body = None
        rel_path = '/attachments/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_labels(
        self,
        id: int,
        prefix: Optional[str] = None,
        sort: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels for attachment\n\nHTTP GET /attachments/{id}/labels\nPath params:\n  - id (int)\nQuery params:\n  - prefix (str, optional)\n  - sort (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if prefix is not None:
            _query['prefix'] = prefix
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/attachments/{id}/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_operations(
        self,
        id: str,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for attachment\n\nHTTP GET /attachments/{id}/operations\nPath params:\n  - id (str)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/attachments/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_content_properties(
        self,
        attachment_id: str,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for attachment\n\nHTTP GET /attachments/{attachment-id}/properties\nPath params:\n  - attachment-id (str)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'attachment-id': attachment_id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/attachments/{attachment-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_attachment_property(
        self,
        attachment_id: str,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for attachment\n\nHTTP POST /attachments/{attachment-id}/properties\nPath params:\n  - attachment-id (str)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'attachment-id': attachment_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/attachments/{attachment-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_content_properties_by_id(
        self,
        attachment_id: str,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for attachment by id\n\nHTTP GET /attachments/{attachment-id}/properties/{property-id}\nPath params:\n  - attachment-id (str)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'attachment-id': attachment_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/attachments/{attachment-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_attachment_property_by_id(
        self,
        attachment_id: str,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for attachment by id\n\nHTTP PUT /attachments/{attachment-id}/properties/{property-id}\nPath params:\n  - attachment-id (str)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'attachment-id': attachment_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/attachments/{attachment-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_attachment_property_by_id(
        self,
        attachment_id: str,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for attachment by id\n\nHTTP DELETE /attachments/{attachment-id}/properties/{property-id}\nPath params:\n  - attachment-id (str)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'attachment-id': attachment_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/attachments/{attachment-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_versions(
        self,
        id: str,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachment versions\n\nHTTP GET /attachments/{id}/versions\nPath params:\n  - id (str)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/attachments/{id}/versions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_version_details(
        self,
        attachment_id: str,
        version_number: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get version details for attachment version\n\nHTTP GET /attachments/{attachment-id}/versions/{version-number}\nPath params:\n  - attachment-id (str)\n  - version-number (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'attachment-id': attachment_id,
            'version-number': version_number,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/attachments/{attachment-id}/versions/{version-number}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_attachment_comments(
        self,
        id: str,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        version: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachment comments\n\nHTTP GET /attachments/{id}/footer-comments\nPath params:\n  - id (str)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)\n  - version (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        if version is not None:
            _query['version'] = version
        _body = None
        rel_path = '/attachments/{id}/footer-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_posts(
        self,
        id: Optional[list[int]] = None,
        space_id: Optional[list[int]] = None,
        sort: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        title: Optional[str] = None,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get blog posts\n\nHTTP GET /blogposts\nQuery params:\n  - id (list[int], optional)\n  - space-id (list[int], optional)\n  - sort (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - title (str, optional)\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if id is not None:
            _query['id'] = id
        if space_id is not None:
            _query['space-id'] = space_id
        if sort is not None:
            _query['sort'] = sort
        if status is not None:
            _query['status'] = status
        if title is not None:
            _query['title'] = title
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_blog_post(
        self,
        private: Optional[bool] = None,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create blog post\n\nHTTP POST /blogposts\nQuery params:\n  - private (bool, optional)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if private is not None:
            _query['private'] = private
        _body = body
        rel_path = '/blogposts'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_by_id(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        get_draft: Optional[bool] = None,
        status: Optional[list[str]] = None,
        version: Optional[int] = None,
        include_labels: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_likes: Optional[bool] = None,
        include_versions: Optional[bool] = None,
        include_version: Optional[bool] = None,
        include_favorited_by_current_user_status: Optional[bool] = None,
        include_webresources: Optional[bool] = None,
        include_collaborators: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get blog post by id\n\nHTTP GET /blogposts/{id}\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - get-draft (bool, optional)\n  - status (list[str], optional)\n  - version (int, optional)\n  - include-labels (bool, optional)\n  - include-properties (bool, optional)\n  - include-operations (bool, optional)\n  - include-likes (bool, optional)\n  - include-versions (bool, optional)\n  - include-version (bool, optional)\n  - include-favorited-by-current-user-status (bool, optional)\n  - include-webresources (bool, optional)\n  - include-collaborators (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if get_draft is not None:
            _query['get-draft'] = get_draft
        if status is not None:
            _query['status'] = status
        if version is not None:
            _query['version'] = version
        if include_labels is not None:
            _query['include-labels'] = include_labels
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_likes is not None:
            _query['include-likes'] = include_likes
        if include_versions is not None:
            _query['include-versions'] = include_versions
        if include_version is not None:
            _query['include-version'] = include_version
        if include_favorited_by_current_user_status is not None:
            _query['include-favorited-by-current-user-status'] = include_favorited_by_current_user_status
        if include_webresources is not None:
            _query['include-webresources'] = include_webresources
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        _body = None
        rel_path = '/blogposts/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_blog_post(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update blog post\n\nHTTP PUT /blogposts/{id}\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/blogposts/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_blog_post(
        self,
        id: int,
        purge: Optional[bool] = None,
        draft: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete blog post\n\nHTTP DELETE /blogposts/{id}\nPath params:\n  - id (int)\nQuery params:\n  - purge (bool, optional)\n  - draft (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if purge is not None:
            _query['purge'] = purge
        if draft is not None:
            _query['draft'] = draft
        _body = None
        rel_path = '/blogposts/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blogpost_attachments(
        self,
        id: int,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        status: Optional[list[str]] = None,
        mediaType: Optional[str] = None,
        filename: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachments for blog post\n\nHTTP GET /blogposts/{id}/attachments\nPath params:\n  - id (int)\nQuery params:\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - status (list[str], optional)\n  - mediaType (str, optional)\n  - filename (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if status is not None:
            _query['status'] = status
        if mediaType is not None:
            _query['mediaType'] = mediaType
        if filename is not None:
            _query['filename'] = filename
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts/{id}/attachments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_by_type_in_blog_post(
        self,
        id: int,
        type: str,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        body_format: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content by type in blog post\n\nHTTP GET /blogposts/{id}/custom-content\nPath params:\n  - id (int)\nQuery params:\n  - type (str, required)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - body-format (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _query['type'] = type
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if body_format is not None:
            _query['body-format'] = body_format
        _body = None
        rel_path = '/blogposts/{id}/custom-content'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_labels(
        self,
        id: int,
        prefix: Optional[str] = None,
        sort: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels for blog post\n\nHTTP GET /blogposts/{id}/labels\nPath params:\n  - id (int)\nQuery params:\n  - prefix (str, optional)\n  - sort (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if prefix is not None:
            _query['prefix'] = prefix
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts/{id}/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_like_count(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get like count for blog post\n\nHTTP GET /blogposts/{id}/likes/count\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/blogposts/{id}/likes/count'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_like_users(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get account IDs of likes for blog post\n\nHTTP GET /blogposts/{id}/likes/users\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts/{id}/likes/users'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blogpost_content_properties(
        self,
        blogpost_id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for blog post\n\nHTTP GET /blogposts/{blogpost-id}/properties\nPath params:\n  - blogpost-id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'blogpost-id': blogpost_id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts/{blogpost-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_blogpost_property(
        self,
        blogpost_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for blog post\n\nHTTP POST /blogposts/{blogpost-id}/properties\nPath params:\n  - blogpost-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'blogpost-id': blogpost_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/blogposts/{blogpost-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blogpost_content_properties_by_id(
        self,
        blogpost_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for blog post by id\n\nHTTP GET /blogposts/{blogpost-id}/properties/{property-id}\nPath params:\n  - blogpost-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'blogpost-id': blogpost_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/blogposts/{blogpost-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_blogpost_property_by_id(
        self,
        blogpost_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for blog post by id\n\nHTTP PUT /blogposts/{blogpost-id}/properties/{property-id}\nPath params:\n  - blogpost-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'blogpost-id': blogpost_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/blogposts/{blogpost-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_blogpost_property_by_id(
        self,
        blogpost_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for blogpost by id\n\nHTTP DELETE /blogposts/{blogpost-id}/properties/{property-id}\nPath params:\n  - blogpost-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'blogpost-id': blogpost_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/blogposts/{blogpost-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for blog post\n\nHTTP GET /blogposts/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/blogposts/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_versions(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get blog post versions\n\nHTTP GET /blogposts/{id}/versions\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/blogposts/{id}/versions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_version_details(
        self,
        blogpost_id: int,
        version_number: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get version details for blog post version\n\nHTTP GET /blogposts/{blogpost-id}/versions/{version-number}\nPath params:\n  - blogpost-id (int)\n  - version-number (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'blogpost-id': blogpost_id,
            'version-number': version_number,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/blogposts/{blogpost-id}/versions/{version-number}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def convert_content_ids_to_content_types(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Convert content ids to content types\n\nHTTP POST /content/convert-ids-to-types\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/content/convert-ids-to-types'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_by_type(
        self,
        type: str,
        id: Optional[list[int]] = None,
        space_id: Optional[list[int]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        body_format: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content by type\n\nHTTP GET /custom-content\nQuery params:\n  - type (str, required)\n  - id (list[int], optional)\n  - space-id (list[int], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - body-format (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _query['type'] = type
        if id is not None:
            _query['id'] = id
        if space_id is not None:
            _query['space-id'] = space_id
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if body_format is not None:
            _query['body-format'] = body_format
        _body = None
        rel_path = '/custom-content'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_custom_content(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create custom content\n\nHTTP POST /custom-content\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/custom-content'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_by_id(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        version: Optional[int] = None,
        include_labels: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_versions: Optional[bool] = None,
        include_version: Optional[bool] = None,
        include_collaborators: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content by id\n\nHTTP GET /custom-content/{id}\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - version (int, optional)\n  - include-labels (bool, optional)\n  - include-properties (bool, optional)\n  - include-operations (bool, optional)\n  - include-versions (bool, optional)\n  - include-version (bool, optional)\n  - include-collaborators (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if version is not None:
            _query['version'] = version
        if include_labels is not None:
            _query['include-labels'] = include_labels
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_versions is not None:
            _query['include-versions'] = include_versions
        if include_version is not None:
            _query['include-version'] = include_version
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        _body = None
        rel_path = '/custom-content/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_custom_content(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update custom content\n\nHTTP PUT /custom-content/{id}\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/custom-content/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_custom_content(
        self,
        id: int,
        purge: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete custom content\n\nHTTP DELETE /custom-content/{id}\nPath params:\n  - id (int)\nQuery params:\n  - purge (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if purge is not None:
            _query['purge'] = purge
        _body = None
        rel_path = '/custom-content/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_attachments(
        self,
        id: int,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        status: Optional[list[str]] = None,
        mediaType: Optional[str] = None,
        filename: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachments for custom content\n\nHTTP GET /custom-content/{id}/attachments\nPath params:\n  - id (int)\nQuery params:\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - status (list[str], optional)\n  - mediaType (str, optional)\n  - filename (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if status is not None:
            _query['status'] = status
        if mediaType is not None:
            _query['mediaType'] = mediaType
        if filename is not None:
            _query['filename'] = filename
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/custom-content/{id}/attachments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_comments(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content comments\n\nHTTP GET /custom-content/{id}/footer-comments\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/custom-content/{id}/footer-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_labels(
        self,
        id: int,
        prefix: Optional[str] = None,
        sort: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels for custom content\n\nHTTP GET /custom-content/{id}/labels\nPath params:\n  - id (int)\nQuery params:\n  - prefix (str, optional)\n  - sort (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if prefix is not None:
            _query['prefix'] = prefix
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/custom-content/{id}/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for custom content\n\nHTTP GET /custom-content/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/custom-content/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_content_properties(
        self,
        custom_content_id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for custom content\n\nHTTP GET /custom-content/{custom-content-id}/properties\nPath params:\n  - custom-content-id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/custom-content/{custom-content-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_custom_content_property(
        self,
        custom_content_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for custom content\n\nHTTP POST /custom-content/{custom-content-id}/properties\nPath params:\n  - custom-content-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/custom-content/{custom-content-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_content_properties_by_id(
        self,
        custom_content_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for custom content by id\n\nHTTP GET /custom-content/{custom-content-id}/properties/{property-id}\nPath params:\n  - custom-content-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/custom-content/{custom-content-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_custom_content_property_by_id(
        self,
        custom_content_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for custom content by id\n\nHTTP PUT /custom-content/{custom-content-id}/properties/{property-id}\nPath params:\n  - custom-content-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/custom-content/{custom-content-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_custom_content_property_by_id(
        self,
        custom_content_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for custom content by id\n\nHTTP DELETE /custom-content/{custom-content-id}/properties/{property-id}\nPath params:\n  - custom-content-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/custom-content/{custom-content-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_labels(
        self,
        label_id: Optional[list[int]] = None,
        prefix: Optional[list[str]] = None,
        cursor: Optional[str] = None,
        sort: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels\n\nHTTP GET /labels\nQuery params:\n  - label-id (list[int], optional)\n  - prefix (list[str], optional)\n  - cursor (str, optional)\n  - sort (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if label_id is not None:
            _query['label-id'] = label_id
        if prefix is not None:
            _query['prefix'] = prefix
        if cursor is not None:
            _query['cursor'] = cursor
        if sort is not None:
            _query['sort'] = sort
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_label_attachments(
        self,
        id: int,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachments for label\n\nHTTP GET /labels/{id}/attachments\nPath params:\n  - id (int)\nQuery params:\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/labels/{id}/attachments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_label_blog_posts(
        self,
        id: int,
        space_id: Optional[list[int]] = None,
        body_format: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get blog posts for label\n\nHTTP GET /labels/{id}/blogposts\nPath params:\n  - id (int)\nQuery params:\n  - space-id (list[int], optional)\n  - body-format (Dict[str, Any], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if space_id is not None:
            _query['space-id'] = space_id
        if body_format is not None:
            _query['body-format'] = body_format
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/labels/{id}/blogposts'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_label_pages(
        self,
        id: int,
        space_id: Optional[list[int]] = None,
        body_format: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get pages for label\n\nHTTP GET /labels/{id}/pages\nPath params:\n  - id (int)\nQuery params:\n  - space-id (list[int], optional)\n  - body-format (Dict[str, Any], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if space_id is not None:
            _query['space-id'] = space_id
        if body_format is not None:
            _query['body-format'] = body_format
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/labels/{id}/pages'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_pages(
        self,
        id: Optional[list[int]] = None,
        space_id: Optional[list[int]] = None,
        sort: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        title: Optional[str] = None,
        body_format: Optional[Dict[str, Any]] = None,
        subtype: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get pages\n\nHTTP GET /pages\nQuery params:\n  - id (list[int], optional)\n  - space-id (list[int], optional)\n  - sort (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - title (str, optional)\n  - body-format (Dict[str, Any], optional)\n  - subtype (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if id is not None:
            _query['id'] = id
        if space_id is not None:
            _query['space-id'] = space_id
        if sort is not None:
            _query['sort'] = sort
        if status is not None:
            _query['status'] = status
        if title is not None:
            _query['title'] = title
        if body_format is not None:
            _query['body-format'] = body_format
        if subtype is not None:
            _query['subtype'] = subtype
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_pages_v1(
        self,
        modified_after: Optional[str] = None,
        modified_before: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        space_key: Optional[str] = None,
        page_ids: Optional[List[str]] = None,
        page_ids_operator: Optional[Literal["in", "not_in"]] = None,
        include_children: bool = False,
        within_ids: Optional[List[str]] = None,
        order_by: Optional[Literal["lastModified", "created", "title"]] = None,
        sort_order: Optional[Literal["asc", "desc"]] = None,
        expand: Optional[str] = None,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        time_offset_hours: int = 0,
        headers: Optional[Dict[str, Any]] = None,
        content_statuses: list[str] | None = None,
    ) -> HTTPResponse:
        """Fetch pages using v1 content-search API with time-based filtering.

        Supports both pagination types to handle different Confluence versions:
        - Offset-based (``start`` / ``limit``) for Data Center and Cloud v1
        - Cursor-based (``cursor`` / ``limit``) for Cloud v2 when available
        
        The API will return pagination info in ``_links.next`` which may contain
        either ``start=N`` (offset) or ``cursor=<token>`` depending on the API version.

        Args:
            modified_after: Filter pages modified after this datetime (ISO 8601)
            modified_before: Filter pages modified before this datetime (ISO 8601)
            created_after: Filter pages created after this datetime (ISO 8601)
            created_before: Filter pages created before this datetime (ISO 8601)
            space_key: Filter pages by specific space key
            page_ids: Filter specific pages by IDs (includes children if include_children=True)
            page_ids_operator: "in" to include pages, "not_in" to exclude (default: "in")
            include_children: Include child pages of specified page_ids (default: False)
            within_ids: Only these page ids, on top of any ``page_ids`` filter
            order_by: CQL sort field - lastModified, created, or title (default: None, API default).
                      Must be specified together with sort_order, or neither.
            sort_order: Sort direction - asc or desc (default: None, API default).
                        Must be specified together with order_by, or neither.
            expand: Comma-separated list of properties to expand (default: None, no expansion)
            start: Offset for pagination (0-based). Extract from _links.next ``start`` param.
            cursor: Cursor for pagination (base64 token). Extract from _links.next ``cursor`` param.
            limit: Number of results per page (default: Confluence API default, typically 25)
            time_offset_hours: Hours to offset date filters (default: 0, no offset).
                               Positive values: subtract from date (go back in time).
                               Negative values: add to date (go forward in time).

        Returns:
            HTTPResponse containing pages array with pagination links

        Raises:
            ValueError: If only one of order_by/sort_order is specified
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        _query: Dict[str, Any] = {}

        # Only add limit if specified, otherwise use API default
        if limit is not None:
            _query["limit"] = limit

        # Add expand parameter
        if expand:
            _query["expand"] = expand

        # Build CQL query for time filtering and ordering
        cql_parts = ["type=page"]

        # Add space filter if provided
        if space_key:
            cql_parts.append(f"space='{space_key}'")

        if within_ids:
            cql_parts.append(f"id in ({', '.join(within_ids)})")

        # Add page IDs filter with children support
        if page_ids:
            ids_str = ", ".join(page_ids)
            is_exclude = page_ids_operator == "not_in"

            if is_exclude:
                # Exclude pages: NOT (id in (...) OR ancestor in (...))
                if include_children:
                    cql_parts.append(f"NOT (id in ({ids_str}) OR ancestor in ({ids_str}))")
                else:
                    cql_parts.append(f"id not in ({ids_str})")
            else:
                # Include pages: (id in (...) OR ancestor in (...))
                if include_children:
                    cql_parts.append(f"(id in ({ids_str}) OR ancestor in ({ids_str}))")
                else:
                    cql_parts.append(f"id in ({ids_str})")

        if modified_after:
            formatted_date = _format_cql_date_with_offset(modified_after, time_offset_hours)
            cql_parts.append(f'lastModified > "{formatted_date}"')
        if modified_before:
            formatted_date = _format_cql_date_with_offset(modified_before, time_offset_hours)
            cql_parts.append(f'lastModified < "{formatted_date}"')
        if created_after:
            formatted_date = _format_cql_date_with_offset(created_after, time_offset_hours)
            cql_parts.append(f'created > "{formatted_date}"')
        if created_before:
            formatted_date = _format_cql_date_with_offset(created_before, time_offset_hours)
            cql_parts.append(f'created < "{formatted_date}"')

        # Combine filters
        cql_query = " AND ".join(cql_parts)

        # Add ordering only if both order_by and sort_order are specified
        if order_by is not None or sort_order is not None:
            if order_by is None or sort_order is None:
                raise ValueError("Both order_by and sort_order must be specified together, or neither")
            cql_query += f" order by {order_by} {sort_order}"

        _query["cql"] = cql_query
        if content_statuses:
            # The search holds current content only unless its context names other statuses (cqlcontext
            # ``contentStatuses``): an archived page is found only so.
            _query["cqlcontext"] = json.dumps({"contentStatuses": list(content_statuses)}, separators=(",", ":"))

        # Add pagination parameters (prefer cursor if both are provided)
        if cursor is not None:
            _query["cursor"] = cursor
        elif start is not None:
            _query["start"] = start

        url = self._v1_rest_api_base() + "/content/search"

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_blogposts_v1(
        self,
        modified_after: Optional[str] = None,
        modified_before: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        space_key: Optional[str] = None,
        blogpost_ids: Optional[List[str]] = None,
        blogpost_ids_operator: Optional[Literal["in", "not_in"]] = None,
        within_ids: Optional[List[str]] = None,
        order_by: Optional[Literal["lastModified", "created", "title"]] = None,
        sort_order: Optional[Literal["asc", "desc"]] = None,
        expand: Optional[str] = None,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        time_offset_hours: int = 0,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Fetch blogposts using v1 content-search API with time-based filtering.

        Supports both pagination types to handle different Confluence versions:
        - Offset-based (``start`` / ``limit``) for Data Center and Cloud v1
        - Cursor-based (``cursor`` / ``limit``) for Cloud v2 when available
        
        See ``get_pages_v1`` for full documentation on pagination handling.

        Args:
            modified_after: Filter blogposts modified after this datetime (ISO 8601)
            modified_before: Filter blogposts modified before this datetime (ISO 8601)
            created_after: Filter blogposts created after this datetime (ISO 8601)
            created_before: Filter blogposts created before this datetime (ISO 8601)
            space_key: Filter blogposts by specific space key
            blogpost_ids: Filter specific blogposts by IDs
            blogpost_ids_operator: "in" to include blogposts, "not_in" to exclude (default: "in")
            within_ids: Only these blog post ids, on top of any ``blogpost_ids`` filter
            order_by: CQL sort field - lastModified, created, or title (default: None, API default).
                      Must be specified together with sort_order, or neither.
            sort_order: Sort direction - asc or desc (default: None, API default).
                        Must be specified together with order_by, or neither.
            expand: Comma-separated list of properties to expand (default: None, no expansion)
            start: Offset for pagination (0-based). Extract from _links.next ``start`` param.
            cursor: Cursor for pagination (base64 token). Extract from _links.next ``cursor`` param.
            limit: Number of results per page (default: Confluence API default, typically 25)
            time_offset_hours: Hours to offset date filters (default: 0, no offset).
                               Positive values: subtract from date (go back in time).
                               Negative values: add to date (go forward in time).

        Returns:
            HTTPResponse containing blogposts array with pagination links

        Raises:
            ValueError: If only one of order_by/sort_order is specified
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        _query: Dict[str, Any] = {}

        # Only add limit if specified, otherwise use API default
        if limit is not None:
            _query["limit"] = limit

        # Add expand parameter
        if expand:
            _query["expand"] = expand

        # Build CQL query for time filtering and ordering
        cql_parts = ["type=blogpost"]

        # Add space filter if provided
        if space_key:
            cql_parts.append(f"space='{space_key}'")

        if within_ids:
            cql_parts.append(f"id in ({', '.join(within_ids)})")

        # Add blogpost IDs filter (no children for blogposts)
        if blogpost_ids:
            ids_str = ", ".join(blogpost_ids)
            is_exclude = blogpost_ids_operator == "not_in"

            if is_exclude:
                cql_parts.append(f"id not in ({ids_str})")
            else:
                cql_parts.append(f"id in ({ids_str})")

        if modified_after:
            formatted_date = _format_cql_date_with_offset(modified_after, time_offset_hours)
            cql_parts.append(f'lastModified > "{formatted_date}"')
        if modified_before:
            formatted_date = _format_cql_date_with_offset(modified_before, time_offset_hours)
            cql_parts.append(f'lastModified < "{formatted_date}"')
        if created_after:
            formatted_date = _format_cql_date_with_offset(created_after, time_offset_hours)
            cql_parts.append(f'created > "{formatted_date}"')
        if created_before:
            formatted_date = _format_cql_date_with_offset(created_before, time_offset_hours)
            cql_parts.append(f'created < "{formatted_date}"')

        # Combine filters
        cql_query = " AND ".join(cql_parts)

        # Add ordering only if both order_by and sort_order are specified
        if order_by is not None or sort_order is not None:
            if order_by is None or sort_order is None:
                raise ValueError("Both order_by and sort_order must be specified together, or neither")
            cql_query += f" order by {order_by} {sort_order}"

        _query["cql"] = cql_query

        # Add pagination parameters (prefer cursor if both are provided)
        if cursor is not None:
            _query["cursor"] = cursor
        elif start is not None:
            _query["start"] = start

        url = self._v1_rest_api_base() + "/content/search"

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_folders_v1(
        self,
        modified_after: Optional[str] = None,
        modified_before: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        space_key: Optional[str] = None,
        folder_ids: Optional[List[str]] = None,
        folder_ids_operator: Optional[Literal["in", "not_in"]] = None,
        order_by: Optional[Literal["lastModified", "created", "title"]] = None,
        sort_order: Optional[Literal["asc", "desc"]] = None,
        expand: Optional[str] = None,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        time_offset_hours: int = 0,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """List folders via v1 ``GET .../rest/api/content/search`` with CQL ``type=folder``.

        Supports both pagination types to handle different Confluence deployments:
        - Offset-based (``start`` / ``limit``) for Data Center and Cloud v1
        - Cursor-based (``cursor`` / ``limit``) for Confluence Cloud when available

        The API will return pagination info in ``_links.next`` which may contain
        either ``start=N`` (offset) or ``cursor=<token>`` depending on the API version.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        _query: Dict[str, Any] = {}

        if limit is not None:
            _query["limit"] = limit

        if expand:
            _query["expand"] = expand

        cql_parts = ["type=folder"]

        if space_key:
            cql_parts.append(f"space='{space_key}'")

        if folder_ids:
            ids_str = ", ".join(folder_ids)
            is_exclude = folder_ids_operator == "not_in"

            if is_exclude:
                cql_parts.append(f"id not in ({ids_str})")
            else:
                cql_parts.append(f"id in ({ids_str})")

        if modified_after:
            formatted_date = _format_cql_date_with_offset(modified_after, time_offset_hours)
            cql_parts.append(f'lastModified > "{formatted_date}"')
        if modified_before:
            formatted_date = _format_cql_date_with_offset(modified_before, time_offset_hours)
            cql_parts.append(f'lastModified < "{formatted_date}"')
        if created_after:
            formatted_date = _format_cql_date_with_offset(created_after, time_offset_hours)
            cql_parts.append(f'created > "{formatted_date}"')
        if created_before:
            formatted_date = _format_cql_date_with_offset(created_before, time_offset_hours)
            cql_parts.append(f'created < "{formatted_date}"')

        cql_query = " AND ".join(cql_parts)

        if order_by is not None or sort_order is not None:
            if order_by is None or sort_order is None:
                raise ValueError("Both order_by and sort_order must be specified together, or neither")
            cql_query += f" order by {order_by} {sort_order}"

        _query["cql"] = cql_query

        if cursor is not None:
            _query["cursor"] = cursor
        elif start is not None:
            _query["start"] = start

        url = self._v1_rest_api_base() + "/content/search"

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_comments_v1(
        self,
        space_key: str,
        modified_after: Optional[str] = None,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        time_offset_hours: int = 0,
        headers: Optional[dict[str, Any]] = None,
        content_type: str = "comment",
    ) -> HTTPResponse:
        """Comments (or attachments) of a space changed after a time, with the page or blog post each is on.

        v1 ``GET .../rest/api/content/search`` with CQL ``type=comment`` (or ``content_type``);
        ``container`` is expanded so each result names its page.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        if content_type not in ("comment", "attachment"):
            raise ValueError(f"Unsupported content type: {content_type}")
        cql_parts = [f"type={content_type}", f'space="{_escape_cql_literal(space_key)}"']
        if modified_after:
            formatted_date = _format_cql_date_with_offset(modified_after, time_offset_hours)
            cql_parts.append(f'lastModified > "{formatted_date}"')
        _query: dict[str, Any] = {"cql": " AND ".join(cql_parts), "expand": "container,version"}
        if limit is not None:
            _query["limit"] = limit
        if cursor is not None:
            _query["cursor"] = cursor
        elif start is not None:
            _query["start"] = start
        req = HTTPRequest(
            method="GET",
            url=self._v1_rest_api_base() + "/content/search",
            headers=_as_str_dict(dict(headers or {})),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def get_page_permissions_v1(
        self,
        page_id: str,
        expand: Optional[str] = None,
        headers: Optional[dict[str, Any]] = None,
        start: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> HTTPResponse:
        """Fetch page permissions using v1 content API.

        Args:
            page_id: The page ID
            expand: Properties to expand (default includes user/group details)
            start: Offset into each operation's user and group lists
            limit: Most users and most groups per operation in one response (Cloud default 100)

        Returns:
            HTTPResponse containing restrictions data
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        if expand:
            _query: Dict[str, Any] = {"expand": expand}
        else:
            _query: Dict[str, Any] = {}
        if start is not None:
            _query["start"] = start
        if limit is not None:
            _query["limit"] = limit
        _path: Dict[str, Any] = {"id": page_id}

        url = self._v1_rest_api_base() + _safe_format_url("/content/{id}/restriction", _path)

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_page_relevant_view_restrictions_v1(
        self,
        page_id: str,
        headers: Optional[Dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /rest/api/content/{id}/restriction/relevantViewRestrictions``.

        Data Center endpoint for effective view (read) restrictions on content.
        Returns ``viewContentRestrictions.results`` — each entry has
        ``operation``, ``restrictions.user``, and optionally ``restrictions.group``.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {"id": page_id}

        url = (
            self._v1_rest_api_base()
            + _safe_format_url(
                "/content/{id}/restriction/relevantViewRestrictions", _path
            )
        )

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query={},
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_content_restriction_by_operation_v1(
        self,
        content_id: str,
        operation_key: str,
        start: int = 0,
        limit: int = 200,
        headers: Optional[dict[str, Any]] = None,
    ) -> HTTPResponse:
        """``GET /rest/api/content/{id}/restriction/byOperation/{operationKey}`` (Data Center, every release from 9.1.0).

        An ``OperationRestriction``: ``operation`` and ``restrictions.user`` / ``restrictions.group``, each a page
        of ``results`` with ``start``, ``limit`` and ``size``. Restrictions set on this content only, not those it
        inherits from its ancestors.
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _path: dict[str, Any] = {"id": content_id, "operationKey": operation_key}
        url = self._v1_rest_api_base() + _safe_format_url(
            "/content/{id}/restriction/byOperation/{operationKey}", _path
        )
        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(dict(headers or {})),
            path=_as_str_dict(_path),
            query=_as_str_dict({"start": start, "limit": limit}),
            body=None,
        )
        return await self._client.execute(req)

    async def get_page_content_v1(
        self,
        page_id: str,
        expand: str = "body.storage,version,space",
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Fetch page content using v1 content API with expand parameter.

        Args:
            page_id: The page ID
            expand: Comma-separated properties to expand

        Returns:
            HTTPResponse containing page data with expanded properties
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        _query: Dict[str, Any] = {"expand": expand}
        _path: Dict[str, Any] = {"id": page_id}

        url = self._v1_rest_api_base() + _safe_format_url("/content/{id}", _path)

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_page_content_v2(
        self,
        page_id: str,
        body_format: str = "storage",
        headers: Optional[Dict[str, Any]] = None,
        status: list[str] | None = None,
    ) -> HTTPResponse:
        """Fetch page content using v2 pages API with body-format parameter.

        Args:
            page_id: The page ID
            status: The statuses the content may have (``status`` in the OpenAPI, a form-style array sent as one
                ``status`` key per value). The API states no default, so callers name the statuses they accept.
            body_format: Format for body content (storage, atlas_doc_format, etc.)

        Returns:
            HTTPResponse containing page data with formatted body
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        _query: Dict[str, Any] = {"body-format": body_format}
        _path: Dict[str, Any] = {"id": page_id}

        rel_path = "/pages/{id}"
        url = self.base_url + _safe_format_url(rel_path, _path)

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=list(_as_str_dict(_query).items()) + [("status", str(s)) for s in (status or [])],
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_blogpost_content_v2(
        self,
        blogpost_id: str,
        body_format: str = "export_view",
        headers: Optional[Dict[str, Any]] = None,
        status: list[str] | None = None,
    ) -> HTTPResponse:
        """Fetch blogpost content using v2 blogposts API with body-format parameter.

        Args:
            blogpost_id: The blogpost ID
            status: The statuses the content may have (``status`` in the OpenAPI, a form-style array sent as one
                ``status`` key per value). The API states no default, so callers name the statuses they accept.
            body_format: Format for body content (export_view, storage, atlas_doc_format, etc.)

        Returns:
            HTTPResponse containing blogpost data with formatted body
        """
        if self._client is None:
            raise ValueError("HTTP client is not initialized")
        _headers: Dict[str, Any] = dict(headers or {})

        _query: Dict[str, Any] = {"body-format": body_format}
        _path: Dict[str, Any] = {"id": blogpost_id}

        rel_path = "/blogposts/{id}"
        url = self.base_url + _safe_format_url(rel_path, _path)

        req = HTTPRequest(
            method="GET",
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=list(_as_str_dict(_query).items()) + [("status", str(s)) for s in (status or [])],
            body=None,
        )

        resp = await self._client.execute(req)
        return resp

    async def create_page(
        self,
        embedded: Optional[bool] = None,
        private: Optional[bool] = None,
        root_level: Optional[bool] = None,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create page\n\nHTTP POST /pages\nQuery params:\n  - embedded (bool, optional)\n  - private (bool, optional)\n  - root-level (bool, optional)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if embedded is not None:
            _query['embedded'] = embedded
        if private is not None:
            _query['private'] = private
        if root_level is not None:
            _query['root-level'] = root_level
        _body = body
        rel_path = '/pages'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_by_id(
        self,
        id: int,
        body_format: Optional[str] = None,
        get_draft: Optional[bool] = None,
        status: Optional[list[str]] = None,
        version: Optional[int] = None,
        include_labels: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_likes: Optional[bool] = None,
        include_versions: Optional[bool] = None,
        include_version: Optional[bool] = None,
        include_favorited_by_current_user_status: Optional[bool] = None,
        include_webresources: Optional[bool] = None,
        include_collaborators: Optional[bool] = None,
        include_direct_children: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get page by id\n\nHTTP GET /pages/{id}\nPath params:\n  - id (int)\nQuery params:\n  - body-format (str, optional) - One of: storage, atlas_doc_format, view, export_view, anonymous_export_view, styled_view, editor\n  - get-draft (bool, optional)\n  - status (list[str], optional)\n  - version (int, optional)\n  - include-labels (bool, optional)\n  - include-properties (bool, optional)\n  - include-operations (bool, optional)\n  - include-likes (bool, optional)\n  - include-versions (bool, optional)\n  - include-version (bool, optional)\n  - include-favorited-by-current-user-status (bool, optional)\n  - include-webresources (bool, optional)\n  - include-collaborators (bool, optional)\n  - include-direct-children (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if get_draft is not None:
            _query['get-draft'] = get_draft
        if status is not None:
            _query['status'] = status
        if version is not None:
            _query['version'] = version
        if include_labels is not None:
            _query['include-labels'] = include_labels
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_likes is not None:
            _query['include-likes'] = include_likes
        if include_versions is not None:
            _query['include-versions'] = include_versions
        if include_version is not None:
            _query['include-version'] = include_version
        if include_favorited_by_current_user_status is not None:
            _query['include-favorited-by-current-user-status'] = include_favorited_by_current_user_status
        if include_webresources is not None:
            _query['include-webresources'] = include_webresources
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        if include_direct_children is not None:
            _query['include-direct-children'] = include_direct_children
        _body = None
        rel_path = '/pages/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_page(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update page\n\nHTTP PUT /pages/{id}\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/pages/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_page(
        self,
        id: int,
        purge: Optional[bool] = None,
        draft: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete page\n\nHTTP DELETE /pages/{id}\nPath params:\n  - id (int)\nQuery params:\n  - purge (bool, optional)\n  - draft (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if purge is not None:
            _query['purge'] = purge
        if draft is not None:
            _query['draft'] = draft
        _body = None
        rel_path = '/pages/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_attachments(
        self,
        id: int,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        status: Optional[list[str]] = None,
        mediaType: Optional[str] = None,
        filename: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get attachments for page\n\nHTTP GET /pages/{id}/attachments\nPath params:\n  - id (int)\nQuery params:\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - status (list[str], optional)\n  - mediaType (str, optional)\n  - filename (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if status is not None:
            _query['status'] = status
        if mediaType is not None:
            _query['mediaType'] = mediaType
        if filename is not None:
            _query['filename'] = filename
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{id}/attachments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_by_type_in_page(
        self,
        id: int,
        type: str,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        body_format: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content by type in page\n\nHTTP GET /pages/{id}/custom-content\nPath params:\n  - id (int)\nQuery params:\n  - type (str, required)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - body-format (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _query['type'] = type
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if body_format is not None:
            _query['body-format'] = body_format
        _body = None
        rel_path = '/pages/{id}/custom-content'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_labels(
        self,
        id: int,
        prefix: Optional[str] = None,
        sort: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels for page\n\nHTTP GET /pages/{id}/labels\nPath params:\n  - id (int)\nQuery params:\n  - prefix (str, optional)\n  - sort (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if prefix is not None:
            _query['prefix'] = prefix
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{id}/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_like_count(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get like count for page\n\nHTTP GET /pages/{id}/likes/count\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/pages/{id}/likes/count'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_like_users(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get account IDs of likes for page\n\nHTTP GET /pages/{id}/likes/users\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{id}/likes/users'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for page\n\nHTTP GET /pages/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/pages/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_content_properties(
        self,
        page_id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for page\n\nHTTP GET /pages/{page-id}/properties\nPath params:\n  - page-id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'page-id': page_id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{page-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_page_property(
        self,
        page_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for page\n\nHTTP POST /pages/{page-id}/properties\nPath params:\n  - page-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'page-id': page_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/pages/{page-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_content_properties_by_id(
        self,
        page_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for page by id\n\nHTTP GET /pages/{page-id}/properties/{property-id}\nPath params:\n  - page-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'page-id': page_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/pages/{page-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_page_property_by_id(
        self,
        page_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for page by id\n\nHTTP PUT /pages/{page-id}/properties/{property-id}\nPath params:\n  - page-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'page-id': page_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/pages/{page-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_page_property_by_id(
        self,
        page_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for page by id\n\nHTTP DELETE /pages/{page-id}/properties/{property-id}\nPath params:\n  - page-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'page-id': page_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/pages/{page-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def post_redact_page(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Redact Content in a Confluence Page\n\nHTTP POST /pages/{id}/redact\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/pages/{id}/redact'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def post_redact_blog(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Redact Content in a Confluence Blog Post\n\nHTTP POST /blogposts/{id}/redact\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/blogposts/{id}/redact'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_page_title(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update page title\n\nHTTP PUT /pages/{id}/title\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/pages/{id}/title'
        url = self.base_url + _safe_format_url(rel_path, _path)
        
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_versions(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get page versions\n\nHTTP GET /pages/{id}/versions\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/pages/{id}/versions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_whiteboard(
        self,
        private: Optional[bool] = None,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create whiteboard\n\nHTTP POST /whiteboards\nQuery params:\n  - private (bool, optional)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if private is not None:
            _query['private'] = private
        _body = body
        rel_path = '/whiteboards'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_by_id(
        self,
        id: int,
        include_collaborators: Optional[bool] = None,
        include_direct_children: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get whiteboard by id\n\nHTTP GET /whiteboards/{id}\nPath params:\n  - id (int)\nQuery params:\n  - include-collaborators (bool, optional)\n  - include-direct-children (bool, optional)\n  - include-operations (bool, optional)\n  - include-properties (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        if include_direct_children is not None:
            _query['include-direct-children'] = include_direct_children
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_properties is not None:
            _query['include-properties'] = include_properties
        _body = None
        rel_path = '/whiteboards/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_whiteboard(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete whiteboard\n\nHTTP DELETE /whiteboards/{id}\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/whiteboards/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_content_properties(
        self,
        id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for whiteboard\n\nHTTP GET /whiteboards/{id}/properties\nPath params:\n  - id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/whiteboards/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_whiteboard_property(
        self,
        id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for whiteboard\n\nHTTP POST /whiteboards/{id}/properties\nPath params:\n  - id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/whiteboards/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_content_properties_by_id(
        self,
        whiteboard_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for whiteboard by id\n\nHTTP GET /whiteboards/{whiteboard-id}/properties/{property-id}\nPath params:\n  - whiteboard-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'whiteboard-id': whiteboard_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/whiteboards/{whiteboard-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_whiteboard_property_by_id(
        self,
        whiteboard_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for whiteboard by id\n\nHTTP PUT /whiteboards/{whiteboard-id}/properties/{property-id}\nPath params:\n  - whiteboard-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'whiteboard-id': whiteboard_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/whiteboards/{whiteboard-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_whiteboard_property_by_id(
        self,
        whiteboard_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for whiteboard by id\n\nHTTP DELETE /whiteboards/{whiteboard-id}/properties/{property-id}\nPath params:\n  - whiteboard-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'whiteboard-id': whiteboard_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/whiteboards/{whiteboard-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for a whiteboard\n\nHTTP GET /whiteboards/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/whiteboards/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_direct_children(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get direct children of a whiteboard\n\nHTTP GET /whiteboards/{id}/direct-children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/whiteboards/{id}/direct-children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_descendants(
        self,
        id: int,
        limit: Optional[int] = None,
        depth: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get descendants of a whiteboard\n\nHTTP GET /whiteboards/{id}/descendants\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)\n  - depth (int, optional)\n  - cursor (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        if depth is not None:
            _query['depth'] = depth
        if cursor is not None:
            _query['cursor'] = cursor
        _body = None
        rel_path = '/whiteboards/{id}/descendants'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_ancestors(
        self,
        id: int,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get all ancestors of whiteboard\n\nHTTP GET /whiteboards/{id}/ancestors\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/whiteboards/{id}/ancestors'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_database(
        self,
        private: Optional[bool] = None,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create database\n\nHTTP POST /databases\nQuery params:\n  - private (bool, optional)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if private is not None:
            _query['private'] = private
        _body = body
        rel_path = '/databases'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_by_id(
        self,
        id: int,
        include_collaborators: Optional[bool] = None,
        include_direct_children: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get database by id\n\nHTTP GET /databases/{id}\nPath params:\n  - id (int)\nQuery params:\n  - include-collaborators (bool, optional)\n  - include-direct-children (bool, optional)\n  - include-operations (bool, optional)\n  - include-properties (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        if include_direct_children is not None:
            _query['include-direct-children'] = include_direct_children
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_properties is not None:
            _query['include-properties'] = include_properties
        _body = None
        rel_path = '/databases/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_database(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete database\n\nHTTP DELETE /databases/{id}\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/databases/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_content_properties(
        self,
        id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for database\n\nHTTP GET /databases/{id}/properties\nPath params:\n  - id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/databases/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_database_property(
        self,
        id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for database\n\nHTTP POST /databases/{id}/properties\nPath params:\n  - id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/databases/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_content_properties_by_id(
        self,
        database_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for database by id\n\nHTTP GET /databases/{database-id}/properties/{property-id}\nPath params:\n  - database-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'database-id': database_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/databases/{database-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_database_property_by_id(
        self,
        database_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for database by id\n\nHTTP PUT /databases/{database-id}/properties/{property-id}\nPath params:\n  - database-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'database-id': database_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/databases/{database-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_database_property_by_id(
        self,
        database_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for database by id\n\nHTTP DELETE /databases/{database-id}/properties/{property-id}\nPath params:\n  - database-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'database-id': database_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/databases/{database-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for a database\n\nHTTP GET /databases/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/databases/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_direct_children(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get direct children of a database\n\nHTTP GET /databases/{id}/direct-children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/databases/{id}/direct-children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_descendants(
        self,
        id: int,
        limit: Optional[int] = None,
        depth: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get descendants of a database\n\nHTTP GET /databases/{id}/descendants\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)\n  - depth (int, optional)\n  - cursor (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        if depth is not None:
            _query['depth'] = depth
        if cursor is not None:
            _query['cursor'] = cursor
        _body = None
        rel_path = '/databases/{id}/descendants'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_ancestors(
        self,
        id: int,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get all ancestors of database\n\nHTTP GET /databases/{id}/ancestors\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/databases/{id}/ancestors'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_smart_link(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create Smart Link in the content tree\n\nHTTP POST /embeds\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/embeds'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_by_id(
        self,
        id: int,
        include_collaborators: Optional[bool] = None,
        include_direct_children: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get Smart Link in the content tree by id\n\nHTTP GET /embeds/{id}\nPath params:\n  - id (int)\nQuery params:\n  - include-collaborators (bool, optional)\n  - include-direct-children (bool, optional)\n  - include-operations (bool, optional)\n  - include-properties (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        if include_direct_children is not None:
            _query['include-direct-children'] = include_direct_children
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_properties is not None:
            _query['include-properties'] = include_properties
        _body = None
        rel_path = '/embeds/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_smart_link(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete Smart Link in the content tree\n\nHTTP DELETE /embeds/{id}\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/embeds/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_content_properties(
        self,
        id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for Smart Link in the content tree\n\nHTTP GET /embeds/{id}/properties\nPath params:\n  - id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/embeds/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_smart_link_property(
        self,
        id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for Smart Link in the content tree\n\nHTTP POST /embeds/{id}/properties\nPath params:\n  - id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/embeds/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_content_properties_by_id(
        self,
        embed_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for Smart Link in the content tree by id\n\nHTTP GET /embeds/{embed-id}/properties/{property-id}\nPath params:\n  - embed-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'embed-id': embed_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/embeds/{embed-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_smart_link_property_by_id(
        self,
        embed_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for Smart Link in the content tree by id\n\nHTTP PUT /embeds/{embed-id}/properties/{property-id}\nPath params:\n  - embed-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'embed-id': embed_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/embeds/{embed-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_smart_link_property_by_id(
        self,
        embed_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for Smart Link in the content tree by id\n\nHTTP DELETE /embeds/{embed-id}/properties/{property-id}\nPath params:\n  - embed-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'embed-id': embed_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/embeds/{embed-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for a Smart Link in the content tree\n\nHTTP GET /embeds/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/embeds/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_direct_children(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get direct children of a Smart Link\n\nHTTP GET /embeds/{id}/direct-children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/embeds/{id}/direct-children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_descendants(
        self,
        id: int,
        limit: Optional[int] = None,
        depth: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get descendants of a smart link\n\nHTTP GET /embeds/{id}/descendants\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)\n  - depth (int, optional)\n  - cursor (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        if depth is not None:
            _query['depth'] = depth
        if cursor is not None:
            _query['cursor'] = cursor
        _body = None
        rel_path = '/embeds/{id}/descendants'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_smart_link_ancestors(
        self,
        id: int,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get all ancestors of Smart Link in content tree\n\nHTTP GET /embeds/{id}/ancestors\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/embeds/{id}/ancestors'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_folder(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create folder\n\nHTTP POST /folders\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/folders'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_by_id(
        self,
        id: int,
        include_collaborators: Optional[bool] = None,
        include_direct_children: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get folder by id\n\nHTTP GET /folders/{id}\nPath params:\n  - id (int)\nQuery params:\n  - include-collaborators (bool, optional)\n  - include-direct-children (bool, optional)\n  - include-operations (bool, optional)\n  - include-properties (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if include_collaborators is not None:
            _query['include-collaborators'] = include_collaborators
        if include_direct_children is not None:
            _query['include-direct-children'] = include_direct_children
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_properties is not None:
            _query['include-properties'] = include_properties
        _body = None
        rel_path = '/folders/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_folder(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete folder\n\nHTTP DELETE /folders/{id}\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/folders/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_content_properties(
        self,
        id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for folder\n\nHTTP GET /folders/{id}/properties\nPath params:\n  - id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/folders/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_folder_property(
        self,
        id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for folder\n\nHTTP POST /folders/{id}/properties\nPath params:\n  - id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/folders/{id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_content_properties_by_id(
        self,
        folder_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for folder by id\n\nHTTP GET /folders/{folder-id}/properties/{property-id}\nPath params:\n  - folder-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'folder-id': folder_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/folders/{folder-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_folder_property_by_id(
        self,
        folder_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for folder by id\n\nHTTP PUT /folders/{folder-id}/properties/{property-id}\nPath params:\n  - folder-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'folder-id': folder_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/folders/{folder-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_folder_property_by_id(
        self,
        folder_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for folder by id\n\nHTTP DELETE /folders/{folder-id}/properties/{property-id}\nPath params:\n  - folder-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'folder-id': folder_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/folders/{folder-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for a folder\n\nHTTP GET /folders/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/folders/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_direct_children(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get direct children of a folder\n\nHTTP GET /folders/{id}/direct-children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/folders/{id}/direct-children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_descendants(
        self,
        id: int,
        limit: Optional[int] = None,
        depth: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get descendants of folder\n\nHTTP GET /folders/{id}/descendants\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)\n  - depth (int, optional)\n  - cursor (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        if depth is not None:
            _query['depth'] = depth
        if cursor is not None:
            _query['cursor'] = cursor
        _body = None
        rel_path = '/folders/{id}/descendants'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_folder_ancestors(
        self,
        id: int,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get all ancestors of folder\n\nHTTP GET /folders/{id}/ancestors\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/folders/{id}/ancestors'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_version_details(
        self,
        page_id: int,
        version_number: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get version details for page version\n\nHTTP GET /pages/{page-id}/versions/{version-number}\nPath params:\n  - page-id (int)\n  - version-number (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'page-id': page_id,
            'version-number': version_number,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/pages/{page-id}/versions/{version-number}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_versions(
        self,
        custom_content_id: int,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content versions\n\nHTTP GET /custom-content/{custom-content-id}/versions\nPath params:\n  - custom-content-id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/custom-content/{custom-content-id}/versions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_version_details(
        self,
        custom_content_id: int,
        version_number: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get version details for custom content version\n\nHTTP GET /custom-content/{custom-content-id}/versions/{version-number}\nPath params:\n  - custom-content-id (int)\n  - version-number (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'custom-content-id': custom_content_id,
            'version-number': version_number,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/custom-content/{custom-content-id}/versions/{version-number}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_spaces(
        self,
        ids: Optional[list[int]] = None,
        keys: Optional[list[str]] = None,
        type: Optional[str] = None,
        status: Optional[str] = None,
        labels: Optional[list[str]] = None,
        favorited_by: Optional[str] = None,
        not_favorited_by: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        description_format: Optional[Dict[str, Any]] = None,
        include_icon: Optional[bool] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get spaces\n\nHTTP GET /spaces\nQuery params:\n  - ids (list[int], optional)\n  - keys (list[str], optional)\n  - type (str, optional)\n  - status (str, optional)\n  - labels (list[str], optional)\n  - favorited-by (str, optional)\n  - not-favorited-by (str, optional)\n  - sort (Dict[str, Any], optional)\n  - description-format (Dict[str, Any], optional)\n  - include-icon (bool, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if ids is not None:
            _query['ids'] = ids
        if keys is not None:
            _query['keys'] = keys
        if type is not None:
            _query['type'] = type
        if status is not None:
            _query['status'] = status
        if labels is not None:
            _query['labels'] = labels
        if favorited_by is not None:
            _query['favorited-by'] = favorited_by
        if not_favorited_by is not None:
            _query['not-favorited-by'] = not_favorited_by
        if sort is not None:
            _query['sort'] = sort
        if description_format is not None:
            _query['description-format'] = description_format
        if include_icon is not None:
            _query['include-icon'] = include_icon
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_space(
        self,
        space_key: Optional[str] = None,
        name: Optional[str] = None,
        description: str = "",
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Create space using v1 API (v2 is restricted to RBAC-enabled sites).
        
        Args:
            space_key: The space key (uppercase alphanumeric)
            name: The display name for the space
            description: Optional description for the space
            body: Optional full body payload (overrides space_key/name/description if provided)
            headers: Optional headers
            
        Returns:
            HTTPResponse from the create operation
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        if body is None:
            if not space_key or not name:
                raise ValueError("Either provide body or both space_key and name")
            body = {
                "key": space_key,
                "name": name,
                "description": {"plain": {"value": description, "representation": "plain"}}
            }

        url = self._v1_rest_api_base() + "/space"
        _headers: Dict[str, Any] = dict(headers or {})

        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers) if _headers else self._client.headers.copy(),
            path={},
            query={},
            body=body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_by_id(
        self,
        id: int,
        description_format: Optional[Dict[str, Any]] = None,
        include_icon: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_properties: Optional[bool] = None,
        include_permissions: Optional[bool] = None,
        include_role_assignments: Optional[bool] = None,
        include_labels: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space by id\n\nHTTP GET /spaces/{id}\nPath params:\n  - id (int)\nQuery params:\n  - description-format (Dict[str, Any], optional)\n  - include-icon (bool, optional)\n  - include-operations (bool, optional)\n  - include-properties (bool, optional)\n  - include-permissions (bool, optional)\n  - include-role-assignments (bool, optional)\n  - include-labels (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if description_format is not None:
            _query['description-format'] = description_format
        if include_icon is not None:
            _query['include-icon'] = include_icon
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_permissions is not None:
            _query['include-permissions'] = include_permissions
        if include_role_assignments is not None:
            _query['include-role-assignments'] = include_role_assignments
        if include_labels is not None:
            _query['include-labels'] = include_labels
        _body = None
        rel_path = '/spaces/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_posts_in_space(
        self,
        id: int,
        sort: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        title: Optional[str] = None,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get blog posts in space\n\nHTTP GET /spaces/{id}/blogposts\nPath params:\n  - id (int)\nQuery params:\n  - sort (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - title (str, optional)\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if sort is not None:
            _query['sort'] = sort
        if status is not None:
            _query['status'] = status
        if title is not None:
            _query['title'] = title
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{id}/blogposts'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_labels(
        self,
        id: int,
        prefix: Optional[str] = None,
        sort: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels for space\n\nHTTP GET /spaces/{id}/labels\nPath params:\n  - id (int)\nQuery params:\n  - prefix (str, optional)\n  - sort (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if prefix is not None:
            _query['prefix'] = prefix
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{id}/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_content_labels(
        self,
        id: int,
        prefix: Optional[str] = None,
        sort: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get labels for space content\n\nHTTP GET /spaces/{id}/content/labels\nPath params:\n  - id (int)\nQuery params:\n  - prefix (str, optional)\n  - sort (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if prefix is not None:
            _query['prefix'] = prefix
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{id}/content/labels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_custom_content_by_type_in_space(
        self,
        id: int,
        type: str,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        body_format: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get custom content by type in space\n\nHTTP GET /spaces/{id}/custom-content\nPath params:\n  - id (int)\nQuery params:\n  - type (str, required)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - body-format (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _query['type'] = type
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if body_format is not None:
            _query['body-format'] = body_format
        _body = None
        rel_path = '/spaces/{id}/custom-content'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for space\n\nHTTP GET /spaces/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/spaces/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_pages_in_space(
        self,
        id: str,
        depth: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        title: Optional[str] = None,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get pages in space\n\nHTTP GET /spaces/{id}/pages\nPath params:\n  - id (int)\nQuery params:\n  - depth (str, optional)\n  - sort (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - title (str, optional)\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if depth is not None:
            _query['depth'] = depth
        if sort is not None:
            _query['sort'] = sort
        if status is not None:
            _query['status'] = status
        if title is not None:
            _query['title'] = title
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{id}/pages'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_properties(
        self,
        space_id: int,
        key: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space properties in space\n\nHTTP GET /spaces/{space-id}/properties\nPath params:\n  - space-id (int)\nQuery params:\n  - key (str, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'space-id': space_id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{space-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_space_property(
        self,
        space_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create space property in space\n\nHTTP POST /spaces/{space-id}/properties\nPath params:\n  - space-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'space-id': space_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/spaces/{space-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_property_by_id(
        self,
        space_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space property by id\n\nHTTP GET /spaces/{space-id}/properties/{property-id}\nPath params:\n  - space-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'space-id': space_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/spaces/{space-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_space_property_by_id(
        self,
        space_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update space property by id\n\nHTTP PUT /spaces/{space-id}/properties/{property-id}\nPath params:\n  - space-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'space-id': space_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/spaces/{space-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_space_property_by_id(
        self,
        space_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete space property by id\n\nHTTP DELETE /spaces/{space-id}/properties/{property-id}\nPath params:\n  - space-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'space-id': space_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/spaces/{space-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_permissions_assignments(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space permissions assignments\n\nHTTP GET /spaces/{id}/permissions\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{id}/permissions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_available_space_permissions(
        self,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get available space permissions\n\nHTTP GET /space-permissions\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/space-permissions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )

        resp = await self._client.execute(req)
        return resp

    async def get_available_space_roles(
        self,
        space_id: Optional[str] = None,
        role_type: Optional[str] = None,
        principal_id: Optional[str] = None,
        principal_type: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get available space roles\n\nHTTP GET /space-roles\nQuery params:\n  - space-id (str, optional)\n  - role-type (str, optional)\n  - principal-id (str, optional)\n  - principal-type (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if space_id is not None:
            _query['space-id'] = space_id
        if role_type is not None:
            _query['role-type'] = role_type
        if principal_id is not None:
            _query['principal-id'] = principal_id
        if principal_type is not None:
            _query['principal-type'] = principal_type
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/space-roles'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_roles_by_id(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space role by ID\n\nHTTP GET /space-roles/{id}\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/space-roles/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_role_mode(
        self,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space role mode\n\nHTTP GET /space-role-mode"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/space-role-mode'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_role_assignments(
        self,
        id: int,
        role_id: Optional[str] = None,
        role_type: Optional[str] = None,
        principal_id: Optional[str] = None,
        principal_type: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space role assignments\n\nHTTP GET /spaces/{id}/role-assignments\nPath params:\n  - id (int)\nQuery params:\n  - role-id (str, optional)\n  - role-type (str, optional)\n  - principal-id (str, optional)\n  - principal-type (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if role_id is not None:
            _query['role-id'] = role_id
        if role_type is not None:
            _query['role-type'] = role_type
        if principal_id is not None:
            _query['principal-id'] = principal_id
        if principal_type is not None:
            _query['principal-type'] = principal_type
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/spaces/{id}/role-assignments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def set_space_role_assignments(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Set space role assignments\n\nHTTP POST /spaces/{id}/role-assignments\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/spaces/{id}/role-assignments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_footer_comments(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get footer comments for page\n\nHTTP GET /pages/{id}/footer-comments\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if status is not None:
            _query['status'] = status
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{id}/footer-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_inline_comments(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        resolution_status: Optional[list[str]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get inline comments for page\n\nHTTP GET /pages/{id}/inline-comments\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - resolution-status (list[str], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if status is not None:
            _query['status'] = status
        if resolution_status is not None:
            _query['resolution-status'] = resolution_status
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{id}/inline-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_footer_comments(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get footer comments for blog post\n\nHTTP GET /blogposts/{id}/footer-comments\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if status is not None:
            _query['status'] = status
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts/{id}/footer-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_inline_comments(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        status: Optional[list[str]] = None,
        resolution_status: Optional[list[str]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get inline comments for blog post\n\nHTTP GET /blogposts/{id}/inline-comments\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - status (list[str], optional)\n  - resolution-status (list[str], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if status is not None:
            _query['status'] = status
        if resolution_status is not None:
            _query['resolution-status'] = resolution_status
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/blogposts/{id}/inline-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_comments(
        self,
        body_format: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get footer comments\n\nHTTP GET /footer-comments\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/footer-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_footer_comment(
        self,
        blogPostId: Optional[str] = None,
        pageId: Optional[str] = None,
        parentCommentId: Optional[str] = None,
        attachmentId: Optional[str] = None,
        customContentId: Optional[str] = None,
        body_body: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create footer comment\n\nHTTP POST /footer-comments\nBody (application/json) fields:\n  - blogPostId (str, optional)\n  - pageId (str, optional)\n  - parentCommentId (str, optional)\n  - attachmentId (str, optional)\n  - customContentId (str, optional)\n  - body (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if blogPostId is not None:
            _body['blogPostId'] = blogPostId
        if pageId is not None:
            _body['pageId'] = pageId
        if parentCommentId is not None:
            _body['parentCommentId'] = parentCommentId
        if attachmentId is not None:
            _body['attachmentId'] = attachmentId
        if customContentId is not None:
            _body['customContentId'] = customContentId
        if body_body is not None:
            _body['body'] = body_body
        rel_path = '/footer-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_comment_by_id(
        self,
        comment_id: int,
        body_format: Optional[Dict[str, Any]] = None,
        version: Optional[int] = None,
        include_properties: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_likes: Optional[bool] = None,
        include_versions: Optional[bool] = None,
        include_version: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get footer comment by id\n\nHTTP GET /footer-comments/{comment-id}\nPath params:\n  - comment-id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - version (int, optional)\n  - include-properties (bool, optional)\n  - include-operations (bool, optional)\n  - include-likes (bool, optional)\n  - include-versions (bool, optional)\n  - include-version (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if version is not None:
            _query['version'] = version
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_likes is not None:
            _query['include-likes'] = include_likes
        if include_versions is not None:
            _query['include-versions'] = include_versions
        if include_version is not None:
            _query['include-version'] = include_version
        _body = None
        rel_path = '/footer-comments/{comment-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_footer_comment(
        self,
        comment_id: int,
        version: Optional[Dict[str, Any]] = None,
        body_body: Optional[str] = None,
        _links: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update footer comment\n\nHTTP PUT /footer-comments/{comment-id}\nPath params:\n  - comment-id (int)\nBody (application/json) fields:\n  - version (Dict[str, Any], optional)\n  - body (str, optional)\n  - _links (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if version is not None:
            _body['version'] = version
        if body_body is not None:
            _body['body'] = body_body
        if _links is not None:
            _body['_links'] = _links
        rel_path = '/footer-comments/{comment-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_footer_comment(
        self,
        comment_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete footer comment\n\nHTTP DELETE /footer-comments/{comment-id}\nPath params:\n  - comment-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/footer-comments/{comment-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_comment_children(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get children footer comments\n\nHTTP GET /footer-comments/{id}/children\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/footer-comments/{id}/children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_like_count(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get like count for footer comment\n\nHTTP GET /footer-comments/{id}/likes/count\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/footer-comments/{id}/likes/count'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_like_users(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get account IDs of likes for footer comment\n\nHTTP GET /footer-comments/{id}/likes/users\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/footer-comments/{id}/likes/users'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_comment_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for footer comment\n\nHTTP GET /footer-comments/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/footer-comments/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_comment_versions(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get footer comment versions\n\nHTTP GET /footer-comments/{id}/versions\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/footer-comments/{id}/versions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_footer_comment_version_details(
        self,
        id: int,
        version_number: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get version details for footer comment version\n\nHTTP GET /footer-comments/{id}/versions/{version-number}\nPath params:\n  - id (int)\n  - version-number (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
            'version-number': version_number,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/footer-comments/{id}/versions/{version-number}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_comments(
        self,
        body_format: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get inline comments\n\nHTTP GET /inline-comments\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/inline-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_inline_comment(
        self,
        blogPostId: Optional[str] = None,
        pageId: Optional[str] = None,
        parentCommentId: Optional[str] = None,
        body_body: Optional[str] = None,
        inlineCommentProperties: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create inline comment\n\nHTTP POST /inline-comments\nBody (application/json) fields:\n  - blogPostId (str, optional)\n  - pageId (str, optional)\n  - parentCommentId (str, optional)\n  - body (str, optional)\n  - inlineCommentProperties (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if blogPostId is not None:
            _body['blogPostId'] = blogPostId
        if pageId is not None:
            _body['pageId'] = pageId
        if parentCommentId is not None:
            _body['parentCommentId'] = parentCommentId
        if body_body is not None:
            _body['body'] = body_body
        if inlineCommentProperties is not None:
            _body['inlineCommentProperties'] = inlineCommentProperties
        rel_path = '/inline-comments'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_comment_by_id(
        self,
        comment_id: int,
        body_format: Optional[Dict[str, Any]] = None,
        version: Optional[int] = None,
        include_properties: Optional[bool] = None,
        include_operations: Optional[bool] = None,
        include_likes: Optional[bool] = None,
        include_versions: Optional[bool] = None,
        include_version: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get inline comment by id\n\nHTTP GET /inline-comments/{comment-id}\nPath params:\n  - comment-id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - version (int, optional)\n  - include-properties (bool, optional)\n  - include-operations (bool, optional)\n  - include-likes (bool, optional)\n  - include-versions (bool, optional)\n  - include-version (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if version is not None:
            _query['version'] = version
        if include_properties is not None:
            _query['include-properties'] = include_properties
        if include_operations is not None:
            _query['include-operations'] = include_operations
        if include_likes is not None:
            _query['include-likes'] = include_likes
        if include_versions is not None:
            _query['include-versions'] = include_versions
        if include_version is not None:
            _query['include-version'] = include_version
        _body = None
        rel_path = '/inline-comments/{comment-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_inline_comment(
        self,
        comment_id: int,
        version: Optional[Dict[str, Any]] = None,
        body_body: Optional[str] = None,
        resolved: Optional[bool] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update inline comment\n\nHTTP PUT /inline-comments/{comment-id}\nPath params:\n  - comment-id (int)\nBody (application/json) fields:\n  - version (Dict[str, Any], optional)\n  - body (str, optional)\n  - resolved (bool, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if version is not None:
            _body['version'] = version
        if body_body is not None:
            _body['body'] = body_body
        if resolved is not None:
            _body['resolved'] = resolved
        rel_path = '/inline-comments/{comment-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_inline_comment(
        self,
        comment_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete inline comment\n\nHTTP DELETE /inline-comments/{comment-id}\nPath params:\n  - comment-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/inline-comments/{comment-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_comment_children(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get children inline comments\n\nHTTP GET /inline-comments/{id}/children\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/inline-comments/{id}/children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_like_count(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get like count for inline comment\n\nHTTP GET /inline-comments/{id}/likes/count\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/inline-comments/{id}/likes/count'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_like_users(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get account IDs of likes for inline comment\n\nHTTP GET /inline-comments/{id}/likes/users\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/inline-comments/{id}/likes/users'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_comment_operations(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get permitted operations for inline comment\n\nHTTP GET /inline-comments/{id}/operations\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/inline-comments/{id}/operations'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_comment_versions(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get inline comment versions\n\nHTTP GET /inline-comments/{id}/versions\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/inline-comments/{id}/versions'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_inline_comment_version_details(
        self,
        id: int,
        version_number: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get version details for inline comment version\n\nHTTP GET /inline-comments/{id}/versions/{version-number}\nPath params:\n  - id (int)\n  - version-number (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
            'version-number': version_number,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/inline-comments/{id}/versions/{version-number}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_comment_content_properties(
        self,
        comment_id: int,
        key: Optional[str] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content properties for comment\n\nHTTP GET /comments/{comment-id}/properties\nPath params:\n  - comment-id (int)\nQuery params:\n  - key (str, optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        if key is not None:
            _query['key'] = key
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/comments/{comment-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_comment_property(
        self,
        comment_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create content property for comment\n\nHTTP POST /comments/{comment-id}/properties\nPath params:\n  - comment-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        rel_path = '/comments/{comment-id}/properties'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_comment_content_properties_by_id(
        self,
        comment_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get content property for comment by id\n\nHTTP GET /comments/{comment-id}/properties/{property-id}\nPath params:\n  - comment-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/comments/{comment-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_comment_property_by_id(
        self,
        comment_id: int,
        property_id: int,
        key: Optional[str] = None,
        value: Optional[str] = None,
        version: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update content property for comment by id\n\nHTTP PUT /comments/{comment-id}/properties/{property-id}\nPath params:\n  - comment-id (int)\n  - property-id (int)\nBody (application/json) fields:\n  - key (str, optional)\n  - value (str, optional)\n  - version (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body: Dict[str, Any] = {}
        if key is not None:
            _body['key'] = key
        if value is not None:
            _body['value'] = value
        if version is not None:
            _body['version'] = version
        rel_path = '/comments/{comment-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_comment_property_by_id(
        self,
        comment_id: int,
        property_id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete content property for comment by id\n\nHTTP DELETE /comments/{comment-id}/properties/{property-id}\nPath params:\n  - comment-id (int)\n  - property-id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'comment-id': comment_id,
            'property-id': property_id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/comments/{comment-id}/properties/{property-id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_tasks(
        self,
        body_format: Optional[Dict[str, Any]] = None,
        include_blank_tasks: Optional[bool] = None,
        status: Optional[str] = None,
        task_id: Optional[list[int]] = None,
        space_id: Optional[list[int]] = None,
        page_id: Optional[list[int]] = None,
        blogpost_id: Optional[list[int]] = None,
        created_by: Optional[list[str]] = None,
        assigned_to: Optional[list[str]] = None,
        completed_by: Optional[list[str]] = None,
        created_at_from: Optional[int] = None,
        created_at_to: Optional[int] = None,
        due_at_from: Optional[int] = None,
        due_at_to: Optional[int] = None,
        completed_at_from: Optional[int] = None,
        completed_at_to: Optional[int] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get tasks\n\nHTTP GET /tasks\nQuery params:\n  - body-format (Dict[str, Any], optional)\n  - include-blank-tasks (bool, optional)\n  - status (str, optional)\n  - task-id (list[int], optional)\n  - space-id (list[int], optional)\n  - page-id (list[int], optional)\n  - blogpost-id (list[int], optional)\n  - created-by (list[str], optional)\n  - assigned-to (list[str], optional)\n  - completed-by (list[str], optional)\n  - created-at-from (int, optional)\n  - created-at-to (int, optional)\n  - due-at-from (int, optional)\n  - due-at-to (int, optional)\n  - completed-at-from (int, optional)\n  - completed-at-to (int, optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        if include_blank_tasks is not None:
            _query['include-blank-tasks'] = include_blank_tasks
        if status is not None:
            _query['status'] = status
        if task_id is not None:
            _query['task-id'] = task_id
        if space_id is not None:
            _query['space-id'] = space_id
        if page_id is not None:
            _query['page-id'] = page_id
        if blogpost_id is not None:
            _query['blogpost-id'] = blogpost_id
        if created_by is not None:
            _query['created-by'] = created_by
        if assigned_to is not None:
            _query['assigned-to'] = assigned_to
        if completed_by is not None:
            _query['completed-by'] = completed_by
        if created_at_from is not None:
            _query['created-at-from'] = created_at_from
        if created_at_to is not None:
            _query['created-at-to'] = created_at_to
        if due_at_from is not None:
            _query['due-at-from'] = due_at_from
        if due_at_to is not None:
            _query['due-at-to'] = due_at_to
        if completed_at_from is not None:
            _query['completed-at-from'] = completed_at_from
        if completed_at_to is not None:
            _query['completed-at-to'] = completed_at_to
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/tasks'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_task_by_id(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get task by id\n\nHTTP GET /tasks/{id}\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        _body = None
        rel_path = '/tasks/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def update_task(
        self,
        id: int,
        body_format: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update task\n\nHTTP PUT /tasks/{id}\nPath params:\n  - id (int)\nQuery params:\n  - body-format (Dict[str, Any], optional)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if body_format is not None:
            _query['body-format'] = body_format
        _body = body
        rel_path = '/tasks/{id}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_child_pages(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get child pages\n\nHTTP GET /pages/{id}/children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/pages/{id}/children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_child_custom_content(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get child custom content\n\nHTTP GET /custom-content/{id}/children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/custom-content/{id}/children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_direct_children(
        self,
        id: int,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        sort: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get direct children of a page\n\nHTTP GET /pages/{id}/direct-children\nPath params:\n  - id (int)\nQuery params:\n  - cursor (str, optional)\n  - limit (int, optional)\n  - sort (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        if sort is not None:
            _query['sort'] = sort
        _body = None
        rel_path = '/pages/{id}/direct-children'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_ancestors(
        self,
        id: int,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get all ancestors of page\n\nHTTP GET /pages/{id}/ancestors\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/pages/{id}/ancestors'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_descendants(
        self,
        id: int,
        limit: Optional[int] = None,
        depth: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get descendants of page\n\nHTTP GET /pages/{id}/descendants\nPath params:\n  - id (int)\nQuery params:\n  - limit (int, optional)\n  - depth (int, optional)\n  - cursor (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if limit is not None:
            _query['limit'] = limit
        if depth is not None:
            _query['depth'] = depth
        if cursor is not None:
            _query['cursor'] = cursor
        _body = None
        rel_path = '/pages/{id}/descendants'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def create_bulk_user_lookup(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create bulk user lookup using ids\n\nHTTP POST /users-bulk\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/users-bulk'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def check_access_by_email(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Check site access for a list of emails\n\nHTTP POST /user/access/check-access-by-email\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/user/access/check-access-by-email'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def invite_by_email(
        self,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Invite a list of emails to the site\n\nHTTP POST /user/access/invite-by-email\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/user/access/invite-by-email'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_data_policy_metadata(
        self,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get data policy metadata for the workspace\n\nHTTP GET /data-policies/metadata"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/data-policies/metadata'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_data_policy_spaces(
        self,
        ids: Optional[list[int]] = None,
        keys: Optional[list[str]] = None,
        sort: Optional[Dict[str, Any]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get spaces with data policies\n\nHTTP GET /data-policies/spaces\nQuery params:\n  - ids (list[int], optional)\n  - keys (list[str], optional)\n  - sort (Dict[str, Any], optional)\n  - cursor (str, optional)\n  - limit (int, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        if ids is not None:
            _query['ids'] = ids
        if keys is not None:
            _query['keys'] = keys
        if sort is not None:
            _query['sort'] = sort
        if cursor is not None:
            _query['cursor'] = cursor
        if limit is not None:
            _query['limit'] = limit
        _body = None
        rel_path = '/data-policies/spaces'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_classification_levels(
        self,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get list of classification levels\n\nHTTP GET /classification-levels"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {}
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/classification-levels'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_space_default_classification_level(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get space default classification level\n\nHTTP GET /spaces/{id}/classification-level/default\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/spaces/{id}/classification-level/default'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def put_space_default_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update space default classification level\n\nHTTP PUT /spaces/{id}/classification-level/default\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/spaces/{id}/classification-level/default'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_space_default_classification_level(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Delete space default classification level\n\nHTTP DELETE /spaces/{id}/classification-level/default\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/spaces/{id}/classification-level/default'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_page_classification_level(
        self,
        id: int,
        status: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get page classification level\n\nHTTP GET /pages/{id}/classification-level\nPath params:\n  - id (int)\nQuery params:\n  - status (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if status is not None:
            _query['status'] = status
        _body = None
        rel_path = '/pages/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def put_page_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update page classification level\n\nHTTP PUT /pages/{id}/classification-level\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/pages/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def post_page_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Reset page classification level\n\nHTTP POST /pages/{id}/classification-level/reset\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/pages/{id}/classification-level/reset'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_blog_post_classification_level(
        self,
        id: int,
        status: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get blog post classification level\n\nHTTP GET /blogposts/{id}/classification-level\nPath params:\n  - id (int)\nQuery params:\n  - status (str, optional)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        if status is not None:
            _query['status'] = status
        _body = None
        rel_path = '/blogposts/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def put_blog_post_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update blog post classification level\n\nHTTP PUT /blogposts/{id}/classification-level\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/blogposts/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def post_blog_post_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Reset blog post classification level\n\nHTTP POST /blogposts/{id}/classification-level/reset\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/blogposts/{id}/classification-level/reset'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_whiteboard_classification_level(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get whiteboard classification level\n\nHTTP GET /whiteboards/{id}/classification-level\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/whiteboards/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def put_whiteboard_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update whiteboard classification level\n\nHTTP PUT /whiteboards/{id}/classification-level\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/whiteboards/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def post_whiteboard_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Reset whiteboard classification level\n\nHTTP POST /whiteboards/{id}/classification-level/reset\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/whiteboards/{id}/classification-level/reset'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_database_classification_level(
        self,
        id: int,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Get database classification level\n\nHTTP GET /databases/{id}/classification-level\nPath params:\n  - id (int)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/databases/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def put_database_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Update database classification level\n\nHTTP PUT /databases/{id}/classification-level\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/databases/{id}/classification-level'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def post_database_classification_level(
        self,
        id: int,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Reset database classification level\n\nHTTP POST /databases/{id}/classification-level/reset\nPath params:\n  - id (int)\nBody: application/json (Any)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'id': id,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/databases/{id}/classification-level/reset'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='POST',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def put_forge_app_property(
        self,
        propertyKey: str,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Create or update a Forge app property.\n\nHTTP PUT /app/properties/{propertyKey}\nPath params:\n  - propertyKey (str)\nBody: application/json (Dict[str, Any])"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _headers.setdefault('Content-Type', 'application/json')
        _path: Dict[str, Any] = {
            'propertyKey': propertyKey,
        }
        _query: Dict[str, Any] = {}
        _body = body
        rel_path = '/app/properties/{propertyKey}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def delete_forge_app_property(
        self,
        propertyKey: str,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Auto-generated from OpenAPI: Deletes a Forge app property.\n\nHTTP DELETE /app/properties/{propertyKey}\nPath params:\n  - propertyKey (str)"""
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _headers: Dict[str, Any] = dict(headers or {})
        _path: Dict[str, Any] = {
            'propertyKey': propertyKey,
        }
        _query: Dict[str, Any] = {}
        _body = None
        rel_path = '/app/properties/{propertyKey}'
        url = self.base_url + _safe_format_url(rel_path, _path)
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=_as_str_dict(_headers),
            path=_as_str_dict(_path),
            query=_as_str_dict(_query),
            body=_body,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_groups(
        self,
        start: Optional[int] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Get groups with offset-based pagination

        HTTP GET /wiki/rest/api/group

        Args:
            start: Starting index for pagination (default: 0)
            limit: Number of results per page (default: 200)
            headers: Additional headers

        Returns:
            HTTPResponse with group data
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}

        if start is not None:
            _query['start'] = start
        if limit is not None:
            _query['limit'] = limit

        # v1 REST base: Cloud (…/wiki or …/wiki/api/v2) and DC (plain host) via _v1_rest_api_base()
        base = self._v1_rest_api_base()
        url = f"{base}/group"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def search_users(
        self,
        cql: Optional[str] = None,
        start: Optional[int] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Search users with CQL query

        HTTP GET /wiki/rest/api/search/user

        Args:
            cql: CQL query string (e.g., "type=user")
            start: Starting index for pagination (default: 0)
            limit: Number of results per page (default: 1000)
            headers: Additional headers

        Returns:
            HTTPResponse with user search results
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}

        if cql is not None:
            _query['cql'] = cql
        if start is not None:
            _query['start'] = start
        if limit is not None:
            _query['limit'] = limit

        base = self._v1_rest_api_base()
        url = f"{base}/search/user"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    def _jira_user_search_url(self) -> Optional[str]:
        """The site's Jira Cloud user search URL; None on Data Center/Server or an unrecognized host,
        where Jira is a separate instance with its own auth."""
        # Determine Jira API URL based on base_url pattern
        url: Optional[str] = None
        
        if "/ex/confluence/" in self.base_url:
            # OAuth/Bearer Token Cloud: proxy pattern
            # base_url: https://api.atlassian.com/ex/confluence/{cloud_id}/wiki/api/v2
            # Jira URL: https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/user/search
            try:
                cloud_id = self.base_url.split("/ex/confluence/")[1].split("/")[0]
                if cloud_id:
                    url = f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/user/search"
            except (IndexError, ValueError):
                pass
        
        else:
            # API_TOKEN Cloud: direct pattern - validate domain properly
            # base_url: https://yoursite.atlassian.net/wiki/api/v2
            # Jira URL: https://yoursite.atlassian.net/rest/api/3/user/search
            try:
                parsed = urlparse(self.base_url)
                # Security: verify domain ends with .atlassian.net (not just contains it)
                # This prevents URL injection attacks like "evil.com/phishing?.atlassian.net"
                # hostname, not netloc: netloc carries the port and any userinfo
                host = (parsed.hostname or '').lower()
                if host.endswith('.atlassian.net') or host == 'atlassian.net':
                    # Construct Jira URL using verified domain
                    jira_base = f"{parsed.scheme}://{parsed.netloc}"
                    url = f"{jira_base}/rest/api/3/user/search"
            except Exception:
                pass
        return url

    async def search_jira_users(self, query: str, max_results: int = 50) -> Optional[HTTPResponse]:
        """GET /rest/api/3/user/search on the site's Jira Cloud, which matches the query against accountId,
        displayName and email. None when the site has no Jira Cloud user search."""
        url = self._jira_user_search_url()
        if not url:
            return None
        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict({}),
            path={},
            query=_as_str_dict({'query': query, 'maxResults': str(max_results)}),
            body=None,
        )
        return await self._client.execute(req)

    async def find_user_account_id_by_email(self, email: str) -> Optional[str]:
        """
        Resolve an Atlassian accountId from email via Jira user search.

        Used when Confluence user search omits emails that users keep private.
        Supports all Atlassian Cloud auth types (OAuth, API_TOKEN, BEARER_TOKEN).
        Not supported for Data Center/Server deployments.
        """
        normalized_email = (email or "").strip()
        if not normalized_email or "@" not in normalized_email:
            return None
        
        response = await self.search_jira_users(normalized_email)
        if not response:
            return None
        
        # Handle rate limiting explicitly (429 Too Many Requests)
        if response.status == HttpStatusCode.TOO_MANY_REQUESTS.value:
            # Raise exception so caller can distinguish rate limit from "not found"
            raise Exception(f"Jira API rate limit exceeded (HTTP 429) for email search: {normalized_email}")
        
        if response.status != HttpStatusCode.OK.value:
            return None

        results = response.json()
        if not isinstance(results, list) or not results:
            return None

        # The /rest/api/3/user/search endpoint uses 'query' which matches against
        # accountId, displayName, AND email. This can return multiple results if
        # another user's display name contains the email string.
        # Strategy: prefer exact email match when visible, fall back to single fuzzy match.
        exact_matches = [
            u for u in results
            if (u.get("emailAddress") or "").lower() == normalized_email.lower()
        ]
        
        if len(exact_matches) == 1:
            user = exact_matches[0]
        elif len(results) == 1 and not _matched_by_something_else(results[0], normalized_email):
            user = results[0]
        else:
            # Multiple results with no exact email match — ambiguous, skip
            return None

        account_id = user.get("accountId")
        account_type = user.get("accountType", "")
        
        # Filter out non-workspace accounts (bots, JSM customers)
        # Only accept "atlassian" accounts or empty string (for compatibility)
        if not account_id or account_type not in ("atlassian", ""):
            return None
        # A deactivated account must not be linked back to the connector.
        if not user.get("active", True):
            return None

        return account_id

    async def get_group_members(
        self,
        group_id: str,
        start: Optional[int] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Get members of a specific group

        HTTP GET /wiki/rest/api/group/{group_id}/membersByGroupId

        Args:
            group_id: The group ID
            start: Starting index for pagination (default: 0)
            limit: Number of results per page (default: 200)
            headers: Additional headers

        Returns:
            HTTPResponse with group member data
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}

        if start is not None:
            _query['start'] = start
        if limit is not None:
            _query['limit'] = limit

        base = self._v1_rest_api_base()
        url = f"{base}/group/{quote(str(group_id), safe='')}/membersByGroupId"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_group_members_by_name(
        self,
        group_name: str,
        start: Optional[int] = None,
        limit: Optional[int] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Get members of a group by group name.

        ``GET /wiki/rest/api/group/{groupName}/member``

        This endpoint works on both Confluence Cloud and Confluence Data Center,
        and is preferred over ``membersByGroupId`` (which requires a numeric/UUID
        group ID that may not be present in older DC versions).

        Response shape (same for Cloud and DC):
          {
            "results": [
              {
                # Cloud:  "accountId": "..."  — UUID, stable identifier
                # DC v1:  "userKey": "...", "username": "..." — stable identifier; no accountId
                "displayName": "...",
                "email": "..."     # Cloud: always present; DC: may be absent for some users
              },
              ...
            ],
            "start": 0,
            "limit": 200,
            "size": 5
          }

        Note on missing emails (DC):
          Elasticsearch/Elastic reference implementation identifies DC users by
          ``userKey`` + ``username``, bypassing the need for email entirely.
          Our connector uses email as the primary identifier; when email is absent,
          callers should attempt a follow-up ``GET /rest/api/user?key={userKey}``
          to resolve the full profile (which usually includes email).
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {}

        if start is not None:
            _query['start'] = start
        if limit is not None:
            _query['limit'] = limit

        base = self._v1_rest_api_base()
        url = f"{base}/group/{quote(str(group_name), safe='')}/member"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_user_by_key(
        self,
        user_key: str,
        expand: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
        lookup_as: Literal["key", "accountId"] = "key",
    ) -> HTTPResponse:
        """Fetch a single user by ``userKey`` (DC) or ``accountId`` (Cloud).

        ``GET /wiki/rest/api/user?key={userKey}``         (DC v1 / Server username)
        ``GET /wiki/rest/api/user?accountId={id}``       (Cloud v1 — required for Cloud IDs)

        On Confluence Cloud, group members expose ``accountId``; passing that value
        as ``?key=`` returns **400** — callers must set ``lookup_as="accountId"``.

        Args:
            user_key: User key (DC) or Atlassian account ID (Cloud), depending on ``lookup_as``.
            lookup_as: Which query parameter to send (``key`` vs ``accountId``).

        Cloud v1 / DC v1 response shape:
          {
            # Cloud:  "accountId": "...", "email": "...", "displayName": "...", "type": "known"
            # DC v1:  "userKey": "...", "username": "...", "email": "...", "displayName": "..."
            #          (email is usually present on the full user record even if absent in list)
          }
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        if lookup_as == "accountId":
            _query: Dict[str, Any] = {"accountId": user_key}
        else:
            _query = {"key": user_key}
        if expand:
            _query['expand'] = expand

        base = self._v1_rest_api_base()
        url = f"{base}/user"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_audit_logs(
        self,
        start_date: Optional[int] = None,
        end_date: Optional[int] = None,
        start: int = 0,
        limit: int = 1000,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Fetch audit logs from Confluence with date range filtering.

        Uses the Confluence REST API audit endpoint to retrieve audit records.
        This is useful for tracking permission changes that don't update
        the page's lastModified timestamp.

        HTTP GET /wiki/rest/api/audit

        Args:
            start_date: Start of date range in milliseconds (Unix epoch * 1000)
            end_date: End of date range in milliseconds (Unix epoch * 1000)
            start: Pagination offset (default: 0)
            limit: Number of results per page (default: 1000, max: 1000)
            headers: Additional headers

        Returns:
            HTTPResponse with audit log records in format:
            {
                "results": [
                    {
                        "author": {"displayName": "...", "accountId": "..."},
                        "creationDate": 1764074955065,
                        "summary": "Content restriction added",
                        "category": "Permissions",
                        "affectedObject": {"name": "...", "objectType": "User|Group"},
                        "changedValues": [...],
                        "associatedObjects": [
                            {"name": "Page Title", "objectType": "Page|Blog"},
                            {"name": "Space Name", "objectType": "Space"}
                        ]
                    }
                ],
                "start": 0,
                "limit": 1000,
                "size": 100,
                "_links": {...}
            }
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {
            'start': start,
            'limit': limit,
        }

        if start_date is not None:
            _query['startDate'] = start_date
        if end_date is not None:
            _query['endDate'] = end_date

        # Use v1 REST audit base (Cloud + DC)
        base = self._v1_rest_api_base()
        url = f"{base}/audit"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def get_auditing_events_v1(
        self,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        limit: int = 100,
        page_cursor: Optional[str] = None,
        categories: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Fetch audit events from Confluence Data Center Auditing API.

        Uses the /rest/auditing/1.0/events endpoint available on DC.
        This is the replacement for the legacy /rest/api/audit endpoint on DC 10.x+.

        HTTP GET /rest/auditing/1.0/events

        Args:
            from_date: Start of date range in ISO-8601 UTC format (YYYY-MM-DDTHH:MM:SS.000Z)
            to_date: End of date range in ISO-8601 UTC format (YYYY-MM-DDTHH:MM:SS.000Z)
            limit: Number of results per page (default: 100)
            page_cursor: Pagination cursor from previous response's pagingInfo.nextPageCursor
            categories: Server-side filter (e.g. "Pages and Blogs") to reduce noise
            headers: Additional headers

        Returns:
            HTTPResponse with audit events in format:
            {
                "entities": [
                    {
                        "timestamp": "2026-06-09T14:04:28.902Z",
                        "type": {
                            "category": "Pages and Blogs",
                            "action": "Content restriction added"
                        },
                        "affectedObjects": [
                            {"name": "My Page", "type": "Page", "id": "131103"},
                            {"name": "Soft dev", "type": "Space", "id": "65547"}
                        ],
                        "changedValues": [...],
                        "author": {"displayName": "...", "accountId": "..."}
                    }
                ],
                "pagingInfo": {
                    "lastPage": true,
                    "nextPageCursor": null,
                    "size": 1
                }
            }

        Note:
            This endpoint is DC-specific. Cloud should continue using get_audit_logs().
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})
        _query: Dict[str, Any] = {
            'limit': limit,
        }

        if from_date is not None:
            _query['from'] = from_date
        if to_date is not None:
            _query['to'] = to_date
        if page_cursor is not None:
            _query['pageCursor'] = page_cursor
        if categories is not None:
            _query['categories'] = categories

        # Convert /rest/api base to /rest/auditing/1.0 while preserving context path
        base = self._v1_rest_api_base()
        auditing_base = base.replace('/rest/api', '/rest/auditing/1.0')
        url = f"{auditing_base}/events"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def search_content_by_titles(
        self,
        titles: list[str],
        content_type: Optional[str] = None,
        expand: str = "version,space,history.lastUpdated,ancestors",
        limit: int = 200,
        headers: Optional[Dict[str, Any]] = None,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        content_statuses: list[str] | None = None,
    ) -> HTTPResponse:
        """Search for content (pages/blogs) by their titles using CQL.

        Uses the Confluence REST API content search endpoint with CQL query
        to find pages and blogposts by their titles.

        HTTP GET /wiki/rest/api/content/search

        Args:
            titles: List of content titles to search for
            content_type: Filter by type - "page", "blogpost", or None for both
            expand: Comma-separated properties to expand
            limit: Max results to return (default: 200)
            headers: Additional headers
            start: Offset of the page to read, from the previous page's ``_links.next``
            cursor: Cursor of the page to read, from the previous page's ``_links.next``
            content_statuses: Statuses to search (cqlcontext ``contentStatuses``); the search holds current content
                only otherwise

        Returns:
            HTTPResponse with matching content items

        Example:
            # Search for specific pages
            response = await datasource.search_content_by_titles(
                titles=["My Page", "Another Page"],
                content_type="page"
            )
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        if not titles:
            raise ValueError('At least one title is required')

        _headers: Dict[str, Any] = dict(headers or {})

        # Build CQL query: title IN ("Title1", "Title2", ...)
        escaped_titles = [_escape_cql_literal(title) for title in titles]
        titles_str = ', '.join(f'"{title}"' for title in escaped_titles)
        cql = f'title IN ({titles_str})'

        # Add content type filter if specified
        if content_type:
            cql = f'{cql} AND type="{content_type}"'

        _query: Dict[str, Any] = {
            'cql': cql,
            'limit': limit,
        }

        if expand:
            _query['expand'] = expand
        if start is not None:
            _query['start'] = start
        if cursor:
            _query['cursor'] = cursor
        if content_statuses:
            _query['cqlcontext'] = json.dumps({"contentStatuses": list(content_statuses)}, separators=(",", ":"))

        # v1 content search (Cloud + DC)
        url = f"{self._v1_rest_api_base()}/content/search"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def search_spaces_cql(
        self,
        search_term: Optional[str] = None,
        limit: int = 25,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Search spaces using CQL for fuzzy matching.

        Uses the Confluence v1 REST API search endpoint with CQL query
        to support fuzzy search by space name or key.

        Supports both pagination types to handle different Confluence versions:
        - Offset-based (``start`` / ``limit``) for Data Center and Cloud v1
        - Cursor-based (``cursor`` / ``limit``) for Cloud v2 when available

        HTTP GET /wiki/rest/api/search

        Args:
            search_term: Search term for space name/key (uses ~ for fuzzy match)
            limit: Max results per page (default 25)
            start: Offset for pagination (0-based). Extract from _links.next ``start`` param.
            cursor: Cursor for pagination (base64 token). Extract from _links.next ``cursor`` param.
            headers: Additional headers

        Returns:
            HTTPResponse with matching spaces:
            {
                "results": [
                    {
                        "space": {"id": "...", "key": "...", "name": "..."},
                        ...
                    }
                ],
                "_links": {"next": "..."}
            }
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})

        # Build CQL query for space search with fuzzy matching
        # Format: type=space and space.title ~ "term"
        escaped_term = _escape_cql_literal(search_term)
        cql = f'type=space and space.title ~ "{escaped_term}*"'

        _query: Dict[str, Any] = {
            'cql': cql,
            'limit': limit
        }
        
        # Add pagination parameters (prefer cursor if both are provided)
        if cursor is not None:
            _query['cursor'] = cursor
        elif start is not None:
            _query['start'] = start

        # v1 CQL search (Cloud + DC)
        url = f"{self._v1_rest_api_base()}/search"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def search_pages_cql(
        self,
        search_term: str,
        space_id: Optional[str] = None,
        limit: int = 25,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Search pages using CQL for fuzzy title matching.

        Uses the Confluence v1 REST API search endpoint with CQL query
        to support fuzzy search by page title.

        Supports both pagination types to handle different Confluence versions:
        - Offset-based (``start`` / ``limit``) for Data Center and Cloud v1
        - Cursor-based (``cursor`` / ``limit``) for Cloud v2 when available

        HTTP GET /wiki/rest/api/search

        Args:
            search_term: Search term for page title (uses ~ for fuzzy match)
            space_id: Optional space ID to filter pages
            limit: Max results per page (default 25)
            start: Offset for pagination (0-based). Extract from _links.next ``start`` param.
            cursor: Cursor for pagination (base64 token). Extract from _links.next ``cursor`` param.
            headers: Additional headers

        Returns:
            HTTPResponse with matching pages:
            {
                "results": [
                    {
                        "content": {"id": "...", "title": "...", "type": "page"},
                        ...
                    }
                ],
                "_links": {"next": "..."}
            }
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})

        # Build CQL query for page search with fuzzy matching
        escaped_term = _escape_cql_literal(search_term)
        cql_parts = [f'title ~ "{escaped_term}*"', 'type=page']
        if space_id:
            cql_parts.append(await self._cql_space_clause(space_id))

        cql = ' and '.join(cql_parts)

        _query: Dict[str, Any] = {
            'cql': cql,
            'limit': limit
        }

        # Add pagination parameters (prefer cursor if both are provided)
        if cursor is not None:
            _query['cursor'] = cursor
        elif start is not None:
            _query['start'] = start

        # v1 CQL search (Cloud + DC)
        url = f"{self._v1_rest_api_base()}/search"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def search_full_text(
        self,
        query: Optional[str] = None,
        space_id: Optional[str] = None,
        content_types: Optional[List[str]] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        contributor: Optional[str] = None,
        creator: Optional[str] = None,
        mention: Optional[str] = None,
        last_modifier: Optional[str] = None,
        last_modified_after: Optional[str] = None,
        last_modified_before: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        labels: Optional[List[str]] = None,
        order_by: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Full-text + structured search across Confluence content using the platform search API.

        Uses the Confluence v1 REST API ``GET /wiki/rest/api/search`` endpoint. Combines
        free-text body search (``siteSearch ~``) with optional authorship, date, label,
        and ORDER BY filters — the same toolbox the Atlassian "Recently worked on" /
        "Advanced search" UIs build on.

        At least one substantive filter must be set (``query``, an authorship slot, a
        date slot, or ``labels``); ``space_id`` and ``content_types`` are scoping
        modifiers and don't count on their own. Calling with nothing set raises
        ``ValueError`` rather than producing an unbounded query.

        Args:
            query: Free-text search across title + body + comments + labels.
                   Mapped to CQL ``siteSearch ~ "<query>"``. When empty/None the clause
                   is omitted (so authorship-only / label-only queries don't 400).
            space_id: Optional space key or numeric ID to restrict the search.
            content_types: Types to include, e.g. ["page", "blogpost"]. Default both.
            limit: Max results (capped at 50 by Confluence).
            cursor: Pagination cursor from a previous response.
            contributor: CQL value for ``contributor = <value>``. Pass the literal
                         ``currentUser()`` (no quotes) for the calling user, or a
                         double-quoted accountId like ``"abc-123"`` for someone else.
            creator: Same format, mapped to ``creator = <value>``.
            mention: Same format, mapped to ``mention = <value>``.
            last_modifier: Same format, mapped to ``lastModifier = <value>``.
            last_modified_after: ISO date (``"2026-05-01"``) or CQL function call
                                 (``now("-7d")``). Mapped to ``lastmodified >= ...``.
            last_modified_before: same, mapped to ``lastmodified <= ...``.
            created_after: same, mapped to ``created >= ...``.
            created_before: same, mapped to ``created <= ...``.
            labels: List of label names. Mapped to ``label in ("a", "b")``.
            order_by: CQL ORDER BY clause, e.g. ``"lastmodified desc"`` or
                      ``"created asc, title asc"``. Appended verbatim — caller is
                      expected to validate format before passing.
            headers: Additional HTTP headers.

        Raises:
            ValueError: when no substantive filter is set, so the call cannot
                        accidentally fan out to every page in the instance.

        Returns:
            HTTPResponse with CQL search results.
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})

        types = content_types or ["page", "blogpost"]
        # Build CQL type clause
        if len(types) == 1:
            type_clause = f'type="{types[0]}"'
        else:
            type_list = ', '.join(f'"{t}"' for t in types)
            type_clause = f'type in ({type_list})'

        # Helper: ISO dates get quoted; CQL function calls (limited whitelist
        # of date-math functions) are passed through unquoted.
        #
        # The whitelist is intentional. The earlier permissive ``^[A-Za-z_]+\(.*\)$``
        # regex matched any-name-followed-by-anything-in-parens, so a value
        # like ``now()) OR foo()`` slipped through and was injected into the
        # CQL grammar producing ``lastmodified >= now()) OR foo()`` — a
        # working CQL-injection primitive when the value comes from
        # LLM-controlled prompt content. The whitelist below covers every
        # CQL date function Atlassian documents and only accepts those exact
        # spellings with optionally-quoted-numeric-offset arguments.
        _CQL_DATE_FUNC_RE = re.compile(
            r'^(?:now|today|yesterday|'
            r'startOfDay|startOfWeek|startOfMonth|startOfYear|'
            r'endOfDay|endOfWeek|endOfMonth|endOfYear)'
            r'\(\s*'
            r'(?:"[+-]?\d+[smhdwMy]?"|\'[+-]?\d+[smhdwMy]?\'|[+-]?\d+[smhdwMy]?)?'
            r'\s*\)$'
        )

        def _temporal_clause(field: str, op: str, value: str) -> str:
            v = (value or '').strip()
            if _CQL_DATE_FUNC_RE.match(v):
                return f'{field} {op} {v}'
            return f'{field} {op} "{_escape_cql_literal(v)}"'

        cql_parts: List[str] = []

        # 1. Free-text clause — only when a non-empty query is provided. The
        # empty-query branch is omitted to avoid HTTP 400 on `siteSearch ~ ""`.
        escaped_query = _escape_cql_literal(query.strip() if query else '')
        if escaped_query:
            cql_parts.append(f'siteSearch ~ "{escaped_query}"')

        # 2. Authorship clauses — `_validate_authorship_value` enforces that
        # each slot is either `currentUser()` or `"<accountId>"`. Anything else
        # (a bare name, an email, an unquoted accountId) raises ValueError up
        # front rather than producing a silent zero-result Confluence query.
        if contributor:
            cql_parts.append(f'contributor = {_validate_authorship_value("contributor", contributor)}')
        if creator:
            cql_parts.append(f'creator = {_validate_authorship_value("creator", creator)}')
        if mention:
            cql_parts.append(f'mention = {_validate_authorship_value("mention", mention)}')
        if last_modifier:
            cql_parts.append(f'lastModifier = {_validate_authorship_value("last_modifier", last_modifier)}')

        # 3. Temporal clauses
        if last_modified_after:
            cql_parts.append(_temporal_clause('lastmodified', '>=', last_modified_after))
        if last_modified_before:
            cql_parts.append(_temporal_clause('lastmodified', '<=', last_modified_before))
        if created_after:
            cql_parts.append(_temporal_clause('created', '>=', created_after))
        if created_before:
            cql_parts.append(_temporal_clause('created', '<=', created_before))

        # 4. Labels
        if labels:
            esc_labels = [_escape_cql_literal(lbl) for lbl in labels if lbl]
            if esc_labels:
                labels_list = ', '.join(f'"{l}"' for l in esc_labels)
                cql_parts.append(f'label in ({labels_list})')

        # Validation: at least one substantive filter must be present. type/space
        # alone would fan out to "every page in the instance/space" — that's the
        # `get_pages_in_space` call, not a search.
        if not cql_parts:
            raise ValueError(
                "search_full_text needs at least one of: query, contributor, "
                "creator, mention, last_modifier, last_modified_after/before, "
                "created_after/before, labels"
            )

        # 5. Type and 6. Space — added after validation so they don't satisfy it
        cql_parts.append(type_clause)
        if space_id:
            cql_parts.append(await self._cql_space_clause(space_id))

        cql = ' AND '.join(cql_parts)

        # 7. ORDER BY — appended outside the AND-join (CQL grammar requires it
        # after all WHERE clauses). Caller validates format.
        if order_by:
            cql = f'{cql} ORDER BY {order_by.strip()}'

        _query: Dict[str, Any] = {
            'cql': cql,
            'limit': min(limit, 50),
            # Include labels in the response so callers can rank/display them
            # without an extra round-trip per result.
            'expand': 'space,version,metadata.labels',
        }
        if cursor is not None:
            _query['cursor'] = cursor

        # Use the REST API v1 search endpoint (Cloud + DC)
        url = f"{self._v1_rest_api_base()}/search"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

    async def count_content_v1(
        self,
        space_key: str,
        content_type: Literal["page", "blogpost"],
        content_statuses: list[str] | None = None,
    ) -> HTTPResponse:
        """How many items of a type a space holds: a CQL search asking for no results, whose ``totalSize`` is the count.

        HTTP GET /wiki/rest/api/search (``limit`` has a minimum of 0; the response carries ``totalSize``)

        Args:
            space_key: The space to count in
            content_type: ``page`` or ``blogpost``
            content_statuses: Statuses to count, as the listing's ``cqlcontext`` names them (current only when None)
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        _query: dict[str, Any] = {
            'cql': f'type={content_type} AND space="{_escape_cql_literal(space_key)}"',
            'limit': 0,
        }
        if content_statuses:
            _query['cqlcontext'] = json.dumps({"contentStatuses": list(content_statuses)}, separators=(",", ":"))
        req = HTTPRequest(
            method='GET',
            url=f"{self._v1_rest_api_base()}/search",
            headers={},
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        return await self._client.execute(req)

    async def search_blogposts_cql(
        self,
        search_term: str,
        space_id: Optional[str] = None,
        limit: int = 25,
        start: Optional[int] = None,
        cursor: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None
    ) -> HTTPResponse:
        """Search blogposts using CQL for fuzzy title matching.

        Uses the Confluence v1 REST API search endpoint with CQL query
        to support fuzzy search by blogpost title.

        Supports both pagination types to handle different Confluence versions:
        - Offset-based (``start`` / ``limit``) for Data Center and Cloud v1
        - Cursor-based (``cursor`` / ``limit``) for Cloud v2 when available

        HTTP GET /wiki/rest/api/search

        Args:
            search_term: Search term for blogpost title (uses ~ for fuzzy match)
            space_id: Optional space ID to filter blogposts
            limit: Max results per page (default 25)
            start: Offset for pagination (0-based). Extract from _links.next ``start`` param.
            cursor: Cursor for pagination (base64 token). Extract from _links.next ``cursor`` param.
            headers: Additional headers

        Returns:
            HTTPResponse with matching blogposts:
            {
                "results": [
                    {
                        "content": {"id": "...", "title": "...", "type": "blogpost"},
                        ...
                    }
                ],
                "_links": {"next": "..."}
            }
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')

        _headers: Dict[str, Any] = dict(headers or {})

        # Build CQL query for blogpost search with fuzzy matching
        escaped_term = _escape_cql_literal(search_term)
        cql_parts = [f'title ~ "{escaped_term}*"', 'type=blogpost']
        if space_id:
            cql_parts.append(await self._cql_space_clause(space_id))

        cql = ' and '.join(cql_parts)

        _query: Dict[str, Any] = {
            'cql': cql,
            'limit': limit
        }

        # Add pagination parameters (prefer cursor if both are provided)
        if cursor is not None:
            _query['cursor'] = cursor
        elif start is not None:
            _query['start'] = start

        # v1 CQL search (Cloud + DC)
        url = f"{self._v1_rest_api_base()}/search"

        req = HTTPRequest(
            method='GET',
            url=url,
            headers=_as_str_dict(_headers),
            path={},
            query=_as_str_dict(_query),
            body=None,
        )
        resp = await self._client.execute(req)
        return resp

# ---- Helpers used by generated methods ----

    async def delete_space(self, space_key: str) -> HTTPResponse:
        """Delete a space by key. Uses v1 REST API.
        
        Args:
            space_key: The space key to delete
            
        Returns:
            HTTPResponse from the delete operation
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        base = self._v1_rest_api_base()
        url = f"{base}/space/{space_key}"
        req = HTTPRequest(
            method='DELETE',
            url=url,
            headers=self._client.headers.copy(),
            path={},
            query={},
            body=None,
        )
        return await self._client.execute(req)

    async def move_page(self, page_id: str, new_parent_id: str) -> HTTPResponse:
        """Move a page under a new parent. Uses v1 REST API.
        
        Args:
            page_id: The ID of the page to move
            new_parent_id: The ID of the new parent page
            
        Returns:
            HTTPResponse from the move operation
        """
        if self._client is None:
            raise ValueError('HTTP client is not initialized')
        base = self._v1_rest_api_base()
        url = f"{base}/content/{page_id}/move/append/{new_parent_id}"
        req = HTTPRequest(
            method='PUT',
            url=url,
            headers=self._client.headers.copy(),
            path={},
            query={},
            body=None,
        )
        return await self._client.execute(req)


def _format_cql_date_with_offset(iso_date: str, offset_hours: int = 0) -> str:
    """Convert ISO 8601 datetime to CQL format with an optional time offset.

    This helper converts ISO dates to CQL format and optionally applies an offset,
    useful for handling timezone differences between app and Confluence server.

    Args:
        iso_date: ISO 8601 formatted datetime string (e.g., "2025-01-15T10:30:00Z")
        offset_hours: Hours to subtract from the date (default: 0, no offset).
                      Positive values: go back in time (for 'after' filters).
                      Negative values: go forward in time (for 'before' filters).

    Returns:
        CQL-formatted date string: "yyyy-MM-dd HH:mm"

    Example:
        # No offset - use date as-is
        date = _format_cql_date_with_offset("2025-01-15T10:30:00Z")
        # Returns: "2025-01-15 10:30"

        # For 'modified_after' filter, subtract 24 hours to ensure no data is missed
        date = _format_cql_date_with_offset("2025-01-15T10:30:00Z", 24)
        # Returns: "2025-01-14 10:30"

        # For 'modified_before' filter, add 24 hours
        date = _format_cql_date_with_offset("2025-01-15T10:30:00Z", -24)
        # Returns: "2025-01-16 10:30"
    """
    # Parse the ISO date string
    if iso_date.endswith('Z'):
        dt = datetime.fromisoformat(iso_date.replace('Z', '+00:00'))
    else:
        dt = datetime.fromisoformat(iso_date)

    # Apply offset (positive = go back, negative = go forward)
    dt_adjusted = dt - timedelta(hours=offset_hours)

    # Format to CQL date format: yyyy-MM-dd HH:mm
    return dt_adjusted.strftime("%Y-%m-%d %H:%M")


def _safe_format_url(template: str, params: Dict[str, object]) -> str:
    class _SafeDict(dict):
        def __missing__(self, key: str) -> str:
            return '{' + key + '}'
    try:
        return template.format_map(_SafeDict(params))
    except Exception:
        return template

def _to_bool_str(v: Union[bool, str, int, float]) -> str:
    if isinstance(v, bool):
        return 'true' if v else 'false'
    return str(v)

def _serialize_value(v: Union[bool, str, int, float, list, tuple, set, None]) -> str:
    if v is None:
        return ''
    if isinstance(v, (list, tuple, set)):
        return ','.join(_to_bool_str(x) for x in v)
    return _to_bool_str(v)

def _as_str_dict(d: Dict[str, Any]) -> Dict[str, str]:
    return {str(k): _serialize_value(v) for k, v in (d or {}).items()}
