"""A file link works for at most one hour: what the Python services sign, decoded offline or read from the call."""
import ast
import logging
from collections import Counter
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

HOUR = 3600
APP = Path(__file__).resolve().parents[4] / "app"


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


@pytest.mark.asyncio
async def test_gcs_link_says_one_hour() -> None:
    from google.cloud import storage
    from google.oauth2 import service_account

    from app.connectors.sources.google_cloud_storage.connector import GCSConnector
    from app.sources.external.gcs.gcs import GCSDataSource

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    creds = service_account.Credentials.from_service_account_info(
        {"type": "service_account", "client_email": "a@b.iam.gserviceaccount.com", "token_uri": "https://oauth2.googleapis.com/token",
         "private_key": pem, "project_id": "p", "private_key_id": "1"})
    source = GCSDataSource(MagicMock(get_storage_client=lambda: storage.Client(project="p", credentials=creds)))
    connector = GCSConnector.__new__(GCSConnector)
    connector.logger, connector.data_source = logging.getLogger("qa"), source
    connector._display_name = "GCS"
    record = SimpleNamespace(id="r", external_record_group_id="bucket", external_record_id="bucket/a/b.txt", record_name="b.txt")
    link = await connector.get_signed_url(record)
    assert _query(link)["X-Goog-Expires"] == str(HOUR)


@pytest.mark.asyncio
async def test_record_token_link_is_one_hour() -> None:
    from app.core.signed_url import SignedUrlConfig, SignedUrlHandler

    config_service = MagicMock(get_config=AsyncMock(return_value={"connectors": {"endpoint": "http://c"}}))
    handler = SignedUrlHandler(logging.getLogger("qa"), SignedUrlConfig(private_key="s" * 40), config_service)
    link = await handler.get_signed_url("r", "o", "u", connector="x")
    claims = jwt.decode(_query(link)["token"], "s" * 40, algorithms=["HS256"])
    assert 0 < claims["exp"] - claims["iat"] <= HOUR


def _is_now(node: ast.AST) -> bool:
    """``datetime.now(...)``, ``datetime.utcnow()`` or ``time.time()``: the moment the link's time is counted from."""
    return isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-2:] in (
        ["datetime", "now"], ["datetime", "utcnow"], ["time", "time"],
    )


Duration = int | float | timedelta


def _duration(node: ast.AST, names: dict[str, ast.AST]) -> Duration | None:
    """What a literal, a constant, a timedelta, or their sum or product is when Python runs it: worked out on the real types, so
    a timedelta rounds as it does there.

    None for anything else, any part of it included (a clock read is one): what cannot be read is refused."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.Name) and node.id in names:
        return _duration(names[node.id], {k: v for k, v in names.items() if k != node.id})
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
        left, right = _duration(node.left, names), _duration(node.right, names)
        if left is None or right is None:
            return None
        try:
            return left + right if isinstance(node.op, ast.Add) else left * right
        except (TypeError, ValueError, OverflowError):
            return None
    if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "timedelta":
        parts = {k.arg: _duration(k.value, names) for k in node.keywords}
        if node.args or not parts or None in parts or None in parts.values():
            return None
        try:
            return timedelta(**parts)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _after_now(node: ast.AST, names: dict[str, ast.AST]) -> Duration | None:
    """How long after the moment of signing ``now``, ``now + x`` or ``now + x + y`` is; None when it is not one of these."""
    if _is_now(node):
        return 0
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)):
        return None
    for moment, added in ((node.left, node.right), (node.right, node.left)):
        after, more = _after_now(moment, names), _duration(added, names)
        if after is not None and more is not None:
            return more if after == 0 else _duration_sum(after, more)
    return None


def _duration_sum(one: Duration, other: Duration) -> Duration | None:
    try:
        return one + other
    except (TypeError, OverflowError):
        return None


def _seconds(node: ast.AST, names: dict[str, ast.AST]) -> float | None:
    found = _duration(node, names)
    if found is None:
        found = _after_now(node, names)
    return found.total_seconds() if isinstance(found, timedelta) else found


def _constants(tree: ast.Module) -> dict[str, ast.AST]:
    """Module names bound once in the whole file. One bound again anywhere, a function's own included, is left out: which
    value a call sees depends on when it runs."""
    bound = Counter(
        n.id if isinstance(n, ast.Name) else n.arg if isinstance(n, ast.arg) else n.asname or n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.arg, ast.alias)) or (isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load))
    )
    return {
        t.id: n.value
        for n in tree.body if isinstance(n, ast.Assign)
        for t in n.targets if isinstance(t, ast.Name) and bound[t.id] == 1
    }


# Signing calls, ours and the vendor SDKs'. Each must state how long its link lasts: an unstated or unreadable
# lifetime fails, as the vendor's default is not ours to rely on.
SIGNERS = {
    "generate_signed_url", "generate_presigned_url", "generate_presigned_post",
    "generate_blob_sas_url", "generate_file_sas_url", "generate_container_sas_url", "generate_account_sas_url",
    "generate_share_sas_url", "generate_user_delegation_sas_url",
    "generate_blob_sas", "generate_file_sas", "generate_container_sas", "generate_account_sas", "generate_share_sas",
}
# Ours, whose own default is at most an hour: checked only when a lifetime is passed.
WITH_A_DEFAULT = {"get_download_url", "presigned_url"}
LIFETIMES = {"expiration", "ExpiresIn", "expires_in", "expiry", "expiration_seconds", "expiration_s"}


def _calls_and_defaults(tree: ast.Module) -> tuple[list[tuple[int, str, ast.expr | None, str | None]], int]:
    """``(line, signer, lifetime, argument)`` for each signing call and each stated default of one of ours."""
    found: list[tuple[int, str, ast.expr | None, str | None]] = []
    calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name not in SIGNERS | WITH_A_DEFAULT:
                continue
            stated = [k for k in node.keywords if k.arg in LIFETIMES]
            calls += bool(stated)
            found += [(node.lineno, name, k.value, k.arg) for k in stated]
            if not stated and name in SIGNERS:
                found.append((node.lineno, name, None, None))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in WITH_A_DEFAULT:
            positional = node.args.posonlyargs + node.args.args
            pairs = list(zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults, strict=True))
            pairs += list(zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True))
            found += [
                (node.lineno, node.name, default, arg.arg)
                for arg, default in pairs
                if arg.arg in LIFETIMES and default is not None
                and not (isinstance(default, ast.Constant) and default.value is None)
            ]
    return found, calls


def _too_long(source: str) -> tuple[list[str], int]:
    tree = ast.parse(source)
    names = _constants(tree)
    found, calls = _calls_and_defaults(tree)
    wrong = []
    for line, signer, value, argument in found:
        seconds = None if value is None else _seconds(value, names)
        # Not "seconds > HOUR", which is false for NaN too.
        if seconds is None or not seconds <= HOUR:
            stated = "no lifetime" if value is None else f"{argument}={ast.unparse(value)}"
            wrong.append(f"{line} {signer}: {stated}")
    return wrong, calls


def test_no_caller_signs_a_file_link_for_more_than_an_hour() -> None:
    """Every call outside the SDK wrappers (``app/sources``) that signs a link states at most an hour."""
    seen, wrong = 0, []
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        if rel.startswith("sources/"):
            continue
        text = path.read_text(encoding="utf-8")
        if not any(name in text for name in SIGNERS | WITH_A_DEFAULT):
            continue
        found, calls = _too_long(text)
        seen += calls
        wrong += [f"{rel}:{problem}" for problem in found]
    assert wrong == []
    assert seen >= 6


@pytest.mark.parametrize(
    "source",
    [
        "s.generate_signed_url(expiration=86400)",
        "s.generate_presigned_url('get_object', ExpiresIn=HOURS * 3600)\nHOURS = 24",
        "s.generate_presigned_url('get_object', Params=p)",
        "s.generate_blob_sas_url(c, b, expiry=datetime.now(timezone.utc) + timedelta(days=1))",
        "s.generate_signed_url(expiration=configured_lifetime())",
        "generate_blob_sas(account, container, blob, permission='r', expiry=later)",
        "f.presigned_url(d, s, t, p, expiration_s=7200)",
        "async def presigned_url(self, path, expiration_s=7200): ...",
    ],
)
def test_the_check_catches_a_longer_or_unstated_lifetime(source: str) -> None:
    assert _too_long(source)[0] != []


@pytest.mark.parametrize(
    "lifetime",
    [
        "3600 + 300",
        "HOUR_ + 300",
        "300 + HOUR_",
        "60 * 60 + 1",
        "1800 + (1200 + 900)",
        "configured() + 60",
        "60 + configured()",
        "datetime.now(timezone.utc) + timedelta(hours=1) + timedelta(seconds=1)",
        "timedelta(minutes=59) + timedelta(minutes=2)",
        "timedelta(1)",
        "timedelta(hours=1, **more)",
        # A clock read inside the duration makes it the whole epoch.
        "timedelta(seconds=3600 + time.time())",
        "timedelta(seconds=time.time() + 3600)",
        "time.time() + time.time()",
        "datetime.now(timezone.utc) + timedelta(seconds=time.time())",
        # Rounded to 4 microseconds first, so 3600.000004 seconds.
        "timedelta(seconds=0.0000035) * 900000001",
        "timedelta(hours=1) + 60",
        "1e999 * 0",
    ],
)
def test_the_check_adds_both_sides_and_refuses_what_it_cannot_read(lifetime: str) -> None:
    assert _too_long(f"HOUR_ = 3600\ns.generate_blob_sas(expiry={lifetime})")[0] != []


@pytest.mark.parametrize(
    "lifetime",
    ["1800 + 1800", "HALF + HALF", "datetime.now(timezone.utc) + timedelta(hours=1)", "datetime.utcnow() + timedelta(minutes=30)",
     "timedelta(minutes=30) + datetime.now(timezone.utc) + timedelta(minutes=30)", "time.time() + HALF * 2"],
)
def test_the_check_lets_up_to_an_hour_through(lifetime: str) -> None:
    assert _too_long(f"HALF = 1800\ns.generate_blob_sas(expiry={lifetime})")[0] == []


@pytest.mark.parametrize(
    "source",
    [
        "LIFE = 7200\ns.generate_signed_url(expiration=LIFE)\nLIFE = 60",
        "LIFE = 60\nLIFE += 7200\ns.generate_signed_url(expiration=LIFE)",
        "LIFE = 60\ndef f():\n    LIFE = 7200\n    s.generate_signed_url(expiration=LIFE)",
        "LIFE = 60\ndef f(LIFE):\n    s.generate_signed_url(expiration=LIFE)",
        "LIFE = 60\nfrom settings import DAY as LIFE\ns.generate_signed_url(expiration=LIFE)",
        "LIFE = 60\nfor LIFE in (7200,):\n    s.generate_signed_url(expiration=LIFE)",
    ],
)
def test_the_check_refuses_a_name_bound_more_than_once(source: str) -> None:
    assert _too_long(source)[0] != []


def test_a_snowflake_stage_link_is_signed_in_one_place() -> None:
    """``GET_PRESIGNED_URL`` is SQL, which the call check cannot see."""
    users = {
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if "GET_PRESIGNED_URL(" in path.read_text(encoding="utf-8")
    }
    assert users == {"connectors/sources/snowflake/data_fetcher.py", "sources/external/snowflake/snowflake_.py"}
