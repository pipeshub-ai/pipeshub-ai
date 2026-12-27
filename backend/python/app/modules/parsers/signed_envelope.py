"""The file inside a signed envelope (.p7m).

A .p7m file is CMS SignedData (RFC 5652; CAdES in the EU): another file with a signature around it. The indexer
reads the file it holds. The signature is not checked: whether it is valid says nothing about what the document
says, and a search index makes no claim about who signed.
"""
from __future__ import annotations

import binascii
import email
import re

from asn1crypto import cms, pem

_MAX_DEPTH = 8  # a file signed again holds another envelope
_SMIME_TYPES = ("application/pkcs7-mime", "application/x-pkcs7-mime")


def _der(data: bytes, *, named: bool) -> bytes | None:
    """The envelope's DER bytes, whichever way the signing tool wrote them. Decided from the first bytes alone: DER
    comes first, so text inside the signed file is never taken for the wrapping. The mail and bare base64 forms are
    read only for a file its name calls an envelope (*named*): a held file is another envelope only when its
    bytes say so beyond doubt, and is not decoded whole to learn that it is not."""
    head = data[:256].lstrip()
    if head[:1] == b"\x30":
        return data
    if head.startswith(b"-----BEGIN"):
        return pem.unarmor(data)[2]
    if not named:
        return None
    if re.match(rb"[\w-]+:", head):  # S/MIME: mail headers, a blank line, then the envelope as the body
        message = email.message_from_bytes(data)
        return message.get_payload(decode=True) if message.get_content_type() in _SMIME_TYPES else None
    if re.fullmatch(rb"[A-Za-z0-9+/=\s]+", head):  # some signing tools write the envelope as bare base64
        return binascii.a2b_base64(data)
    return None


def _held(data: bytes, *, named: bool = False) -> bytes | None:
    try:
        if (der := _der(data, named=named)) is None:
            return None
        info = cms.ContentInfo.load(der)
        if info["content_type"].native != "signed_data":
            return None
        return info["content"]["encap_content_info"]["content"].native
    except (ValueError, TypeError, KeyError):  # asn1crypto parses lazily, so a broken envelope fails on any of these reads
        return None


def signed_content(data: bytes) -> bytes | None:
    """The file *data* holds, through every envelope around it. None when it holds none: a signature kept apart from
    its file, an encrypted envelope, or bytes that are no envelope at all."""
    content = _held(data, named=True)
    for _ in range(_MAX_DEPTH):
        if content is None or (inner := _held(content)) is None:
            break
        content = inner
    return content or None
