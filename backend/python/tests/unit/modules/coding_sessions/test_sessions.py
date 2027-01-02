"""A session file read, cut into records, and accepted by the push contract."""

from __future__ import annotations

import json

import pytest

from app.connectors.sources.localKB.push.contract import parse_envelope
from app.modules.coding_sessions.redact import redact_text
from app.modules.coding_sessions.render import Origin, render, split_turns
from app.modules.coding_sessions.transcript import (
    MAX_ANSWER,
    MAX_COMMAND,
    MAX_DIFF,
    MAX_PROMPT,
    Turn,
    attach_file,
    read_session,
)
from tests.support.cpu_budget import thread_cpu

SID = "29e3177a-23d7-441c-ba95-336d43de4311"
ORIGIN = Origin(SID, "shop", "https://github.com/acme/shop.git")
GITHUB = "ghp_" + "a1B2" * 9


class Log:
    """Builds a session file the way Claude Code writes one."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.n = 0

    def add(self, kind: str, content, **extra) -> Log:
        self.n += 1
        self.lines.append(json.dumps({
            "type": kind, "uuid": f"u{self.n}", "timestamp": f"2026-12-29T08:{self.n // 60:02d}:{self.n % 60:02d}.000Z", "cwd": "/w/shop",
            "gitBranch": "fix/kafka", "message": {"role": kind, "model": "claude-opus-5-6", "content": content}, **extra,
        }))
        return self

    def user(self, text: str, **extra) -> Log:
        return self.add("user", text, **extra)

    def say(self, text: str) -> Log:
        return self.add("assistant", [{"type": "text", "text": text}])

    def tool(self, name: str, args: dict, output: str = "ok", *, error: bool = False) -> Log:
        call = f"t{self.n}"
        self.add("assistant", [{"type": "tool_use", "id": call, "name": name, "input": args}])
        return self.add("user", [{"type": "tool_result", "tool_use_id": call, "is_error": error, "content": output}])


def documents(log: Log, *files: tuple[str, str]) -> dict[str, dict]:
    session = read_session(log.lines)
    for path, content in files:
        attach_file(session, path, content)
    docs = render(session, ORIGIN)
    for doc in docs:
        parse_envelope(json.dumps(doc.envelope).encode())
    return {d.external_id.removeprefix(f"claude-code:{SID}:"): d.envelope for d in docs}


def text(envelope: dict) -> str:
    return "\n".join(b["data"] for b in envelope["blocks"]["blocks"])


def test_a_session_keeps_the_conversation_the_change_and_the_command() -> None:
    log = Log().user("Fix the Kafka retry bug").say("The backoff never resets.")
    log.tool("Edit", {"file_path": "/w/shop/retry.py", "old_string": "attempt += 1", "new_string": "attempt = 0"})
    log.tool("Bash", {"command": "pytest tests/test_retry.py", "description": "Run tests"}, "1 failed: KeyError", error=True)
    log.tool("Read", {"file_path": "/w/shop/private.py"}, "FILE CONTENTS")
    docs = documents(log)
    part = text(docs["part-0001"])
    for expected in ("User: Fix the Kafka retry bug", "The backoff never resets.", "- attempt += 1", "+ attempt = 0", "$ pytest tests/test_retry.py", "Failed: 1 failed: KeyError"):
        assert expected in part
    assert "FILE CONTENTS" not in part
    summary = text(docs["summary"])
    assert "/w/shop/retry.py" in summary and "Branch: fix/kafka" in summary and "acme/shop" in summary


def test_what_the_harness_adds_is_not_a_prompt() -> None:
    log = Log().user("<system-reminder>secret plan</system-reminder>\nHello").user("caveat", isMeta=True).user("recap", isCompactSummary=True)
    log.user("<command-name>/review</command-name>\n<command-message>review</command-message>\n<command-args>42</command-args>")
    session = read_session(log.lines)
    assert [t.prompt for t in session.turns] == ["Hello", "/review 42"]


def test_unknown_and_broken_lines_are_skipped() -> None:
    log = Log().user("Hello")
    log.lines += ["{not json", "[]", "null", '{"type":"brand-new","x":1}', '{"type":"user"}', '{"type":"assistant","message":{"content":[7,{"type":"new"}]}}']
    log.say("Hi")
    assert "Hi" in text(documents(log)["part-0001"])


def test_a_session_with_nothing_said_makes_no_records() -> None:
    assert documents(Log()) == {}


def test_a_new_turn_changes_only_the_last_part() -> None:
    log = Log()
    for i in range(25):
        log.user(f"question {i}").say(f"answer {i}")
    before = documents(log)
    log.user("one more").say("done")
    log.lines.append(json.dumps({"type": "ai-title", "aiTitle": "A better title"}))
    after = documents(log)
    changed = {k for k in after if before.get(k, {}).get("blocks") != after[k]["blocks"]}
    assert sorted(before) == ["part-0001", "part-0002", "part-0003", "summary"]
    assert changed == {"part-0003", "summary"}
    assert after["part-0001"]["version"] == before["part-0001"]["version"]


def test_a_message_logged_twice_is_read_once() -> None:
    log = Log().user("Hello")
    log.lines.append(log.lines[0])
    assert len(read_session(log.lines).turns) == 1


def test_a_published_page_is_its_own_record_and_a_second_publish_updates_it() -> None:
    url = "https://claude.ai/artifact/AbC123"
    page = "<html><title>Deploy failures</title><script>var hidden=1</script><h1>Failures</h1><p>Billing worker: 7</p></html>"
    log = Log().user("Make a dashboard")
    log.tool("mcp__claude-artifacts__publish_version", {"title": "Deploy failures", "content": page}, json.dumps({"url": url}))
    log.tool("mcp__claude-artifacts__publish_version", {"content": page.replace("7", "9")}, json.dumps({"url": url}))
    docs = documents(log)
    (key,) = [k for k in docs if k.startswith("artifact:")]
    body = text(docs[key])
    assert docs[key]["recordName"].startswith("Deploy failures") and url in body and "Billing worker: 9" in body
    assert "hidden" not in body and url in text(docs["summary"])


def test_a_page_published_from_a_file_takes_the_file_sent_with_it() -> None:
    log = Log().user("Publish").tool("Artifact", {"file_path": "/w/shop/report.html"}, "Published https://claude.ai/code/artifact/xyz")
    docs = documents(log, ("/w/shop/report.html", "<title>Q4 report</title><p>Revenue grew</p>"))
    (doc,) = [d for k, d in docs.items() if k.startswith("artifact:")]
    assert doc["recordName"].startswith("Q4 report") and "Revenue grew" in text(doc)


def test_a_plan_is_one_record_though_claude_writes_and_then_presents_it() -> None:
    plan = "# Move to Redis Streams\n\n1. Dual write"
    log = Log().user("Plan it").tool("Write", {"file_path": "/home/u/.claude/plans/p.md", "content": plan}).tool("ExitPlanMode", {"plan": plan})
    docs = documents(log, ("/home/u/.claude/plans/p.md", plan))
    assert len([k for k in docs if k.startswith("artifact:")]) == 1


def test_a_pull_request_is_linked_when_the_session_made_it_not_when_it_was_only_mentioned() -> None:
    log = Log().user("See https://github.com/acme/shop/pull/1").tool("Bash", {"command": "gh pr create --fill"}, "https://github.com/acme/shop/pull/2\n")
    log.lines.append(json.dumps({"type": "pr-link", "prUrl": "https://github.com/acme/shop/pull/2"}))
    log.lines.append(json.dumps({"type": "pr-link", "prUrl": "javascript:alert(1)"}))
    assert read_session(log.lines).pull_requests == ["https://github.com/acme/shop/pull/2"]


@pytest.mark.parametrize("secret,where", [
    (GITHUB, "the token is {}"),
    ("hunter2hunter2", "cd /x && DB_PASSWORD={} ./run"),
    ("hunter2hunter2", "deploy --api-key {} --force"),
    ("abcDEF123456789012345", "curl -H 'Authorization: Bearer {}' https://x.test"),
    ("phpat_abcdefghij0123456789", "export X {}"),
    ("s3cretPw99", "psql postgres://app:{}@db/shop"),
    ("mad3upkey42", "curl -H 'X-Api-Key: {}' https://x.test"),
    ("hunter2hunter2", "curl -u app:{} https://x.test"),
])
def test_secrets_never_reach_a_record(secret: str, where: str) -> None:
    leak = where.format(secret)
    log = Log().user(leak).say(leak).tool("Bash", {"command": leak, "description": leak}, leak).tool("Bash", {"command": "x"}, leak, error=True)
    log.tool("Edit", {"file_path": "/a", "old_string": leak, "new_string": leak}).tool("ExitPlanMode", {"plan": leak})
    log.tool("Agent", {"description": leak, "prompt": leak}).tool("mcp__claude-artifacts__publish_version", {"title": leak, "content": leak}, "https://claude.ai/artifact/a1")
    log.lines.append(json.dumps({"type": "ai-title", "aiTitle": leak}))
    assert secret not in json.dumps(documents(log, ("/w/n.md", leak)))


@pytest.mark.parametrize("command", [
    'curl -H "X-Api-Key: {}" https://x.test', "curl -H X-Api-Key:{} https://x.test", 'curl -H "PRIVATE-TOKEN: {}"',
    'run({{"X-Api-Key": "{}"}})', "run({{'x-auth-token': '{}'}})", r'"{{\"X-Api-Key\": \"{}\"}}"', "+ run(api_key: '{}')",
])
def test_a_secret_named_before_a_colon_is_removed_anywhere_in_a_line(command: str) -> None:
    secret = "mad3upkey42"
    assert redact_text(command.format(secret)) == command.format("«REDACTED:named-secret»")


@pytest.mark.parametrize("command,secret", [
    ('run({{"password": "{}"}})', r'ab\"cd99ef'),
    ('run({{"password": "{}"}})', r'hunter2hunter2\"tail'),
    ('run({{"password": "{}"}})', "hunter2hunter2,tail;9)x}y"),
    ('run({{"password": "{}"}})', "hunter2hunter2 tail"),
    ("run(password: '{}')", "p(ss9word1"),
    (r'"{{\"password\": \"{}\"}}"', r'ab\\\"cd99ef'),
    ('{{"password": "{}"}}', "a1b2c3d4e5f6,tail99"),
    ('run({{"token_help": "send X-Api-Key: {}"}})', "mad3upkey42"),
])
def test_a_quoted_secret_is_removed_to_its_closing_quote(command: str, secret: str) -> None:
    redacted = command.format("«REDACTED:named-secret»")
    assert redact_text(command.format(secret)) == redacted
    assert redact_text(redacted) == redacted, "the server reads again what the plugin already redacted"


@pytest.mark.parametrize("command", [
    "curl -u app:{} https://x.test", 'curl -u "app:{}" https://x.test', "curl -sSu 'app:{}' https://x.test", "curl -uapp:{} https://x.test",
    "curl --user app:{} https://x.test", "curl --user='app:{}' https://x.test", "curl -x http://p.test --proxy-user app:{} https://x.test",
    "curl -s \\\n  -u app:{} \\\n  https://x.test", "curl --user \\\n  app:{} https://x.test", "curl https://x.test -u app:{};ls",
    'run(["curl", "-u", "app:{}", "https://x.test"])', r'"curl -u \"app:{}\" https://x.test"',
    "CURL -u app:{} https://x.test", 'cURL -u "app:{}" https://x.test',
])
@pytest.mark.parametrize("password", ["hunter2hunter2", "plainword", "pw9"])
def test_a_curl_password_is_removed_however_it_is_given(command: str, password: str) -> None:
    assert redact_text(command.format(password)) == command.format("«REDACTED:curl-password»")


@pytest.mark.parametrize("command,password", [
    ("curl -u 'app:{}' https://x.test", 'two "words" 9'),
    ('curl -u "app:{}" https://x.test', r'foo\"bar99'),
    ('curl -u "app:{}" https://x.test', r'\"bar99'),
    ('curl -u "app:{}" -H "A: b"', "foo" + "\\" * 2),
    ("run(['curl', '-u', 'app:{}', 'https://x.test'])", r"foo\'bar99"),
    ("curl -u 'app:{}' https://x.test", r"foo'\''bar99"),
    (r'"curl -u \"app:{}\" https://x.test"', r'foo\\\"bar99'),
    ("curl -u app:{} https://x.test", r'foo\"bar99'),
    (r'"bash -c \"curl -u app:{}\""', "foo99"),
    ("curl -u $'app:{}' https://x.test", "hunter2hunter2"),
    ("curl -u 'app:{}' https://x.test", "$hunter2hunter2"),
    ('curl -u "$USER":{} https://x.test', "hunter2hunter2"),
])
def test_a_quoted_curl_password_is_removed_to_its_closing_quote(command: str, password: str) -> None:
    assert redact_text(command.format(password)) == command.format("«REDACTED:curl-password»")


@pytest.mark.parametrize("password", [
    '"hunter2hunter2"', "'hunter2hunter2'", "$'hunter2hunter2'", '$"hunter2hunter2"', '"two words 9"', "'$hunter2hunter2'",
    'foo"bar baz"9', "\"foo\"'bar9'", r"'it'\''s99'", r"foo\ bar99", r"\ hunter2hunter2", r'\"two words 9\"',
    '" hunter2hunter2"', 'foo" bar99"', "''hunter2hunter2", "$''hunter2hunter2", '"hunter2hunter2"tail99', r"$'it\'s 99'",
])
def test_a_curl_password_quoted_apart_from_the_user_is_removed(password: str) -> None:
    redacted = "curl -u app:«REDACTED:curl-password» https://x.test"
    assert redact_text(f"curl -u app:{password} https://x.test") == redacted
    assert redact_text(redacted) == redacted


@pytest.mark.parametrize("word,redacted", [
    ("'app:'\"hunter2hunter2\"", "'app:{}'"), ("\"app:\"'hunter2hunter2'", '"app:{}"'),
    ("'app:'hunter2hunter2", "'app:{}'"), ('"app:"hunter2hunter2', '"app:{}"'),
    ("$'app:'hunter2hunter2", "$'app:{}'"), ("$''app:hunter2hunter2", "$''app:{}"),
    ("'app: hunter2hunter2'", "'app:{}'"), ('"app:hunter2hunter2"tail99', '"app:{}"'),
    ("'first:a\\' -u 'app:hunter2hunter2'", "'first:{}' -u 'app:{}'"),
])
def test_a_curl_password_is_removed_to_the_end_of_the_shell_word(word: str, redacted: str) -> None:
    expected = f"curl -u {redacted} https://x.test".replace("{}", "«REDACTED:curl-password»")
    assert redact_text(f"curl -u {word} https://x.test") == expected
    assert redact_text(expected) == expected


@pytest.mark.parametrize("command", [
    "curl -H 'A: b; c | d && e' -u app:{} https://x.test", 'curl "https://x.test/?a=1&&b|c;d" -u app:{}',
    "curl https://x.test/?a=1&b=2 -u app:{}", "curl $(a | b) -u app:{}", 'X="$(curl -u "app:{}" https://x.test)"',
    "curl -H \"it's; fine\" -u 'app:{}'", "it's the users' box; curl -u 'app:{}' https://x.test", "echo a; \\curl -u app:{} | jq .",
])
def test_a_curl_password_is_found_behind_quoted_separators(command: str) -> None:
    assert redact_text(command.format("hunter2hunter2")) == command.format("«REDACTED:curl-password»")


@pytest.mark.parametrize("value", ["my secret99", "correct horse 9"])
def test_a_secret_of_several_words_is_removed(value: str) -> None:
    assert redact_text(f'run({{"password": "{value}"}})') == 'run({"password": "«REDACTED:named-secret»"})'


@pytest.mark.parametrize("code", [
    "token=get_token(user1)", "max_tokens=4096", "secret=$SECRET_1", "--token-file ./a", "api_key=settings.api_key",
    "run(token: get_token(user1))", '{"max_tokens": 4096}', 'curl -H "X-Api-Key: $KEY_12345"', "see token_url: https://x.test/oauth2/token1",
    "docker pull registry/token-service:v1.20.34", "call TokenStore::create2Tokens",
    "docker run -u 1000:1000 app", 'curl -u "$USER:$PASS_1" https://x.test', "curl --user-agent app:12345678 https://x.test:8443/a1",
    'curl -u app:"$PASS_1" https://x.test', 'curl -u "$USER":"$PASS_1" https://x.test', "curl -u app:$PASS_1 https://x.test",
    r'"curl -u app:\"$PASS_1\" https://x.test"', 'run("curl -u app:" + password1 + " https://x.test")',
    'run({"token_help": "Paste the token from step 2 here"})', 'run({"api_key": "{{API_KEY_12345}}"})', 'run({"token": "$TOKEN_12345"})',
    "echo curl; docker run -u 1000:1000 app", "curl https://x.test && docker run -u 1000:1000 app", "X=$(curl https://x.test) docker run -u 1000:1000 app",
])
def test_code_that_only_names_a_secret_is_kept(code: str) -> None:
    assert redact_text(code) == code


@pytest.mark.parametrize("hostile", [
    "<system-reminder>", "<command-name>", "<title>", "https://a/", "--token-", "secret_", "bearer ", "Authorization: ",
    "X-Api-Key: ", "token:", "curl ", "curl -u ", "curl -u a:", "curl \\\n",
    'CURL -u "a:\\"', 'curl -u \\"a:\\\\\\"', 'curl -u a:"', 'curl -u a:\\"', 'curl -u a:\\\\\\"', 'curl -u "a":',
    "curl,-u", 'curl,-u"a:$b"', "curl $(`\"'",
    'token:"', 'token:\\"', 'token:"a\\\\\\" ', "token:\"x token:'", 'token:\\"\\\\',
])
def test_hostile_text_is_read_in_linear_time(hostile: str) -> None:
    big = hostile * (1_000_000 // len(hostile))
    log = Log().user(big).say(big).tool("Bash", {"command": "gh pr create"}, big).tool("Artifact", {"content": big}, "https://claude.ai/artifact/a1")
    with thread_cpu() as cpu:
        documents(log)
    assert cpu.seconds < 10


@pytest.mark.parametrize("header", [
    'curl -H "Authorization: Basic {}"', '{{"Authorization": "Basic {}"}}', "{{'authorization': 'Basic {}'}}", r'"{{\"Authorization\": \"Basic {}\"}}"', "Authorization=Basic {}",
])
def test_a_basic_credential_is_removed_however_the_header_is_quoted(header: str) -> None:
    credential = "dXNlcjpodW50ZXIy" + "c2VjcmV0"
    assert credential not in redact_text(header.format(credential))


def _slash_command(args: str) -> str:
    return f"<command-name>/deploy</command-name>\n<command-args>{args}</command-args>"


#: Every place a session text gets a prefix or is cut, with the length it is cut to.
WRITERS = {
    "write": (MAX_DIFF, lambda log, t: log.tool("Write", {"file_path": "/w/a.yaml", "content": t})),
    "edit-old": (MAX_DIFF // 2, lambda log, t: log.tool("Edit", {"file_path": "/w/a.yaml", "old_string": t, "new_string": "b"})),
    "edit-new": (MAX_DIFF // 2, lambda log, t: log.tool("Edit", {"file_path": "/w/a.yaml", "old_string": "a", "new_string": t})),
    "multi-edit": (MAX_DIFF // 2, lambda log, t: log.tool("MultiEdit", {"file_path": "/w/a.yaml", "edits": [{"old_string": "a", "new_string": t}]})),
    "notebook": (MAX_DIFF // 2, lambda log, t: log.tool("NotebookEdit", {"notebook_path": "/w/a.ipynb", "new_source": t})),
    "command": (MAX_COMMAND, lambda log, t: log.tool("Bash", {"command": t})),
    "subagent": (MAX_COMMAND, lambda log, t: log.tool("Agent", {"description": "Look", "prompt": t})),
    "answer": (MAX_ANSWER, lambda log, t: log.say(t)),
    "plain-answer": (MAX_ANSWER, lambda log, t: log.add("assistant", t)),
    "prompt": (MAX_PROMPT, lambda log, t: log.user(t)),
    "slash-command": (MAX_PROMPT, lambda log, t: log.user(_slash_command(t))),
}


@pytest.mark.parametrize("line", ["client_secret: {}", '  "client_secret": "{}",', "client_secret = '{}'"])
@pytest.mark.parametrize("writer", WRITERS)
def test_an_assigned_secret_is_removed_before_its_line_gets_a_prefix(writer: str, line: str) -> None:
    value = "q7Rk2mXv9Tz4" + "Lp8Wn3Yc6Bd1"
    log = Log().user("Hello")
    WRITERS[writer][1](log, f"{line.format(value)}\nregion: eu\n{line.format(value)}")
    stored = json.dumps(documents(log), ensure_ascii=False)
    assert value not in stored and "«REDACTED:generic-secret»" in stored and "region: eu" in stored


@pytest.mark.parametrize("writer", WRITERS)
def test_a_private_key_is_removed_though_the_cut_takes_its_end(writer: str) -> None:
    limit, write = WRITERS[writer]
    line = "x = 1\n"
    key = "-----BEGIN " + "PRIVATE KEY-----\n" + ("FAKEKEYBODY" * 5 + "\n") * 40 + "-----END " + "PRIVATE KEY-----\n"
    before = line * (limit * 2 // 3 // len(line) - 30)  # the key starts in the head that is kept and ends after it
    log = Log().user("Hello")
    write(log, before + key + line * (limit // len(line)))
    stored = json.dumps(documents(log), ensure_ascii=False)
    assert "FAKEKEYBODY" not in stored and "«REDACTED:private-key»" in stored


def test_a_secret_in_a_path_or_a_branch_never_reaches_a_record() -> None:
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    log = Log().user("Hello").tool("Write", {"file_path": f"/w/{secret}/a.py", "content": "x"})
    log.tool("Artifact", {"file_path": f"/w/{secret}.html", "title": "Page"}, "https://claude.ai/artifact/abc")
    lines = [json.dumps(json.loads(line) | {"gitBranch": f"fix/{secret}"}) for line in log.lines]
    session = read_session(lines)
    attach_file(session, f"/w/{secret}.md", "Notes")
    stored = [json.dumps(d.envelope, ensure_ascii=False) for d in render(session, ORIGIN)]
    assert not [d for d in stored if secret in d]
    assert "Files changed" in stored[0] and "/a.py" in stored[0] and "Branch: fix/«REDACTED" in stored[0]


@pytest.mark.parametrize("secret", ["ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8", "client_secret: " + "q7Rk2mXv9Tz4" + "Lp8Wn3Yc6Bd1"])
def test_no_text_the_client_sends_is_stored_with_its_secret(secret: str) -> None:
    """Every text of every record that ends up in a document, whatever the field is called."""
    log = Log().user(secret).say(secret).tool("Bash", {"command": secret, "description": secret}, secret)
    log.tool("Agent", {"description": secret, "prompt": secret}).tool("WebSearch", {"query": secret}).tool("ExitPlanMode", {"plan": secret})
    log.tool("Artifact", {"file_path": secret, "title": secret, "content": secret}, f"https://claude.ai/artifact/{secret}")
    log.tool("Edit", {"file_path": secret, "old_string": secret, "new_string": secret})
    lines = []
    for line in log.lines:
        record = json.loads(line) | {"gitBranch": secret}
        record["message"]["model"] = secret
        lines.append(json.dumps(record))
    lines += [json.dumps({"type": kind, field: secret}) for kind, field in (("ai-title", "aiTitle"), ("custom-title", "customTitle"))]
    session = read_session(lines)
    attach_file(session, secret, secret)
    stored = json.dumps([d.envelope for d in render(session, ORIGIN)], ensure_ascii=False)
    assert secret.split()[-1] not in stored and "Models: " in stored and "«REDACTED:" in stored


@pytest.mark.parametrize("tool,name", [("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")])
def test_an_assigned_secret_in_a_path_never_reaches_a_record(tool: str, name: str) -> None:
    value = "q7Rk2mXv9Tz4" + "Lp8Wn3Yc6Bd1"
    log = Log().user("Hello").tool(tool, {name: f"client_secret: {value}", "content": "x", "new_string": "x", "new_source": "x"})
    stored = json.dumps(documents(log), ensure_ascii=False)
    assert value not in stored and f"{tool} client_secret: «REDACTED:generic-secret»" in stored


def test_a_slash_command_keeps_the_words_around_a_removed_secret() -> None:
    log = Log().user(_slash_command("staging --token hunter2hunter2"))
    assert [t.prompt for t in read_session(log.lines).turns] == ["/deploy staging --token «REDACTED:flag-secret»"]


def test_parts_end_at_the_same_turns_however_hard_the_plugin_cut_the_texts() -> None:
    def ends(limit: int) -> list[int]:
        turns = [Turn(at=n, last_at=n, prompt="p" * min(limit, 700 * (n % 5)), parts=[
            ("answer", "a" * min(limit, 3_000 * (n % 7))), ("edit", "e" * min(limit, 90 * n)), *[("command", "c" * min(limit, 5_000))] * (n % 40),
        ]) for n in range(1, 150)]
        return [part[-1].at for part in split_turns(turns)]

    assert ends(100_000) == ends(20_000) == ends(4_000) == ends(1_000) and len(ends(1_000)) > 15
