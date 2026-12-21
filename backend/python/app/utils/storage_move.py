"""One call to the storage service's move-tree endpoint, shared by the writer's
relocation (BlobStorage) and connector-side moves (StorageCleanupHelper)."""

from typing import Any

import aiohttp

from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import Routes
from app.utils.request_context import inject_request_headers


class MoveTreeError(Exception):
    """move-tree answered other than 200. Carries the status and the error code only: the
    answer's body can quote the stored paths, which hold record names."""

    def __init__(self, status_code: int, code: str | None = None) -> None:
        super().__init__(f"move-tree failed: {status_code} {code or ''}".rstrip())
        self.status_code = status_code
        self.code = code


class MoveTreeSourceMissing(MoveTreeError):
    """404: nothing stored under the old path for the documents it names."""


async def post_move_tree(
    session: aiohttp.ClientSession,
    nodejs_endpoint: str,
    headers: dict[str, str],
    old_path: str,
    new_path: str,
    *,
    virtual_record_id: str | None = None,
    virtual_record_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Move what is stored under *old_path* to *new_path*; raises :class:`MoveTreeError` on a
    non-200 (:class:`MoveTreeSourceMissing` on a 404).

    *virtual_record_ids* (the folder form) names everything the mover owns
    beneath old_path; the endpoint leaves anything else in place.
    """
    body: dict[str, Any] = {"oldPath": old_path, "newPath": new_path}
    if virtual_record_id:
        body["virtualRecordId"] = virtual_record_id
    elif virtual_record_ids is not None:
        body["virtualRecordIds"] = virtual_record_ids
    async with session.post(
        f"{nodejs_endpoint}{Routes.STORAGE_MOVE_TREE.value}", json=body, headers=inject_request_headers(headers),
    ) as resp:
        if resp.status != HttpStatusCode.SUCCESS.value:
            code = None
            try:
                error = (await resp.json(content_type=None)).get("error")
                code = error.get("code") if isinstance(error, dict) and isinstance(error.get("code"), str) else None
            except Exception:
                pass  # not JSON: the status says enough
            if resp.status == HttpStatusCode.NOT_FOUND.value:
                raise MoveTreeSourceMissing(resp.status, code)
            raise MoveTreeError(resp.status, code)
        result = await resp.json()
    return result if isinstance(result, dict) else {"moved": 0}
