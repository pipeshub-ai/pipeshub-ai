"""Uploading with a connected app that is limited to a folder, against a live stack.

A personal access token and an OAuth app's token, each limited to one folder, may
put files into that folder and below it when their owner could, and nowhere else.
Nothing here waits for indexing: a file is uploaded, listed and read. An upload is
refused until an embedding model is chosen, hence ``ai_models_configured``.

The tree, in collection A: ``picked`` / ``picked/below`` and ``sibling``; in
collection B: ``elsewhere``.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import requests
from helper.clients.kb_client import KBClient, parse_kb_upload_response
from helper.mcp_oauth import (
    authorization_code_token,
    create_oauth_app,
    delete_oauth_app,
)
from helper.second_user import SecondUser, create_second_user, delete_second_user
from neo4j import GraphDatabase
from pipeshub_client import PipeshubClientError
from security.test_connection_limits import (  # noqa: F401 - fixtures
    OUTSIDE_MESSAGE,
    PATS,
    USER_GRANTS,
    _bearer,
    _folder_id,
    base_url,
    mcp,
    user_jwt,
)

logger = logging.getLogger("connection-limit-uploads-it")

pytestmark = [pytest.mark.integration, pytest.mark.security]

NO_UPLOAD = "You do not have permission to upload to this knowledge base"
KINDS = ["pat", "oauth"]
#: The connector remembers what a limit's folders hold for 30 s.
MEMO_SECONDS = 30


@pytest.fixture(scope="module")
def tree(kb_client: KBClient, ai_models_configured) -> Iterator[dict[str, str]]:
    tag = uuid.uuid4().hex[:8]
    kb_a = kb_client.create_kb(f"limit-up-a-{tag}")["id"]
    kb_b = kb_client.create_kb(f"limit-up-b-{tag}")["id"]
    try:
        picked = _folder_id(kb_client.create_folder(kb_a, "picked"))
        out = {
            "tag": tag, "kb_a": kb_a, "kb_b": kb_b, "picked": picked,
            "below": _folder_id(kb_client.create_folder(kb_a, "below", parent_id=picked)),
            "sibling": _folder_id(kb_client.create_folder(kb_a, "sibling")),
            "elsewhere": _folder_id(kb_client.create_folder(kb_b, "elsewhere")),
        }
        for key, folder in (("picked_file", picked), ("sibling_file", out["sibling"])):
            done = kb_client.upload_file(kb_a, f"{key}.md", b"# first\n", folder_id=folder, mimetype="text/markdown")
            assert done["summary"]["failed"] == 0, done
            out[key] = str(done["records"][0]["recordId"])
        yield out
    finally:
        for kb_id in (kb_a, kb_b):
            try:
                kb_client.delete_kb(kb_id)
            except Exception as e:  # noqa: BLE001 - teardown must not mask test results
                logger.warning("could not delete KB %s: %s", kb_id, e)


@pytest.fixture(scope="module")
def mint(base_url: str, user_jwt: str) -> Iterator[Callable[..., str]]:  # noqa: F811
    """A token of ``kind`` limited to ``limit`` (None: no limit), owned by the user of ``session``."""
    pats: list[tuple[str, str]] = []
    apps: list[str] = []

    def make(kind: str, limit: dict | None, *, session: str | None = None, scopes: list[str] | None = None) -> str:
        session = session or user_jwt
        if kind == "pat":
            body: dict[str, Any] = {"name": f"limit-up-{uuid.uuid4().hex[:8]}", "expiryDays": 30}
            if limit is not None:
                body["knowledgeLimit"] = limit
            if scopes:
                body["scopes"] = scopes
            resp = requests.post(f"{base_url}{PATS}", json=body, headers=_bearer(session), timeout=30)
            assert resp.status_code == 201, f"minting a PAT: {resp.status_code} {resp.text[:300]}"
            pats.append((resp.json()["token"]["id"], session))
            return resp.json()["token"]["accessToken"]
        app = create_oauth_app(
            base_url, user_jwt, f"limit-up-{uuid.uuid4().hex[:8]}", grant_types=USER_GRANTS,
            knowledge_limit=limit, scopes=scopes,
        )
        apps.append(app.id)
        return authorization_code_token(base_url, session, app)["access_token"]

    yield make
    for token_id, session in pats:
        requests.delete(f"{base_url}{PATS}/{token_id}", headers=_bearer(session), timeout=30)
    for app_id in apps:
        try:
            delete_oauth_app(base_url, user_jwt, app_id)
        except Exception as e:  # noqa: BLE001 - teardown must not mask test results
            logger.warning("could not delete OAuth app %s: %s", app_id, e)


@pytest.fixture(scope="module", params=KINDS)
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(scope="module")
def folder_token(kind: str, mint, tree) -> str:
    return mint(kind, {"records": [tree["picked"]]})


def upload(
    base_url: str, token: str, kb_id: str, folder_id: str | None, *, name: str | None = None,  # noqa: F811
    path: str | None = None,
) -> tuple[int, str, list[str]]:
    """(status, answer text, ids of the records it made)."""
    name = name or f"up-{uuid.uuid4().hex[:8]}.md"
    data = {"files_metadata": json.dumps([{"file_path": path, "last_modified": 1}])} if path else None
    with requests.post(
        f"{base_url}/api/v1/knowledgeBase/{kb_id}/upload",
        params={"folderId": folder_id} if folder_id else None,
        headers=_bearer(token),
        files=[("files", (name, b"# uploaded\n", "text/markdown"))],
        data=data,
        stream=True,
        timeout=120,
    ) as resp:
        if resp.status_code != 200:
            return resp.status_code, resp.text, []
        try:
            body = parse_kb_upload_response(resp)
        except PipeshubClientError as refused:  # accepted, but every file in it was refused
            return 200, str(refused), []
        return 200, json.dumps(body), [str(r["recordId"]) for r in body.get("records") or []]


def replace(base_url: str, token: str, record_id: str, content: bytes) -> requests.Response:  # noqa: F811
    return requests.put(
        f"{base_url}/api/v1/knowledgeBase/record/{record_id}",
        headers=_bearer(token),
        files={"file": (f"{record_id}.md", content, "text/markdown")},
        timeout=120,
    )


def read(base_url: str, token: str, record_id: str) -> requests.Response:  # noqa: F811
    return requests.get(f"{base_url}/api/v1/knowledgeBase/stream/record/{record_id}", headers=_bearer(token), timeout=60)


def read_once_readable(base_url: str, token: str, record_id: str) -> requests.Response:  # noqa: F811
    """The record read by the same token, waiting out the limit's memory of the folder."""
    started = time.monotonic()
    while True:
        resp = read(base_url, token, record_id)
        if resp.status_code != 403 or time.monotonic() > started + MEMO_SECONDS + 10:
            logger.info("read by the uploader: %s after %.0f s", resp.status_code, time.monotonic() - started)
            return resp
        assert OUTSIDE_MESSAGE in resp.text, resp.text[:300]
        time.sleep(2)


def records_of(kb_client: KBClient, tree: dict[str, str]) -> set[str]:
    return {
        str(item.get("id") or item.get("_key"))
        for kb_id in (tree["kb_a"], tree["kb_b"])
        for item in kb_client.list_records(kb_id)["items"]
    }


def assert_refused(status: int, text: str, message: str) -> None:
    assert status == 403, f"{status} {text[:300]}"
    assert message in text, text[:300]


class TestInsideTheFolder:
    @pytest.mark.parametrize("folder", ["picked", "below"])
    def test_a_file_goes_in_and_the_same_token_reads_it(self, base_url, folder_token, tree, folder) -> None:  # noqa: F811
        status, text, ids = upload(base_url, folder_token, tree["kb_a"], tree[folder])
        assert status == 200 and len(ids) == 1, f"{status} {text[:400]}"
        resp = read_once_readable(base_url, folder_token, ids[0])
        assert resp.status_code == 200 and b"# uploaded" in resp.content, f"{resp.status_code} {resp.text[:300]}"

    def test_a_folder_path_stays_below_the_folder(self, base_url, folder_token, tree, kb_client) -> None:  # noqa: F811
        name = f"deep-{uuid.uuid4().hex[:8]}.md"
        status, text, ids = upload(
            base_url, folder_token, tree["kb_a"], tree["picked"], name=name, path=f"sibling/{name}",
        )
        assert status == 200 and len(ids) == 1, f"{status} {text[:400]}"
        # "sibling" here is a new folder below the picked one, not the collection's folder of that name.
        resp = read_once_readable(base_url, folder_token, ids[0])
        assert resp.status_code == 200, f"{resp.status_code} {resp.text[:300]}"
        parent = kb_client.get_record(ids[0])["record"].get("parentNodeId")
        assert parent not in (None, tree["sibling"], tree["picked"])

    def test_a_new_version_goes_in(self, base_url, folder_token, tree) -> None:  # noqa: F811
        content = f"# second {uuid.uuid4().hex}\n".encode()
        resp = replace(base_url, folder_token, tree["picked_file"], content)
        assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
        # What a task's metadata row is filed under when the answer hides the collection.
        assert resp.json()["record"].get("connectorId") == tree["kb_a"]
        assert read_once_readable(base_url, folder_token, tree["picked_file"]).content == content


class TestOutsideTheFolder:
    @pytest.mark.parametrize(("kb", "folder"), [
        ("kb_a", None),            # the collection root
        ("kb_a", "sibling"),
        ("kb_b", None),            # another collection
        ("kb_b", "elsewhere"),
        ("kb_a", "elsewhere"),     # another collection's folder under this one's URL
        ("kb_b", "picked"),        # the picked folder under another collection's URL
    ])
    def test_nothing_goes_in(self, base_url, folder_token, tree, kb_client, kb, folder) -> None:  # noqa: F811
        before = records_of(kb_client, tree)
        status, text, _ = upload(base_url, folder_token, tree[kb], tree[folder] if folder else None)
        assert_refused(status, text, OUTSIDE_MESSAGE)
        assert records_of(kb_client, tree) == before

    @pytest.mark.parametrize("kb", ["kb_a", "unknown"])
    def test_an_id_that_does_not_exist_is_answered_as_an_outside_one(
        self, base_url, folder_token, tree, kb,  # noqa: F811
    ) -> None:
        kb_id = tree.get(kb) or str(uuid.uuid4())
        status, text, _ = upload(base_url, folder_token, kb_id, str(uuid.uuid4()))
        assert_refused(status, text, OUTSIDE_MESSAGE)

    def test_the_parent_folder_is_outside(self, base_url, kind, mint, tree, kb_client) -> None:  # noqa: F811
        below_only = mint(kind, {"records": [tree["below"]]})
        before = records_of(kb_client, tree)
        status, text, _ = upload(base_url, below_only, tree["kb_a"], tree["picked"])
        assert_refused(status, text, OUTSIDE_MESSAGE)
        assert records_of(kb_client, tree) == before

    @pytest.mark.parametrize("path", ["../{n}", "a/../../{n}", "/{n}", "..\\..\\{n}"])
    def test_a_path_cannot_climb_out(self, base_url, folder_token, tree, kb_client, path) -> None:  # noqa: F811
        before = records_of(kb_client, tree)
        name = f"climb-{uuid.uuid4().hex[:8]}.md"
        status, text, ids = upload(
            base_url, folder_token, tree["kb_a"], tree["picked"], name=name, path=path.format(n=name),
        )
        # Refused as a whole, or answered with every file refused: a server error is neither.
        assert (400 <= status < 500 or status == 200) and not ids, f"{status} {text[:400]}"
        assert records_of(kb_client, tree) == before

    def test_a_new_version_of_a_sibling_file_is_refused(self, base_url, folder_token, user_jwt, tree) -> None:  # noqa: F811
        was = read(base_url, user_jwt, tree["sibling_file"]).content
        resp = replace(base_url, folder_token, tree["sibling_file"], b"# changed\n")
        assert_refused(resp.status_code, resp.text, OUTSIDE_MESSAGE)
        assert read(base_url, user_jwt, tree["sibling_file"]).content == was

    def test_a_file_pick_gives_no_upload(self, base_url, kind, mint, user_jwt, tree, kb_client) -> None:  # noqa: F811
        token = mint(kind, {"records": [tree["picked_file"]]})
        before = records_of(kb_client, tree)
        was = read(base_url, user_jwt, tree["picked_file"]).content
        for folder in (tree["picked"], tree["picked_file"], None):
            status, text, ids = upload(base_url, token, tree["kb_a"], folder)
            # 403 exactly, and without the collection's name: the limit hides it.
            assert_refused(status, text, OUTSIDE_MESSAGE)
            assert not ids and tree["tag"] not in text, text[:300]
        resp = replace(base_url, token, tree["picked_file"], b"# changed\n")
        assert_refused(resp.status_code, resp.text, OUTSIDE_MESSAGE)
        assert read(base_url, user_jwt, tree["picked_file"]).content == was
        assert records_of(kb_client, tree) == before

    def test_a_folder_moved_out_or_in_counts_at_once(self, base_url, kind, mint, tree, kb_client) -> None:  # noqa: F811
        token = mint(kind, {"records": [tree["picked"]]})
        # Made after the limit's folders were last read, and used with no wait.
        status, text, _ = upload(base_url, token, tree["kb_a"], tree["picked"])
        assert status == 200, f"{status} {text[:300]}"
        moving = _folder_id(kb_client.create_folder(tree["kb_a"], f"moving-{kind}", parent_id=tree["picked"]))
        status, text, ids = upload(base_url, token, tree["kb_a"], moving)
        assert status == 200 and ids, f"{status} {text[:300]}"
        # Now a read by this token remembers the file as inside.
        assert read_once_readable(base_url, token, ids[0]).status_code == 200
        kb_client.move_record(tree["kb_a"], moving, None)
        before = records_of(kb_client, tree)
        status, text, _ = upload(base_url, token, tree["kb_a"], moving)
        assert_refused(status, text, OUTSIDE_MESSAGE)
        resp = replace(base_url, token, ids[0], b"# changed\n")
        assert_refused(resp.status_code, resp.text, OUTSIDE_MESSAGE)
        assert records_of(kb_client, tree) == before
        kb_client.move_record(tree["kb_a"], moving, tree["picked"])
        status, text, ids = upload(base_url, token, tree["kb_a"], moving)
        assert status == 200 and ids, f"{status} {text[:300]}"

    @pytest.mark.parametrize("moved", ["the_folder_above", "the_file"])
    def test_a_file_pick_adds_no_version_once_the_file_left_the_folder(
        self, base_url, kind, mint, user_jwt, tree, kb_client, moved,  # noqa: F811
    ) -> None:
        outer = _folder_id(kb_client.create_folder(tree["kb_a"], f"outer-{moved}-{kind}"))
        inner = _folder_id(kb_client.create_folder(tree["kb_a"], f"inner-{moved}-{kind}", parent_id=outer))
        status, text, ids = upload(base_url, user_jwt, tree["kb_a"], inner)
        assert status == 200 and ids, f"{status} {text[:300]}"
        token = mint(kind, {"records": [outer, ids[0]]})
        assert read_once_readable(base_url, token, ids[0]).status_code == 200
        resp = replace(base_url, token, ids[0], b"# while inside\n")
        assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
        kb_client.move_record(tree["kb_a"], inner if moved == "the_folder_above" else ids[0], None)
        resp = replace(base_url, token, ids[0], b"# changed\n")
        assert_refused(resp.status_code, resp.text, OUTSIDE_MESSAGE)
        assert read(base_url, user_jwt, ids[0]).content == b"# while inside\n"

    def test_the_upload_tool_only_reaches_the_root(self, base_url, folder_token, tree, kb_client) -> None:  # noqa: F811
        before = records_of(kb_client, tree)
        (text, is_error), = mcp(base_url, folder_token, ("pipeshub_upload", {
            "collectionId": tree["kb_a"], "documents": [{"name": "tool.md", "text": "x"}],
        }))
        # The tool words every 403 itself, so only the refusal can be asserted here.
        assert is_error and "403" in text, text[:600]
        assert records_of(kb_client, tree) == before

    def test_the_limit_does_not_stand_in_for_the_scope(self, base_url, kind, mint, tree) -> None:  # noqa: F811
        token = mint(kind, {"records": [tree["picked"]]}, scopes=["kb:read", "kb:write"])
        status, text, _ = upload(base_url, token, tree["kb_a"], tree["picked"])
        assert status == 403, f"{status} {text[:300]}"
        assert OUTSIDE_MESSAGE not in text


class TestTheOwnersOwnRights:
    @pytest.fixture(scope="class")
    def other(self, pipeshub_client) -> Iterator[SecondUser]:
        pipeshub_client._ensure_access_token()
        user = create_second_user(pipeshub_client)
        try:
            yield user
        finally:
            delete_second_user(pipeshub_client, user, strict=True)

    def _grant(self, kb_client: KBClient, tree: dict[str, str], other: SecondUser, role: str) -> None:
        resp = kb_client.post(f"/{tree['kb_a']}/permissions", json={"userIds": [other.user_id], "role": role})
        assert resp.status_code < 300, f"{resp.status_code} {resp.text[:300]}"

    def test_a_limit_never_adds_a_right(self, base_url, kind, mint, tree, other, kb_client) -> None:  # noqa: F811
        """One person, one collection: no role, then reader, then writer."""
        def attempt() -> tuple[int, str, list[str]]:
            token = mint(kind, {"records": [tree["picked"]]}, session=other.token)
            return upload(base_url, token, tree["kb_a"], tree["picked"])

        before = records_of(kb_client, tree)
        kb_client.delete(f"/{tree['kb_a']}/permissions", json={"userIds": [other.user_id]})
        # No access at all: the folder is outside what this app can see, as on a read.
        status, text, _ = attempt()
        assert status in (403, 404), f"{status} {text[:300]}"
        self._grant(kb_client, tree, other, "READER")
        status, text, _ = attempt()
        assert_refused(status, text, NO_UPLOAD)
        assert records_of(kb_client, tree) == before
        kb_client.delete(f"/{tree['kb_a']}/permissions", json={"userIds": [other.user_id]})
        self._grant(kb_client, tree, other, "WRITER")
        status, text, ids = attempt()
        assert status == 200 and ids, f"{status} {text[:300]}"


class TestAnotherWorkspace:
    """A collection that belongs to another workspace, even one this person still has a grant on."""

    @pytest.fixture
    def foreign(self, kb_client: KBClient) -> Iterator[dict[str, str]]:
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").strip().lower() != "neo4j":
            pytest.skip("moves a collection to another workspace in the graph, written for Neo4j")
        kb = kb_client.create_kb(f"limit-up-foreign-{uuid.uuid4().hex[:8]}")["id"]
        folder = _folder_id(kb_client.create_folder(kb, "picked"))
        move = "MATCH (n) WHERE n.id = $kb OR EXISTS { (n)-[:BELONGS_TO]->(:App {id: $kb}) } SET n.orgId = $org RETURN count(n) AS n"
        driver = GraphDatabase.driver(
            os.environ["TEST_NEO4J_URI"],
            auth=(os.environ["TEST_NEO4J_USERNAME"], os.environ["TEST_NEO4J_PASSWORD"]),
        )
        own = str(kb_client._client.org_id)
        try:
            with driver.session(database=os.getenv("TEST_NEO4J_DATABASE") or None) as session:
                assert session.run(move, kb=kb, org=uuid.uuid4().hex[:24]).single()["n"] >= 2
                try:
                    yield {"kb": kb, "folder": folder}
                finally:
                    session.run(move, kb=kb, org=own).consume()
        finally:
            driver.close()
            kb_client.delete_kb(kb)

    def test_no_token_uploads_there(self, base_url, kind, mint, foreign) -> None:  # noqa: F811
        limited = mint(kind, {"records": [foreign["folder"]]})
        status, text, ids = upload(base_url, limited, foreign["kb"], foreign["folder"])
        assert_refused(status, text, OUTSIDE_MESSAGE)
        status, text, ids = upload(base_url, mint(kind, None), foreign["kb"], foreign["folder"])
        assert status in (403, 404) and not ids, f"{status} {text[:300]}"
