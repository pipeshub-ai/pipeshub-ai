"""Hand-read JSON request bodies: 400 when the body cannot be read as an object, 422 when a text field is not text."""

import json
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect

from app.config.constants.http_status_code import HttpStatusCode

NOT_JSON = "The request body is not valid JSON."
NOT_OBJECT = "The request body must be a JSON object."
CLIENT_LEFT = "The client closed the connection before the body ended."

# JSONDecodeError and UnicodeDecodeError are ValueErrors; a deeply nested body raises RecursionError.
_UNREADABLE = (ValueError, RecursionError)


def _object(parsed: object) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=NOT_OBJECT)
    return parsed


def json_object(raw: bytes) -> dict[str, Any]:
    """The body bytes as a JSON object; 400 when they are not one."""
    try:
        parsed = json.loads(raw)
    except _UNREADABLE as e:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=NOT_JSON) from e
    return _object(parsed)


async def read_json_object(request: Request, *, required: bool = True) -> dict[str, Any]:
    """``await request.json()`` as an object; 400 when it is not one. Not required: an empty or blank body is ``{}``."""
    try:
        parsed = await request.json()
    except ClientDisconnect as e:
        # A 400 the routes pass through, so the client leaving is not their catch-all's 500 and ERROR line.
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=CLIENT_LEFT) from e
    except _UNREADABLE as e:
        # request.json() is json.loads(body), so the decode error carries the body text: no second read.
        if not required and isinstance(e, json.JSONDecodeError) and not e.doc.strip():
            return {}
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=NOT_JSON) from e
    return _object(parsed)


def text_field(body: Mapping[str, Any], key: str) -> str:
    """``body[key]`` stripped; absent or null is ``""``; any other type answers 422 (the value is never echoed)."""
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise HTTPException(status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value, detail=f"{key} must be text.")
    return value.strip()
