"""The upload route: who may call it, where a session goes, and what a repeat does."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.edition_config  # noqa: F401 - loads the edition seams before a router
from app.api.routes import coding_sessions as R
from app.connectors.sources.localKB.push import worker as W
from app.connectors.sources.localKB.push.admission import Admission
from app.connectors.sources.localKB.push.contract import PushRefusal
from app.connectors.sources.localKB.push.ledger import PushLedger
from app.connectors.sources.localKB.push.service import KbPushService, PushResult
from app.connectors.sources.localKB.push.spool import Spool
from app.core import org_context
from app.modules.coding_sessions.upload import build_documents
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from collections.abc import Callable

SID = "29e3177a-23d7-441c-ba95-336d43de4311"
URL = f"/api/v1/coding-sessions/{SID}"
LINE = json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-12-29T08:00:00.000Z", "cwd": "/w", "message": {"content": "Why Redis?"}})


class Config:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.logger = MagicMock()

    async def get_config(self, key, default=None, use_cache=True, raise_on_error=False) -> object:
        return self.data.get(key, default)

    async def set_config(self, key, value, **_kw) -> bool:
        self.data[key] = value
        return True

    async def create_config_if_absent(self, key, value, **_kw) -> bool:
        return self.data.setdefault(key, value) is value


bridge_cas_class(Config)


class Server:
    """The push's decisions (version, same content, trash) over a dict, in place of the stores."""

    def __init__(self) -> None:
        self.user, self.enabled, self.made = "ana", True, 0
        self.kbs: dict[str, dict] = {}
        self.records: dict[tuple[str, str], dict] = {}
        self.folders: dict[str, dict] = {}
        self.config, self.admission = Config(), Admission()
        self.kb_service = MagicMock()
        self.kb_service.create_knowledge_base = AsyncMock(side_effect=self._create)
        self.kb_service.delete_knowledge_base = AsyncMock(side_effect=lambda kb_id, *_a: self.kbs.pop(kb_id))
        self.graph = MagicMock()
        self.graph.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: self.kbs.get(key) or self.folders.get(key))
        self.graph.find_folder_by_name_in_parent = AsyncMock(side_effect=self._find)
        self.kb_service.create_folder_in_kb = AsyncMock(side_effect=lambda kb, name, *_a: self._folder(kb, None, name))
        self.kb_service.create_nested_folder = AsyncMock(side_effect=lambda kb, parent, name, *_a: self._folder(kb, parent, name))
        self.kb_service.updateFolder = AsyncMock(side_effect=self._rename)
        self.kb_service.delete_folder = AsyncMock(side_effect=lambda _kb, folder, _user: self.folders.pop(folder))
        self.push_service = MagicMock(
            authorize=AsyncMock(side_effect=lambda _kb, user: f"key-{user}"), push=self._push,
            read_session=AsyncMock(side_effect=lambda body, session_id, **_caller: build_documents(body, session_id)),
        )

    async def _create(self, *, user_id, org_id, name) -> dict:
        self.made += 1
        kb_id = f"kb{self.made}-{user_id}"
        self.kbs[kb_id] = {"id": kb_id, "orgId": org_id, "owner": user_id}
        return {"id": kb_id, "success": True}

    def _find(self, kb_id, name, parent=None, **_kw) -> dict | None:
        return next((f for f in self.folders.values() if (f["connectorId"], f["parent"], f["recordName"]) == (kb_id, parent, name)), None)

    def _folder(self, kb_id, parent, name) -> dict:
        if self._find(kb_id, name, parent):
            return {"success": False, "code": 409}
        self.made += 1
        key = f"folder{self.made}"
        self.folders[key] = {"id": key, "connectorId": kb_id, "parent": parent, "recordName": name}
        return {"success": True, "id": key}

    def _rename(self, folder, kb_id, _user, name) -> dict:
        if self._find(kb_id, name, self.folders[folder]["parent"]):
            return {"success": False, "code": 409}
        self.folders[folder]["recordName"] = name
        return {"success": True}

    def tree(self) -> list[str]:
        """Every file's path, as a person sees it in the collection."""
        def path(folder: str | None) -> str:
            return path(self.folders[folder]["parent"]) + self.folders[folder]["recordName"] + "/" if folder else ""
        return sorted(path(r["folder"]) + r["recordName"] for r in self.records.values())

    async def _push(self, *, kb_id, user_id, org_id, body, folder_id) -> PushResult:
        new = json.loads(body)
        key = (kb_id, new["externalRecordId"])
        old = self.records.get(key)
        status = "created"
        if old:
            if new["version"] < old["version"]:
                raise PushRefusal(409, "STALE_VERSION", "newer stored", extra={"currentVersion": old["version"]})
            same = new["blocks"] == old["blocks"]
            if new["version"] == old["version"] and not same:
                raise PushRefusal(409, "VERSION_CONFLICT", "different", extra={"currentVersion": old["version"]})
            status = "unchanged" if same else "updated"
        elif folder_id not in self.folders:
            raise PushRefusal(404, "FOLDER_NOT_FOUND", "gone")
        folder = old["folder"] if old else folder_id
        if any(k != key and (r["folder"], r["recordName"]) == (folder, new["recordName"]) for k, r in self.records.items()):
            raise PushRefusal(409, "DUPLICATE_NAME", "taken")
        self.records[key] = {**new, "folder": folder}
        return PushResult(status, 200, f"rec-{new['externalRecordId']}", kb_id, new["externalRecordId"], new["version"], status != "unchanged", "r", None, None, None)


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
def client(server: Server, monkeypatch) -> TestClient:
    app = FastAPI()
    app.include_router(R.router)
    app.container = MagicMock(config_service=lambda: server.config)
    app.state.graph_provider = server.graph
    app.dependency_overrides[R.kb_router.get_kb_service] = lambda: server.kb_service
    app.dependency_overrides[R.kb_router.get_kafka_service] = lambda: MagicMock()
    monkeypatch.setattr(R, "is_coding_sessions_enabled", AsyncMock(side_effect=lambda _c: server.enabled))
    monkeypatch.setattr(R.kb_router, "_push_service", lambda *_a: server.push_service)
    monkeypatch.setattr(R.push_api, "runtime_for", lambda _app: MagicMock(admission=server.admission))

    @app.middleware("http")
    async def sign_in(request, call_next: Callable) -> object:
        request.state.user = {"userId": server.user, "orgId": "org1"}
        org_context.set_request_context(org_context.OrgContext("org1", server.user, "user", "jwt", "-"))
        return await call_next(request)

    return TestClient(app)


def send(client: TestClient, transcript: str = LINE, **more) -> Any:  # noqa: ANN401
    return client.put(URL, json={"transcript": transcript, "project": "shop", **more})


def test_a_session_is_stored_and_a_repeat_changes_nothing(client, server) -> None:
    first = send(client)
    assert first.status_code == 200, first.text
    assert (first.json()["created"], first.json()["recordId"]) == (2, f"rec-claude-code:{SID}:summary")
    again = send(client).json()
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 2)
    assert server.kb_service.create_knowledge_base.await_count == 1


def test_each_person_has_their_own_collection(client, server) -> None:
    mine = send(client).json()["kbId"]
    server.user = "bo"
    theirs = send(client).json()["kbId"]
    assert mine != theirs and server.kbs[mine]["owner"] == "ana" and server.kbs[theirs]["owner"] == "bo"


def test_a_deleted_collection_is_made_again(client, server) -> None:
    gone = send(client).json()["kbId"]
    server.kbs.pop(gone)
    assert send(client).json()["kbId"] != gone


def test_a_lost_race_for_the_collection_leaves_one(client, server) -> None:
    key = R.service.collection_key("org1", "ana")

    async def another_process_wins(**kw) -> dict:
        made = await server._create(**kw)
        server.kbs["winner"] = {"id": "winner", "orgId": "org1"}
        server.config.data[key] = {"kbId": "winner"}
        return made

    server.kb_service.create_knowledge_base = AsyncMock(side_effect=another_process_wins)
    assert send(client).json()["kbId"] == "winner"
    assert list(server.kbs) == ["winner"]


def test_a_new_title_without_a_new_message_is_stored(client, server) -> None:
    send(client)
    answer = send(client, titled("Choosing Redis Streams")).json()
    assert (answer["updated"], answer["unchanged"]) == (1, 1)


def test_changes_without_a_new_message_are_all_stored_and_an_older_upload_is_not(client, server) -> None:
    def summary() -> str:
        return next(r["recordName"] for (_, ext), r in server.records.items() if ext.endswith(":summary"))

    for title in ("First", "Second", "Third", "Fourth"):
        assert send(client, titled(title)).status_code == 200 and summary() == f"{title} - summary"
    before = {k: r["version"] for k, r in server.records.items()}
    assert send(client, titled("Fourth")).json()["updated"] == 0
    assert {k: r["version"] for k, r in server.records.items()} == before, "a repeat changes no version"
    send(client, titled("Older", LINE.replace("08:00", "07:00")))
    assert summary() == "Fourth - summary"


def test_every_version_of_an_attached_file_is_stored(client, server) -> None:
    for text in ("draft", "second", "third"):
        send(client, files=[{"path": "/w/notes.md", "content": text}])
        assert text in json.dumps(next(r for (_, ext), r in server.records.items() if ":artifact:" in ext)["blocks"])


def titled(title: str, line: str = LINE) -> str:
    return line + "\n" + json.dumps({"type": "ai-title", "aiTitle": title})


def test_a_session_and_its_subagents_have_a_folder(client, server) -> None:
    send(client, titled("Choosing Redis / Kafka"))
    send(client, agentId="a1b2c3", agentName="Fix flaky tests")
    folder = "Choosing Redis - Kafka · 2026-12-29"
    assert server.tree() == [
        f"{folder}/Choosing Redis / Kafka - summary", f"{folder}/Part 01",
        f"{folder}/Subagents/Fix flaky tests/Fix flaky tests - summary", f"{folder}/Subagents/Fix flaky tests/Part 01",
    ]


def test_a_subagent_that_arrives_first_waits_in_a_folder_the_session_then_names(client, server) -> None:
    send(client, agentId="a1b2c3", agentName="..")
    assert server.tree()[0].startswith("Session · 2026-12-29/Subagents/Subagent/")
    send(client, titled("Choosing Redis"))
    assert {p.split("/")[0] for p in server.tree()} == {"Choosing Redis · 2026-12-29"}


def test_the_folder_follows_the_title_until_the_person_renames_it(client, server) -> None:
    send(client, titled("First"))
    folder = next(iter(server.folders.values()))
    later = LINE + "\n" + LINE.replace("u1", "u2").replace("08:00", "09:00")
    send(client, titled("Second", later))
    assert folder["recordName"] == "Second · 2026-12-29"
    send(client, titled("First"))
    assert folder["recordName"] == "Second · 2026-12-29", "an older upload that arrives late"
    folder["recordName"] = "Mine"
    send(client, titled("Third", later))
    assert folder["recordName"] == "Mine" and len(server.folders) == 1


def test_two_sessions_of_one_title_have_two_folders(client, server) -> None:
    send(client)
    other = "aaaaaaaa-23d7-441c-ba95-336d43de4311"
    assert client.put(URL.replace(SID, other), json={"transcript": LINE}).status_code == 200
    assert {f["recordName"] for f in server.folders.values()} == {"Why Redis? · 2026-12-29", "Why Redis? · 2026-12-29 (aaaaaaaa)"}


def test_a_file_whose_name_is_taken_gets_another_and_keeps_it(client, server) -> None:
    kb_id = send(client).json()["kbId"]
    taken = server.records.pop((kb_id, f"claude-code:{SID}:part-0001"))
    server.records[(kb_id, "someone-moved-this-in")] = taken
    assert send(client).json()["created"] == 1
    again = send(client).json()
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 2)


@pytest.mark.parametrize("agent", [{}, {"agentId": "a1b2c3"}])
def test_a_session_whose_folder_was_deleted_stays_deleted(client, server, agent) -> None:
    send(client)
    server.folders.clear()
    server.records.clear()
    answer = send(client, LINE + "\n" + LINE.replace("u1", "u2"), **agent)
    assert answer.status_code == 200 and answer.json()["deleted"] is True
    assert not server.folders and not server.records


def test_a_database_that_cannot_answer_is_not_a_deleted_session(client, server) -> None:
    send(client)
    read = server.graph.get_document.side_effect

    def broken(key: str, *a, **k) -> dict | None:
        if key in server.folders:
            raise ConnectionError
        return read(key, *a, **k)

    server.graph.get_document.side_effect = broken
    assert send(client).status_code == 500


def test_a_folder_made_before_a_crash_is_used(client, server) -> None:
    kb_id = send(client).json()["kbId"]
    server.config.data.pop(f"{R.service.collection_key('org1', 'ana')}/{SID}")
    server._folder(kb_id, None, f"Why Redis? · 2026-12-29 ({SID[:8]})")
    before = len(server.folders)
    assert send(client).status_code == 200 and len(server.folders) == before


@pytest.mark.parametrize("winner", ["same folder", "another folder", "another slot"])
def test_a_lost_race_for_the_folder_keeps_the_one_that_was_saved(client, server, winner) -> None:
    """Two subagents of one session arrive together, and the other upload saves first."""
    kb_id = send(client).json()["kbId"]
    key = f"{R.service.collection_key('org1', 'ana')}/{SID}"
    make = server._folder

    def the_other_saves_first(kb: str, parent: str, name: str, *_a) -> dict:
        made = make(kb, parent, name)
        if name == "Subagents":
            theirs = {"same folder": made["id"], "another folder": make(kb, parent, "Subagents (2)")["id"], "another slot": None}[winner]
            saved = server.config.data[key]
            more = {"subagents": {"id": theirs, "name": name, "wanted": name, "at": 0}} if theirs else {"agent:other": {"id": "x", "name": "x", "wanted": "x", "at": 0}}
            server.config.data[key] = {**saved, "folders": {**saved["folders"], **more}}
        return made

    server.kb_service.create_nested_folder.side_effect = the_other_saves_first
    for _ in range(2):
        answer = send(client, agentId="a1b2c3", agentName="Fix flaky tests")
        assert answer.status_code == 200 and not answer.json()["deleted"]
    saved = server.config.data[key]["folders"]
    assert saved["subagents"]["id"] in server.folders and saved["agent:a1b2c3"]["id"] in server.folders
    assert (kb_id, f"claude-code:{SID}:agent-a1b2c3:part-0001") in server.records
    assert ("agent:other" in saved) == (winner == "another slot")


def test_an_upload_to_a_replaced_collection_leaves_the_new_ones_folders_alone(client, server) -> None:
    key = f"{R.service.collection_key('org1', 'ana')}/{SID}"
    theirs = {"kbId": "new", "folders": {"session": {"id": "f", "name": "n", "wanted": "n", "at": 1}}}

    def replaced_meanwhile(kb_id: str, name: str, *_a) -> dict:
        server.config.data[key] = theirs
        return server._folder(kb_id, None, name)

    server.kb_service.create_folder_in_kb.side_effect = replaced_meanwhile
    assert send(client).status_code == 503 and server.config.data[key] == theirs


def test_a_race_that_does_not_end_is_a_503_and_keeps_the_folder(client, server) -> None:
    server.config.data[R.service.collection_key("org1", "ana")] = {"kbId": "kb0"}
    server.kbs["kb0"] = {"id": "kb0", "orgId": "org1"}
    server.config.compare_and_set_config = AsyncMock(return_value=False)
    answer = send(client)
    assert answer.status_code == 503 and answer.headers["retry-after"] == "5" and len(server.folders) == 1


def test_a_subagent_titled_by_its_whole_prompt_has_a_short_folder(client, server) -> None:
    send(client, agentId="a1b2c3", agentName="Fix the flaky tests " * 10)
    name = next(f["recordName"] for f in server.folders.values() if f["recordName"].startswith("Fix"))
    assert len(name) <= 81 and name.endswith("…")


def test_an_empty_session_makes_no_folder(client, server) -> None:
    assert send(client, "").status_code == 200 and not server.folders


def test_a_subagent_is_stored_beside_its_session(client, server) -> None:
    send(client)
    kb_id = send(client, agentId="a1b2c3", agentName="Fix flaky tests").json()["kbId"]
    assert (kb_id, f"claude-code:{SID}:agent-a1b2c3:part-0001") in server.records
    assert (kb_id, f"claude-code:{SID}:part-0001") in server.records


def test_off_answers_404_and_makes_nothing(client, server) -> None:
    server.enabled = False
    assert send(client).status_code == 404 and not server.kbs


@pytest.mark.parametrize("body", [{}, {"transcript": 5}, {"transcript": "", "agentId": "../x"}])
def test_a_bad_upload_is_a_400_that_repeats_none_of_it(client, body) -> None:
    r = client.put(URL, json=body)
    assert (r.status_code, r.json()["detail"]["reasonCode"]) == (400, "UPLOAD_INVALID") and "../x" not in r.text


def test_a_bad_session_id_is_refused(client) -> None:
    assert client.put("/api/v1/coding-sessions/a:b:c:d:e", json={"transcript": LINE}).status_code == 422


def test_two_uploads_of_one_person_at_once_are_a_429(client, server) -> None:
    server.admission._in_flight.add("key-ana")
    r = send(client)
    assert r.status_code == 429 and r.headers["retry-after"] == "1"


def test_an_upload_that_took_too_long_to_read_is_a_503_and_frees_the_person(client, server) -> None:
    server.push_service.read_session = AsyncMock(side_effect=PushRefusal(503, "PUSH_TIMEOUT", "Too long.", extra={"retryAfter": 5}))
    r = send(client)
    assert (r.status_code, r.headers["retry-after"]) == (503, "5") and not server.records
    assert server.push_service.read_session.await_args.kwargs == {"org_id": "org1", "user_id": "ana"}
    assert not server.admission._in_flight


# ---- the worker process that reads an upload ----------------------------------------------------------


#: These start the real worker, which reads its memory from /proc (Linux only).
needs_proc = pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="not applicable on this platform: no /proc")


def reading(tmp_path, worker: W.PushWorker) -> KbPushService:
    return KbPushService(
        graph_provider=MagicMock(), kb_service=MagicMock(), processor_for_kb=AsyncMock(), schema_registry=MagicMock(), storage=MagicMock(),
        worker=worker, spool=Spool(str(tmp_path)), publish_event=AsyncMock(), ledger=PushLedger(),
    )


def left_in(spool: Spool) -> list[str]:
    return [name for name in os.listdir(spool.dir) if name.endswith(".in")]


@needs_proc
async def test_an_upload_is_read_in_the_push_worker(tmp_path) -> None:
    worker = W.PushWorker()
    push = reading(tmp_path, worker)
    body = json.dumps({"transcript": titled("Choosing Redis"), "project": "shop"}).encode()
    try:
        assert await push.read_session(body, SID, org_id="org1", user_id="ana") == build_documents(body, SID)
        assert worker._proc.pid != os.getpid() and not left_in(push.spool)
        with pytest.raises(PushRefusal) as e:
            await push.read_session(b"{}", SID, org_id="org1", user_id="ana")
        assert (e.value.status, e.value.reason) == (400, "UPLOAD_INVALID") and not left_in(push.spool)
    finally:
        await worker.close()
        push.spool.close()


@needs_proc
async def test_an_upload_over_the_time_limit_is_stopped_and_held_against_its_sender_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(W.cpu, "read", lambda _pid, proc_root="/proc": None)  # an overrun, whatever the host's load
    worker = W.PushWorker(kill_after_s=0.0)
    push = reading(tmp_path, worker)
    lines = [LINE.replace("u1", f"u{n}") for n in range(20_000)]
    body = json.dumps({"transcript": "\n".join(lines)}).encode()
    try:
        with pytest.raises(PushRefusal) as e:
            await push.read_session(body, SID, org_id="org1", user_id="ana")
        assert (e.value.status, e.value.reason) == (503, "PUSH_TIMEOUT")
        assert worker._proc is None and not left_in(push.spool), "the process is gone, and the work with it"
        with pytest.raises(PushRefusal):
            await push.read_session(body, SID, org_id="org1", user_id="ana")
        assert worker._proc is None, "the same upload is refused before a process is started for it"
        worker.kill_after_s = 60
        docs, _place = await push.read_session(json.dumps({"transcript": LINE}).encode(), SID, org_id="org1", user_id="bo")
        assert len(docs) == 2
    finally:
        await worker.close()
        push.spool.close()
