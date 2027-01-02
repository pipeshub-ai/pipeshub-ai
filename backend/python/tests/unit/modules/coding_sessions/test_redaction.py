"""Secrets after a name and a colon, and what curl is given, are removed from session text however they are written."""
from __future__ import annotations

import json
import random
import re
from typing import TYPE_CHECKING

import pytest

from app.modules.coding_sessions import redact
from app.modules.coding_sessions.redact import redact_text
from tests.support.cpu_budget import thread_cpu

if TYPE_CHECKING:
    from collections.abc import Iterator

SECRET = "hunter2hunter2"


@pytest.mark.parametrize("command", [
    'curl -H "X-Api-Key: {}" https://x.test', "curl -H X-Api-Key:{} https://x.test", 'curl -H "PRIVATE-TOKEN: {}"',
    'run({{"X-Api-Key": "{}"}})', "run({{'x-auth-token': '{}'}})", r'"{{\"X-Api-Key\": \"{}\"}}"', "+ run(api_key: '{}')",
])
def test_a_secret_named_before_a_colon_is_removed_anywhere_in_a_line(command: str) -> None:
    redacted = command.format("«REDACTED:named-secret»")
    assert redact_text(command.format("mad3upkey42")) == redacted
    assert redact_text(redacted) == redacted, "the server reads again what the plugin already redacted"


@pytest.mark.parametrize("command,secret", [
    ('run({{"password": "{}"}})', r'ab\"cd99ef'), ('run({{"password": "{}"}})', "hunter2hunter2,tail;9)x}y"), ('run({{"password": "{}"}})', "correct horse 9"),
    ("run(password: '{}')", "p(ss9word1"), (r'"{{\"password\": \"{}\"}}"', r'ab\\\"cd99ef'), ('run({{"token_help": "send X-Api-Key: {}"}})', "mad3upkey42"),
])
def test_a_quoted_secret_is_removed_to_its_closing_quote(command: str, secret: str) -> None:
    redacted = command.format("«REDACTED:named-secret»")
    assert redact_text(command.format(secret)) == redacted == redact_text(redacted)


@pytest.mark.parametrize("command", [
    "curl -u app:{} https://x.test", 'curl -u "app:{}" https://x.test', "curl -sSu 'app:{}' https://x.test", "curl -uapp:{} https://x.test",
    "curl --user app:{} https://x.test", "curl --user='app:{}' https://x.test", "curl -x http://p.test --proxy-user app:{} https://x.test",
    "curl -s \\\n  -u app:{} \\\n  https://x.test", "curl https://x.test -u app:{};ls", 'run(["curl", "-u", "app:{}", "https://x.test"])',
    r'"curl -u \"app:{}\" https://x.test"', "CURL '-u' \"$USER:{}\" https://x.test", "`curl -u app:{} https://x.test`",
])
@pytest.mark.parametrize("password", [SECRET, "plainword", "pw9"])
def test_only_the_password_of_a_plain_user_is_removed(command: str, password: str) -> None:
    redacted = command.format("«REDACTED:curl-password»")
    assert redact_text(command.format(password)) == redacted == redact_text(redacted)


@pytest.mark.parametrize("header", ["X-Api-Key: short", "Cookie: a=b; c=two words", "Private-Token: nodigits", "Authorization: Basic x1"])
def test_a_secret_header_of_curl_is_removed_whatever_its_value(header: str) -> None:
    name = header.split(":")[0]
    assert redact_text(f"curl -H '{header}' https://x.test") == f"curl -H '{name}: «REDACTED:curl-header»' https://x.test"
    assert redact_text(f"curl -H '{header}'\"more\" https://x.test") == "curl -H «REDACTED:curl-header»"


@pytest.mark.parametrize("word", [
    "app,team:{}", "app]x:{}", "'app\n:{}'", "$'app\\x3a{}'", "$'app\\U0000003a{}'", '"app user:{}"', "app\\:{}", '"$USER:{}"', "{}:",
])
def test_an_unusual_user_does_not_hide_the_password(word: str) -> None:
    for command in ("curl -u {} host", "curl --proxy-user {} https://x.test", 'curl "-u "{} host', "curl -u{} host"):
        assert SECRET not in redact_text(command.replace("{}", word.replace("{}", SECRET), 1))


@pytest.mark.parametrize("empty", ["-H Accept:", "-H X-Api-Key:", "-H ''", '-H "Accept:"', "-A ''", "-A", "-e ''", "-b ''", "-b", "-u ''", "-u", "-H Accept: -H Foo:", "--header=Accept:", "'-H' Accept:"])
def test_an_option_without_a_value_does_not_hide_the_next_one(empty: str) -> None:
    for user in ("-uapp:{}", "-u app:{}", "--user=app:{}", "'-uapp:{}'", '"-u app:a\\" {}"', "-H X-Api-Key:{}", "-HX-Api-Key:{}"):
        assert SECRET not in redact_text(f"curl {empty} {user.format(SECRET)} https://x.test")


def _patterns() -> list[tuple[re.Pattern[str], bool]]:
    """Every pattern of the module, and whether it is looked for anywhere in a text or only tried at one place."""
    found, todo = [], [(name, value) for name, value in vars(redact).items() if not name.startswith("__")]
    while todo:
        name, value = todo.pop()
        if isinstance(value, re.Pattern):
            found.append((value, name in {"_PAT", "_AUTH_HEADER", "_BEARER", "_INLINE", "_FLAG", "_COLON", "_CURL_USER", "_CURL_HEADER", "_QUOTE", "_LIKE_AN_OPTION"}))
        elif isinstance(value, (list, tuple, dict)):
            todo += [(name, inner) for inner in (value.values() if isinstance(value, dict) else value)]
    return found


def _hard_texts(length: int) -> Iterator[str]:
    """Runs of each kind of character and of pairs of them, behind what each pattern starts with."""
    kinds = [" ", "\t", "\n", "\\", '"', "'", "`", "$", "(", ")", "-", ":", "=", ",", ";", "a", "u", "1", "/", "«", "»", "[", "{"]
    starts = ["", "-u ", '"-u a:', "-u 'a", "'-H Foo:", "-H X-Api-Key: ", '"', "password: ", "token=", "--token ", "authorization: bearer ", "«REDACTED:", "$'"]
    units = [*kinds, *(a + b for a in kinds for b in (" ", "\\", '"', "-", ":", "a") if a != b), "-u ", "-u=", "-H a:", '\\"-u a:', "\\\\\\\"-", "token", "password:", "-'u'"]
    for start in starts:
        for unit in units:
            yield start + unit * (length // len(unit))


def test_every_pattern_reads_hard_texts_in_linear_time() -> None:
    """What reads a run of characters again for each of them takes seconds for one of these texts, not milliseconds."""
    texts = list(_hard_texts(6_000))
    for pattern, anywhere in _patterns():
        for text in texts:
            with thread_cpu() as cpu:
                for start in (0, 3, 3_000):
                    pattern.match(text, start)
                if anywhere:
                    for _ in pattern.finditer(text):
                        pass
            assert cpu.seconds < 0.3, (pattern.pattern, text[:30])


def test_hard_texts_are_cleaned_in_linear_time() -> None:
    for text in _hard_texts(6_000):
        with thread_cpu() as cpu:
            redact_text("curl " + text)
        assert cpu.seconds < 0.3, text[:30]


def test_a_coded_colon_is_a_colon() -> None:
    for text in ("curl -H $'X-Api-Key\\x3a {}' host", "$'password\\x3a {}'", "$'X-Api-Key\\072 {}'"):
        assert SECRET not in redact_text(text.replace("{}", SECRET))


def test_what_is_not_plain_takes_the_rest_of_the_command() -> None:
    assert redact_text("a\ncurl -s -u app:two\\ words https://x.test\nb") == "a\ncurl -s -u «REDACTED:curl-password»\nb"
    assert redact_text("curl -u 'app:two\nlines' https://x.test\nb") == "curl -u «REDACTED:curl-password»\nb"
    assert redact_text('run("curl -u a\\ b:c x")\nkept = "b"') == 'run("curl -u «REDACTED:curl-password»\nkept = "b"'


@pytest.mark.parametrize("start", ["-u 'app:x", '-u "app:', '-H "X-Api-Key: x', "-u app:$'x"])
@pytest.mark.parametrize("end", ["", "'", '"', "' x\n", '" x\n'])
def test_a_quote_open_at_the_end_of_the_line_is_followed(start: str, end: str) -> None:
    assert SECRET not in redact_text(f"don't: curl {start}\n{'y' * 5000}\n{SECRET}{end if end[:1] in start else ''}")


def _piece(rng: random.Random, part: str) -> str:
    """A part of a password as a shell word may hold it, beside text that looks like the end of something."""
    other = rng.choice(["", "", " ", "+ ", ", ", "; ", ") ", "|", "&&", "(", "#", "<", "«", "\t", "\n", "//x"])
    escaped = "\\" + rng.choice(" ;|&$()'\"")
    return rng.choice([
        part, f'"{other}{part}"', f"'{other}{part}'", f"$'{other}{part}'", escaped + part, f'"{part}\\""', f"''{part}", f"$(echo {part})", f"${{X}}{part}", f"{part}\\\n",
    ])


def test_a_password_given_to_curl_never_survives() -> None:
    """Random users, quoting, commands around it, strings around that, and lines before and after."""
    rng = random.Random(4124)
    users = ["app:", "'app:'", '"app:"', "$'app:'", '"app user:"', r"app\ user:", "$(id -un):", "`whoami`:", '"$USER":', "$(echo $(whoami)):", 'app":"', "app':'", "sk_live_1:"]
    headers = ["", "-H 'a: b; c' ", r'-H "don\"t" ', r"-H 'don'\''t' ", '-H "x: $(" ', r'-H "x: \$(" ', "-H 'C:\\' ", '-d \'{"a": "b"}\' ', '-H "d: $(date)" ', '-H "it\'s" ', r'-H a\"b ']
    options = ["-u ", "-u", "-sSu ", "--user ", "--user=", "'-u' ", '"--user" ', "-U ", "--proxy-user ", "-u \\\n ", "-'u' ", "--'user' ", "--us''er ", "-$'u' ", "-\\u ", "-sS'u' ", '"-"u ', "--use\\r="]
    places = ["curl {}", "x=$(curl {})", 'x="$(curl {})"', "a | curl {} | jq '.a'", "don't: curl {}", "`curl {}`", "curl -u a:$(curl {})"]
    for _ in range(6000):
        parts = ["".join(rng.choices("bdfghjkmpqvwxz", k=6)) + "7" for _ in range(rng.randint(1, 3))]
        text = rng.choice(places).replace("{}", rng.choice(headers) + rng.choice(options) + rng.choice(users) + "".join(_piece(rng, p) for p in parts) + " https://x.test")
        if rng.random() < 0.2 and "\n" not in text:  # not read: quotes in such a string that go on over line breaks
            text = rng.choice(['bash -c "{}"', 'run("{}" + x)']).replace("{}", text.replace("\\", "\\\\").replace('"', '\\"'))
        for _ in range(rng.randint(0, 3)):
            text = json.dumps({"c": f"line\n{text}"})
        text = rng.choice(["", "it's\n", 'say "x" (\n']) + text + rng.choice(["", "\n$(b) `c` 'd'"])
        redacted = redact_text(text)
        assert not [part for part in parts if part in redacted], text
        assert redact_text(redacted) == redacted, text


def test_a_secret_header_given_to_curl_never_survives() -> None:
    rng = random.Random(4124)
    for _ in range(3000):
        part = "".join(rng.choices("bdfghjkmpqvwxz", k=6)) + "7"
        name = rng.choice(["X-Api-Key", "Private-Token", "cookie", "Authorization"])
        word = rng.choice(["'{}: '{}", '"{}: "{}', "{}:{}", "$'{}: '{}", '"{}"\': \'{}']).format(name, _piece(rng, part))
        word = rng.choice([word, f"'{name}: {part}'", f'"{name}: two {part}"', f"{name}:{part}"])
        text = f"curl {rng.choice(['-H ', '-sSH ', '--header ', '--header=', '-H', '--proxy-header ', "-'H' ", "--head''er "])}{word} https://x.test"
        for _ in range(rng.randint(0, 3)):
            text = json.dumps({"c": text})
        redacted = redact_text(text)
        assert part not in redacted and redact_text(redacted) == redacted, text


@pytest.mark.parametrize("text,kept", [
    ('CURL_OPTS="-u app:{}"', 'CURL_OPTS="-u app:{}"'), ("CURL_OPTS='-u app:{}'", "CURL_OPTS='-u app:{}'"), ('curl "-uapp:{}" https://x.test', 'curl "-uapp:{}" https://x.test'),
    ('curl "--user=app:{}" https://x.test', 'curl "--user=app:{}" https://x.test'), ('args = ["-u app:{}", "x"]  # curl', 'args = ["-u app:{}", "x"]  # curl'),
    ('With `curl`, pass "-u user:{}" for basic auth.', 'With `curl`, pass "-u user:{}" for basic auth.'), ("curl's `-u user:{}` and don't", "curl's `-u user:{}` and don't"),
])
def test_the_quote_that_holds_an_option_and_its_value_stays(text: str, kept: str) -> None:
    after = "\nline\necho \"done\"\nlast"
    once = redact_text(text.format(SECRET) + after)
    assert once == kept.format("«REDACTED:curl-password»") + after
    assert redact_text(once) == once


def test_a_quote_that_is_never_closed_takes_ten_lines_at_most() -> None:
    lines = "\n".join(f"line {n} password: mad3upkey42" for n in range(30))
    redacted = redact_text(f"curl -u 'app:x\n{lines}")
    assert redacted.count("line") == 20 and "mad3upkey42" not in redacted


def test_a_second_cleaning_changes_nothing() -> None:
    """The plugin cleans a text and the server cleans it again."""
    rng = random.Random(4124)
    pieces = [
        "-u ", "--user ", "--user=", "-H ", "-H X-Api-Key: ", "-u app:", "curl ", '"', "'", "\\", '\\"', "`", "$(", ")", " ", ";", "a1b2c3d4", "x", "\n", ":", "=", ",", "{", "}",
        "X-Api-Key: ", "password: ", "token=", "$X", "-", "https://x.test", "«", "»", "«REDACTED:x»",
    ]
    for _ in range(30_000):
        once = redact_text("curl " + "".join(rng.choices(pieces, k=rng.randint(2, 14))))
        assert redact_text(once) == once


@pytest.mark.parametrize("unit", [
    "-u=", "-H=", "--user=", "=--user", "-u==", "=-u=", "-u=-H=", "-H x:=", "-H a: b -u ", '-u "a" ', "-u a\\ ", ",-ux", '"-u ', '\\\\\\"-\\', '-\\\\\\\\"', "-\\\\\\'", '-u a:\\"\n', "-u 'a\n", "-'u'",
])
@pytest.mark.parametrize("start", ["curl ", 'run("curl ', "curl $("])
def test_the_time_grows_with_the_length_of_the_text(start: str, unit: str) -> None:
    with thread_cpu() as cpu:
        redact_text(start + unit * (200_000 // len(unit)))
    assert cpu.seconds < 3  # 0.4 or less here; it was minutes for some of them


@pytest.mark.parametrize("code", [
    "token=get_token(user1)", "secret=$SECRET_1", "api_key=settings.api_key", "run(token: get_token(user1))", '{"max_tokens": 4096}', '{"max_tokens": 16384000, "total_tokens": 12345678}', "token_expires_at: 1767225600",
    "see token_url: https://x.test/oauth2/token1", "docker pull registry/token-service:v1.20.34", "call TokenStore::create2Tokens",
    'curl -H "X-Api-Key: $KEY_12345"', 'curl -H "Authorization: Bearer $T" https://x.test', "curl -H 'Content-Type: a/b' https://x.test",
    'curl -u "$USER:$PASS_1" https://x.test', 'curl -u app:"$PASS_1" https://x.test', "curl -u <user>:<password> https://x.test", "curl --user-agent app:12345678 https://x.test:8443/a1",
    "curl https://x.test:80 && git push -u origin main", "curl https://x.test | sort -u | head", 'x="$(curl https://x.test:80 | sort -u "$dir/a.env")"', "curl https://x.test; diff -u <(a) b:c", "curl -u app https://x.test:80", "docker run -u 1000:1000 app", 'docker run --user "$(id -u):$(id -g)" curl',
    'run({"token_help": "Paste the token from step 2 here"})', 'run({"api_key": "{{API_KEY_12345}}"})', 'run({"token": "$TOKEN_12345"})',
])
def test_what_holds_no_secret_is_kept(code: str) -> None:
    assert redact_text(code) == code


@pytest.mark.parametrize("start", ["curl ", "curl -u a:", 'curl -u "a:', '["curl","-u","a:"', "curl -H 'token: "])
@pytest.mark.parametrize("hostile", [
    "-u ", "-u a ", '-u "a', "-u \\\n", '-u a:b"\n', "-H token: ", '-H "token: a ', "--user «", "-u <a b ", "\\", '"', "'", "$(", "`", " ", ":", "a", 'token:"', 'token:"a\\\\\\" ', "X-Api-Key: ",
])
def test_hostile_text_is_read_in_linear_time(start: str, hostile: str) -> None:
    with thread_cpu() as cpu:
        redact_text(start + hostile * (400_000 // len(hostile)))
    assert cpu.seconds < 5
