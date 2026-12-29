"""One person at PipesHub: signs in with a password and looks for things where people look.

Search, the record page, preview and download, chat, the public search API and MCP. Every answer is returned as it came,
so a check can look for a hidden word anywhere in it. A server that fails is never read as "found nothing".
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from typing import Any

import evidence
import requests

NOT_FOUND = (403, 404)
CHAT_SECONDS = 300
API_SCOPES = ["semantic:read", "semantic:write", "kb:read", "connector:read", "conversation:chat", "mcp:read"]


class ServerTrouble(Exception):
    """PipesHub failed, so the answer says nothing about who may read what."""


@dataclass
class Reply:
    status: int
    text: str
    data: bytes = b""

    @property
    def refused(self) -> bool:
        return self.status in NOT_FOUND

    def json(self) -> Any:  # noqa: ANN401
        return json.loads(self.text)


@dataclass
class Answer:
    """One chat turn. `said` is the last answer with its sources; `seen` is everything the stream carried in this turn."""

    conversation: str | None = None
    said: str = ""
    seen: list[str] = field(default_factory=list)

    @property
    def raw(self) -> str:
        return self.said + "\n" + "\n".join(self.seen)


def claims(token: str) -> dict[str, Any]:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


class Person:
    tries = 5  # a run that kills a service waits longer: a start can take a minute

    def __init__(self, address: str, email: str, password: str, name: str = "") -> None:
        self.address, self.email, self._password = address.rstrip("/"), email, password
        self.name = name or email
        self._session = self._api_token = None
        self._mcp_session: dict[str, str] | None = None

    # Signing in

    def sign_in(self) -> None:
        start = self._send("POST", "/api/v1/userAccount/initAuth", json={"email": self.email})
        self._must(start, "initAuth")
        done = self._send("POST", "/api/v1/userAccount/authenticate", headers={"x-session-token": start.headers.get("x-session-token", "")},
                          json={"method": "password", "credentials": {"password": self._password}, "email": self.email})
        self._must(done, "authenticate")
        answer = done.json()
        token = answer["accessToken"]
        if "userId" not in claims(token) and answer.get("orgId"):  # some installs give the org's session in a second call
            switched = self._send("POST", "/api/v1/auth/token/switch", headers={"Authorization": f"Bearer {token}"},
                                  json={"orgId": answer["orgId"]})
            self._must(switched, "token/switch")
            token = switched.json()["accessToken"]
        self._session = token

    @property
    def org_id(self) -> str | None:
        """The org the session belongs to, as its token says."""
        if self._session is None:
            self.sign_in()
        return claims(self._session or "").get("orgId")

    @property
    def api_token(self) -> str:
        """A personal access token, for the public API and MCP."""
        if self._api_token is None:
            made = self.call("POST", "/api/v1/personal-access-tokens", json={"name": "custom source check", "scopes": API_SCOPES, "expiryDays": 7})
            if made.status != 201:
                raise ServerTrouble(f"no personal access token for {self.email}: {made.status} {made.text[:300]}")
            self._api_token = made.json()["token"]["accessToken"]
        return self._api_token

    # Requests

    def _send(self, method: str, path: str, **more: Any) -> requests.Response:  # noqa: ANN401
        response = requests.request(method, self.address + path, timeout=more.pop("timeout", 60), **more)
        streamed = more.get("stream")
        evidence.note(self.name, method, path, more.get("json") or more.get("params") or "", response.status_code,
                      "(stream)" if streamed else response.text)
        return response

    @staticmethod
    def _must(response: requests.Response, what: str) -> None:
        if not response.ok:
            raise ServerTrouble(f"{what}: {response.status_code} {response.text[:300]}")

    def _authorised(self, method: str, path: str, api: bool, **more: Any) -> requests.Response:  # noqa: ANN401
        """Waits when told to, signs in again once, and raises when the server fails."""
        headers, problem = more.pop("headers", {}), ""
        for attempt in range(self.tries):
            if self._session is None:
                self.sign_in()
            token = self.api_token if api else self._session
            try:
                response = self._send(method, path, headers={**headers, "Authorization": f"Bearer {token}"}, **more)
            except (requests.ConnectionError, requests.Timeout) as e:
                problem = type(e).__name__
                time.sleep(min(2**attempt, 15))
                continue
            if response.status_code == 401 and not api and attempt == 0:
                self._session = None
                continue
            if response.status_code == 429 or response.status_code >= 500:
                problem = f"{response.status_code} {response.text[:300]}"
                after = response.headers.get("Retry-After", "")
                time.sleep(int(after) if after.isdigit() else min(2**attempt, 15))
                continue
            if response.status_code == 401:
                raise ServerTrouble(f"{self.name} {method} {path}: 401 {response.text[:300]}")
            return response
        raise ServerTrouble(f"{self.name} {method} {path}: {problem}")

    def call(self, method: str, path: str, *, api: bool = False, **more: Any) -> Reply:  # noqa: ANN401
        response = self._authorised(method, path, api, **more)
        return Reply(response.status_code, response.text, response.content)

    # Where people look

    def search(self, query: str, *, api: bool = False, limit: int = 50, **more: Any) -> Reply:  # noqa: ANN401
        """The search page and the public search API are one route: `api` sends the personal access token."""
        body = {"query": query, "limit": limit, "rewriteQuery": False, "saveHistory": False, **more}
        reply = self.call("POST", "/api/v1/search", api=api, json=body)
        if reply.status not in (200, *NOT_FOUND):
            raise ServerTrouble(f"search as {self.name}: {reply.status} {reply.text[:300]}")
        return reply

    def names(self, query: str) -> Reply:
        """Folders, titles and people by name. Without the message: it may repeat the question."""
        reply = self.call("POST", "/api/v1/search/entities", json={"query": query, "limit": 25})
        if reply.status != 200:
            raise ServerTrouble(f"search by name for {self.email}: {reply.status} {reply.text[:300]}")
        return Reply(200, json.dumps({k: v for k, v in reply.json().items() if k != "message"}))

    def lookup(self, reference: str) -> Reply:
        return self.call("GET", "/api/v1/connectors/record/lookup", params={"identifiers": reference})

    def record(self, record_id: str) -> Reply:
        return self.call("GET", f"/api/v1/knowledgeBase/record/{record_id}")

    def content(self, record_id: str) -> Reply:
        return self.call("GET", f"/api/v1/connectors/record/{record_id}/content")

    def download(self, record_id: str) -> Reply:
        return self.call("GET", f"/api/v1/knowledgeBase/stream/record/{record_id}")

    def browse(self, node: str | None = None) -> Reply:
        """Every page of what this person can walk through, from the top."""
        texts, cursor = [], None
        while True:
            params: dict[str, Any] = {"limit": 200, "depth": 3, **({"nodeId": node} if node else {}), **({"cursor": cursor} if cursor else {})}
            page = self.call("GET", "/api/v1/connectors/navigate", params=params)
            texts.append(page.text)
            cursor = (page.json().get("pagination") or {}).get("next_cursor") if page.status == 200 else None
            if not cursor:
                return Reply(page.status, "\n".join(texts))

    def ask(self, question: str, conversation: str | None = None, agent: str | None = None) -> Answer:
        root = f"/api/v1/agents/{agent}/conversations" if agent else "/api/v1/conversations"
        path = f"{root}/{conversation}/messages/stream" if conversation else f"{root}/stream"
        answer = Answer(conversation)
        with self._authorised("POST", path, False, json={"query": question, "chatMode": "quick" if agent else "internal_search"}, stream=True,
                              timeout=CHAT_SECONDS, headers={"Accept": "text/event-stream"}) as response:
            if response.status_code != 200:
                raise ServerTrouble(f"chat as {self.name}: {response.status_code} {response.text[:300]}")
            for event in _events(response):
                if event.get("parentRunId") is not None:  # a helper's own run, not the answer
                    answer.seen.append(json.dumps(event))
                    continue
                if event.get("type") == "RUN_ERROR":
                    raise ServerTrouble(f"chat as {self.name}: {event.get('message')}")
                if event.get("type") == "RUN_FINISHED":
                    talk = (event.get("result") or {}).get("conversation") or {}
                    answer.conversation = talk.get("_id") or answer.conversation
                    replies = [m for m in talk.get("messages") or [] if m.get("messageType") == "bot_response"]
                    if not replies:
                        raise ServerTrouble(f"chat as {self.name}: finished without an answer")
                    answer.said = json.dumps(replies[-1])
                    evidence.note(self.name, "POST", path, question, 200, answer.said)
                    return answer
                if event.get("name") == "conversation_created":
                    answer.conversation = (event.get("value") or {}).get("conversationId") or answer.conversation
                answer.seen.append(json.dumps(event))
        raise ServerTrouble(f"chat as {self.name}: the answer stopped halfway")

    def tool(self, name: str, **arguments: Any) -> Reply:  # noqa: ANN401
        """One MCP tool, called the way an AI app does. A tool that refuses answers 200 with `isError`: given here as 403."""
        if self._mcp_session is None:
            hello = self._mcp("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                             "clientInfo": {"name": "custom-source-check", "version": "1"}}, {})
            session = hello.headers.get("Mcp-Session-Id")
            self._mcp_session = {"Mcp-Session-Id": session} if session else {}
        answer = _rpc(self._mcp("tools/call", {"name": name, "arguments": arguments}, self._mcp_session))
        if "error" in answer:
            raise ServerTrouble(f"MCP {name} as {self.name}: {answer['error']}")
        result = answer["result"]
        text = json.dumps(result)
        blobs = b"".join(base64.b64decode(c["resource"]["blob"]) for c in result.get("content", ())
                         if c.get("type") == "resource" and c["resource"].get("blob"))
        return Reply(403 if result.get("isError") else 200, text, blobs)

    def _mcp(self, method: str, params: dict[str, Any], headers: dict[str, str]) -> requests.Response:
        response = self._authorised("POST", "/mcp", True, headers={**headers, "Accept": "application/json, text/event-stream"},
                                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=120)
        self._must(response, f"MCP {method} as {self.name}")
        return response


def _events(response: requests.Response) -> Any:  # noqa: ANN401
    """The `data:` part of each frame of a server-sent stream, as JSON."""
    waiting = b""
    for piece in response.iter_content(chunk_size=None):
        waiting += piece.replace(b"\r\n", b"\n")
        while b"\n\n" in waiting:
            frame, waiting = waiting.split(b"\n\n", 1)
            data = "".join(line[5:].strip() for line in frame.decode().split("\n") if line.startswith("data:"))
            if data:
                yield json.loads(data)


def _rpc(response: requests.Response) -> dict[str, Any]:
    if "text/event-stream" not in response.headers.get("Content-Type", ""):
        return response.json()
    lines = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
    return next(m for m in map(json.loads, lines) if "result" in m or "error" in m)
