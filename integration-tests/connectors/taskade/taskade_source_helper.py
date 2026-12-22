# pyright: ignore-file

"""The Taskade account the suite syncs from, through the REST API v1 (https://www.taskade.com/api/documentation/v1).

``TASKADE_TEST_API_TOKEN`` is a personal access token, created in Taskade under Settings > API. Use an account of its
own: the connector reads every project of the workspace the suite works in. ``TASKADE_TEST_WORKSPACE_ID`` names that
workspace; without it, the first one the token lists.

The API cannot delete a project, so the suite keeps two projects and reuses them on every run. A run deletes the tasks
an earlier run left, adds its own, and deletes them at the end.
"""

from __future__ import annotations

import os
import time
from typing import Any

import requests

API = "https://www.taskade.com/api/v1"
TOKEN_ENV = "TASKADE_TEST_API_TOKEN"
WORKSPACE_ENV = "TASKADE_TEST_WORKSPACE_ID"

# The pace the connector keeps: the API limits requests per minute for each IP address, which the two share.
_INTERVAL_SEC = 2.0
_ATTEMPTS = 5


class TaskadeSource:
    def __init__(self, token: str) -> None:
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"
        self._last_call = 0.0
        self.workspace_id = ""
        self.workspace_name = ""

    def call(self, method: str, path: str, body: dict[str, Any] | None = None, *, missing_ok: bool = False) -> dict[str, Any]:
        for attempt in range(_ATTEMPTS):
            time.sleep(max(0.0, self._last_call + _INTERVAL_SEC - time.monotonic()))
            response = self._session.request(method, f"{API}{path}", json=body, timeout=60)
            self._last_call = time.monotonic()
            if response.status_code != 429 or attempt == _ATTEMPTS - 1:
                break
            retry_after = response.headers.get("Retry-After", "")
            time.sleep(min(float(retry_after), 120.0) if retry_after.isdigit() else 30.0)
        if missing_ok and response.status_code == 404:
            return {}
        # The body can hold the account's content, so only the status goes in the message.
        assert response.ok, f"Taskade {method} {path}: HTTP {response.status_code}"
        return response.json()

    def open_workspace(self) -> None:
        workspaces = [item for item in self.call("GET", "/workspaces")["items"] if item]
        wanted = os.getenv(WORKSPACE_ENV, "").strip()
        found = next((item for item in workspaces if not wanted or item["id"] == wanted), None)
        assert found is not None, f"the token lists no workspace {wanted or 'at all'}"
        self.workspace_id, self.workspace_name = found["id"], found["name"]

    def project(self, title: str) -> str:
        """The id of the suite's project ``title``, without the tasks of an earlier run. Created when missing."""
        # The workspace's id also names its home folder, where the API puts a project made in the workspace.
        listed = [item for item in self.call("GET", f"/folders/{self.workspace_id}/projects")["items"] if item]
        found = next((item for item in listed if item.get("name") == title), None)
        if found is None:
            found = self.call("POST", f"/workspaces/{self.workspace_id}/projects", {
                "contentType": "text/markdown", "content": f"# {title}\n\n- placeholder",
            })["item"]
        self.clear(found["id"], title)
        return found["id"]

    def tasks(self, project_id: str) -> list[dict[str, Any]]:
        tasks: list[dict[str, Any]] = []
        after = ""
        while True:
            page = self.call("GET", f"/projects/{project_id}/tasks?limit=1000{after}")
            tasks += page["items"]
            if not page["hasMore"]:
                return tasks
            after = f"&after={page['nextCursor']}"

    def clear(self, project_id: str, title: str) -> None:
        """Delete every task but the root, which holds the project's title."""
        for task in self.tasks(project_id):
            if task.get("parentId") or task.get("text") != title:
                # Deleting a parent takes its children with it.
                self.call("DELETE", f"/projects/{project_id}/tasks/{task['id']}", missing_ok=True)

    def add_task(self, project_id: str, text: str, parent_id: str | None = None) -> str:
        self.call("POST", f"/projects/{project_id}/tasks", {"tasks": [{
            "contentType": "text/plain", "content": text, "taskId": parent_id, "placement": "beforeend",
        }]})
        return next(task["id"] for task in self.tasks(project_id) if task.get("text") == text)

    def complete_task(self, project_id: str, task_id: str) -> None:
        self.call("POST", f"/projects/{project_id}/tasks/{task_id}/complete")

    def set_note(self, project_id: str, task_id: str, text: str) -> None:
        self.call("PUT", f"/projects/{project_id}/tasks/{task_id}/note", {"type": "text/markdown", "value": text})

    def close(self) -> None:
        self._session.close()
