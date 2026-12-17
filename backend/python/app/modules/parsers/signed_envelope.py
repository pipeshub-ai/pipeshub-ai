"""The file inside a signed envelope (.p7m).

A .p7m file is CMS SignedData (RFC 5652; CAdES in the EU): another file with a signature around it. The indexer
reads the file it holds. The signature is not checked: whether it is valid says nothing about what the document
says, and a search index makes no claim about who signed.
"""
from __future__ import annotations

import binascii

from asn1crypto import cms, pem

_MAX_DEPTH = 8  # a file signed again holds another envelope


def _held(data: bytes) -> bytes | None:
    try:
        if pem.detect(data):
            data = pem.unarmor(data)[2]
        elif data.lstrip()[:1] != b"\x30":  # not DER: some signing tools write the envelope as bare base64
            data = binascii.a2b_base64(data)
        info = cms.ContentInfo.load(data)
        if info["content_type"].native != "signed_data":
            return None
        return info["content"]["encap_content_info"]["content"].native
    except (ValueError, TypeError, KeyError):  # asn1crypto parses lazily, so a broken envelope fails on any of these reads
        return None


def signed_content(data: bytes) -> bytes | None:
    """The file *data* holds, through every envelope around it. None when it holds none: a signature kept apart from
    its file, an encrypted envelope, or bytes that are no envelope at all."""
    content = _held(data)
    for _ in range(_MAX_DEPTH):
        if content is None or (inner := _held(content)) is None:
            break
        content = inner
    return content or None
