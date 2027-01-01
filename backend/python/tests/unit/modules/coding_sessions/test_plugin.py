"""The Claude Code plugin's uploader (``integrations/claude-code``), run as Claude Code runs it, against a local server."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.api.routes.coding_sessions import build_documents

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[6]
SCRIPTS = ROOT / "integrations/claude-code/scripts"
SID = "29e3177a-23d7-441c-ba95-336d43de4311"
SECRET = "ghp_" + "a1B2" * 9


def plugin() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pipeshub_sessions_plugin", SCRIPTS / "sessions.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("copy,source", [
    ("secret_scan.py", "backend/python/app/modules/parsers/code_parser/secret_scan.py"),
    ("redact.py", "backend/python/app/modules/coding_sessions/redact.py"),
])
def test_the_plugin_removes_secrets_with_the_servers_rules(copy: str, source: str) -> None:
    assert (SCRIPTS / copy).read_bytes() == (ROOT / source).read_bytes(), f"copy {source} to integrations/claude-code/scripts/{copy}"


class PipesHub:
    def __init__(self) -> None:
        self.answers: list[int | tuple[int, dict]] = []
        self.got: list[tuple[str, str, bytes]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"]))
                outer.got.append((self.path, self.headers["authorization"], body))
                answer = outer.answers.pop(0) if outer.answers else 200
                code, error = answer if isinstance(answer, tuple) else (answer, None)
                self.send_response(code)
                self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(json.dumps({"error": error} if error else {}).encode())

            def log_message(self, *_a) -> None:
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"


@pytest.fixture
def hub() -> Iterator[PipesHub]:
    hub = PipesHub()
    yield hub
    hub.http.shutdown()
    hub.http.server_close()


class Laptop:
    def __init__(self, tmp: Path, hub: PipesHub) -> None:
        self.data, self.project = tmp / "data", tmp / "work" / "shop"
        self.project.mkdir(parents=True)
        self.config = tmp / "claude"
        self.session = self.config / "projects" / "-work-shop" / f"{SID}.jsonl"
        self.session.parent.mkdir(parents=True)
        self.env = {
            **os.environ, "CLAUDE_PLUGIN_DATA": str(self.data), "CLAUDE_CONFIG_DIR": str(self.config), "PIPESHUB_SESSIONS_SETTLE_SECONDS": "0",
            "CLAUDE_PLUGIN_OPTION_SERVER_URL": hub.url + "/", "CLAUDE_PLUGIN_OPTION_API_TOKEN": "tok", "CLAUDE_PLUGIN_OPTION_PROJECTS": str(tmp / "work"),
        }

    def write(self, *records: dict, tail: str = "") -> None:
        base = {"cwd": str(self.project), "timestamp": "2026-12-29T08:00:00.000Z"}
        self.session.write_text("".join(json.dumps({**base, **r}) + "\n" for r in records) + tail)

    def run(self, *args: str, stdin: str = "") -> str:
        return subprocess.run([sys.executable, str(SCRIPTS / "sessions.py"), *args], env=self.env, input=stdin, capture_output=True, text=True, timeout=25, check=True).stdout

    def queue(self) -> None:
        """What the Stop hook leaves, without the detached uploader it starts."""
        sys.path.insert(0, str(SCRIPTS))
        try:
            import sessions
            sessions.enqueue(self.data, self.session, str(self.project), wait=False)
        finally:
            sys.path.remove(str(SCRIPTS))

    @property
    def waiting(self) -> int:
        return len(list((self.data / "queue").glob("*.json")))


@pytest.fixture
def laptop(tmp_path: Path, hub: PipesHub) -> Laptop:
    laptop = Laptop(tmp_path, hub)
    laptop.write({"type": "user", "uuid": "u1", "message": {"content": "Why Redis?"}})
    return laptop


def user(text: str, uid: str = "u1") -> dict:
    return {"type": "user", "uuid": uid, "message": {"content": text}}


def test_what_leaves_the_laptop(laptop: Laptop, hub: PipesHub) -> None:
    report = laptop.project / "report.md"
    report.write_text(f"# Findings\nkey {SECRET}")
    laptop.write(
        user(f"token {SECRET}"),
        {"type": "api-request", "params": {"system": "SYSTEM PROMPT"}},
        {"type": "assistant", "uuid": "a1", "message": {"content": [
            {"type": "thinking", "thinking": "PRIVATE THOUGHT"}, {"type": "text", "text": "Reading"},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/.env"}},
            {"type": "tool_use", "id": "t2", "name": "Write", "input": {"file_path": str(report), "content": "draft"}},
            {"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "cd /x && cat .env"}},
            {"type": "tool_use", "id": "t3", "name": "mcp__x__login", "input": {"password": "plainword"}},
        ]}},
        {"type": "user", "uuid": "u3", "message": {"content": [{"type": "tool_result", "tool_use_id": "t4", "is_error": True, "content": "ENV CONTENTS"}]}},
        {"type": "user", "uuid": "u2", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ENV CONTENTS"}]}, "toolUseResult": {"file": "ENV CONTENTS"}},
        tail='{"type":"user","message":{"content":"HALF WRITTEN',
    )
    laptop.queue()
    laptop.run("upload")
    ((path, auth, body),) = hub.got
    assert (path, auth) == (f"/api/v1/coding-sessions/{SID}", "Bearer tok")
    for private in (SECRET, "SYSTEM PROMPT", "PRIVATE THOUGHT", "ENV CONTENTS", "HALF WRITTEN", "plainword"):
        assert private not in body.decode(), private
    names = [d.envelope["recordName"] for d in build_documents(body, SID)[0]]
    assert len(names) == 3 and names[-1].startswith("report.md"), "the server reads what the plugin sends"
    assert laptop.waiting == 0


def test_an_unchanged_session_is_not_sent_again_and_a_longer_one_is(laptop: Laptop, hub: PipesHub) -> None:
    for _ in range(2):
        laptop.queue()
        laptop.run("upload")
    assert len(hub.got) == 1
    laptop.write(user("Why Redis?"), user("And Kafka?", "u2"))
    laptop.queue()
    laptop.run("upload")
    assert len(hub.got) == 2


def test_subagents_go_with_their_session(laptop: Laptop, hub: PipesHub) -> None:
    folder = laptop.session.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-abc.jsonl").write_text(laptop.session.read_text())
    (folder / "agent-abc.meta.json").write_text('{"description": "Fix flaky tests"}')
    laptop.queue()
    laptop.run("upload")
    assert [json.loads(b).get("agentName") for _, _, b in hub.got] == [None, "Fix flaky tests"]


def test_a_busy_server_is_tried_again(laptop: Laptop, hub: PipesHub) -> None:
    hub.answers = [429, 503]
    laptop.queue()
    laptop.run("upload")
    assert len(hub.got) == 3 and laptop.waiting == 0


@pytest.mark.parametrize("code,words", [(401, "token"), (404, "answer 404")])
def test_a_refusal_keeps_the_session_queued_and_says_why(laptop: Laptop, hub: PipesHub, code: int, words: str) -> None:
    hub.answers = [code]
    laptop.queue()
    laptop.run("upload")
    assert len(hub.got) == 1 and laptop.waiting == 1
    assert words in laptop.run("status")


TOO_LARGE = (413, {"code": "HTTP_PAYLOAD_TOO_LARGE", "message": "m", "reasonCode": "SESSION_TOO_LARGE"})
LIMITED_TOKEN = (403, {"code": "HTTP_FORBIDDEN", "message": "This connected app is limited to some of your sources, so it cannot add a new one. Add it"})
OFF = (404, {"code": "HTTP_NOT_FOUND", "message": "Coding session search is not turned on for this server."})


def days_pass(laptop: Laptop, hours: float = 25) -> None:
    """Every refusal is now this much older, more than a day by default."""
    for path in [*(laptop.data / "refused").glob("*.json"), laptop.data / "last_error.json"]:
        if path.exists():
            kept = json.loads(path.read_text())
            for entry in kept["parts"].values() if "parts" in kept else [kept]:
                entry["at"] -= hours * 3600
            path.write_text(json.dumps(kept))


def later_starts(laptop: Laptop, times: int = 5) -> None:
    for _ in range(times):
        laptop.run("upload")


@pytest.mark.parametrize("answer,words", [
    (TOO_LARGE, "An admin can raise the limit in Workspace > Labs"), (413, "Ask an admin to raise the upload limit"),
    ((400, {"reasonCode": "UPLOAD_INVALID"}), "answer 400"), (422, "answer 422"),
])
def test_a_refused_session_is_told_once_and_not_sent_at_every_start(laptop: Laptop, hub: PipesHub, answer: object, words: str) -> None:
    hub.answers = [answer]
    laptop.queue()
    later_starts(laptop)
    status = laptop.run("status")
    assert len(hub.got) == 1 and "Waiting: 0" in status
    assert status.count(words) == 1 and SID in status and "tried again once a day" in status
    assert "tok" not in (laptop.data / "refused" / f"{SID}.json").read_text()
    days_pass(laptop)  # and the limit was raised
    later_starts(laptop)
    assert len(hub.got) == 2 and "Not uploaded" not in laptop.run("status")
    assert "Uploaded sessions: 1" in laptop.run("status")


@pytest.mark.parametrize("answer", [409, (400, {"reasonCode": "CLIENT_DISCONNECTED"}), 401, 424, 403, 404, (404, {"reasonCode": "KB_NOT_FOUND"}),
    (403, {"reasonCode": "KB_ROLE_INSUFFICIENT", "message": "You do not have permission to write to this knowledge base."}),
    (403, {"message": "A refusal this plugin does not know."}), (404, {"message": "A missing thing this plugin does not know."}),
])
def test_an_answer_that_may_pass_is_tried_again_at_the_next_start(laptop: Laptop, hub: PipesHub, answer: object) -> None:
    hub.answers = [answer]
    laptop.queue()
    laptop.run("upload")
    assert laptop.waiting == 1
    laptop.run("upload")
    assert len(hub.got) == 2 and laptop.waiting == 0


def test_a_refused_session_is_sent_again_when_smaller_and_not_when_longer(laptop: Laptop, hub: PipesHub) -> None:
    hub.answers = [TOO_LARGE]
    for records in ([user("a long question " * 20)], [user("a long question " * 20), user("more", "u2")]):
        laptop.write(*records)
        laptop.queue()
        laptop.run("upload")
    assert len(hub.got) == 1 and laptop.waiting == 0
    laptop.write(user("short"))
    laptop.queue()
    laptop.run("upload")
    assert len(hub.got) == 2 and "Not uploaded" not in laptop.run("status")


@pytest.mark.parametrize("answer", [TOO_LARGE, OFF])
@pytest.mark.parametrize("change", ["import", "token", "plugin"])
def test_what_else_makes_it_worth_another_try(laptop: Laptop, hub: PipesHub, answer: object, change: str) -> None:
    hub.answers = [answer]
    laptop.queue()
    later_starts(laptop, 2)
    assert len(hub.got) == 1
    if change == "import":
        laptop.run("import", "--projects", str(laptop.project))
    elif change == "token":
        laptop.env["CLAUDE_PLUGIN_OPTION_API_TOKEN"] = "tok2"
    else:
        for path in [*(laptop.data / "refused").glob("*.json"), laptop.data / "last_error.json"]:
            if path.exists():
                path.write_text(path.read_text().replace(plugin().plugin_version(), "0.0.9"))
    later_starts(laptop, 2)
    assert len(hub.got) == 2 and laptop.waiting == 0


@pytest.mark.parametrize("answer,words", [
    (OFF, "turned on for this PipesHub: an admin can"), ((403, {"code": "HTTP_FORBIDDEN", "message": "Insufficient scope. Required: kb:upload"}), "kb:upload scope"),
    (LIMITED_TOKEN, "without that limit"),
])
def test_a_missing_scope_or_the_feature_off_is_asked_once_an_hour(laptop: Laptop, hub: PipesHub, answer: object, words: str) -> None:
    hub.answers = [answer]
    laptop.queue()
    later_starts(laptop)
    status = laptop.run("status")
    assert len(hub.got) == 1 and "Waiting: 1" in status and words in status and "once an hour" in status
    days_pass(laptop, 0.9)
    laptop.run("upload")
    assert len(hub.got) == 1
    days_pass(laptop, 0.2)
    laptop.run("upload")
    assert len(hub.got) == 2 and "Last problem" not in laptop.run("status")


@pytest.mark.parametrize("answer,words", [
    (403, "(answer 403)"), ((403, {"message": "Blocked"}), "(answer 403)"), ((404, {"reasonCode": "KB_NOT_FOUND"}), "(answer 404, KB_NOT_FOUND)"),
    ((403, {"reasonCode": "KB_ROLE_INSUFFICIENT"}), "(answer 403, KB_ROLE_INSUFFICIENT)"), ((403, {"reasonCode": "run this: x"}), "(answer 403)"),
])
def test_a_refusal_that_is_not_known_is_not_called_a_missing_scope_or_the_feature_off(laptop: Laptop, hub: PipesHub, answer: object, words: str) -> None:
    hub.answers = [answer]
    laptop.queue()
    laptop.run("upload")
    status = laptop.run("status")
    assert words in status
    assert not any(wrong in status for wrong in ("scope", "turned on", "limited", "once an hour", "run this"))


def test_the_plugin_knows_the_servers_own_sentences() -> None:
    """The plugin tells these refusals apart by how they start, so a changed sentence has to be changed there too."""
    route = (ROOT / "backend/python/app/api/routes/coding_sessions.py").read_text()
    sources = {
        "Insufficient scope": [ROOT / "backend/nodejs/apps/src/libs/middlewares/require-scopes.middleware.ts", ROOT / "backend/python/app/api/middlewares/auth.py"],
        "This connected app is limited to some of your sources": [ROOT / "backend/python/app/api/connection_limit.py"],
        "Coding session search is not turned on": [ROOT / "backend/python/app/api/routes/coding_sessions.py"],
    }
    assert {start for _, start in plugin().STOPS} == set(sources) and "refuse_new_source_with_connection_limit" in route
    for start, files in sources.items():
        for file in files:
            assert start in file.read_text(), file


def test_an_hour_does_not_bring_back_a_session_that_is_too_large(laptop: Laptop, hub: PipesHub) -> None:
    hub.answers = [TOO_LARGE]
    laptop.queue()
    laptop.run("upload")
    days_pass(laptop, 23)
    laptop.run("upload")
    assert len(hub.got) == 1


@pytest.mark.parametrize("by", ["hour", "import"])
def test_the_smallest_waiting_session_asks_whether_the_feature_is_on(laptop: Laptop, hub: PipesHub, by: str) -> None:
    line = json.loads(laptop.session.read_text())
    for name, turns in (("large-session", 300), ("small-session", 2), ("middle-session", 30)):
        laptop.session.with_name(f"{name}.jsonl").write_text("".join(json.dumps({**line, "uuid": f"u{n}"}) + "\n" for n in range(turns)))
    # The smallest file of all has nothing to send, so it says nothing about the feature.
    laptop.session.write_text(json.dumps({"type": "ai-title", "aiTitle": "t", "cwd": str(laptop.project)}) + "\n")
    laptop.run("import", "--projects", str(laptop.project))
    hub.answers = [OFF, OFF]
    laptop.run("upload")
    for _ in range(2):  # refused once more, then the feature is on
        if by == "hour":
            days_pass(laptop, 1.1)
        else:
            laptop.run("import", "--projects", str(laptop.project))
        later_starts(laptop, 2)
    asked = [path.rsplit("/", 1)[1] for path, _, _ in hub.got[1:]]
    assert asked[:2] == ["small-session", "small-session"] and sorted(asked[2:]) == ["large-session", "middle-session"]
    assert laptop.waiting == 0 and "Last problem" not in laptop.run("status")


@pytest.mark.parametrize("answer,still_off", [
    (TOO_LARGE, False), ((400, {"reasonCode": "UPLOAD_INVALID"}), False),
    (413, True), ((413, {"reasonCode": "body_too_large"}), True),  # a proxy's and the gateway's, before the feature is looked at
])
def test_a_refusal_by_the_sessions_service_shows_that_the_feature_is_on(laptop: Laptop, hub: PipesHub, answer: object, still_off: bool) -> None:
    hub.answers = [OFF, answer]
    laptop.queue()
    laptop.run("upload")
    days_pass(laptop, 1.1)
    later_starts(laptop, 2)
    status = laptop.run("status")
    assert len(hub.got) == 2 and laptop.waiting == 0 and "Not uploaded" in status
    assert ("not turned on" in status) == still_off


def test_a_refused_session_does_not_hold_up_the_others(laptop: Laptop, hub: PipesHub) -> None:
    other = laptop.session.with_name("0ther-session.jsonl")
    other.write_text(laptop.session.read_text())
    hub.answers = [TOO_LARGE]
    laptop.run("import", "--projects", str(laptop.project))
    laptop.run("upload")
    assert len(hub.got) == 2 and laptop.waiting == 0
    assert "Uploaded sessions: 1" in laptop.run("status")


def test_subagents_of_a_refused_session_are_not_sent_and_a_refused_subagent_stops_no_other(laptop: Laptop, hub: PipesHub) -> None:
    folder = laptop.session.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    for name in ("a", "b"):
        (folder / f"agent-{name}.jsonl").write_text(laptop.session.read_text())
    hub.answers = [TOO_LARGE, 200, TOO_LARGE]
    laptop.queue()
    later_starts(laptop)
    assert len(hub.got) == 1
    days_pass(laptop)
    later_starts(laptop)
    assert [json.loads(b).get("agentId") for _, _, b in hub.got[1:]] == [None, "a", "b"]
    assert f"a subagent of {SID}" in laptop.run("status")
    days_pass(laptop)
    later_starts(laptop)
    assert [json.loads(b).get("agentId") for _, _, b in hub.got[4:]] == ["a"]
    assert "Not uploaded" not in laptop.run("status")


def test_a_session_too_large_to_send_is_told_and_leaves_the_queue(laptop: Laptop, hub: PipesHub) -> None:
    laptop.write(*(user("x" * 1000, f"u{n}") for n in range(9500)))
    laptop.queue()
    laptop.run("upload")
    assert not hub.got and laptop.waiting == 0 and "too large to upload" in laptop.run("status")


@pytest.mark.parametrize("gone", ["transcript", "project"])
def test_a_refusal_is_forgotten_with_its_session_or_project(laptop: Laptop, hub: PipesHub, gone: str) -> None:
    hub.answers = [TOO_LARGE]
    laptop.queue()
    laptop.run("upload")
    if gone == "transcript":
        laptop.session.unlink()
    else:
        laptop.env["CLAUDE_PLUGIN_OPTION_PROJECTS"] = "/somewhere/else"
    days_pass(laptop)
    laptop.run("upload")
    assert len(hub.got) == 1 and laptop.waiting == 0 and "Not uploaded" not in laptop.run("status")


def test_the_hook_starts_the_uploader_for_a_refused_session(laptop: Laptop, hub: PipesHub, monkeypatch: pytest.MonkeyPatch) -> None:
    hub.answers = [TOO_LARGE]
    laptop.queue()
    laptop.run("upload")
    module, started = plugin(), []
    monkeypatch.setattr(module, "start_uploader", lambda: started.append(1))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name": "SessionStart"}'))
    module.hook(laptop.data)
    assert started == [1]


def test_only_chosen_projects_are_queued(laptop: Laptop) -> None:
    stop = json.dumps({"hook_event_name": "Stop", "transcript_path": str(laptop.session), "cwd": str(laptop.project)})
    laptop.data.mkdir()
    (laptop.data / "upload.lock").touch()  # an uploader is running: the hook's own exits at once
    for projects in ("", str(laptop.project) + "-other", "/somewhere/else"):
        laptop.env["CLAUDE_PLUGIN_OPTION_PROJECTS"] = projects
        laptop.run("hook", stdin=stop)
        assert laptop.waiting == 0, projects
    laptop.env["CLAUDE_PLUGIN_OPTION_PROJECTS"] = f"/somewhere/else, {laptop.project}"
    laptop.run("hook", stdin=stop)
    assert laptop.waiting == 1


def test_a_project_taken_out_after_queueing_is_not_sent(laptop: Laptop, hub: PipesHub) -> None:
    for projects in ("", "/somewhere/else"):
        laptop.queue()
        laptop.env["CLAUDE_PLUGIN_OPTION_PROJECTS"] = projects
        laptop.run("upload")
        assert not hub.got and laptop.waiting == 0, projects


@pytest.mark.parametrize("setting", ["CLAUDE_PLUGIN_OPTION_SERVER_URL", "CLAUDE_PLUGIN_OPTION_API_TOKEN"])
def test_another_server_or_person_gets_the_session_too(laptop: Laptop, hub: PipesHub, setting: str) -> None:
    laptop.queue()
    laptop.run("upload")
    laptop.env[setting] = hub.url.replace("127.0.0.1", "localhost") if setting.endswith("URL") else "tok2"
    for _ in range(2):
        laptop.queue()
        laptop.run("upload")
    assert len(hub.got) == 2
    assert "tok" not in "".join(p.read_text() for p in (laptop.data / "sent").iterdir())


@pytest.mark.parametrize("address,sent", [
    ("https://pipeshub.example.com", True), ("http://localhost:3000", True), ("http://127.0.0.1:3000", True), ("http://[::1]:3000", True),
    ("http://pipeshub.example.com", False), ("http://10.0.0.5:3000", False), ("http://localhost.example.com", False),
    ("http://localhost@example.com", False), ("ftp://localhost", False), ("http://[bad", False), ("", False),
])
def test_only_https_or_this_computer_is_sent_to(address: str, sent: bool) -> None:
    assert (plugin().address_problem(address) == "") == sent


def test_a_plain_http_address_sends_nothing_and_says_why(laptop: Laptop, hub: PipesHub) -> None:
    laptop.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = "http://pipeshub.example.com"
    laptop.queue()
    laptop.run("upload")
    assert not hub.got and laptop.waiting == 1 and "https://" in laptop.run("status")


def test_pause_stops_new_sessions(laptop: Laptop) -> None:
    laptop.run("pause")
    laptop.run("hook", stdin=json.dumps({"hook_event_name": "Stop", "transcript_path": str(laptop.session)}))
    assert laptop.waiting == 0 and "Paused" in laptop.run("status")


def test_the_hook_is_silent_whatever_it_is_given(laptop: Laptop) -> None:
    for stdin in ("", "[]", '{"transcript_path": "/gone.jsonl"}'):
        assert laptop.run("hook", stdin=stdin) == ""


def test_import_queues_what_is_already_there(laptop: Laptop) -> None:
    assert "Queued 1" in laptop.run("import", "--projects", str(laptop.project))
    assert "nothing was queued" in laptop.run("import", "--projects", "")


@pytest.mark.parametrize("command", [
    "cat .env", "cd /x && head -5 a.py", "ls; tail -n 3 log.txt", "cat a.py | grep key", "sudo cat /etc/hosts", "LC_ALL=C grep -rn key src",
    "sed -n 1,20p a.py", "cat a.py 2>/dev/null", "for f in *.py; do cat $f; done", "# look\ncat a.py", "timeout 5 /bin/cat a", "echo 'it\ncat .env",
    "cat > a.sh <<'EOF'\necho hi\nEOF\ncat .env", "(cat .env)", "Get-Content .env", "cat \\\n .env",
    "env -i cat a", "sudo -u root cat a", "sudo -uroot cat a", "sudo -nu root cat a", "sudo --user root cat a", "sudo --user=root cat a", "nice -n 5 cat a",
    "nice -5 cat a", "timeout -k 5 10 cat a", "timeout --signal KILL 10 cat a", "/usr/bin/env A=b cat a", "sudo -E env -u X nice cat a", "env -- cat a",
])
def test_a_command_that_shows_a_file(command: str) -> None:
    assert plugin().shows_a_file(command)


@pytest.mark.parametrize("command", [
    "npm test | tail -20", "pytest -q 2>&1 | grep FAILED", "cat > a.py <<'EOF'\ncat .env\nEOF\npytest", "echo x > a; git status", "sed -i s/a/b/ a.py && pytest",
    "git commit -m \"$(cat <<'EOF'\nfix: cat\nEOF\n)\"", "V=$(cat version) && make", "echo 'a; cat b'", "cat a b > c && make", "category list", "", "git log --grep cat",
    "command -v cat", "sudo -u cat whoami", "nice -n 5 make", "timeout 10 make", "env", "sudo", "timeout",
])
def test_a_command_that_shows_something_else(command: str) -> None:
    assert not plugin().shows_a_file(command)
