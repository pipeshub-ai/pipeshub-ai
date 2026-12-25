"""A file link works for at most one hour: what the Python services sign, decoded offline or read from the call."""
import ast
import logging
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


_UNITS = {"days": 86400, "hours": 3600, "minutes": 60, "seconds": 1, "weeks": 604800}


def _is_now(node: ast.AST) -> bool:
    """``datetime.now(...)``, ``datetime.utcnow()`` or ``time.time()``: the moment the link's time is counted from."""
    return isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-2:] in (
        ["datetime", "now"], ["datetime", "utcnow"], ["time", "time"],
    )


def _constant(node: ast.AST, names: dict[str, ast.AST]) -> float | None:
    """Seconds of a literal, a module constant, a timedelta, and their sums and products; ``now + x`` counts x.

    None for anything else, any part of it included: what cannot be read is refused."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id in names:
        return _constant(names[node.id], {k: v for k, v in names.items() if k != node.id})
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
        adding = isinstance(node.op, ast.Add)
        left, right = (
            0.0 if adding and _is_now(part) else _constant(part, names) for part in (node.left, node.right)
        )
        if left is None or right is None:
            return None
        return left + right if adding else left * right
    if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "timedelta":
        if node.args or not node.keywords or any(k.arg not in _UNITS for k in node.keywords):
            return None
        parts = [(_constant(k.value, names), _UNITS[k.arg]) for k in node.keywords]
        return sum(v * u for v, u in parts) if all(v is not None for v, _ in parts) else None
    return None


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
    names = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    found, calls = _calls_and_defaults(tree)
    wrong = []
    for line, signer, value, argument in found:
        seconds = None if value is None else _constant(value, names)
        if seconds is None or seconds > HOUR:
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
    ],
)
def test_the_check_adds_both_sides_and_refuses_what_it_cannot_read(lifetime: str) -> None:
    assert _too_long(f"HOUR_ = 3600\ns.generate_blob_sas(expiry={lifetime})")[0] != []


@pytest.mark.parametrize(
    "lifetime",
    ["1800 + 1800", "HALF + HALF", "datetime.now(timezone.utc) + timedelta(hours=1)", "datetime.utcnow() + timedelta(minutes=30)"],
)
def test_the_check_lets_up_to_an_hour_through(lifetime: str) -> None:
    assert _too_long(f"HALF = 1800\ns.generate_blob_sas(expiry={lifetime})")[0] == []


def test_a_snowflake_stage_link_is_signed_in_one_place() -> None:
    """``GET_PRESIGNED_URL`` is SQL, which the call check cannot see."""
    users = {
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if "GET_PRESIGNED_URL(" in path.read_text(encoding="utf-8")
    }
    assert users == {"connectors/sources/snowflake/data_fetcher.py", "sources/external/snowflake/snowflake_.py"}
