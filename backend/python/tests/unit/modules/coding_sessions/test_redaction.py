"""Secrets after a name and a colon, and the password given to curl, are removed from session text."""
from __future__ import annotations

import pytest

from app.modules.coding_sessions.redact import redact_text
from tests.support.cpu_budget import thread_cpu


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
    "X-Api-Key: ", "token:", "curl ", "curl -u ", "curl -u a:", "curl \\\n",
    'CURL -u "a:\\"', 'curl -u \\"a:\\\\\\"', 'curl -u a:"', 'curl -u a:\\"', 'curl -u a:\\\\\\"', 'curl -u "a":',
    "curl,-u", 'curl,-u"a:$b"', "curl $(`\"'",
    'token:"', 'token:\\"', 'token:"a\\\\\\" ', "token:\"x token:'", 'token:\\"\\\\',
])
def test_hostile_text_is_read_in_linear_time(hostile: str) -> None:
    with thread_cpu() as cpu:
        redact_text(hostile * (1_000_000 // len(hostile)))
    assert cpu.seconds < 10
