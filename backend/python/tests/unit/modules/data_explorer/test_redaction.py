"""Redaction: secrets never leave the server, whatever field they are in; big values are summarised."""
import pytest

from app.modules.data_explorer.redaction import (
    MAX_LIST,
    MAX_STRING,
    REDACTED,
    hides_secret,
    redact,
    secret_key,
    secret_value,
)


@pytest.mark.parametrize("key", ["password", "clientSecret", "client_secret", "accessToken", "refresh_token", "apiKey", "api-key",
                                 "privateKey", "credentials", "cookie", "signature", "encryptedConfig", "authorization", "auth",
                                 "salt", "otp", "hash", "AWS_ACCESS_KEY", "pageToken"])
def test_secret_keys(key: str) -> None:
    assert secret_key(key)


@pytest.mark.parametrize("key", ["name", "email", "authorId", "authored", "author", "orgId", "recordName", "contentHash",
                                 "lastRefreshedAt", "kind"])
def test_ordinary_keys(key: str) -> None:
    assert not secret_key(key)


@pytest.mark.parametrize("value", [
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "-----BEGIN PRIVATE KEY-----\nMIIE...\n-----END PRIVATE KEY-----",
    "A" * 99 + "=",
    "Zm9vYmFy" * 20,
])
def test_secret_values(value: str) -> None:
    assert secret_value(value)


@pytest.mark.parametrize("value", [
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",   # a sha256: kept, it identifies content
    "6b0dda702063d9f61705ef26", "64b7933b-3247-4feb-9f0e-7b6f1611fe42", "Quarterly plan v2.pdf", "https://example.com/a/b",
])
def test_ordinary_values(value: str) -> None:
    assert not secret_value(value)


def test_nested_secrets_are_hidden_and_the_rest_kept() -> None:
    doc = {"name": "Drive", "config": {"auth": {"clientSecret": "s3cr3t", "clientId": "abc"}, "note": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"},
           "tokens": [{"accessToken": "a"}], "empty": {"password": ""}}
    out = redact(doc)
    assert out["name"] == "Drive"
    assert out["config"]["auth"] == REDACTED                      # the whole auth object goes
    assert out["config"]["note"] == REDACTED
    assert out["tokens"] == REDACTED
    assert out["empty"]["password"] == ""                          # nothing to hide


def test_a_json_string_is_read_as_its_object_so_nested_secrets_are_hidden() -> None:
    # Neo4j keeps nested fields as JSON text: the secret inside must be hidden as in any other store.
    got = redact({"config": '{"host": "db.local", "password": "hunter2", "tls": {"privateKey": "k"}}', "note": "{not json"})
    assert got == {"config": {"host": "db.local", "password": REDACTED, "tls": {"privateKey": REDACTED}}, "note": "{not json"}
    assert redact('["a", {"apiKey": "x"}]') == ["a", {"apiKey": REDACTED}]


def test_a_json_string_too_big_to_read_is_hidden_whole() -> None:
    # Cut short instead, its opening could still show a secret.
    big = '{"password": "hunter2", "padding": "' + "x" * 100_000 + '"}'
    assert redact({"config": big}) == {"config": REDACTED}
    assert hides_secret(big)


def test_hides_secret_says_whether_showing_a_value_masks_any_of_it() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlX2hlcmU"
    assert hides_secret(jwt) and hides_secret('{"password": "x"}') and hides_secret({"a": {"token": "t"}})
    assert not hides_secret("Quarterly plan") and not hides_secret('{"host": "db"}') and not hides_secret(None)
    assert not hides_secret({"token": ""})            # an empty secret is shown as empty, nothing is masked


def test_vectors_long_text_and_long_lists_are_summarised() -> None:
    text = ("lorem ipsum " * 400)[:MAX_STRING + 10]
    out = redact({"embedding": [0.123456] * 1536, "text": text, "ids": list(range(MAX_LIST + 5)), "blob": "x" * 5000})
    assert out["embedding"] == {"vector": {"dims": 1536, "preview": [0.1235] * 8}}
    assert out["text"].endswith("[+10 chars]")
    assert out["blob"] == REDACTED              # a long run with no spaces reads as encoded data
    assert len(out["ids"]) == MAX_LIST + 1 and out["ids"][-1] == "[+5 more]"


def test_odd_values_become_text_and_depth_is_bounded() -> None:
    deep: dict = {}
    cur = deep
    for _ in range(30):
        cur["n"] = {}
        cur = cur["n"]
    assert "[too deep]" in str(redact(deep))
    assert redact({"when": object})["when"].startswith("<class")
