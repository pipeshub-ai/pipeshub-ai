import ssl
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.services.graph_db.neo4j.neo4j_client import neo4j_tls_options


def _self_signed_ca_pem() -> bytes:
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
    return cert.public_bytes(serialization.Encoding.PEM)


def test_off_by_default() -> None:
    assert neo4j_tls_options("bolt://neo4j:7687", {}) == {}


def test_on_verifies_the_server_with_a_tls_1_2_floor() -> None:
    options = neo4j_tls_options("bolt://neo4j:7687", {"NEO4J_TLS_ENABLED": "true"})

    context = options["ssl_context"]
    assert options["encrypted"] is True
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_the_ca_bundle_is_trusted(tmp_path) -> None:
    path = tmp_path / "ca.crt"
    path.write_bytes(_self_signed_ca_pem())

    context = neo4j_tls_options("neo4j://neo4j:7687", {"NEO4J_TLS_ENABLED": "true", "NEO4J_TLS_CA_PATH": str(path)})[
        "ssl_context"
    ]

    assert len(context.get_ca_certs()) == 1


def test_verification_can_be_turned_off_explicitly() -> None:
    context = neo4j_tls_options(
        "bolt://neo4j:7687", {"NEO4J_TLS_ENABLED": "true", "NEO4J_TLS_REJECT_UNAUTHORIZED": "false"}
    )["ssl_context"]

    assert context.verify_mode == ssl.CERT_NONE


def test_a_secure_scheme_with_tls_variables_is_refused() -> None:
    with pytest.raises(ValueError, match=r"neo4j\+s://"):
        neo4j_tls_options("neo4j+s://neo4j:7687", {"NEO4J_TLS_ENABLED": "true"})


def test_a_misspelt_flag_is_refused() -> None:
    with pytest.raises(ValueError, match="NEO4J_TLS_ENABLED"):
        neo4j_tls_options("bolt://neo4j:7687", {"NEO4J_TLS_ENABLED": "yes"})
