"""The OAuth test helper reads a stored connector config in both forms the app writes (no live services).

Since #6669 the app keeps an encrypted config as its own text (iv:ciphertext:tag); entries written before
hold it JSON-encoded. The helper refused the new form as "not valid JSON", which failed every sign-in test.
"""

from __future__ import annotations

import json

import pytest
from helper.oauth_token_helper import _stored_ciphertext

CIPHERTEXT = "a1b2:c3d4:e5f6"


@pytest.mark.parametrize("raw", [CIPHERTEXT.encode(), json.dumps(CIPHERTEXT).encode()], ids=["text", "json"])
def test_both_stored_forms_give_the_ciphertext(raw: bytes) -> None:
    assert _stored_ciphertext(raw, "Redis", "c1") == CIPHERTEXT


@pytest.mark.parametrize("raw", [b"\xff\xfe", json.dumps({"auth": {}}).encode()], ids=["not-text", "not-encrypted"])
def test_anything_else_is_refused_rather_than_overwritten(raw: bytes) -> None:
    with pytest.raises(RuntimeError, match="Aborting to prevent data loss"):
        _stored_ciphertext(raw, "Redis", "c1")
