#!/usr/bin/env python3
"""A stand-in PipesHub for testing setup.sh's password and OAuth sign-in offline.

Usage: fake_pipeshub.py PORT_FILE LOG_FILE MODE
MODE is ok, sso (sign-in needs another step), pat-refused (token creation
fails) or bad-init (initAuth answers with something other than a JSON object). Every request is appended to LOG_FILE as one JSON line.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT_FILE, LOG_FILE, MODE = sys.argv[1:4]
SESSION = "session-jwt-for-test"
PAT = "pat_fake-personal-access-token"
# code:read is left out to check that setup drops a scope the account can't give.
OFFERED = ["openid", "semantic:write", "connector:read", "kb:read", "user:read", "usergroup:read", "team:read", "agent:read"]
# The OAuth app was registered with the kit's scope list; a grant for any other scope fails.
APP_SCOPES = {"semantic:write", "connector:read", "kb:read", "user:read", "team:read", "agent:read", "code:read"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, status, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode() if length else ""
        with open(LOG_FILE, "a") as log:
            log.write(json.dumps({
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": json.loads(raw) if raw else None,
            }) + "\n")
        authed = self.headers.get("Authorization") == f"Bearer {SESSION}"
        if self.path == "/api/v1/userAccount/initAuth":
            if MODE == "bad-init":
                return self._reply(200, "not json", {"x-session-token": "pre-auth"})
            return self._reply(200, {"allowedMethods": ["password"]}, {"x-session-token": "pre-auth"})
        if self.path == "/api/v1/userAccount/authenticate":
            if self.headers.get("x-session-token") != "pre-auth":
                return self._reply(401, {"error": {"message": "missing pre-auth session"}})
            if MODE == "sso":
                return self._reply(200, {"nextStep": 1})
            return self._reply(200, {"accessToken": SESSION, "refreshToken": "session-refresh"})
        if self.path == "/api/v1/personal-access-tokens/scopes":
            if not authed:
                return self._reply(401, {"error": {"message": "no session"}})
            return self._reply(200, {"scopes": [{"name": s} for s in OFFERED]})
        if self.path == "/api/v1/personal-access-tokens" and self.command == "POST":
            if not authed:
                return self._reply(401, {"error": {"message": "no session"}})
            if MODE == "pat-refused":
                return self._reply(403, {"error": {"message": "Personal access tokens are turned off"}})
            body = json.loads(raw)
            return self._reply(201, {"token": {
                "id": "1", "name": body["name"], "scopes": body["scopes"],
                "expiresAt": "2027-01-08T00:00:00.000Z", "accessToken": PAT,
            }})
        if self.path == "/api/v1/oauth2/token" and self.command == "POST":
            extra = sorted(set(json.loads(raw).get("scope", "").split()) - APP_SCOPES)
            if extra:
                return self._reply(400, {"error": "invalid_scope", "error_description": "Scope not allowed for this app: " + " ".join(extra)})
            return self._reply(200, {"access_token": "oauth-fake-access-token", "token_type": "Bearer"})
        return self._reply(404, {"error": {"message": "not found"}})

    do_GET = _handle
    do_POST = _handle


server = HTTPServer(("127.0.0.1", 0), Handler)
with open(PORT_FILE, "w") as f:
    f.write(str(server.server_address[1]))
server.serve_forever()
