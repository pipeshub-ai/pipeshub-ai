import json

import httplib2
import pytest
from googleapiclient.errors import HttpError

from app.connectors.sources.google.common.connector_google_exceptions import is_unreadable_file_error


def _http_error(status: int, reason: str) -> HttpError:
    body = {"error": {"code": status, "message": "m", "errors": [{"reason": reason, "domain": "global"}]}}
    return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode(), uri="https://www.googleapis.com/drive/v3/files/f")


@pytest.mark.parametrize("status,reason,unreadable", [
    (404, "notFound", True),
    (403, "forbidden", True),
    (403, "appNotAuthorizedToFile", True),
    (403, "insufficientPermissions", False),
    (403, "rateLimitExceeded", False),
    (403, "userRateLimitExceeded", False),
    (403, "dailyLimitExceeded", False),
    (429, "rateLimitExceeded", False),
    (500, "backendError", False),
    (503, "backendError", False),
    (401, "authError", False),
])
def test_unreadable_file_error(status, reason, unreadable):
    assert is_unreadable_file_error(_http_error(status, reason)) is unreadable


def test_non_http_errors_are_not_unreadable():
    assert is_unreadable_file_error(TimeoutError("read timed out")) is False
    assert is_unreadable_file_error(ConnectionError("reset")) is False
