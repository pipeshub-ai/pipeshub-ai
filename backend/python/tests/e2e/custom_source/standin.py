"""A stand-in for PipesHub: the push contract, signed uploads, and just enough of sign-in, search, chat and MCP to ask.

It proves the client (format, errors, retries) and the answer sheet (its access check is written from the contract's own
words, apart from `crm.readers`). It proves nothing about PipesHub. What a request may look like comes from the published
schemas; only the rules those leave to their text are written here. `faults` breaks the next push calls; `leak` breaks a
permission check on purpose, to show that the scenarios notice.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import typed
from published import ENTRIES
from source_app.pdf import one_page

if TYPE_CHECKING:
    from published import Published

Json = dict[str, Any]
FILE_BYTES = 31457280  # the install's own setting, not in the description
PDF_PAGES = 500
CAPABILITIES = {"groups": False, "orgGrants": False, "fullSync": False, "listFiles": False, "attributes": True, "attributeFilters": False, "combineAll": True}
LATER = ("/sessions", "/holds")  # named in the description of later releases
URGENT = ("/items/access", "/access/changes", "/delete")
# What an update leaves alone when it is left out, and what a new item starts with
KEPT = {"items": {"kind": "item", "container": None, "parent": None, "url": None, "createdAt": None, "updatedAt": None, "type": None,
                  "people": [], "links": [], "fields": {}, "attributes": None},
        "containers": {"kind": "container", "parent": None, "url": None}}
BASELINE = {"collection": ("quorvantine", "The holiday calendar lists quorvantine as a closing day."),
            "connector": ("brindleworth", "The old wiki explains brindleworth in detail.")}


class Stop(Exception):
    """The whole request fails."""

    def __init__(self, status: int, reason: str | None, message: str = "", details: Json | None = None, **headers: str) -> None:
        self.status, self.headers = status, {k.replace("_", "-"): v for k, v in headers.items()}
        self.body = {"error": {"code": "HTTP_ERROR", "message": message or reason or "failed", "requestId": secrets.token_hex(4),
                               **({"reasonCode": reason} if reason else {}), **({"details": details} if details else {})}}
        super().__init__(reason)


class Bad(Exception):
    """One entry fails."""

    def __init__(self, code: str, message: str = "", *, retry: bool = False, details: Json | None = None, field: str | None = None,
                 parts: Json | None = None) -> None:
        self.parts = parts or {}
        self.error: Json = {"code": code, "message": message or code, "retryable": retry}
        if retry:
            self.error["retryAfterSeconds"] = 0
        if details:
            self.error["details"] = details
        if field:
            self.error["fieldErrors"] = [{"field": field, "message": message or code}]
        super().__init__(code)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Standin:
    def __init__(self, published: Published) -> None:
        self.published, self.drift = published, []  # answers of its own that the description does not allow
        self.limits = {k: v for k, v in published.limits.items() if k in published.components["schemas"]["IngestLimits"]["properties"]}
        self.lock = threading.RLock()
        self.orgs: dict[str, Json] = {}
        self.users: dict[str, Json] = {}
        self.tokens: dict[str, Json] = {}
        self.sources: dict[str, Json] = {}
        self.uploads: dict[str, Json] = {}
        self.talks: dict[str, Json] = {}
        self.mails: list[Json] = []
        self.calls: list[tuple[str, Any]] = []  # what was pushed, as it arrived
        self.faults: list[Any] = []
        self.store_down = 0
        self.settings: dict[str, Json] = {}
        self.agents: dict[str, Json] = {}
        self.leak: set[str] = set()  # search, open, chat, mcp, browse, hint, stale, old, inherit, other org, agent, comes back, names, not listed, no text
        self.combine_all = True
        self.groups_offered = False
        self.index_seconds = 0.03
        self.port = 0
        self.start()

    @property
    def address(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        app = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_: object) -> None: ...

            def _any(self) -> None:
                app.answer(self)

            do_GET = do_POST = do_PUT = do_DELETE = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def restart(self, down: float = 0.2) -> None:
        """The process goes away and comes back; what was saved is still there."""
        self.stop()
        time.sleep(down)
        self.start()

    # HTTP

    def answer(self, http: BaseHTTPRequestHandler) -> None:
        raw = http.rfile.read(int(http.headers.get("Content-Length") or 0))
        url = urlparse(http.path)
        try:
            status, body, headers = self.route(http, url.path, parse_qs(url.query), raw)
        except Stop as e:
            status, body, headers = e.status, e.body, e.headers
        if status == 0:  # the answer gets lost
            http.close_connection = True
            http.connection.close()
            return
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        http.send_response(status)
        for name, value in {"Content-Type": "application/json", "Cache-Control": "no-store", **headers}.items():
            http.send_header(name, value)
        http.send_header("Content-Length", str(len(data)))
        http.end_headers()
        http.wfile.write(data)

    def route(self, http: BaseHTTPRequestHandler, path: str, query: dict[str, list[str]], raw: bytes) -> tuple[int, Any, dict[str, str]]:
        method = http.command
        if path.startswith("/bucket/"):
            return self.store(path.removeprefix("/bucket/"), raw)
        if path.startswith("/mail/"):
            return 200, self.mailbox(path, query), {}
        path = path.removeprefix("/api/v1")
        token = (http.headers.get("Authorization") or "").removeprefix("Bearer ")
        if path == "/oauth2/token":
            return self.push_token(parse_qs(raw.decode()))
        push = re.fullmatch(r"/connectors/([\w-]+)/ingest(/.*)?", path)
        if push:
            try:
                status, body, headers = self.push(http, method, push[1], push[2] or "", token, raw, query)
            except Stop as e:
                self.keep_to(method, push[2] or "", e.status, e.body)
                raise
            if status:
                self.keep_to(method, push[2] or "", status, body)
            return status, body, headers
        body = json.loads(raw) if raw else {}
        with self.lock:
            opened = {"/org": self.sign_up, "/userAccount/initAuth": self.first_step, "/userAccount/authenticate": self.second_step,
                      "/userAccount/password/reset/token": self.set_password}.get(path)
            if opened and method == "POST":
                return opened(body, http.headers, token)
            who = self.tokens.get(token)
            if not who or "email" not in who or self.users[who["email"]].get("off"):
                raise Stop(401, "not_authenticated", WWW_Authenticate="Bearer")
            return self.people(method, path, query, body, self.users[who["email"]])

    def keep_to(self, method: str, path: str, status: int, body: Any) -> None:  # noqa: ANN401
        try:
            self.published.check(method, path, status, body)
        except AssertionError as e:
            self.drift.append(str(e))

    # Accounts

    def sign_up(self, body: Json, _headers: object, _token: str) -> tuple[int, Any, dict[str, str]]:
        org_id = secrets.token_hex(12)
        self.orgs[org_id] = {"_id": org_id, "registeredName": body["registeredName"]}
        self.users[body["contactEmail"]] = {"email": body["contactEmail"], "id": secrets.token_hex(12), "org": org_id, "admin": True,
                                            "password": body["password"]}
        return 200, self.orgs[org_id], {}

    def first_step(self, body: Json, _headers: object, _token: str) -> tuple[int, Any, dict[str, str]]:
        return 200, {"allowedMethods": ["password"]}, {"x-session-token": digest(body["email"])}

    def second_step(self, body: Json, headers: Any, _token: str) -> tuple[int, Any, dict[str, str]]:  # noqa: ANN401
        user = self.users.get(body["email"])
        if not user or user.get("off") or user["password"] != body["credentials"]["password"] or headers.get("x-session-token") != digest(body["email"]):
            raise Stop(400, None, "Incorrect password")
        return 200, {"accessToken": self.token(user), "refreshToken": ""}, {}

    def set_password(self, body: Json, _headers: object, token: str) -> tuple[int, Any, dict[str, str]]:
        user = next((u for u in self.users.values() if u.get("reset") == token), None)
        if not user:
            raise Stop(401, None, "Invalid link")
        user.update(password=body["password"], reset=None)
        return 200, {"data": "password reset"}, {}

    def token(self, user: Json) -> str:
        claims = base64.urlsafe_b64encode(json.dumps({"orgId": user["org"], "userId": user["id"]}).encode()).decode().rstrip("=")
        made = f"eyJ0.{claims}.{secrets.token_hex(8)}"
        self.tokens[made] = {"email": user["email"]}
        return made

    def mailbox(self, path: str, query: dict[str, list[str]]) -> Json:
        if path.endswith("/search"):
            return {"messages": [m for m in self.mails if f'to:"{m["to"]}"' == query["query"][0]]}
        return next(m for m in self.mails if m["ID"] == path.rsplit("/", 1)[1])

    # What a signed-in person can call

    def people(self, method: str, path: str, query: dict[str, list[str]], body: Json, user: Json) -> tuple[int, Any, dict[str, str]]:
        parts = path.strip("/").split("/")
        if path == "/org":
            return 200, self.orgs[user["org"]], {}
        if path == "/personal-access-tokens":
            return 201, {"message": "made", "token": {"accessToken": self.token(user)}}, {}
        if path == "/search":
            return self.search(body, user)
        if path == "/search/entities":
            words = set(re.findall(r"\w+", body["query"].lower()))
            names = self.browse(user)["rows"] if "names" not in self.leak else [r.get("title") or r["name"] for r in self.all_places()]
            found = [t for t in names if words & set(re.findall(r"\w+", t.lower()))]
            return 200, {"status": "success", "results": [{"entityId": digest(t), "name": t} for t in found]}, {}
        if path == "/mcp":
            return self.mcp(body, user)
        if parts[0] == "agents":
            return self.agent(method, parts, body, user)
        if parts[0] == "conversations":
            return self.chat(None if parts[1] == "stream" else parts[1], body, user)
        if path == "/connectors/record/lookup":
            return 200, self.lookup(query["identifiers"][0], user), {}
        if path == "/connectors/navigate":
            return 200, self.browse(user), {}
        if "record" in parts and method == "GET":
            return self.open(parts, user)
        if not user["admin"]:
            raise Stop(403, None, "Admin access required")
        if path == "/service-accounts":
            return 201, {"id": secrets.token_hex(12)}, {}
        if path == "/configurationManager/platform/settings":
            if method == "POST":
                self.settings[user["org"]] = body
            return 200, self.settings.setdefault(user["org"], {"featureFlags": {}}), {}
        return self.admin(method, path, parts, body, user)

    def admin(self, method: str, path: str, parts: list[str], body: Json, user: Json) -> tuple[int, Any, dict[str, str]]:
        if path == "/configurationManager/smtpConfig":
            return 200, {}, {}
        if path == "/users/bulk/invite":
            for email in body["emails"]:
                reset = secrets.token_hex(8)
                self.users.setdefault(email, {"email": email, "id": secrets.token_hex(12), "org": user["org"], "admin": False, "password": None})
                self.users[email]["reset"] = reset
                self.back(self.users[email])
                self.mails.append({"ID": secrets.token_hex(6), "to": email, "HTML": "", "Text": f"{self.address}/reset-password#token={reset}"})
            return 200, {"queued": True}, {}
        if path == "/connectors" and method == "POST":
            made = f"conn-{secrets.token_hex(4)}"
            self.sources[made] = {"org": user["org"], "state": "active", "credentials": {}, "containers": {}, "items": {}, "schemas": []}
            return 200, {"success": True, "connector": {"connectorId": made}}, {}
        if parts[0] == "users":
            who = next((u for u in self.users.values() if u["id"] == parts[1] and u["org"] == user["org"]), None)
            if not who:
                raise Stop(404, None, "User not found")
            if parts[2:] == ["reactivate"]:
                self.back(who)
            else:
                who["off"] = True
            return 200, {}, {}
        source = self.sources.get(parts[1]) if parts[0] == "connectors" and len(parts) > 1 else None
        if not source or source["org"] != user["org"]:
            raise Stop(404, "not_found")
        if parts[2:] == ["ingest-admin", "credentials"] and method == "POST":
            made, secret = f"cl_{secrets.token_hex(4)}", secrets.token_hex(12)
            source["credentials"] = {made: secret}  # a source has one: the new one stops the old one
            return 201, {"clientId": made, "clientSecret": secret}, {"Location": f"{path}/{made}"}
        if parts[2:4] == ["ingest-admin", "credentials"] and method == "DELETE":
            source["credentials"].pop(parts[4], None)
            return 204, b"", {}
        if parts[2:] == ["ingest-admin", "held-emails"]:
            held = {u["email"] for u in self.users.values() if u["org"] == source["org"] and u.get("held")}
            return 200, {"heldEmails": [{"email": e, "released": True, "seen": self.seen(e)} for e in sorted(held) if self.waits(source, e)],
                         "nextCursor": None, "hasMore": False}, {}
        if parts[2:] == ["ingest-admin", "held-emails", "confirm"]:
            if not body.get("seen"):
                raise Stop(400, "invalid_request")
            who = self.users.get(body["email"], {})
            done = bool(who.get("held") and self.waits(source, body["email"]) and body["seen"] == self.seen(body["email"]))
            if done:
                who.update(held=False)
            return 200, {"email": body["email"], "result": "applied" if done else "unchanged"}, {}
        if parts[2:] == ["toggle"]:
            source["state"] = "active" if body["enabled"] else "paused"
            return 200, {"success": True}, {}
        if parts[2:] == [] and method == "DELETE":
            del self.sources[parts[1]]
            return 202, {"success": True, "status": "DELETING"}, {}
        raise Stop(404, "not_found")

    @staticmethod
    def seen(email: str) -> str:
        return hashlib.sha256(email.encode()).hexdigest()

    def back(self, who: Json) -> None:
        """An account that was off and comes back gets nothing until it is confirmed, and what it had waits."""
        if who.pop("off", False) and "comes back" not in self.leak:
            who["held"] = True
            for row in self.all_places():
                if who["email"] in {g["email"].lower() for g in row["access"].get("grants", ())}:
                    row["waits"] = row.get("waits", set()) | {who["email"]}

    def all_places(self) -> list[Json]:
        return [row for source in self.sources.values() for kind in ("containers", "items") for row in source[kind].values()]

    @staticmethod
    def waits(source: Json, email: str) -> list[tuple[str, str]]:
        return [(kind[:-1], key) for kind in ("containers", "items") for key, row in source[kind].items()
                if row["deleted"] is None and email in row.get("waits", ())]

    def to_send_again(self, source: Json) -> set[tuple[str, str]]:
        return {found for u in self.users.values() if u["org"] == source["org"] and not u.get("held") for found in self.waits(source, u["email"])}

    # Finding and reading, as a person

    def reads(self, user: Json, source: Json, row: Json, kind: str, how: str = "") -> bool:
        """The contract's section on permissions, over what was pushed."""
        if source["org"] != user["org"]:  # "group id": groups of the same id count as one, whoever's they are
            return "other org" in self.leak or ("group id" in self.leak and self.in_group(user, row, list(self.sources.values())))
        if how and how in self.leak:
            return True
        rule = row["access"]
        named = (any(g["email"].lower() == user["email"].lower() for g in rule["grants"]) or self.in_group(user, row, [source])) \
            and not user.get("held") \
            and user["email"].lower() not in row.get("waits", ())
        if rule["inheritFrom"] == "none":
            return named
        name, above = ("containers", row["parent"]) if kind == "containers" or rule["inheritFrom"] == "container" else ("items", row["parent"])
        if kind == "items" and rule["inheritFrom"] == "container":
            above = row["container"]
        parent = source[name].get(above)
        around = bool(parent and parent["deleted"] is None and self.reads(user, source, parent, name))
        if "inherit" in self.leak:  # forgets that a list may narrow what is inherited
            return around or named
        return (around and named) if rule.get("combine") == "all" else (around or named)

    @staticmethod
    def in_group(user: Json, row: Json, sources: list[Json]) -> bool:
        ids = {g["id"] for g in row["access"]["grants"] if g["type"] == "group"}
        return any(user["email"].lower() in members for s in sources for i, members in s.get("groups", {}).items() if i in ids)

    def readable(self, user: Json, how: str) -> list[Json]:
        now = time.monotonic()
        return [row for source in self.sources.values() for row in source["items"].values()
                if row["deleted"] is None and row["ready_at"] <= now and self.reads(user, source, row, "items", how)]

    def find(self, text: str, user: Json, how: str) -> list[Json]:
        words = {w for w in re.findall(r"\w+", text.lower()) if len(w) >= 10}
        return [r for r in self.readable(user, how) if words & set(re.findall(r"\w+", f"{r['title']} {self.text(r)}".lower()))]

    def text(self, row: Json) -> str:
        return (row.get("old_text") or "") + row["text"] if "old" in self.leak else row["text"]

    def search(self, body: Json, user: Json) -> tuple[int, Any, dict[str, str]]:
        hits = self.find(body["query"], user, "search")
        clauses = (body.get("filters") or {}).get("people") or ()
        if clauses:  # words are not ranked here, so a filter alone finds
            hits = self.readable(user, "search")
        for clause in clauses:
            hits = [h for h in hits if any(p["role"] in clause["roles"] and p.get("email") in clause.get("emails", ()) for p in h["people"])]
        extra = [t for _word, t in BASELINE.values() if user["org"] == next(iter(self.orgs)) and body["query"].lower() in t.lower()]
        if not self.readable(user, "search") and not extra and "hint" not in self.leak:
            raise Stop(404, None, "Nothing in your selection is available to search")
        found = [{"content": h["title"] if "no text" in self.leak else self.text(h), "metadata": {"recordId": h["record"], "recordName": h["title"], "webUrl": h["url"]}} for h in hits]
        found += [{"content": t, "metadata": {"recordId": digest(t)[:12], "recordName": "baseline"}} for t in extra]
        about = {"hidden": [r["url"] for r in self.all_rows() if r["title"] == body["query"]]} if "hint" in self.leak else {}
        return 200, {"searchResponse": {"searchResults": found, "records": [], **about}}, {}

    def all_rows(self) -> list[Json]:
        return [r for s in self.sources.values() for r in s["items"].values() if r["deleted"] is None]

    def lookup(self, reference: str, user: Json) -> Json:
        found = [r for r in self.readable(user, "search") if r["url"] == reference]
        return {"matches": [{"record_id": r["record"], "name": r["title"]} for r in found], "ambiguous": False,
                "not_found_identifiers": [] if found else [reference], "text": found[0]["title"] if found else "Not found"}

    def browse(self, user: Json) -> Json:
        folders = [c["name"] for s in self.sources.values() for c in s["containers"].values()
                   if c["deleted"] is None and self.reads(user, s, c, "containers", "browse")]
        return {"rows": folders + [r["title"] for r in self.readable(user, "browse")], "pagination": {"next_cursor": None}}

    def open(self, parts: list[str], user: Json) -> tuple[int, Any, dict[str, str]]:
        record = parts[-2] if parts[-1] == "content" else parts[-1]
        row = next((r for r in self.readable(user, "open") if r["record"] == record), None)
        if not row:
            raise Stop(404, None, "Record not found")
        if parts[1] == "stream":
            return 200, row["file"], {"Content-Type": "application/octet-stream"}
        if parts[-1] == "content":
            return 200, {"content": self.text(row), "name": row["title"]}, {}
        return 200, {"record": {"id": record, "recordName": row["title"], "webUrl": row["url"]}}, {}

    def chat(self, talk: str | None, body: Json, user: Json) -> tuple[int, Any, dict[str, str]]:
        talk = talk or secrets.token_hex(12)
        messages = self.talks.setdefault(talk, {"_id": talk, "messages": []})["messages"]
        hits = self.find(body["query"], user, "chat")
        said = " ".join(self.text(h) for h in hits) or "I found nothing."
        messages.append({"messageType": "user_query", "content": body["query"]})
        messages.append({"messageType": "bot_response", "content": said,
                         "citations": [{"citationData": {"metadata": {"recordId": h["record"], "webUrl": h["url"]}}} for h in hits]})
        events = [{"type": "CUSTOM", "name": "conversation_created", "value": {"conversationId": talk}},
                  {"type": "RUN_FINISHED", "result": {"conversation": self.talks[talk]}}]
        return 200, "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode(), {"Content-Type": "text/event-stream"}

    def agent(self, method: str, parts: list[str], body: Json, user: Json) -> tuple[int, Any, dict[str, str]]:
        """An agent searches as the person asking; a service agent as its own account, which nothing is shared with."""
        if parts[1] == "create":
            made = {"_key": secrets.token_hex(8), "org": user["org"], "creator": user, "knowledge": [], **body}
        else:
            made = self.agents.get(parts[1])
            if not made or made["org"] != user["org"]:
                raise Stop(404, None, "Agent not found")
            if parts[2:] == ["conversations", "stream"]:
                own = made.get("isServiceAccount") or not made["knowledge"]
                reader = made["creator"] if "agent" in self.leak else {**user, "email": "nobody"} if own else user
                return self.chat(None, body, reader)
            if method == "DELETE":
                del self.agents[parts[1]]
                return 200, {}, {}
            made = {**made, **body}
        if body.get("serviceAccountUserId") and not user.get("admin"):
            raise Stop(403, None, "Only an administrator can choose the service account")
        if made.get("isServiceAccount") and not made.get("serviceAccountUserId") and made["knowledge"]:
            raise Stop(400, None, "A custom source can be attached to a service-account agent only when it is bound to a service account.")
        self.agents[made["_key"]] = made
        return 201 if parts[1] == "create" else 200, {"status": "success", "agent": {"_key": made["_key"]}}, {}

    def mcp(self, body: Json, user: Json) -> tuple[int, Any, dict[str, str]]:
        if body["method"] == "initialize":
            return 200, {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}}, {}
        name, given = body["params"]["name"], body["params"]["arguments"]
        if name == "pipeshub_search":
            text = json.dumps([{"recordId": h["record"], "url": h["url"], "text": self.text(h)} for h in self.find(given["query"], user, "mcp")])
        else:
            row = next((r for r in self.readable(user, "mcp") if r["record"] == given["recordId"]), None)
            if not row:
                return 200, {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": "403"}]}}, {}
            text = f"{row['title']} {self.text(row)}"
        frame = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}})
        return 200, f"event: message\ndata: {frame}\n\n".encode(), {"Content-Type": "text/event-stream"}

    # Pushing

    def push_token(self, form: dict[str, list[str]]) -> tuple[int, Any, dict[str, str]]:
        client = form["client_id"][0]
        source = next((i for i, s in self.sources.items() if s["credentials"].get(client) == form["client_secret"][0]), None)
        if not source or form["grant_type"] != ["client_credentials"] or form["scope"] != ["connector:ingest"]:
            return 401, {"error": "invalid_client"}, {"WWW-Authenticate": "Bearer"}
        made = secrets.token_hex(12)
        self.tokens[made] = {"client": client, "source": source}
        return 200, {"access_token": made, "token_type": "Bearer", "expires_in": 3600}, {}

    def expire_tokens(self) -> None:
        self.tokens = {k: v for k, v in self.tokens.items() if "client" not in v}

    def push(self, http: BaseHTTPRequestHandler, method: str, source_id: str, path: str, token: str, raw: bytes,
             query: dict[str, list[str]]) -> tuple[int, Any, dict[str, str]]:
        with self.lock:
            fault = self.faults.pop(0) if self.faults else None
            if fault == "drop":
                return 0, b"", {}
            if isinstance(fault, Stop):
                raise fault
            who, source = self.tokens.get(token), self.sources.get(source_id)
            if not who:
                raise Stop(401, "not_authenticated", WWW_Authenticate="Bearer")
            if "client" not in who:
                raise Stop(403, "wrong_credential", "Use the push credential of this source")
            if not source or who.get("source") != source_id:  # the same words for "not yours" and "does not exist"
                raise Stop(404, "not_found", "No such source")
            if who["client"] not in source["credentials"]:
                raise Stop(401, "not_authenticated", WWW_Authenticate="Bearer")
            if path.startswith(LATER):
                raise Stop(404, "not_offered", "This install does not offer this")
            if method == "GET":
                reads = {"": self.about, "/problems": self.problems, "/schema": self.schema}
                if path not in reads:
                    raise Stop(404, "not_found")
                return 200, reads[path](source, query), {}
            if source["state"] == "paused" and (path.startswith("/uploads") or path == "/schema"):
                raise Stop(409, "source_paused", "This source is paused")
            limit = "urgentRequestBytes" if path in URGENT else "requestBytes"
            if len(raw) > self.limits[limit]:
                raise Stop(413, "body_too_large", details={"limit": limit, "max": self.limits[limit]})
            if not (http.headers.get("Content-Type") or "").startswith("application/json") or http.headers.get("Content-Encoding"):
                raise Stop(415, "unsupported_media_type")
            try:
                body = json.loads(raw)
            except ValueError:
                raise Stop(400, "invalid_request", "The body is not JSON") from None
            self.calls.append((path, body))
            status, answer = self.batch(source_id, source, method, path, body, fault if isinstance(fault, int) else None)
            return (0, b"", {}) if fault == "lost" else (status, answer, {})

    def about(self, source: Json, _query: object) -> Json:
        live = [r for r in source["items"].values() if r["deleted"] is None]
        states = [self.indexing(r) for r in live]
        return {"state": source["state"], "openSession": None, "resendNeeded": len(self.to_send_again(source)), "capabilities": {**CAPABILITIES, "combineAll": self.combine_all, "groups": self.groups_offered}, "limits": {**self.limits, "fileBytes": FILE_BYTES},
                "counts": {"live": len(live), "indexed": states.count("COMPLETED"), "indexing": states.count("QUEUED"),
                           "failed": states.count("FAILED"), "at": _now()}}

    def problems(self, source: Json, query: dict[str, list[str]]) -> Json:
        found = [{"entity": "item", "id": r["id"], "code": "indexing_failed" if r["unread"] else "hash_mismatch", "message": r["broken"], "at": _now()}
                 for r in source["items"].values() if r["deleted"] is None and r["broken"] and not (r["unread"] and "not listed" in self.leak)]
        found += [{"entity": kind, "id": key, "code": "resend_needed", "message": "Send it again.", "at": _now()} for kind, key in sorted(self.to_send_again(source))]
        start, size = int(query.get("cursor", ["0"])[0]), int(query.get("limit", ["100"])[0])
        more = len(found) > start + size
        return {"problems": found[start:start + size], "nextCursor": str(start + size) if more else None, "hasMore": more}

    def schema(self, source: Json, query: dict[str, list[str]]) -> Json:
        version = int(query.get("schemaVersion", [str(len(source["schemas"]))])[0])
        if version > len(source["schemas"]):
            raise Stop(400, "invalid_request", "No such schema version")
        return {"schemaVersion": version, "properties": source["schemas"][version - 1] if version else []}

    def declare(self, source: Json, body: Json) -> Json:
        full = [{"filterable": False, "facetable": False, "searchable": False, "retrievable": True, "enumValues": [], **p} for p in body["properties"]]
        for field in full:
            field["enumValues"] = [{"label": o["value"], **o} for o in field["enumValues"]]
        types = {p["name"]: p["type"] for known in source["schemas"] for p in known}
        for place, field in enumerate(full):
            if types.get(field["name"], field["type"]) != field["type"]:
                raise _whole([(f"properties.{place}.type", "The type of a field cannot change", "")])
        def version_of(fields: list[Json]) -> list[Any]:  # flags and labels may change without a new version
            return sorted([f["name"], f["type"], sorted(o["value"] for o in f["enumValues"])] for f in fields)

        same = next((i for i, known in enumerate(source["schemas"]) if version_of(known) == version_of(full)), None)
        if same is None:
            source["schemas"].append(full)
        else:
            source["schemas"][same] = full
        source["fields"] = full
        return {"schemaVersion": len(source["schemas"]) if same is None else same + 1, "properties": full, "created": same is None}

    @staticmethod
    def indexing(row: Json) -> str:
        return "FAILED" if row["broken"] else "COMPLETED" if row["ready_at"] <= time.monotonic() else "QUEUED"

    def batch(self, source_id: str, source: Json, method: str, path: str, body: Json, reached: int | None) -> tuple[int, Any]:
        """`reached`: the time ran out after so many entries."""
        kinds = {"/items": ("item", self.item), "/containers": ("container", self.container), "/items/access": ("item", self.item_access),
                 "/access/changes": (None, self.change), "/delete": (None, self.delete), "/uploads": (None, self.ask),
                 "/uploads/complete": (None, self.complete), "/uploads/abort": (None, self.abort), "/groups": ("group", self.group)}
        if method.lower() not in self.published.paths.get(path, {}):
            raise Stop(404, "not_found")
        if wrong := self.published.errors(self.published.envelope(path, method.lower()), body, "ask"):
            raise _whole(wrong)
        if path == "/schema":
            return 200, self.declare(source, body)
        if path == "/status":
            return 200, self.status(source, body)
        entity, work = kinds[path]
        entries = next(iter(body.values()))
        if sum(_grants(e) for e in entries) > self.limits["grantsPerRequest"]:
            raise Stop(400, "invalid_request", "Too many grants", {"limit": "grantsPerRequest", "max": self.limits["grantsPerRequest"]})
        ids = [(e.get("entity"), e.get("id")) if isinstance(e, dict) else e for e in entries]
        results = []
        for place, entry in enumerate(entries):
            result: Json = {"index": place}
            if isinstance(entry, dict):
                result |= {k: v for k, v in (("entity", entity or entry.get("entity")), ("id", entry.get("id"))) if isinstance(v, str)}
            try:
                if reached is not None and place >= reached:
                    raise Bad("not_processed", retry=True)
                if ids.count(ids[place]) > 1:
                    raise Bad("duplicate_id", field="id")
                if path in ENTRIES:
                    self.shape(path, entry)
                # shortcut: PipesHub also takes a whole list that only got shorter; no journey sends one while paused.
                if source["state"] == "paused" and path != "/delete" and (path != "/access/changes" or entry.get("add")):
                    raise Bad("source_paused", "This source is paused")
                result |= work(source_id, source, entry)
            except Bad as e:
                result |= {**e.parts, "error": e.error}
            row = source["items"].get(result.get("id")) if result.get("entity") == "item" and path in ("/items", "/items/access", "/access/changes") else None
            if row and row["deleted"] is None:
                result["recordId"] = row["record"]
            results.append(result)
        return 200, {"failed": sum("error" in r for r in results), "results": results}

    # One entry

    def shape(self, path: str, entry: Any) -> None:  # noqa: ANN401
        """The published schema first, then the rules its text adds to it."""
        wrong = self.published.entry_errors(path, entry)
        for field, message, rule in wrong:
            if rule in ("maxLength", "maxItems") and field in ("content.text", "access.grants"):
                raise Bad({"content.text": "text_too_large", "access.grants": "too_many_grants"}[field], message, field=field)
        if wrong:
            error = Bad("invalid_entry", "The entry is not as described")
            error.error["fieldErrors"] = [{"field": field, "message": message} for field, message, _rule in wrong]
            raise error
        for name in ("version", "baseVersion", "access.version"):
            value = (entry.get("access") or {}).get("version") if name == "access.version" else entry.get(name)
            if value is not None and value > time.time() * 1000 + self.published.limits["versionAheadMs"]:
                raise Bad("version_out_of_range", "Later than now plus 5 minutes", field=name)
        if len(((entry.get("content") or {}).get("text") or "").encode()) > self.limits["inlineBytes"]:
            raise Bad("text_too_large", "Send it as a file through /uploads", field="content.text")
        if (access := entry.get("access")) is not None:
            self.access_rules(access, entry)
        for place, person in enumerate(entry.get("people") or ()):
            if not {"email", "name"} & set(person):
                raise Bad("invalid_entry", "Send email, name or both", field=f"people.{place}")
        for place, link in enumerate(entry.get("links") or ()):
            if ("id" in link) == ("url" in link):
                raise Bad("invalid_entry", "Send exactly one of id and url", field=f"links.{place}")
        if entry.get("parent") == entry["id"] and path in ("/items", "/containers"):
            raise Bad("invalid_entry", "It is its own parent", field="parent")

    def access_rules(self, access: Json, entry: Json) -> None:
        above = access["inheritFrom"]
        if above == "none" and access.get("combine") == "all":
            raise Bad("invalid_entry", "There is nothing to combine with", field="access.combine")
        if above != "none" and "combine" not in access:
            raise Bad("invalid_entry", "Say any or all: there is no default", field="access.combine")
        if above != "none" and above in entry and entry[above] is None:
            raise Bad("invalid_entry", f"There is no {above}", field="access.inheritFrom")
        if access.get("combine") == "all" and not self.combine_all:
            raise Bad("not_supported_yet", "This install cannot combine with all", field="access.combine")
        for place, grant in enumerate(access["grants"]):
            if grant["type"] != "user" and not (grant["type"] == "group" and self.groups_offered):
                raise Bad(f"{grant['type']}{'s' if grant['type'] == 'group' else '_grants'}_not_supported", "Name people instead", field=f"access.grants.{place}")

    @staticmethod
    def access(access: Json) -> Json:
        return {"version": access["version"], "inheritFrom": access["inheritFrom"], "combine": access.get("combine", "any"),
                "grants": [{"type": "user", "email": email} for email in sorted({g["email"].lower() for g in access["grants"] if g["type"] == "user"})]
                + [{"type": "group", "id": i, "email": ""} for i in sorted({g["id"] for g in access["grants"] if g["type"] == "group"})]}

    @staticmethod
    def access_digest(access: Json) -> str:
        return digest({k: v for k, v in access.items() if k != "version"})

    @staticmethod
    def row(kind: str, entry: Json, old: Json | None) -> Json:
        """What is left out stays as it is stored."""
        name = "title" if kind == "items" else "name"
        kept = {k: entry[k] if k in entry else (old or {}).get(k, default) for k, default in KEPT[kind].items()}
        if old and old["deleted"] is None and kept["kind"] != old["kind"]:
            raise Bad("kind_conflict", "Its kind cannot change", field="kind")
        return {"id": entry["id"], "title": entry[name], "name": entry[name], **kept}

    def container(self, _id: str, source: Json, entry: Json) -> Json:
        old = source["containers"].get(entry["id"])
        row = self.row("containers", entry, old)
        if row["parent"]:
            self.container_there(source, row["parent"], "parent")
        above = self.levels(source, row["parent"], entry["id"])
        if above + self.levels_below(source, entry["id"]) + 1 > self.limits["containerLevels"]:
            raise Bad("too_deep", "At most 20 levels", field="parent")
        return self.save(source, "containers", old, row, entry, {})

    @staticmethod
    def container_there(source: Json, name: str, field: str) -> None:
        if name not in source["containers"] or source["containers"][name]["deleted"] is not None:
            raise Bad("container_not_found", "No such container", field=field)

    def levels(self, source: Json, start: str | None, moving: str) -> int:
        count = 0
        while start:
            if start == moving:
                raise Bad("parent_cycle", "It would be inside itself", field="parent")
            count, start = count + 1, source["containers"][start]["parent"]
        return count

    def levels_below(self, source: Json, top: str) -> int:
        return max((1 + self.levels_below(source, c["id"]) for c in source["containers"].values() if c["parent"] == top and c["deleted"] is None), default=0)

    def item(self, _id: str, source: Json, entry: Json) -> Json:
        old = source["items"].get(entry["id"])
        if not old and "content" not in entry:
            raise Bad("content_missing", "Required for a new item", field="content")
        row = self.row("items", entry, old)
        if row["container"]:
            self.container_there(source, row["container"], "container")
        above = source["items"].get(row["parent"])
        above = above if above and above["deleted"] is None else None
        if above and above["container"] != row["container"]:
            raise Bad("parent_in_other_container", "Its parent is in another container", field="parent")
        if row["attributes"] and row["attributes"]["schemaVersion"] > len(source["schemas"]):
            raise Bad("attribute_invalid", "Unknown schema version", field="attributes.schemaVersion")
        if row["attributes"]:
            fields = {f["name"]: f for f in source["schemas"][row["attributes"]["schemaVersion"] - 1]}
            for name, value in row["attributes"]["values"].items():
                if name not in fields or not typed.fits(fields[name], value):
                    raise Bad("attribute_invalid", "Does not fit the field", field=f"attributes.values.{name}")
            row["attributes"]["values"] = {k: v for k, v in row["attributes"]["values"].items() if v is not None}
        result = self.save(source, "items", old, row, entry, self.content(entry, old))
        if row["parent"] and not above:
            result["warnings"] = [*result.get("warnings", ()), {"code": "parent_not_defined", "ref": row["parent"]}]
        return result

    def content(self, entry: Json, old: Json | None) -> Json:
        content = entry.get("content")
        if content is None:
            return {k: old[k] for k in ("text", "file", "broken", "unread", "ref")} if old else {}
        if "none" in content:
            return {"text": "", "file": b"", "broken": None, "unread": False, "ref": None}
        if "contentRef" in content:
            upload = next((u for u in self.uploads.values() if u["ref"] == content["contentRef"] and u["item"] == entry["id"]), None)
            if not upload:
                raise Bad("content_ref_invalid", "Ask /uploads again", field="content.contentRef")
            right = upload["sha256"] == hashlib.sha256(upload["data"]).hexdigest()
            why = _unreadable(upload["data"]) if right else "The file does not match its sha256"
            return {"text": "" if right and why else _file_text(upload["data"]), "file": upload["data"], "ref": upload["ref"],
                    "broken": why, "unread": right and why is not None}
        text = content["text"] if "text" in content else json.dumps(content["blocks"])
        return {"text": text, "file": text.encode(), "broken": None, "unread": False, "ref": None}

    def save(self, source: Json, kind: str, old: Json | None, row: Json, entry: Json, content: Json) -> Json:
        """Contract 4.2: content is compared first, then the version; place and permissions are saved together or not at all."""
        if old and old["deleted"] is not None:
            if entry.get("restoreOf") != old["deleted"]:
                raise Bad("item_deleted", "To bring it back, send restoreOf", details={"deleteVersion": old["deleted"]})
            if missing := [k for k in ("access", "content") if k not in entry and (k == "access" or kind == "items")]:
                raise Bad("restore_incomplete", "Required to bring it back", field=missing[0])
        if "access" not in entry and not old:
            raise Bad("access_required", "Required for a new entry", field="access")
        access = self.access(entry["access"]) if "access" in entry else old["access"]  # type: ignore[index]
        if access["inheritFrom"] != "none" and not row.get("parent" if kind == "containers" else access["inheritFrom"]):
            raise Bad("invalid_entry", f"There is no {access['inheritFrom']}", field="access.inheritFrom")
        held = {k: v for k, v in content.items() if k != "ref"}  # the same file under a new reference is the same file
        new_digest = digest([row, {k: (v.hex() if isinstance(v, bytes) else v) for k, v in held.items()}])
        parts = {"content": "applied", "access": "applied"} if "access" in entry else {"content": "applied"}
        if old and old["deleted"] is None:
            parts["content"] = _compare(new_digest == old["digest"], entry["version"], old["version"])
            if "access" in entry:
                parts["access"] = _compare(self.access_digest(access) == self.access_digest(old["access"]), access["version"], old["access"]["version"])
            places = ("container", "parent") if kind == "items" else ("parent",)
            if "access" not in entry and parts["content"] == "applied" and any(row[k] != old[k] for k in places):
                raise Bad("access_required", "Required when its place changes", field="access")
            if "conflict" in parts.values():
                code = "version_conflict" if parts["content"] == "conflict" else "access_conflict"
                raise Bad(code, parts=dict.fromkeys(parts, "conflict"), details={"currentVersion": old["version"], "currentAccessVersion": old["access"]["version"]})
            if parts["content"] == "stale" and parts.get("access") == "applied" and any(entry.get(k, "") != old[k] for k in places):
                raise Bad("access_conflict", "Use /items/access", parts={"content": "stale", "access": "conflict"},
                          details={k: old[k] for k in places})
        made = dict(old or new_row())
        if parts["content"] == "applied":
            if old and content and content["text"] != old["text"]:
                made["old_text"] = old["text"]
            made |= {**row, **content, "digest": new_digest, "ready_at": time.monotonic() + self.index_seconds, "deleted": None}
        if parts["content"] in ("applied", "unchanged"):
            made["version"] = max(entry["version"], made["version"])
        if (parts.get("access") in ("applied", "unchanged") or not old) and not (old and "stale" in self.leak):
            made["access"] = {**access, "version": max(access["version"], made["access"]["version"])}
        if "access" in entry:
            made["waits"] = {u["email"] for u in self.users.values() if u.get("held") and u["email"] in {g["email"].lower() for g in made["access"]["grants"]}}
        source[kind][entry["id"]] = made
        for part, code, details in (("content", "stale_version", {"currentVersion": made["version"]}),
                                    ("access", "stale_access_version", {"currentAccessVersion": made["access"]["version"]})):
            if parts.get(part) == "stale":
                raise Bad(code, parts=parts, details=details)
        known = {u["email"].lower() for u in self.users.values() if u["org"] == source["org"]}
        waiting = [{"code": "email_pending", "ref": g["email"]} for g in made["access"]["grants"] if g["type"] == "user" and g["email"] not in known]
        waiting += [{"code": "group_not_defined", "ref": g["id"]} for g in made["access"]["grants"]
                    if g["type"] == "group" and g["id"] not in source.get("groups", {})]
        return parts | ({"warnings": waiting} if waiting else {})

    def item_access(self, _id: str, source: Json, entry: Json) -> Json:
        old = source["items"].get(entry["id"])
        if not old:
            raise Bad("invalid_entry", "No such item", field="id")
        if old["deleted"] is not None:
            raise Bad("item_deleted", details={"deleteVersion": old["deleted"]})
        access = self.access(entry["access"])
        if access["inheritFrom"] != "none" and not old[access["inheritFrom"]]:
            raise Bad("invalid_entry", f"There is no {access['inheritFrom']}", field="access.inheritFrom")
        result = _compare(self.access_digest(access) == self.access_digest(old["access"]), access["version"], old["access"]["version"])
        current = {"currentAccessVersion": old["access"]["version"]}
        if result in ("conflict", "stale"):
            raise Bad("access_conflict" if result == "conflict" else "stale_access_version", parts={"access": result}, details=current)
        if "stale" not in self.leak:
            old["access"] = {**access, "version": max(access["version"], old["access"]["version"])}
            old["waits"] = {u["email"] for u in self.users.values() if u.get("held") and u["email"] in {g["email"].lower() for g in old["access"]["grants"]}}
        return {"access": result}

    def change(self, _id: str, source: Json, entry: Json) -> Json:
        if entry["entity"] == "group":
            raise Bad("groups_not_supported", "This install has no groups")
        add, remove = ({g.get("email", "").lower() for g in entry.get(k, ())} for k in ("add", "remove"))
        if any(g["type"] != "user" for k in ("add", "remove") for g in entry.get(k, ())):
            raise Bad("groups_not_supported", "Name people instead")
        if entry["version"] <= entry["baseVersion"]:
            raise Bad("invalid_entry", "Must be higher than baseVersion", field="version")
        if add & remove or not 1 <= len(entry.get("add", ())) + len(entry.get("remove", ())) <= self.limits["changeEntries"]:
            raise Bad("invalid_entry", "1 to 1,000 readers, each in add or in remove", field="add")
        row = source[f"{entry['entity']}s"].get(entry["id"])
        if not row or row["deleted"] is not None:
            raise Bad("invalid_entry", "No such entry", field="id")
        sent = digest(entry)
        if row["last_change"] == sent and row["access"]["version"] == entry["version"]:
            return {"access": "unchanged"}
        if entry["baseVersion"] != row["access"]["version"]:
            raise Bad("base_version_mismatch", parts={"access": "conflict"}, details={"currentAccessVersion": row["access"]["version"]})
        now = {g["email"] for g in row["access"]["grants"]}
        if remove - now:
            raise Bad("nothing_to_remove", field="remove")
        row["access"] = {**row["access"], "version": entry["version"],
                         "grants": [{"type": "user", "email": e} for e in sorted((now - remove) | add)]}
        row["last_change"] = sent
        return {"access": "applied"}

    def delete(self, source_id: str, source: Json, entry: Json) -> Json:
        if entry["entity"] == "group":
            raise Bad("groups_not_supported", "This install has no groups")
        version, rows = entry["version"], source[f"{entry['entity']}s"]
        old = rows.get(entry["id"]) or new_row()
        if old["deleted"] is not None:
            old["deleted"] = max(old["deleted"], version)
            return {"result": "unchanged"}
        if version < old["version"]:
            raise Bad("stale_version", "It is newer than this delete and still readable", parts={"result": "stale"}, details={"currentVersion": old["version"]})
        if version <= old["last_delete"]:
            raise Bad("version_conflict", "It was brought back after this delete and is still readable", parts={"result": "conflict"},
                      details={"deleteVersion": old["last_delete"]})
        below = [(k, r["id"]) for k in ("containers", "items") for r in source[k].values()
                 if r["deleted"] is None and entry["id"] in ((r["parent"],) if k == entry["entity"] + "s" else (r.get("container"),))]
        if below and not entry.get("cascade"):
            raise Bad("has_children", "Something is still under it")
        for kind, name in below:
            self.delete(source_id, source, {"entity": kind[:-1], "id": name, "version": max(version, source[kind][name]["version"]), "cascade": True})
        old["deleted"] = old["last_delete"] = version
        rows[entry["id"]] = old
        if entry["entity"] == "item":  # its file is gone too: a restore uploads it again
            self.uploads = {k: u for k, u in self.uploads.items() if (u["source"], u["item"]) != (source_id, entry["id"])}
        return {"result": "applied"}

    def group(self, _id: str, source: Json, entry: Json) -> Json:
        """Only the members: enough to try the scenarios. Changing or deleting a group by the other calls is not modelled."""
        if not self.groups_offered:
            raise Bad("groups_not_supported", "This install has no groups. Name people in the grants")
        groups = source.setdefault("groups", {})
        if not (entry["id"] in groups and "stale" in self.leak):
            groups[entry["id"]] = {email.lower() for email in entry["members"]}
        return {"result": "applied"}

    def status(self, source: Json, body: Json) -> Json:
        asked = [(kind, i) for kind in ("items", "containers", "groups") for i in body.get(kind, ())]
        if not 1 <= len(asked) <= self.limits["itemsPerRequest"]:
            raise Stop(400, "invalid_request", "Ask for 1 to 100 ids", {"limit": "itemsPerRequest", "max": self.limits["itemsPerRequest"]})
        return {"failed": 0, "results": [{"index": n, "entity": kind[:-1], "id": i, **self.status_of(source, kind, i)} for n, (kind, i) in enumerate(asked)]}

    def status_of(self, source: Json, kind: str, entry: str) -> Json:
        row = source.get(kind, {}).get(entry)
        if not row:
            return {"state": "unknown"}
        if row["deleted"] is not None:
            return {"state": "deleted", "deleteVersion": row["deleted"]}
        found = {"state": "live", "version": row["version"], "accessVersion": row["access"]["version"], "accessState": "ok"}
        if kind == "containers":
            return found
        above = source["items"].get(row["parent"])
        if row["access"]["inheritFrom"] == "parent" and (not above or above["deleted"] is not None):
            found["accessState"] = "unresolved"
        return found | {"recordId": row["record"], "indexing": self.indexing(row), **({"indexingReason": row["broken"]} if row["broken"] else {}),
                        **{k: row[k] for k in ("type", "people", "links", "fields", "attributes") if row[k]}}

    # Files

    def ask(self, source_id: str, source: Json, entry: Json) -> Json:
        if entry["size"] > FILE_BYTES:
            raise Bad("file_too_large", details={"limit": "fileBytes", "max": FILE_BYTES}, field="size")
        _, dot, ending = entry["fileName"].rpartition(".")
        if not dot or ending.lower() not in self.published.file_types:
            raise Bad("type_not_allowed", f"Files {f'ending in .{ending.lower()}' if dot else 'without an ending'} cannot be indexed.", field="fileName")
        row = source["items"].get(entry["id"])
        if row and row["deleted"] is None and row["ref"] and not row["broken"] and hashlib.sha256(row["file"]).hexdigest() == entry["sha256"]:
            return {"result": "unchanged", "contentRef": row["ref"]}
        same = {"source": source_id, "item": entry["id"], "name": entry["fileName"], "sha256": entry["sha256"], "size": entry["size"]}
        upload_id = next((k for k, u in self.uploads.items() if same.items() <= u.items()), None)
        if upload_id and self.uploads[upload_id]["ref"]:
            return {"result": "ready", "uploadId": upload_id, "contentRef": self.uploads[upload_id]["ref"]}
        if not upload_id:
            upload_id = f"up_{secrets.token_hex(6)}"
            self.uploads[upload_id] = {**same, "data": None, "ref": None, "key": ""}
        self.uploads[upload_id]["key"] = secrets.token_hex(12)
        return {"result": "waiting", "uploadId": upload_id, "method": "PUT", "expiresInSeconds": 900,
                "url": f"{self.address}/bucket/{self.uploads[upload_id]['key']}?signature={secrets.token_hex(12)}",
                "headers": {"Content-Type": "application/pdf"}}

    def store(self, key: str, raw: bytes) -> tuple[int, Any, dict[str, str]]:
        with self.lock:
            if self.store_down:
                self.store_down -= 1
                return 503, {}, {}
            upload = next((u for u in self.uploads.values() if u["key"] == key), None)
            if not upload:
                return 403, {}, {}
            upload["data"] = raw
            return 200, {}, {}

    def complete(self, source_id: str, _source: Json, upload_id: str) -> Json:
        upload = self.uploads.get(upload_id)
        if not upload or upload["source"] != source_id:
            raise Bad("upload_not_found")
        known = {"entity": "item", "uploadId": upload_id}
        if upload["ref"]:
            return known | {"result": "ready", "contentRef": upload["ref"]}
        if upload["data"] is None:
            raise Bad("not_uploaded", parts=known)
        if len(upload["data"]) != upload["size"]:
            raise Bad("size_mismatch", parts=known, details={"announced": upload["size"], "stored": len(upload["data"])})
        if not upload["data"].startswith((b"%PDF", b"PK")):
            raise Bad("type_not_allowed", parts=known)
        upload["ref"] = f"cref_{secrets.token_hex(12)}"
        return known | {"result": "ready", "contentRef": upload["ref"]}

    def abort(self, source_id: str, _source: Json, upload_id: str) -> Json:
        if upload_id in self.uploads and self.uploads[upload_id]["source"] == source_id:
            del self.uploads[upload_id]
        return {"entity": "item", "result": "removing", "uploadId": upload_id}


def new_row() -> Json:
    """An entry never seen before. A delete keeps it as deleted, so that its first push cannot come late."""
    return {"record": str(uuid.uuid4()), "deleted": None, "last_delete": -1, "ready_at": 0.0, "last_change": None, "version": 0,
            "access": {"version": 0}, "kind": None, "text": "", "ref": None}


def _whole(wrong: list[tuple[str, str, str]]) -> Stop:
    """The request makes no sense as a whole."""
    stop = Stop(400, "invalid_request", f"{wrong[0][0]}: {wrong[0][1]}")
    if wrong[0][2] == "maxItems":
        stop.body["error"]["details"] = {"limit": "itemsPerRequest", "max": 100}
    elif wrong[0][0]:
        stop.body["error"]["fieldErrors"] = [{"field": field, "message": message} for field, message, _rule in wrong]
    return stop


def _grants(entry: Any) -> int:  # noqa: ANN401
    entry = entry if isinstance(entry, dict) else {}
    lists = [(entry.get("access") or {}).get("grants"), entry.get("add"), entry.get("remove")]
    return sum(len(x) for x in lists if isinstance(x, list))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _compare(same: bool, version: int, stored: int) -> str:
    if same:
        return "unchanged"
    return "applied" if version > stored else "conflict" if version == stored else "stale"


def _unreadable(data: bytes) -> str | None:
    """Why nothing in this file can be searched."""
    if b"/Encrypt" in data:
        return "The file needs a password"
    if len(re.findall(rb"/Type /Page\b", data)) > PDF_PAGES:
        return f"The file has more than {PDF_PAGES} pages"
    return None if _file_text(data).strip() else "No text was found in the file"


def _file_text(data: bytes) -> str:
    if data.startswith(b"PK"):
        return " ".join(re.findall(r"<w:t>([^<]*)</w:t>", zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode()))
    return " ".join(m.decode("latin-1") for m in re.findall(rb"\(([^)]*)\) Tj", data))


assert _file_text(one_page("a", "b")) == "a b"
