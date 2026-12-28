import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.services.vector_db.qdrant.config import QdrantConfig, qdrant_tls_options
from app.services.vector_db.qdrant.qdrant import QdrantService


def _ca_file(tmp_path: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "ca.crt"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


def test_off_by_default() -> None:
    assert qdrant_tls_options({}) == {}
    assert qdrant_tls_options({"QDRANT_TLS_ENABLED": "false"}) == {}


def test_on_verifies_rest_and_grpc_against_the_ca_with_a_tls_1_2_floor(tmp_path: Path) -> None:
    ca = _ca_file(tmp_path)

    options = qdrant_tls_options({"QDRANT_TLS_ENABLED": "true", "QDRANT_TLS_CA_PATH": str(ca)})

    context = options["verify"]
    assert options["https"] is True
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    assert len(context.get_ca_certs()) == 1
    assert options["grpc_options"] == {"root_certificates": ca.read_bytes()}
    assert options["check_compatibility"] is False


def test_without_a_ca_path_the_system_store_is_trusted() -> None:
    options = qdrant_tls_options({"QDRANT_TLS_ENABLED": "true"})

    assert options["verify"].verify_mode == ssl.CERT_REQUIRED
    assert options["grpc_options"] == {}


def test_a_missing_ca_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        qdrant_tls_options({"QDRANT_TLS_ENABLED": "true", "QDRANT_TLS_CA_PATH": str(tmp_path / "absent.crt")})


def test_a_misspelt_flag_is_refused() -> None:
    with pytest.raises(ValueError, match="QDRANT_TLS_ENABLED"):
        qdrant_tls_options({"QDRANT_TLS_ENABLED": "yes"})


@patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
async def test_the_client_gets_https_the_context_and_the_grpc_roots(
    client_cls: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca = _ca_file(tmp_path)
    monkeypatch.setenv("QDRANT_TLS_ENABLED", "true")
    monkeypatch.setenv("QDRANT_TLS_CA_PATH", str(ca))
    service = QdrantService(QdrantConfig(host="qdrant", port=6333, api_key="k", prefer_grpc=True))

    await service.connect()

    kwargs = client_cls.call_args.kwargs
    assert kwargs["https"] is True
    assert isinstance(kwargs["verify"], ssl.SSLContext)
    assert kwargs["check_compatibility"] is False
    assert kwargs["grpc_options"]["root_certificates"] == ca.read_bytes()
    assert kwargs["grpc_options"]["grpc.max_send_message_length"] == 64 * 1024 * 1024
    clients = client_cls.call_count
    await service.connect()
    assert client_cls.call_count == clients, "a reconnect with the same settings keeps its client"


@patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
async def test_without_tls_the_client_is_unchanged(client_cls: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QDRANT_TLS_ENABLED", raising=False)
    service = QdrantService(QdrantConfig(host="qdrant", port=6333, api_key="k", prefer_grpc=True))

    await service.connect()

    kwargs = client_cls.call_args.kwargs
    assert kwargs["https"] is False
    assert "verify" not in kwargs and "check_compatibility" not in kwargs
    assert "root_certificates" not in kwargs["grpc_options"]


@pytest.mark.parametrize("prefer_grpc", [False, True])
async def test_a_reconnect_with_the_same_settings_keeps_the_real_client(
    prefer_grpc: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real client writes its user agent into the grpc_options it is given; that write must not reach the saved
    # settings, or the next connect() sees a change and replaces a working client.
    ca = _ca_file(tmp_path)
    monkeypatch.setenv("QDRANT_TLS_ENABLED", "true")
    monkeypatch.setenv("QDRANT_TLS_CA_PATH", str(ca))
    service = QdrantService(QdrantConfig(host="qdrant", port=6333, api_key="k", prefer_grpc=prefer_grpc))

    await service.connect()
    first = service.client
    await service.connect()

    assert service.client is first
    assert "grpc.primary_user_agent" not in service._client_kwargs["grpc_options"]
    await service.disconnect()
