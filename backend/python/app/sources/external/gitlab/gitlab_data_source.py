"""
Cleaned-up GitLab data source: the authoritative async/sync wrapper over python-gitlab.

This file is the sibling of ``gitlab_.py`` and replaces it after the refactor swap.
Only methods actively used by the GitLab connector (gitlab/) or the GitLab agent
action (app/agents/actions/gitlab/gitlab.py) are retained.  Unused CRUD methods
(branches, tags, pipelines, releases, milestones, labels, member mutations, group
mutations) have been removed.

Rule: do not add new methods speculatively here.  If a new use-case requires a new
method, route through ``code-generator/gitlab.py`` to regenerate and then cherry-pick.

Usage note
----------
The ``# Used by:`` comment blocks above each method are a snapshot in time and will
drift as the codebase evolves.  Their purpose is to make the initial mapping of
``connector → data-source`` calls discoverable at a glance; treat them as hints,
not guarantees.
"""

from __future__ import annotations

import logging
from itertools import islice
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

import httpx
from gitlab import Gitlab
from gitlab.exceptions import GitlabError

from app.sources.client.gitlab.gitlab import GitLabResponse
from app.sources.client.http.address_guard import guarded_async_client

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable
    from datetime import datetime


logger = logging.getLogger(__name__)

# Per merge request: the newest commits read, and the diff kept.
MR_COMMITS_LIMIT = 250
MR_DIFF_MAX_FILES = 300
MR_DIFF_MAX_BYTES = 2 * 1024 * 1024
MR_DIFF_MAX_NAMED = 5000
# The paths of omitted files that are kept (for naming them and linking them as changed), in UTF-8 bytes. Git paths
# can be 4 KB long, so a count alone does not bound them.
MR_DIFF_MAX_NAME_BYTES = 1024 * 1024
# Small pages: a page holds up to ``per_page`` full patches (response bytes plus parsed JSON) at once, so the
# peak memory of one merge request is set by this, not by the merge request's size. Not on GitLab before 15.7: its
# ``/changes`` answers every patch in one response, so there the caps bound what is kept, not the read.
# The peak assumes GitLab's default 200 KB patch limit per file; a self-managed admin can raise it (to 500 KB), and the
# peak grows with it. A page of patches with emoji or CJK in them is held at 4 or 2 bytes per character as Python str.
MR_DIFF_PAGE_SIZE = 20


def _cap_diffs(
    entries: Iterable[dict[str, Any]], max_files: int, max_bytes: int, max_named: int, max_name_bytes: int = MR_DIFF_MAX_NAME_BYTES,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Keep the first files' patches within the caps; name the rest.

    Streams ``entries`` so an omitted file's patch is dropped as soon as it is
    seen. Once one file does not fit, every later file is named only, so the
    kept files are always the first ones in GitLab's order. A named file keeps
    its new path, its old path when it differs, and its new/deleted/renamed
    flags when set (the merge request still links to it as changed), never its
    patch.

    ``omitted_exact`` is false when the count is only a lower bound: reading
    stopped early and GitLab sent no total (it omits it above 10,000 files).

    ``cancelled`` is checked before each entry, so once it is true no further
    page is requested (the one in flight cannot be interrupted).
    """
    kept: list[dict[str, Any]] = []
    used = 0
    named: list[dict[str, Any]] = []
    named_bytes = 0
    omitted = 0
    full = False
    stopped_early = False
    for entry in entries:
        if cancelled is not None and cancelled():
            raise RuntimeError("merge request diff read cancelled")
        if not full:
            size = len((entry.get("diff") or "").encode("utf-8"))
            if len(kept) < max_files and used + size <= max_bytes:
                kept.append(entry)
                used += size
                continue
            full = True
        omitted += 1
        new_path, old_path = entry.get("new_path") or "", entry.get("old_path") or ""
        name_size = len(new_path.encode("utf-8")) + len(old_path.encode("utf-8"))
        if len(named) >= max_named or named_bytes + name_size > max_name_bytes:
            # Enough names; the rest of the pages are not read, only counted from GitLab's total.
            stopped_early = True
            break
        named_bytes += name_size
        # Up to 5,000 of these are held while the pages are read: only the keys that carry something.
        name = {"new_path": new_path, "omitted": True}
        if old_path != new_path:
            name["old_path"] = old_path
        for flag in ("new_file", "deleted_file", "renamed_file"):
            if entry.get(flag):
                name[flag] = True
        named.append(name)
    exact = not stopped_early
    total = getattr(entries, "total", None)
    if isinstance(total, int):
        omitted = max(omitted, total - len(kept))
        exact = True
    return {
        "changes": kept + named, "truncated": omitted > 0, "omitted_count": omitted, "omitted_exact": exact,
    }


def _status_of(exc: BaseException) -> int | None:
    """The source's HTTP status behind a failure, when it reported one.

    python-gitlab hangs it off ``GitlabError.response_code``; the direct httpx
    calls in this module raise ``HTTPStatusError`` instead. Without it every
    failure reaches the streaming layer as an opaque 500.
    """
    code = getattr(exc, "response_code", None)
    if isinstance(code, int):
        return code
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


class GitLabDataSource:
    """
    Typed wrapper over python-gitlab for common GitLab read operations.

    Accepts either a python-gitlab ``Gitlab`` instance *or* any object that
    exposes ``.get_sdk() -> Gitlab`` (e.g. ``GitLabClient``).  Pass
    ``base_url`` to override the GitLab instance host used for GraphQL and
    direct HTTP calls (required for self-managed / GitLab EE deployments).

    All synchronous methods return ``GitLabResponse``; async methods (GraphQL,
    image fetch, attachment streaming) are also provided.
    """

    def __init__(
        self,
        client_or_sdk: Gitlab | object,
        base_url: str = "https://gitlab.com",
    ) -> None:
        # Accept either a raw SDK or a wrapper that exposes .get_sdk()
        if hasattr(client_or_sdk, "get_sdk"):
            sdk_fn = getattr(client_or_sdk, "get_sdk")
            self._sdk: Gitlab = cast(Gitlab, sdk_fn())
            token_fn = getattr(client_or_sdk, "get_token", None)
            if token_fn:
                self.token = token_fn()
        else:
            self._sdk = cast(Gitlab, client_or_sdk)
            self.token = None

        self._base_url = base_url.rstrip("/")
        # The client's address rule (False: public addresses only), for the calls made here too.
        allow_private = getattr(client_or_sdk, "allow_private", None)
        self._allow_private: bool | None = allow_private if isinstance(allow_private, bool) else None
        # Shared async HTTP client — created lazily, reused across all GraphQL
        # and direct HTTP calls to avoid per-request TCP+TLS setup overhead.
        # Callers must use aclose() to tear it down.
        self._http_client: httpx.AsyncClient | None = None
        # The old-GitLab fallback is logged once per data source (one per connector run), not once per merge request.
        self._warned_no_diffs = False

    # ------------------------------------------------------------------
    # HTTP client lifecycle
    # ------------------------------------------------------------------

    @property
    def http_client(self) -> httpx.AsyncClient:
        """Return the lazily-initialised shared async HTTP client."""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = guarded_async_client(
                allow_private=self._allow_private,
                follow_redirects=True,
                timeout=60.0,
            )
        return self._http_client

    async def aclose(self) -> None:
        """Close the shared HTTP client.  Call when this data source is no longer needed."""
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _project(self, project_id: int | str) -> object:
        """Return a lazy project handle by numeric ID or full path.

        ``lazy=True`` builds the handle from the id alone. Without it every
        caller pays a full ``GET /projects/:id`` round trip before the call it
        actually wants — on the per-file paths (file content, commit history)
        that doubles the request count. Callers that need the project payload
        itself (``get_project``, ``update_project``) fetch eagerly inline.
        """
        return self._sdk.projects.get(project_id, lazy=True)

    @staticmethod
    def _params(**kwargs: object) -> dict[str, object]:
        """Build a kwargs dict, dropping None values and empty containers."""
        out: dict[str, object] = {}
        for k, v in kwargs.items():
            if v is None:
                continue
            if isinstance(v, (list, dict)) and len(v) == 0:
                continue
            out[k] = v
        return out

    # ------------------------------------------------------------------
    # User
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/connector.py  - GitLabConnector.init (resolve current user)
    #   gitlab/connector.py  - GitLabConnector.test_connection_and_access
    #   gitlab/users.py      - UsersSync._resolve_creator_identity
    def get_user(self, user_id: int | str | None = None) -> GitLabResponse:
        """Return the authenticated user (no args) or any user by numeric/string ID.

        ``data`` is a python-gitlab ``CurrentUser`` (no args) or ``User`` object.
        GitLab OMITS ``is_admin`` and ``is_auditor`` from the response when the
        caller does not have those flags — read them with ``getattr(user, 'is_admin', False)``.
        """
        try:
            if user_id is None:
                self._sdk.auth()
                return GitLabResponse(success=True, data=self._sdk.user)
            return GitLabResponse(success=True, data=self._sdk.users.get(user_id))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/projects.py - ProjectsSync._resolve_projects_with_filters (lookup by path)
    def get_project(self, project_id: int | str) -> GitLabResponse:
        """Return a single project by numeric ID or full path.

        Returns ``success=False`` on 403/404 instead of re-raising so callers
        can handle stale filter entries without aborting the whole sync.
        """
        try:
            # Eager: callers read path_with_namespace / namespace /
            # default_branch off the result, none of which exist on a lazy handle.
            return GitLabResponse(success=True, data=self._sdk.projects.get(project_id))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/projects.py - ProjectsSync._resolve_projects_with_filters (unscoped)
    #   gitlab/users.py    - UsersSync._sync_users_unscoped
    #   gitlab/scope.py    - ScopeHelper._paged_list_projects_with_role_fallback
    #   gitlab/filters.py  - FiltersOps._gitlab_project_filter_options
    def list_projects(
        self,
        search: str | None = None,
        *,
        membership: bool | None = None,
        min_access_level: int | None = None,
        owned: bool | None = None,
        starred: bool | None = None,
        simple: bool | None = None,
        get_all: bool | None = None,
        iterator: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
        order_by: str | None = None,
        sort: str | None = None,
        pagination: str | None = None,
        search_namespaces: bool | None = None,
    ) -> GitLabResponse:
        """List accessible projects with optional filters.

        Key flags:
        - ``membership=True``: only projects where the caller has a membership row.
        - ``min_access_level=10``: all projects where the caller is Guest+.  On some
          GitLab versions ``membership`` silently omits Guest-level projects; prefer
          ``min_access_level=10`` for picker UIs.
        - ``pagination='keyset'`` + ``order_by='id'`` + ``sort='asc'``: keyset
          pagination — strongly recommended for full-scan sweeps; per-page cost stays
          constant regardless of offset depth.
        - ``iterator=True``: return a lazy ``GitlabList`` instead of materialising all
          pages; preferred on large tenants so callers can log progress.
        """
        try:
            extra: dict[str, object] = {}
            if iterator is not None:
                extra["iterator"] = iterator
            params = self._params(
                search=search,
                membership=membership,
                min_access_level=min_access_level,
                owned=owned,
                starred=starred,
                simple=simple,
                page=page,
                per_page=per_page,
                order_by=order_by,
                sort=sort,
                pagination=pagination,
                search_namespaces=search_namespaces,
            )
            return GitLabResponse(
                success=True,
                data=self._sdk.projects.list(get_all=get_all, **extra, **params),
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/projects.py - ProjectsSync._resolve_projects_with_filters (group-scoped)
    #   gitlab/filters.py  - FiltersOps._gitlab_project_filter_options (scoped picker)
    def list_group_projects(
        self,
        group_id: int | str,
        *,
        include_subgroups: bool = True,
        search: str | None = None,
        get_all: bool | None = None,
        iterator: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
        order_by: str | None = None,
        sort: str | None = None,
        simple: bool | None = None,
    ) -> GitLabResponse:
        """List projects belonging to a group, optionally including all subgroups.

        ``simple=True`` returns the smaller project payload (id, path, name only),
        which is enough for picker UIs.  ``iterator=True`` returns a lazy
        ``GitlabList`` instead of materialising all pages.
        """
        try:
            g = self._sdk.groups.get(group_id, lazy=True)
            extra: dict[str, object] = {}
            if iterator is not None:
                extra["iterator"] = iterator
            params = self._params(
                include_subgroups=include_subgroups,
                search=search,
                page=page,
                per_page=per_page,
                order_by=order_by,
                sort=sort,
                simple=simple,
            )
            return GitLabResponse(
                success=True,
                data=g.projects.list(get_all=get_all, **extra, **params),
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.create_project
    def create_project(
        self,
        name: str,
        namespace_id: int | None = None,
        visibility: str | None = None,
        description: str | None = None,
        initialize_with_readme: bool | None = None,
        default_branch: str | None = None,
    ) -> GitLabResponse:
        """Create a new project.  Returns the created ``Project`` in ``data``."""
        try:
            payload = self._params(
                name=name,
                namespace_id=namespace_id,
                visibility=visibility,
                description=description,
                initialize_with_readme=initialize_with_readme,
                default_branch=default_branch,
            )
            return GitLabResponse(success=True, data=self._sdk.projects.create(payload))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.update_project
    def update_project(
        self,
        project_id: int | str,
        name: str | None = None,
        description: str | None = None,
        visibility: str | None = None,
        default_branch: str | None = None,
        topics: list[str] | None = None,
    ) -> GitLabResponse:
        """Update mutable project fields.  Returns the updated ``Project`` in ``data``."""
        try:
            # Eager: mutates fields on the object and returns the project payload.
            p = self._sdk.projects.get(project_id)
            changed = False
            if name is not None:
                setattr(p, "name", name)
                changed = True
            if description is not None:
                setattr(p, "description", description)
                changed = True
            if visibility is not None:
                setattr(p, "visibility", visibility)
                changed = True
            if default_branch is not None:
                setattr(p, "default_branch", default_branch)
                changed = True
            if topics is not None and len(topics) > 0:
                setattr(p, "topics", topics)
                changed = True
            if changed:
                p.save()
            return GitLabResponse(success=True, data=p)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.delete_project
    def delete_project(self, project_id: int | str) -> GitLabResponse:
        """Delete a project.  Returns ``True`` in ``data`` on success."""
        try:
            self._project(project_id).delete()
            return GitLabResponse(success=True, data=True)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Issues
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/issues.py - IssuesSync._fetch_issues_batched
    def list_project_milestones(self, project_id: int | str) -> GitLabResponse:
        """Every milestone the project's issues can name: its own and its groups'."""
        try:
            items = self._project(project_id).milestones.list(get_all=True, include_ancestors=True)
            return GitLabResponse(success=True, data=items)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    def list_project_iterations(self, project_id: int | str) -> GitLabResponse:
        """The iterations of the project's groups; iterations belong to groups, not projects."""
        try:
            items = self._project(project_id).iterations.list(get_all=True, include_ancestors=True)
            return GitLabResponse(success=True, data=items)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    def list_issues(
        self,
        project_id: int | str,
        state: str | None = None,
        labels: list[str] | None = None,
        search: str | None = None,
        author_id: int | None = None,
        assignee_id: int | None = None,
        updated_after: datetime | None = None,
        updated_before: datetime | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        order_by: str | None = None,
        sort: str | None = None,
        get_all: bool | None = None,
        per_page: int | None = None,
        page: int | None = None,
        *,
        iterator: bool | None = None,
    ) -> GitLabResponse:
        """List project issues with optional filters.  ``data`` is a list of ``ProjectIssue``,
        or with ``iterator=True`` a ``GitlabList`` whose ``total`` is GitLab's x-total."""
        try:
            p = self._project(project_id)
            extra: dict[str, object] = {"iterator": iterator} if iterator is not None else {}
            params = self._params(
                state=state,
                labels=labels,
                search=search,
                author_id=author_id,
                assignee_id=assignee_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                order_by=order_by,
                sort=sort,
                per_page=per_page,
                page=page,
            )
            return GitLabResponse(success=True, data=p.issues.list(get_all=get_all, **extra, **params))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/issues.py - IssuesSync._build_ticket_blocks
    #   gitlab/issues.py - IssuesSync._check_and_fetch_updated_record_for_reindex
    def get_issue(self, project_id: int | str, issue_iid: int) -> GitLabResponse:
        """Fetch a single issue by IID.  ``data`` is a ``ProjectIssue``."""
        try:
            return GitLabResponse(success=True, data=self._project(project_id).issues.get(issue_iid))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.create_issue
    def create_issue(
        self,
        project_id: int | str,
        title: str,
        description: str | None = None,
        labels: list[str] | None = None,
        assignee_ids: list[int] | None = None,
        milestone_id: int | None = None,
    ) -> GitLabResponse:
        """Create an issue.  Returns the created ``ProjectIssue`` in ``data``."""
        try:
            payload = self._params(
                title=title,
                description=description,
                labels=labels,
                assignee_ids=assignee_ids,
                milestone_id=milestone_id,
            )
            return GitLabResponse(success=True, data=self._project(project_id).issues.create(payload))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.update_issue
    def update_issue(
        self,
        project_id: int | str,
        issue_iid: int,
        title: str | None = None,
        description: str | None = None,
        labels: list[str] | None = None,
        state_event: str | None = None,
    ) -> GitLabResponse:
        """Update issue fields.  Use ``state_event='close'`` / ``'reopen'`` to change state."""
        try:
            p = self._project(project_id)
            issue = p.issues.get(issue_iid)
            changed = False
            if title is not None:
                setattr(issue, "title", title)
                changed = True
            if description is not None:
                setattr(issue, "description", description)
                changed = True
            if labels is not None and len(labels) > 0:
                setattr(issue, "labels", labels)
                changed = True
            if state_event is not None:
                setattr(issue, "state_event", state_event)
                changed = True
            if changed:
                issue.save()
            return GitLabResponse(success=True, data=issue)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.delete_issue
    def delete_issue(self, project_id: int | str, issue_iid: int) -> GitLabResponse:
        """Delete an issue.  Returns ``True`` in ``data`` on success."""
        try:
            self._project(project_id).issues.delete(issue_iid)
            return GitLabResponse(success=True, data=True)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/issues.py    - IssuesSync._build_ticket_blocks
    #   gitlab/attachments.py - AttachmentsHelper.make_files_records_from_notes
    def list_issue_notes(
        self, project_id: int | str, issue_iid: int, get_all: bool | None = None
    ) -> GitLabResponse:
        """List notes (comments) on an issue.  ``data`` is a list of ``ProjectIssueNote``."""
        try:
            issue = self._project(project_id).issues.get(issue_iid, lazy=True)
            return GitLabResponse(success=True, data=issue.notes.list(get_all=get_all, activity_filter="only_comments"))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Merge Requests
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/merge_requests.py - MergeRequestsSync._fetch_prs_batched
    def list_merge_requests(
        self,
        project_id: int | str,
        state: str | None = None,
        labels: list[str] | None = None,
        search: str | None = None,
        author_id: int | None = None,
        assignee_id: int | None = None,
        order_by: str | None = None,
        sort: str | None = None,
        updated_after: datetime | None = None,
        updated_before: datetime | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        get_all: bool | None = None,
        per_page: int | None = None,
        page: int | None = None,
        *,
        iterator: bool | None = None,
    ) -> GitLabResponse:
        """List merge requests with optional filters.  ``data`` is a list of ``ProjectMergeRequest``,
        or with ``iterator=True`` a ``GitlabList`` whose ``total`` is GitLab's x-total."""
        try:
            p = self._project(project_id)
            extra: dict[str, object] = {"iterator": iterator} if iterator is not None else {}
            params = self._params(
                state=state,
                labels=labels,
                search=search,
                author_id=author_id,
                assignee_id=assignee_id,
                order_by=order_by,
                sort=sort,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                per_page=per_page,
                page=page,
            )
            return GitLabResponse(success=True, data=p.mergerequests.list(get_all=get_all, **extra, **params))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/merge_requests.py - MergeRequestsSync._build_pull_request_blocks
    #   gitlab/merge_requests.py - MergeRequestsSync._check_and_fetch_updated_record_for_reindex
    #   gitlab/comments.py       - CommentsHelper._build_merge_request_comment_blocks
    def get_merge_request(self, project_id: int | str, mr_iid: int) -> GitLabResponse:
        """Fetch a single merge request by IID.  ``data`` is a ``ProjectMergeRequest``."""
        try:
            return GitLabResponse(
                success=True,
                data=self._project(project_id).mergerequests.get(id=mr_iid),
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/comments.py - CommentsHelper._build_merge_request_comment_blocks
    #   gitlab/attachments.py - AttachmentsHelper.make_files_records_from_notes
    def list_merge_request_notes(
        self, project_id: int | str, mr_iid: int, get_all: bool | None = None
    ) -> GitLabResponse:
        """List notes (comments) on a merge request.  ``data`` is a list of ``ProjectMergeRequestNote``."""
        try:
            p = self._sdk.projects.get(project_id, lazy=True)
            mr = p.mergerequests.get(id=mr_iid, lazy=True)
            return GitLabResponse(success=True, data=mr.notes.list(get_all=get_all, activity_filter="only_comments"))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/comments.py - CommentsHelper._build_merge_request_comment_blocks (fallback for old GitLab)
    def list_merge_request_changes(
        self, project_id: int | str, mr_iid: int
    ) -> GitLabResponse:
        """Return the diff payload for a merge request (file-level changes).

        ``data`` is a dict with a ``changes`` list; each entry has
        ``new_path``, ``old_path``, ``diff``, ``new_file``, ``deleted_file``,
        ``too_large``, and ``generated_file`` fields.

        ``access_raw_diffs`` asks for every patch under GitLab's hard limit.
        Without it, GitLab collapses (empties) any patch of 10% of that limit
        or more on a merge request that changes more than one file, so a
        medium-sized edit would arrive with no diff.

        This endpoint is deprecated and returns every patch in one response;
        ``list_merge_request_diffs`` is the bounded read and uses this only on
        GitLab versions that lack ``/diffs``.
        """
        try:
            p = self._sdk.projects.get(project_id, lazy=True)
            mr = p.mergerequests.get(id=mr_iid, lazy=True)
            return GitLabResponse(success=True, data=mr.changes(get_all=True, access_raw_diffs="true"))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/comments.py - CommentsHelper._build_merge_request_comment_blocks
    def list_merge_request_diffs(
        self,
        project_id: int | str,
        mr_iid: int,
        *,
        max_files: int = MR_DIFF_MAX_FILES,
        max_bytes: int = MR_DIFF_MAX_BYTES,
        max_named: int = MR_DIFF_MAX_NAMED,
        max_name_bytes: int = MR_DIFF_MAX_NAME_BYTES,
        cancelled: Callable[[], bool] | None = None,
    ) -> GitLabResponse:
        """Read a merge request's diff, bounded, entirely in the calling worker thread.

        Pages ``GET .../merge_requests/:iid/diffs`` (20 per page; GitLab serves
        it with the patches expanded, so medium patches are not emptied the way
        a plain ``/changes`` does). Files keep their patch until ``max_files``
        files or ``max_bytes`` of patch text; later files are returned by name
        only (their paths, flags and ``"omitted": True``), up to ``max_named`` names
        and ``max_name_bytes`` of paths, and the rest are counted.

        ``data`` is ``{"changes": [...], "truncated": bool, "omitted_count": int, "omitted_exact": bool}``.
        On GitLab before 15.7 (404 on ``/diffs``) the deprecated ``/changes`` is
        read once and the same caps are applied after the fetch: they bound what
        is kept, but that read holds the whole response.

        ``cancelled`` stops the read before its next page once it returns true
        (the caller gave up on the result).
        """
        try:
            pid = quote(str(project_id), safe="") if not isinstance(project_id, int) else project_id
            path = f"/projects/{pid}/merge_requests/{mr_iid}/diffs"
            try:
                # Fetches the first page only: a 404 here means no /diffs, a 404 on a later page is a failure.
                entries: Iterable[dict[str, Any]] = self._sdk.http_list(path, iterator=True, per_page=MR_DIFF_PAGE_SIZE)
            except GitlabError as e:
                if getattr(e, "response_code", None) != 404:
                    raise
                legacy = self.list_merge_request_changes(project_id, mr_iid)
                if not legacy.success:
                    return legacy
                if not self._warned_no_diffs:
                    self._warned_no_diffs = True
                    logger.warning("GitLab has no /diffs endpoint (404); reading the deprecated /changes")
                entries = (legacy.data or {}).get("changes", [])
            data = _cap_diffs(entries, max_files, max_bytes, max_named, max_name_bytes, cancelled)
            return GitLabResponse(success=True, data=data)
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/merge_requests.py - MergeRequestsSync._build_pull_request_blocks
    def list_merge_requests_commits(
        self, project_id: int | str, mr_iid: int, *, limit: int = MR_COMMITS_LIMIT
    ) -> GitLabResponse:
        """Read the newest ``limit`` commits of a merge request, in the calling worker thread.

        GitLab lists a merge request's commits newest first. python-gitlab
        returns a lazy list whose later pages are fetched by whoever iterates
        it, so it is drained here (at most ``ceil((limit + 1) / 100)`` requests,
        100 per page) and never handed to the event loop.

        ``data`` is ``{"commits": [ProjectCommit, ...], "more": bool}``;
        ``more`` is true when the merge request has more than ``limit`` commits.
        """
        try:
            p = self._sdk.projects.get(project_id, lazy=True)
            mr = p.mergerequests.get(id=mr_iid, lazy=True)
            items = list(islice(mr.commits(per_page=100), limit + 1))
            return GitLabResponse(
                success=True, data={"commits": items[:limit], "more": len(items) > limit}
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.create_merge_request
    def create_merge_request(
        self,
        project_id: int | str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str | None = None,
        labels: list[str] | None = None,
        assignee_id: int | None = None,
        assignee_ids: list[int] | None = None,
        remove_source_branch: bool | None = None,
        draft: bool | None = None,
    ) -> GitLabResponse:
        """Create a merge request.  Returns the created ``ProjectMergeRequest`` in ``data``."""
        try:
            payload = self._params(
                source_branch=source_branch,
                target_branch=target_branch,
                title=title,
                description=description,
                labels=labels,
                assignee_id=assignee_id,
                assignee_ids=assignee_ids,
                remove_source_branch=remove_source_branch,
                draft=draft,
            )
            return GitLabResponse(success=True, data=self._project(project_id).mergerequests.create(payload))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   app/agents/actions/gitlab/gitlab.py - GitLab.merge_merge_request
    def merge_merge_request(
        self,
        project_id: int | str,
        mr_iid: int,
        merge_when_pipeline_succeeds: bool | None = None,
        squash: bool | None = None,
    ) -> GitLabResponse:
        """Accept (merge) a merge request.  Returns the merge result in ``data``."""
        try:
            mr = self._project(project_id).mergerequests.get(mr_iid)
            params = self._params(
                merge_when_pipeline_succeeds=merge_when_pipeline_succeeds,
                squash=squash,
            )
            return GitLabResponse(success=True, data=mr.merge(**params))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Repository (REST)
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/repos.py - ReposSync._sync_repo_main (get HEAD SHA)
    def get_branch(self, project_id: int | str, branch: str) -> GitLabResponse:
        """Fetch a branch object.  ``data`` has a ``commit`` field with the HEAD SHA."""
        try:
            return GitLabResponse(success=True, data=self._project(project_id).branches.get(branch))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/filters.py - FiltersHelper._branch_filter_options
    def list_branches(
        self,
        project_id: int | str,
        search: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> GitLabResponse:
        """One page of a project's branches, by name; ``search`` matches part of the name."""
        params: dict[str, object] = {"page": page, "per_page": per_page, "get_all": False}
        if search:
            params["search"] = search
        try:
            return GitLabResponse(success=True, data=self._project(project_id).branches.list(**params))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/repos.py - ReposSync._sync_repo_incremental
    def compare_commits(
        self,
        project_id: int | str,
        from_sha: str,
        to_sha: str,
        straight: bool = False,
    ) -> GitLabResponse:
        """Compare two refs and return changed-file diffs.

        Wraps ``GET /projects/:id/repository/compare``.  ``data`` includes
        ``diffs``, ``commits``, and related fields.
        """
        try:
            return GitLabResponse(
                success=True,
                data=self._project(project_id).repository_compare(from_sha, to_sha, straight=straight),
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/repos.py - ReposSync._code_file_source_timestamps
    def list_commits_for_path(
        self,
        project_id: int | str,
        path: str,
        ref_name: str | None = None,
        *,
        per_page: int = 100,
    ) -> GitLabResponse:
        """Return the newest and oldest commit date for a repository path (1–2 REST pages).

        ``data`` is a dict with ``newest_committed_date``, ``oldest_committed_date``,
        and ``commit_count``.
        """
        try:
            p = self._project(project_id)
            query_data: dict[str, object] = {"path": path, "per_page": per_page, "page": 1}
            if ref_name is not None:
                query_data["ref_name"] = ref_name

            first_resp = self._sdk.http_request("get", p.commits.path, query_data=query_data)
            first_resp.raise_for_status()
            first_payload = first_resp.json()
            if not isinstance(first_payload, list):
                message = (
                    first_payload.get("message") if isinstance(first_payload, dict) else "Unexpected commits response"
                )
                return GitLabResponse(success=False, error=str(message))

            first_page: list[dict[str, object]] = first_payload
            if not first_page:
                return GitLabResponse(
                    success=True,
                    data={"newest_committed_date": None, "oldest_committed_date": None, "commit_count": 0},
                )

            total_pages = int(first_resp.headers.get("X-Total-Pages") or 1)
            commit_count = int(first_resp.headers.get("X-Total") or len(first_page))
            newest = first_page[0]
            if total_pages <= 1:
                oldest = first_page[-1]
            else:
                last_resp = self._sdk.http_request(
                    "get", p.commits.path, query_data={**query_data, "page": total_pages}
                )
                last_resp.raise_for_status()
                last_payload = last_resp.json()
                if not isinstance(last_payload, list):
                    message = (
                        last_payload.get("message") if isinstance(last_payload, dict) else "Unexpected commits response"
                    )
                    return GitLabResponse(success=False, error=str(message))
                last_page: list[dict[str, object]] = last_payload
                oldest = last_page[-1] if last_page else first_page[-1]

            return GitLabResponse(
                success=True,
                data={
                    "newest_committed_date": newest.get("committed_date"),
                    "oldest_committed_date": oldest.get("committed_date"),
                    "commit_count": commit_count,
                },
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/repos.py - ReposSync._sync_repo_incremental (incremental diff rename detection)
    #   gitlab/repos.py - ReposSync._upsert_code_files_by_paths
    def list_repo_tree(
        self,
        project_id: int | str,
        ref: str | None = None,
        path: str | None = None,
        recursive: bool | None = None,
        get_all: bool | None = None,
        iterator: bool | None = None,
    ) -> GitLabResponse:
        """List the repository tree (folders and files).

        ``get_all=True`` materialises all pages in memory; ``iterator=True``
        returns a lazy ``GitlabList`` instead.  The two are mutually exclusive.
        """
        try:
            p = self._project(project_id)
            payload = self._params(
                ref=ref,
                path=path,
                recursive=recursive,
                get_all=get_all,
                iterator=iterator,
            )
            return GitLabResponse(success=True, data=p.repository_tree(**payload))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/repos.py    - ReposSync._sync_repo_full (file content download)
    #   gitlab/comments.py - CommentsHelper._build_merge_request_comment_blocks
    def get_file_content(
        self, project_id: int | str, file_path: str, ref: str = "HEAD"
    ) -> GitLabResponse:
        """Fetch the content of a repository file at a given ref.

        ``data`` is a python-gitlab ``ProjectFile`` with a base64-encoded ``content`` attribute.
        """
        try:
            p = self._project(project_id)
            return GitLabResponse(success=True, data=p.files.get(**self._params(ref=ref, file_path=file_path)))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Repository (GraphQL)
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/repos.py - ReposSync._fetch_entries_page (full repository walk)
    async def get_repo_entries_g(
        self, project_id: int | str, ref: str | None = "HEAD", after_cursor: str = ""
    ) -> GitLabResponse:
        """Fetch one page of the repository tree: folders and files together.

        Returns ``data`` as raw bytes of the JSON response body; the caller
        parses ``json.loads(response.data)['data']['project']...``.

        ``paginatedTree`` paginates a *single* entry stream that carries both
        directories and blobs, so selecting ``trees`` and ``blobs`` in one query
        costs the same round trip as either alone. Walking the stream twice —
        once for each — doubled the request count for no extra data.

        GraphQL is used instead of the REST tree endpoint because REST
        materialises every entry for a recursive call, which is prohibitively
        slow on large repos; ``paginatedTree`` gives cursor-based progress.
        """
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        query = """
        query ($fullPath: ID!, $branch: String!, $afterCursor: String!) {
          project(fullPath: $fullPath) {
            name
            repository {
              rootRef
              paginatedTree(recursive: true, ref: $branch, after: $afterCursor) {
                nodes {
                  trees {
                    nodes { name path sha type webPath webUrl }
                  }
                  blobs {
                    nodes { name path sha type webPath webUrl }
                  }
                }
                pageInfo { endCursor hasNextPage }
              }
            }
          }
        }
        """
        try:
            resp = await self.http_client.post(
                f"{self._base_url}/api/graphql",
                headers=headers,
                json={
                    "query": query,
                    "variables": {
                        "fullPath": project_id,
                        "branch": ref or "HEAD",
                        "afterCursor": after_cursor,
                    },
                },
            )
            resp.raise_for_status()
            return GitLabResponse(success=True, data=resp.content)
        except httpx.HTTPStatusError as e:
            retry_after = e.response.headers.get("Retry-After")
            return GitLabResponse(
                success=False, error=f"{type(e).__name__}: {e}", status_code=e.response.status_code,
                retry_after=float(retry_after) if retry_after and retry_after.isdigit() else None,
            )
        except Exception as e:
            return GitLabResponse(success=False, error=f"{type(e).__name__}: {e}", status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Members
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/projects.py - ProjectsSync._sync_project_members_as_pseudo
    #   gitlab/users.py    - UsersSync._sync_users_unscoped
    #   gitlab/users.py    - UsersSync._sync_users_scoped
    def list_project_members_all(
        self,
        project_id: str | int,
        get_all: bool | None = None,
        iterator: bool | None = None,
    ) -> GitLabResponse:
        """List all project members including inherited ones (``/members/all``).

        ``iterator=True`` returns a lazy ``GitlabList`` for streaming pagination —
        preferred on projects with large inherited-membership sets.
        """
        try:
            p = self._project(project_id)
            extra: dict[str, object] = {}
            if iterator is not None:
                extra["iterator"] = iterator
            return GitLabResponse(success=True, data=p.members_all.list(get_all=get_all, **extra))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/projects.py - ProjectsSync._ensure_gitlab_group_record_groups
    def list_group_members(
        self,
        group_id: int | str,
        *,
        get_all: bool | None = None,
    ) -> GitLabResponse:
        """List direct group members (``/members``), not members inherited from a parent."""
        try:
            g = self._sdk.groups.get(group_id, lazy=True)
            return GitLabResponse(success=True, data=g.members.list(get_all=get_all))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/users.py    - UsersSync._sync_users_unscoped
    #   gitlab/users.py    - UsersSync._sync_users_scoped
    def list_group_members_all(
        self,
        group_id: int | str,
        get_all: bool | None = None,
        iterator: bool | None = None,
    ) -> GitLabResponse:
        """List all group members including inherited ones (``/members/all``).

        ``iterator=True`` returns a lazy ``GitlabList`` for streaming pagination.
        """
        try:
            g = self._sdk.groups.get(group_id, lazy=True)
            extra: dict[str, object] = {}
            if iterator is not None:
                extra["iterator"] = iterator
            return GitLabResponse(success=True, data=g.members_all.list(get_all=get_all, **extra))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Groups
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/users.py    - UsersSync._sync_users_unscoped
    #   gitlab/users.py    - UsersSync._sync_users_scoped (NOT_IN path)
    #   gitlab/scope.py    - ScopeHelper._paged_list_groups_with_role_fallback
    #   gitlab/scope.py    - ScopeHelper._expand_groups_with_descendants
    #   gitlab/filters.py  - FiltersOps._gitlab_group_filter_options
    def list_groups(
        self,
        search: str | None = None,
        get_all: bool | None = None,
        iterator: bool | None = None,
        owned: bool | None = None,
        min_access_level: int | None = None,
        all_available: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
        order_by: str | None = None,
        sort: str | None = None,
    ) -> GitLabResponse:
        """List groups visible to the authenticated user.

        Key flags:
        - ``min_access_level=10``: only groups where the caller is Guest+ (has a
          membership row).  Does NOT work for EE Auditors whose access flows from a
          user-level flag rather than a membership row.
        - ``all_available=True``: every group the caller can read, including those
          accessible via EE Auditor / Admin role.  Required for admin/auditor syncs.
        - ``iterator=True``: returns a lazy ``GitlabList``; strongly preferred on
          large EE tenants where ``get_all=True`` may block silently for hours.

        Note: keyset pagination is only supported for unauthenticated ``/groups``
        calls.  For authenticated callers, use ``per_page=100`` for efficiency.
        """
        try:
            extra: dict[str, object] = {}
            if iterator is not None:
                extra["iterator"] = iterator
            params = self._params(
                search=search,
                owned=owned,
                min_access_level=min_access_level,
                all_available=all_available,
                page=page,
                per_page=per_page,
                order_by=order_by,
                sort=sort,
            )
            return GitLabResponse(
                success=True,
                data=self._sdk.groups.list(get_all=get_all, **extra, **params),
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/scope.py    - ScopeHelper._expand_groups_with_descendants (auditor fallback)
    def list_descendant_groups(
        self,
        group_id: int | str,
        search: str | None = None,
        get_all: bool | None = None,
        iterator: bool | None = None,
        owned: bool | None = None,
        min_access_level: int | None = None,
        all_available: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
        order_by: str | None = None,
        sort: str | None = None,
    ) -> GitLabResponse:
        """List descendant groups of a group (full subtree, parent excluded).

        Wraps ``GET /groups/:id/descendant_groups``.  Used primarily to recover
        subgroups whose access is inherited from an ancestor's Reporter+ membership
        when the EE Auditor listing path misses them.  Returns
        ``GroupDescendantGroup`` objects with ``id``, ``name``, ``full_path``, etc.
        """
        try:
            g = self._sdk.groups.get(group_id, lazy=True)
            extra: dict[str, object] = {}
            if iterator is not None:
                extra["iterator"] = iterator
            params = self._params(
                search=search,
                owned=owned,
                min_access_level=min_access_level,
                all_available=all_available,
                page=page,
                per_page=per_page,
                order_by=order_by,
                sort=sort,
            )
            return GitLabResponse(
                success=True,
                data=g.descendant_groups.list(get_all=get_all, **extra, **params),
            )
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # Used by:
    #   gitlab/projects.py   - ProjectsSync._ensure_gitlab_group_record_groups
    #   gitlab/users.py      - UsersSync._sync_users_scoped (per-group member walk)
    def get_group(self, group_id: int | str) -> GitLabResponse:
        """Fetch a group by numeric ID or full path.  ``data`` is a python-gitlab ``Group``."""
        try:
            return GitLabResponse(success=True, data=self._sdk.groups.get(group_id))
        except Exception as e:
            return GitLabResponse(success=False, error=str(e), status_code=_status_of(e))

    # ------------------------------------------------------------------
    # Direct HTTP (images and attachment streaming)
    # ------------------------------------------------------------------

    # Used by:
    #   gitlab/attachments.py - AttachmentsHelper.embed_images_as_base64
    async def get_img_bytes(self, image_url: str, max_bytes: int | None = None) -> GitLabResponse:
        """Fetch raw image bytes from a GitLab attachment URL.

        Returns ``GitLabResponse`` with ``data`` as ``bytes`` on success, or
        ``success=False`` with the HTTP status or error message. With ``max_bytes``
        a larger image is not downloaded: reading stops past the limit and the
        call fails with status 413.
        """
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "*/*"}
        try:
            async with self.http_client.stream("GET", image_url, headers=headers) as resp:
                resp.raise_for_status()
                body = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    body.extend(chunk)
                    if max_bytes is not None and len(body) > max_bytes:
                        return GitLabResponse(success=False, error=f"Image at {image_url} exceeds {max_bytes} bytes",
                                              status_code=413)
            return GitLabResponse(success=True, data=bytes(body))
        except httpx.HTTPStatusError as e:
            return GitLabResponse(
                success=False,
                error=f"HTTP {e.response.status_code} fetching image from {image_url}",
                status_code=e.response.status_code,
            )
        except Exception as e:
            return GitLabResponse(success=False, error=f"Error fetching image from {image_url}: {e}", status_code=_status_of(e))

    # Used by:
    #   gitlab/attachments.py - AttachmentsHelper._fetch_attachment_content
    async def get_attachment_files_content(
        self, weburl: str
    ) -> AsyncGenerator[bytes, None]:
        """Stream raw bytes for an attachment file from its web URL.

        Yields 64 KB chunks so large attachments do not buffer in memory.
        Raises ``httpx.HTTPStatusError`` on non-2xx responses.
        """
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/octet-stream"}
        async with self.http_client.stream("GET", weburl, headers=headers) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                yield chunk
