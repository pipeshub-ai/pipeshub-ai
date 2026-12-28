"""A signed envelope (.p7m) gives back the file it holds, in every form signing tools write one."""
from __future__ import annotations

import base64
from datetime import UTC, datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, pkcs7
from cryptography.x509.oid import NameOID

from app.modules.parsers.signed_envelope import signed_content

_DOCUMENT = b"%PDF-1.4 the document that was signed\n" * 50


def signed(data: bytes, *, detached: bool = False, encoding: Encoding = Encoding.DER) -> bytes:
    """*data* in a CMS SignedData envelope, signed with a throwaway key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test signer")])
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
        .not_valid_before(datetime(2020, 1, 1, tzinfo=UTC)).not_valid_after(datetime(2040, 1, 1, tzinfo=UTC))
        .sign(key, hashes.SHA256())
    )
    options = [pkcs7.PKCS7Options.Binary, *([pkcs7.PKCS7Options.DetachedSignature] if detached else [])]
    return pkcs7.PKCS7SignatureBuilder().set_data(data).add_signer(certificate, key, hashes.SHA256()).sign(encoding, options)


@pytest.mark.parametrize(
    "envelope",
    [
        signed(_DOCUMENT),
        signed(_DOCUMENT, encoding=Encoding.PEM),
        base64.encodebytes(signed(_DOCUMENT)),  # bare base64, with line breaks
        # Mail headers, a blank line, then base64: what `openssl smime -sign -nodetach` writes by default.
        b'MIME-Version: 1.0\nContent-Disposition: attachment; filename="smime.p7m"\n'
        b'Content-Type: application/x-pkcs7-mime; smime-type=signed-data; name="smime.p7m"\n'
        b"Content-Transfer-Encoding: base64\n\n" + base64.encodebytes(signed(_DOCUMENT)),
        signed(signed(_DOCUMENT)),  # signed again by a second person
        # The header OpenSSL writes when it streams (indefinite lengths, content in chunks), around a short document.
        bytes.fromhex("3080 06092a864886f70d010702 a080 3080 020101 3100 3080 06092a864886f70d010701 a080 2480"
                      "0403 616263 0403 646566 0000 0000 0000 3100 0000 0000 0000"),
    ],
    ids=["der", "pem", "base64", "smime", "signed-twice", "streamed"],
)
def test_the_file_inside_an_envelope_comes_back_whole(envelope: bytes) -> None:
    assert signed_content(envelope) == (b"abcdef" if envelope[:2] == b"\x30\x80" else _DOCUMENT)


@pytest.mark.parametrize(
    "data",
    [signed(_DOCUMENT, detached=True), b"", b"hello world", _DOCUMENT, b"0\x82zz", b"MIIB", signed(_DOCUMENT)[:200]],
    ids=["detached", "empty", "text", "plain-pdf", "broken-der", "broken-base64", "cut-short"],
)
def test_bytes_that_hold_no_file_give_none(data: bytes) -> None:
    assert signed_content(data) is None


@pytest.mark.parametrize(
    "document",
    [
        b"how to read a key: -----BEGIN PRIVATE KEY----- and so on",
        b"Subject: minutes\n\nof the meeting",
        b"QUJD" * 100,
        b"0 items",
        _DOCUMENT + signed(b"another file", encoding=Encoding.PEM),  # a PDF with a signed attachment kept as PEM
        base64.encodebytes(signed(b"another file")),  # a text file that is the base64 of an envelope
    ],
    ids=["pem-marker", "mail-headers", "base64-text", "der-first-byte", "pem-envelope-inside", "base64-of-an-envelope"],
)
def test_text_inside_the_signed_file_is_never_taken_for_the_wrapping(document: bytes) -> None:
    assert signed_content(signed(document)) == document
