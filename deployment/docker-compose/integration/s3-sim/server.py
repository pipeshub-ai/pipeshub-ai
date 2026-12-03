"""moto's server for the S3 integration suite: seeded at start, then with IAM authentication on.

The entrypoint of the s3-sim service (docker-compose.integration.s3-sim.yml). It
starts moto, loads the account in seed.py while moto still skips authentication,
turns authentication on (so a wrong secret is refused with SignatureDoesNotMatch
and the denied bucket with AccessDenied, as on AWS), and only then reports ready.
Seeding in the server's own process means a restarted container comes back with
the same account rather than empty.

Two additions to moto 5.2.5, the version the compose file pins by digest:

  * Presigned URLs. With authentication on, moto reads the key and signature of
    every S3 request from its Authorization header, which a presigned URL does not
    have, and answers 500. The connector streams every file through a presigned
    URL, so this checks the query-string signature the way AWS does (SigV4, with
    the session token of assumed-role credentials, refused once expired) and then
    applies the same IAM policies as for any other request.
  * Fixed keys. moto makes up access keys; the suite needs known ones, so the
    seeded user's key is swapped for seed.ACCESS_KEY_ID / seed.SECRET_ACCESS_KEY.
  * Old objects. moto dates an object when it is written, so the seeded ones would
    be seconds older than the suite's first sync. A sync saves no checkpoint later
    than its listing's start less the clock-skew margin (15 minutes), so every
    resume would send them again, which TC-LIFE-001 refuses. On AWS the suite's
    objects are old. Every seeded object is moved to SEEDED_AT, keeping the whole
    seconds between them (the corpus's two batches stay a second apart).
"""

from __future__ import annotations

import logging
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlparse

import requests
import seed
from botocore.auth import S3SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from moto import settings
from moto.core.authorization import ActionAuthenticatorMixin
from moto.iam import access_control
from moto.iam.models import iam_backends
from moto.s3.models import s3_backends
from moto.server import ThreadedMotoServer

PORT = 5000
READY_FILE = Path("/tmp/s3-sim-ready")


class PresignedS3IAMRequest(access_control.S3IAMRequest):
    """An S3 request signed in its query string (a presigned URL) rather than an Authorization header."""

    def __init__(self, *, query: list[tuple[str, str]], raw_path: str, headers: dict[str, str], **kwargs: Any) -> None:  # noqa: ANN401
        self._query = query
        self._params = dict(query)
        self._raw_path = raw_path
        headers = dict(headers)
        # The base class reads the key and the credential scope from an Authorization header.
        headers["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self._params['X-Amz-Credential']}, "
            f"SignedHeaders={self._params.get('X-Amz-SignedHeaders', 'host')}, "
            f"Signature={self._params['X-Amz-Signature']}"
        )
        # Assumed-role credentials carry their session token in the query too.
        if "X-Amz-Security-Token" in self._params:
            headers["X-Amz-Security-Token"] = self._params["X-Amz-Security-Token"]
        super().__init__(headers=headers, **kwargs)

    def _calculate_signature(self) -> str:
        expires = int(self._params["X-Amz-Expires"])
        signed_at = datetime.strptime(self._params["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) > signed_at + timedelta(seconds=expires):
            self._raise_access_denied()  # AWS: 403 AccessDenied, "Request has expired"
        # The canonical request as AWS builds it: path and query re-encoded the SigV4 way, so a client
        # that spells an escape differently from botocore still matches.
        canonical_query = "&".join(
            sorted(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in self._query if k != "X-Amz-Signature")
        )
        path = quote(unquote(self._raw_path), safe="/~")
        signed_headers = self._params.get("X-Amz-SignedHeaders", "host").split(";")
        headers = {k: v for k, v in self._headers.items() if k.lower() in signed_headers}
        request = AWSRequest(method=self._method, url=f"http://{headers.get('Host', 'localhost')}{path}?{canonical_query}", headers=headers)
        request.context["timestamp"] = self._params["X-Amz-Date"]
        auth = S3SigV4QueryAuth(self._access_key.create_credentials(), self._service, self._region, expires=expires)
        canonical_request = auth.canonical_request(request)
        return auth.signature(auth.string_to_sign(request, canonical_request), request)


_moto_authenticate = ActionAuthenticatorMixin._authenticate_and_authorize_action


def _authenticate_and_authorize_action(self: Any, iam_request_cls: type, resource: str = "*") -> None:  # noqa: ANN401
    raw_query = urlparse(self.uri).query
    if (
        iam_request_cls is access_control.S3IAMRequest
        and ActionAuthenticatorMixin.request_count >= settings.INITIAL_NO_AUTH_ACTION_COUNT
        and "Authorization" not in self.headers
        and "X-Amz-Signature=" in raw_query
    ):
        iam_request = PresignedS3IAMRequest(
            query=parse_qsl(raw_query, keep_blank_values=True),
            raw_path=self.raw_path,
            headers=self.headers,
            account_id=self.current_account,
            method=self.method,
            path=self.raw_path,
            data=self.data,
            body=self.raw_body,
            action=self._get_action(),
        )
        iam_request.check_signature()
        iam_request.check_action_permitted(resource)
        return
    _moto_authenticate(self, iam_request_cls, resource)


def pin_access_key(user_name: str, access_key_id: str, secret_access_key: str) -> None:
    """Give the user's only access key the fixed id and secret the suite signs with."""
    backend = iam_backends[seed.ACCOUNT_ID]["aws"]
    (key,) = backend.get_user(user_name).access_keys
    del backend.access_keys[key.access_key_id]
    key.access_key_id, key.secret_access_key = access_key_id, secret_access_key
    backend.access_keys[access_key_id] = key


# Naive UTC, like the datetimes moto keeps.
SEEDED_AT = datetime(2026, 1, 1)


def backdate_seeded_objects() -> None:
    """Date every object the seed wrote from SEEDED_AT on, the whole seconds between them kept."""
    backend = s3_backends[seed.ACCOUNT_ID]["aws"]
    keys = [key for bucket in backend.buckets.values() for key in bucket.keys.values()]
    if not keys:
        return
    first = min(key.last_modified for key in keys)
    for key in keys:
        key.last_modified = SEEDED_AT + timedelta(seconds=int((key.last_modified - first).total_seconds()))


def main() -> None:
    # PID 1 ignores SIGTERM unless it handles it, which would make every `docker stop` wait for SIGKILL.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # moto_server's own output: one line per request (werkzeug), which the CI job keeps with the compose logs.
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    READY_FILE.unlink(missing_ok=True)
    ActionAuthenticatorMixin._authenticate_and_authorize_action = _authenticate_and_authorize_action

    server = ThreadedMotoServer(ip_address="0.0.0.0", port=PORT, verbose=False)
    server.start()
    local = f"http://127.0.0.1:{PORT}"
    started = time.monotonic()
    seed.seed(local)
    pin_access_key(seed.USER_NAME, seed.ACCESS_KEY_ID, seed.SECRET_ACCESS_KEY)
    backdate_seeded_objects()
    # From here every request is authenticated, as on AWS.
    requests.post(f"{local}/moto-api/reset-auth", data=b"0", timeout=10).raise_for_status()
    READY_FILE.touch()
    logging.getLogger("s3-sim").info("s3-sim ready on :%d in %.1fs", PORT, time.monotonic() - started)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
