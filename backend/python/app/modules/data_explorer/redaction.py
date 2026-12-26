"""What the explorer never shows: secrets, whatever field they sit in, and the bulk of large values.

Applied to every document, edge and value before it leaves the server. A key that names a secret hides its whole value; a string that
looks like a token, key or long encoded blob is hidden wherever it is. A string holding a JSON object or array (how Neo4j stores nested
fields) is read as that object, so a secret nested in it is hidden too. Embeddings are summarised and long text is cut.
"""
from __future__ import annotations

import json
import re
from typing import Any

REDACTED = "[redacted]"
_SECRET_KEY = re.compile(
    r"pass(word|phrase|wd)?$|secret|token|api_?key|credential|private_?key|access_?key|cookie|signature|encrypted|"
    r"^auth(orization)?$|^(salt|otp|pin|totp|hash|hmac|session_?key|bearer)$",
    re.IGNORECASE,
)
_JWT = re.compile(r"^eyJ[\w-]{4,}\.[\w-]{4,}\.[\w-]*$")
_BLOB = re.compile(r"^[A-Za-z0-9+/=_-]+$")
MAX_STRING = 4000
MAX_LIST = 200
MAX_DEPTH = 12
VECTOR_PREVIEW = 8


def _normalised_key(key: str) -> str:
    return re.sub(r"[-\s]", "_", key)


def secret_key(key: str) -> bool:
    return bool(_SECRET_KEY.search(_normalised_key(key)))


def secret_value(value: str) -> bool:
    if "-----BEGIN" in value or _JWT.match(value):
        return True
    return len(value) >= 64 and bool(_BLOB.match(value)) and (len(value) >= 100 or any(c in value for c in "+/="))


def _too_big_json(value: str) -> bool:
    """A string that looks like a JSON object or array but is too big to parse: shown whole it could carry a secret."""
    text = value.strip()
    return bool(text) and text[0] in "{[" and len(text) > MAX_STRING * 25


def _json_container(value: str) -> dict | list | None:
    """The object or array a string holds as JSON (Neo4j's nested fields), else None."""
    text = value.strip()
    if not text or text[0] not in "{[" or len(text) > MAX_STRING * 25:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def hides_secret(value: Any) -> bool:  # noqa: ANN401
    """Whether showing `value` would mask any part of it: a search must not match there, or its hits would reveal what is hidden."""
    def masked(v: Any) -> bool:  # noqa: ANN401
        if v == REDACTED:
            return True
        if isinstance(v, dict):
            return any(masked(x) for x in v.values())
        if isinstance(v, list):
            return any(masked(x) for x in v)
        return False

    return masked(redact(value))


def _vector(value: list) -> bool:
    return len(value) > 32 and all(isinstance(x, float) for x in value[:64])


def redact(value: Any, *, depth: int = 0) -> Any:  # noqa: ANN401
    if depth > MAX_DEPTH:
        return "[too deep]"
    if isinstance(value, dict):
        return {k: (REDACTED if isinstance(k, str) and secret_key(k) and v not in (None, "", [], {}) else redact(v, depth=depth + 1))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if _vector(list(value)):
            return {"vector": {"dims": len(value), "preview": [round(x, 4) for x in value[:VECTOR_PREVIEW]]}}
        out = [redact(v, depth=depth + 1) for v in value[:MAX_LIST]]
        if len(value) > MAX_LIST:
            out.append(f"[+{len(value) - MAX_LIST} more]")
        return out
    if isinstance(value, str):
        if secret_value(value) or _too_big_json(value):
            return REDACTED
        nested = _json_container(value)
        if nested is not None:
            return redact(nested, depth=depth + 1)
        return value if len(value) <= MAX_STRING else f"{value[:MAX_STRING]}… [+{len(value) - MAX_STRING} chars]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)
