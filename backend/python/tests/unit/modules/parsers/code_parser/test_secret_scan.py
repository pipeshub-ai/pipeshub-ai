"""Credential redaction ahead of parsing, embedding and LLM calls (S-2)."""
from __future__ import annotations

import pytest

from app.modules.parsers.code_parser.file_role import (
    is_sensitive_path,
    should_index_code_file,
)
from app.modules.parsers.code_parser.secret_scan import (
    redact_secrets,
    redact_secrets_bytes,
)

# Assembled at runtime so provider secret scanners don't flag this file on push.
_PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA7Yt0aQ\n-----END RSA " + "PRIVATE KEY-----"
_GH = "gh" + "p_0123456789abcdefghijABCDEFGHIJ012345"
_GL = "gl" + "pat-a1B2c3D4e5F6g7H8i9J0"
_STRIPE = "sk" + "_live_4eC39HqLyjWDarjtT1zdp7dc"
_GOOGLE = "AI" + "zaSyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY"


@pytest.mark.parametrize(
    "text, secret, kind",
    [
        ('AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "AKIAIOSFODNN7EXAMPLE")',
         "AKIAIOSFODNN7EXAMPLE", "aws-access-key"),
        (f"token = '{_GH}'", _GH, "github-token"),
        (f"GITLAB = '{_GL}'", _GL, "gitlab-token"),
        (f'stripe.api_key = "{_STRIPE}"', _STRIPE, "stripe-key"),
        (f"key: {_GOOGLE}", _GOOGLE, "google-api-key"),
        (f"KEY = '''{_PEM}'''", "MIIEowIBAAKCAQEA7Yt0aQ", "private-key"),
        ("DATABASE_URL=postgresql://acme:s3cr3tPassw0rd@db:5432/acme", "s3cr3tPassw0rd", "url-password"),
        ('PAYMENTS_API_KEY = os.getenv("PAYMENTS_API_KEY", "CANARYSECRET-7f3a9c1e5b2d4086")',
         "CANARYSECRET-7f3a9c1e5b2d4086", "generic-secret"),
        ('export DEPLOY_TOKEN="${DEPLOY_TOKEN:-CANARYSECRET-3f6e9a2d71c08b54}"',
         "CANARYSECRET-3f6e9a2d71c08b54", "generic-secret"),
        ('db_password = "CANARYSECRET-e0d4c2b1a9f87766"', "CANARYSECRET-e0d4c2b1a9f87766", "generic-secret"),
        ('{"client_secret": "9f8e7d6c5b4a39281706f5e4"}', "9f8e7d6c5b4a39281706f5e4", "generic-secret"),
        ("JWT_SIGNING_KEY=k8Hq2Lp9Zr4Wm7Tx", "k8Hq2Lp9Zr4Wm7Tx", "generic-secret"),
    ],
)
def test_secrets_are_redacted(text: str, secret: str, kind: str) -> None:
    result = redact_secrets(text)
    assert secret not in result.text
    assert f"«REDACTED:{kind}»" in result.text
    assert kind in result.kinds


@pytest.mark.parametrize(
    "text",
    [
        'token_url="https://oauth2.googleapis.com/token",',
        'TOKEN_PATH = "/oauth2/v2.0/token"',
        "credentials = base64.b64encode(f\"{user}:{password}\".encode()).decode()",
        "client_via_token = GitHubClientViaToken(token=token,per_page=90)",
        "const resolvedCredentials = resolveS3Credentials({",
        'API_KEY_ENV = "PAYMENTS_API_KEY"',
        'password = os.environ["DB_PASSWORD"]',
        'api_key = "your-api-key-here"',
        'SECRET_KEY = "changeme-in-production-123"',
        "description='postgresql://user:password@host:5432/database'",
        "max_tokens = 4096",
        "def refresh_token(self, token: str) -> str:",
    ],
)
def test_ordinary_code_is_left_alone(text: str) -> None:
    assert redact_secrets(text).count == 0


def test_line_structure_is_preserved() -> None:
    text = 'a = 1\nJWT_SIGNING_KEY = "k8Hq2Lp9Zr4Wm7Tx"\nb = 2\n'
    assert redact_secrets(text).text.splitlines() == ["a = 1", 'JWT_SIGNING_KEY = "«REDACTED:generic-secret»"', "b = 2"]


def test_bytes_without_secrets_come_back_unchanged() -> None:
    raw = b"def f():\n    return 1\n"
    out, result = redact_secrets_bytes(raw)
    assert out is raw
    assert result.count == 0


def test_binary_content_is_not_touched() -> None:
    raw = b"\xff\xfe\x00AKIAIOSFODNN7EXAMPLE"
    out, result = redact_secrets_bytes(raw)
    assert out is raw and result.count == 0


def test_a_file_that_is_not_utf8_is_still_redacted() -> None:
    raw = b'# caf\xe9\naws_key = "AKIAIOSFODNN7EXAMPLE"\n'
    out, result = redact_secrets_bytes(raw)
    assert result.count >= 1
    assert b"AKIAIOSFODNN7EXAMPLE" not in out
    assert out.startswith(b"# caf\xe9\n"), "the other bytes are kept as they were"


@pytest.mark.parametrize(
    "path, sensitive",
    [
        (".env", True),
        ("services/api/.env.production", True),
        ("config/prod.env", True),
        (".env.example", False),
        ("deploy/certs/server.pem", True),
        ("infra/terraform/prod.tfvars", True),
        ("infra/terraform.tfstate", True),
        ("keys/id_rsa", True),
        ("keys/id_rsa.pub", False),
        ("secrets/client.p12", True),
        (".npmrc", True),
        ("credentials.json", True),
        ("app/credentials_service.py", False),
        ("src/config.env.ts", False),
        # Kubeconfigs, cloud/CLI credential files, service-account and OAuth-client downloads, custom-named SSH keys.
        (".kube/config", True),
        ("home/.kube/config", True),
        (".Kube/config", True),
        ("deploy/kubeconfig", True),
        (".kubeconfig", True),
        ("ops/admin.kubeconfig", True),
        ("ops/kubeconfig.yaml", True),
        ("kubeconfig.yml", True),
        (".docker/config.json", True),
        (".dockercfg", True),
        (".envrc", True),
        (".vault-token", True),
        (".s3cfg", True),
        ("_netrc", True),
        (".boto", True),
        (".my.cnf", True),
        ("gcloud/application_default_credentials.json", True),
        ("infra/prod.tfvars.json", True),
        ("infra/x.auto.tfvars.json", True),
        ("hdfs.keytab", True),
        ("AuthKey_ABC123.p8", True),
        ("gcp/service-account.json", True),
        ("keys/service_account.json", True),
        ("firebase/serviceAccountKey.json", True),
        ("keys/sa-key.json", True),
        ("sa_key.json", True),
        ("p-firebase-adminsdk-ab12c-0123456789.json", True),
        ("client_secret.json", True),
        ("client_secrets.json", True),
        ("client_secret_1-a.apps.googleusercontent.com.json", True),
        ("keys/id_rsa_work", True),
        ("id_ed25519_github", True),
        ("id_rsa-old", True),
        ("keys/github_rsa", True),
        ("keys/my-work_rsa", True),
        ("keys/work_ed25519", True),
        ("etc/ssh/ssh_host_ed25519_key", True),
        ("deploy_key", True),
        ("ci/deploy-key", True),
        ("deploykey", True),
        (".cargo/credentials.toml", True),
        (".terraform.d/credentials.tfrc.json", True),
        (".terraformrc", True),
        ("terraform.rc", True),
        (".gnupg/secring.gpg", True),
        (".azure/accessTokens.json", True),
        (".azure/msal_token_cache.json", True),
        (".config/gh/hosts.yml", True),
        # Near misses: the same names as source, docs, templates, public keys or another tool's file.
        ("config.json", False),
        ("app/config.json", False),
        ("docker/config.json", False),
        ("src/kube/config.go", False),
        (".kube/config.yaml.example", False),
        (".kube/cache/http/config", False),
        ("pkg/kubeconfig/kubeconfig.go", False),
        ("kubeconfig_test.go", False),
        ("docs/kubeconfig.md", False),
        ("google-services.json", False),
        ("service_account.py", False),
        ("serviceaccount.yaml", False),
        ("src/service-account-schema.json", False),
        ("client_secret.py", False),
        ("client_secret_test.go", False),
        ("client_secret.json.example", False),
        ("service-account.json.example", False),
        ("variables.tfvars.json.example", False),
        ("id_rsa_work.pub", False),
        ("id_ed25519_github.pub", False),
        ("parse_rsa.py", False),
        ("crypto/gen_rsa.go", False),
        ("include/config/CRYPTO_RSA", False),
        ("deploy_key.pub", False),
        ("deploy_keys.py", False),
        ("ssh_host_rsa_key.pub", False),
        ("ssh_host_keys", False),
        (".envrc.example", False),
        ("envrc.md", False),
        ("s3cfg.py", False),
        ("my.cnf", False),
        ("keytab.c", False),
        ("src/app.p8.lua", False),
        ("c579bf8f-6820-47a5-b2da-a11267eb8435.json", False),
        ("credentials.toml.example", False),
        ("credentials.tfrc.json.example", False),
        ("terraformrc.go", False),
        ("terraform.rc.example", False),
        (".gnupg/pubring.gpg", False),
        ("accessTokens.ts", False),
        ("msal_token_cache.py", False),
        ("ansible/hosts.yml", False),
    ],
)
def test_sensitive_paths(path: str, sensitive: bool) -> None:
    assert is_sensitive_path(path) is sensitive
    if sensitive:
        assert should_index_code_file(path)[0] is False


def test_every_token_rule_has_the_literals_that_gate_it() -> None:
    """A rule whose regex runs only when one of its literals is in the text needs a hint
    entry; one added without it would raise a KeyError on every file."""
    from app.modules.parsers.code_parser.secret_scan import _TOKEN_HINTS, _TOKEN_RULES

    assert {kind for kind, _ in _TOKEN_RULES} == set(_TOKEN_HINTS)


@pytest.mark.parametrize("text", [
    "x = 1\ny = compute(x)\n",
    "passwd_hash = h\n",
    "the ſecret is here\n",  # the long s matches `s` under IGNORECASE but is not lowered to it
])
def test_the_secret_name_shortcut_never_hides_a_match(text: str) -> None:
    from app.modules.parsers.code_parser.secret_scan import (
        _SECRET_NAME,
        _may_name_a_secret,
    )

    if _SECRET_NAME.search(text):
        assert _may_name_a_secret(text)


def test_a_removed_key_block_keeps_the_lines_after_it_where_they_were() -> None:
    """Line numbers and line links below a key block still point at the right lines of the real file."""
    text = "first = 1\n" + _PEM + "\nlast = 2\n"
    lines = redact_secrets(text).text.splitlines()
    assert len(lines) == len(text.splitlines())
    assert lines[1] == "«REDACTED:private-key»" and lines[2:4] == ["", ""] and lines[4] == "last = 2"


def test_the_largest_file_a_pushed_repository_takes_is_still_scanned() -> None:
    from app.connectors.sources.local_repo import store

    limit = store.MAX_BODY_BYTES - store.ENVELOPE_BYTES
    body = b"API_TOKEN=Zx81kq0LmP4vT7rW2yN6\n" + b"a" * (limit - 64) + b"\n"
    assert redact_secrets_bytes(body)[1].count == 1


def test_a_one_line_token_keeps_the_line_count() -> None:
    """Only a block that spans lines gets newlines back; a one-line token adds none."""
    text = "a = 1\nkey = 'AKIAABCDEFGHIJKLMNOP'\nb = 2\n"
    out = redact_secrets(text).text
    assert out.count("\n") == text.count("\n") and "AKIA" not in out


_JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"
_OPENAI = "sk-" + "proj-Ab3dEf6hIj9kLm2nOp5q" + "T3BlbkFJ" + "Zz9yXw8vUt7sRq6pOn5m"
_PGP = ("-----BEGIN PGP " + "PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\nComment: a-b\n\nlQOYBFxyz\n=abcd\n"
        "-----END PGP " + "PRIVATE KEY BLOCK-----")
_ENCRYPTED_PEM = ("-----BEGIN RSA " + "PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A1B\n\nMIIEowIBAAKC\n"
                  "-----END RSA " + "PRIVATE KEY-----")


@pytest.mark.parametrize(("text", "secret", "kind"), [
    (f"Authorization: Bearer {_JWT}", "eyJzdWIi", "jwt"),
    (f'{{"id_token":"{_JWT}"}}', "eyJzdWIi", "jwt"),
    (f"OPENAI_API_KEY={_OPENAI}", "T3BlbkFJ", "openai-key"),
    (_PGP, "lQOYBFxyz", "private-key"),
    (_ENCRYPTED_PEM, "MIIEowIBAAKC", "private-key"),
    ("-----BEGIN RSA " + "PRIVATE KEY-----\nabc\n" + _PEM, "MIIEowIBAAKCAQEA7Yt0aQ", "private-key"),
])
def test_the_linear_token_rules_still_find_their_tokens(text: str, secret: str, kind: str) -> None:
    result = redact_secrets(text)
    assert secret not in result.text and kind in result.kinds


def test_a_token_written_against_a_key_block_does_not_keep_the_block() -> None:
    """The key-block rule runs first: a token rule that also takes `-` would otherwise eat the BEGIN marker."""
    text = "token: xoxb-1234567890" + "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA7Yt0aQ\n-----END RSA PRIVATE KEY-----\n"
    result = redact_secrets(text)
    assert "MIIEowIBAAKCAQEA7Yt0aQ" not in result.text and "private-key" in result.kinds
    assert result.text.count("\n") == text.count("\n")


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_a_removed_key_block_keeps_its_line_endings(ending: str) -> None:
    """A file saved with CR-only (or CRLF) line ends keeps its line count past a removed key block."""
    text = ending.join(["first = 1", *_PEM.split("\n"), "last = 2", ""])
    out = redact_secrets(text).text
    assert "MIIEowIBAAKCAQEA7Yt0aQ" not in out
    assert out.splitlines() == ["first = 1", "«REDACTED:private-key»", "", "", "last = 2"]


def test_a_removed_key_block_with_a_lone_cr_then_a_lone_lf_keeps_both_breaks() -> None:
    """The CR and LF of two different line ends must not meet as one CRLF once the text between them is removed."""
    lines = _PEM.split("\n")
    text = "first = 1\n" + lines[0] + "\r" + lines[1] + "\n" + lines[2] + "\nlast = 2\n"
    out = redact_secrets(text).text
    assert "MIIEowIBAAKCAQEA7Yt0aQ" not in out
    assert len(out.splitlines()) == len(text.splitlines())
    assert out.splitlines()[4] == "last = 2"


def test_a_lone_cr_before_the_end_line_and_an_lf_after_it_stay_two_breaks() -> None:
    """The END line itself sits between the two line ends; removing it must not join them into one CRLF."""
    lines = _PEM.split("\n")
    text = "first = 1\n" + "\n".join(lines[:-1]) + "\r" + lines[-1] + "\nlast = 2\n"
    out = redact_secrets(text).text
    assert "MIIEowIBAAKCAQEA7Yt0aQ" not in out
    assert len(out.splitlines()) == len(text.splitlines())
    assert out.splitlines()[-1] == "last = 2"


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_utf16_and_utf32_text_with_a_byte_order_mark_is_scanned(codec: str) -> None:
    """Every text reader decodes these, so the scan reads them too and writes the result back in the same encoding."""
    import codecs

    from app.modules.parsers.code_parser.secret_scan import looks_binary
    from app.modules.parsers.text_decoding import decode_text

    bom = {"utf-16-le": codecs.BOM_UTF16_LE, "utf-16-be": codecs.BOM_UTF16_BE,
           "utf-32-le": codecs.BOM_UTF32_LE, "utf-32-be": codecs.BOM_UTF32_BE}[codec]
    text = "first = 1\n" + _PEM + "\naws_key = 'AKIAIOSFODNN7EXAMPLE'\nlast = 2\n"
    raw = bom + text.encode(codec)
    assert not looks_binary(raw)
    out, result = redact_secrets_bytes(raw)
    assert result.count == 2 and out.startswith(bom)
    read = decode_text(out)
    assert "MIIEowIBAAKCAQEA7Yt0aQ" not in read and "AKIAIOSFODNN7EXAMPLE" not in read
    assert read.splitlines()[-1] == "last = 2" and len(read.splitlines()) == len(text.splitlines())
    clean = bom + "x = 1\n".encode(codec)
    assert redact_secrets_bytes(clean)[0] is clean


def test_a_utf8_byte_order_mark_does_not_hide_a_first_line_secret() -> None:
    """The mark is kept out of the text the line-start rules read, and written back; other bytes round-trip unchanged."""
    import codecs

    raw = codecs.BOM_UTF8 + b"API_TOKEN=q8Zr2Lm7Xv4Pk9Tn3Wb6\n# caf\xe9\n"
    out, result = redact_secrets_bytes(raw)
    assert result.count == 1 and b"q8Zr2Lm7Xv4Pk9Tn3Wb6" not in out
    assert out.startswith(codecs.BOM_UTF8) and not out.startswith(codecs.BOM_UTF8 * 2)
    assert out.endswith(b"# caf\xe9\n")
