"""Taskade REST API v1 endpoints the Taskade connector reads.

Every endpoint and field here is in the public OpenAPI document,
https://www.taskade.com/api/documentation/v1/json. Read only: every call is a GET.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from app.sources.client.http.http_request import HTTPRequest

if TYPE_CHECKING:
    from app.sources.client.http.http_response import HTTPResponse
    from app.sources.client.taskade.taskade import TaskadeClient

# The largest page GET /projects/{projectId}/tasks accepts.
TASK_PAGE_LIMIT = 1000


@dataclass
class TaskadeResponse:
    """One answer of the Taskade API: the JSON body on success, the status and the vendor's error otherwise."""

    success: bool
    status: int
    data: Any = None
    code: Optional[str] = None
    message: Optional[str] = None
    retry_after: Optional[str] = None

    def describe(self) -> str:
        """The vendor's error as ``<code>: <message> (HTTP <status>)``, for logs and user messages."""
        reason = ": ".join(part for part in (self.code, self.message) if part) or "no error detail"
        return f"{reason} (HTTP {self.status})"


class TaskadeDataSource:
    """One async method per Taskade endpoint the connector reads."""

    def __init__(self, client: TaskadeClient) -> None:
        self._http = client.get_client()
        self._base_url = self._http.get_base_url().rstrip("/")

    async def _get(self, path: str, path_params: Optional[dict[str, str]] = None,
                   query: Optional[dict[str, str]] = None) -> TaskadeResponse:
        request = HTTPRequest(
            url=f"{self._base_url}{path}",
            method="GET",
            path_params=path_params or {},
            query_params=query or {},
        )
        response: HTTPResponse = await self._http.execute(request)
        status = response.status
        try:
            body = response.json()
        except ValueError:
            body = None
        if 200 <= status < 300:
            if not isinstance(body, dict):
                # A 2xx without a JSON object is not an answer: never read it as "no items".
                return TaskadeResponse(success=False, status=status, message="the answer was not a JSON object")
            return TaskadeResponse(success=True, status=status, data=body)
        error = body if isinstance(body, dict) else {}
        return TaskadeResponse(
            success=False,
            status=status,
            code=str(error.get("code") or "") or None,
            message=str(error.get("message") or error.get("statusMessage") or "")[:300] or None,
            retry_after=response.headers.get("retry-after"),
        )

    async def list_workspaces(self) -> TaskadeResponse:
        """GET /workspaces: the workspaces of the token's owner."""
        return await self._get("/workspaces")

    async def list_workspace_folders(self, workspace_id: str) -> TaskadeResponse:
        """GET /workspaces/{workspaceId}/folders. The home folder has the workspace's own id."""
        return await self._get("/workspaces/{workspaceId}/folders", {"workspaceId": workspace_id})

    async def list_folder_projects(self, folder_id: str) -> TaskadeResponse:
        """GET /folders/{folderId}/projects."""
        return await self._get("/folders/{folderId}/projects", {"folderId": folder_id})

    async def list_project_tasks(self, project_id: str, after: Optional[str] = None,
                                 limit: int = TASK_PAGE_LIMIT) -> TaskadeResponse:
        """GET /projects/{projectId}/tasks, one page: ``items``, ``hasMore`` and ``nextCursor``."""
        query = {"limit": str(limit)}
        if after:
            query["after"] = after
        return await self._get("/projects/{projectId}/tasks", {"projectId": project_id}, query)

    async def get_task_note(self, project_id: str, task_id: str) -> TaskadeResponse:
        """GET /projects/{projectId}/tasks/{taskId}/note. A task without a note answers 404."""
        return await self._get(
            "/projects/{projectId}/tasks/{taskId}/note",
            {"projectId": project_id, "taskId": task_id},
        )
