"""What a Private-mode chat request to a local server carries for prompt caching and its budget.

- **The conversation salt.** A local server reuses a slot's cached prompt for any request that starts the same way,
  and how fast it answers tells the caller how much was reused. So a request could learn whether another
  conversation began with a guessed text. llama.cpp has no salt parameter, so the salt is a line in the prompt:
  ``<conversation id=SALT/>`` first in the first user message, which ends the shared prefix right after the static
  part (system prompt and tools) every conversation may share. It is added on the wire only (after every callback,
  ledger and trace has seen the request), never stored with the conversation and never logged.
- **llama.cpp's slot and cache fields:** ``id_slot`` from the slot lease, so the server never picks a slot by prompt
  similarity, and ``cache_prompt``.
- **The output limit**, lowered to the call's budget, never raised.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from functools import cache
from typing import Any, Final

SALT_HEX_CHARS: Final = 32
_SALT_LABEL: Final = b"pipeshub/ai-mode/conversation-salt/v1"
_OUTPUT_FIELDS: Final = ("max_completion_tokens", "max_tokens")


class SaltSecretMissing(RuntimeError):
    """The deployment has no ``SECRET_KEY``, so no conversation salt can be derived. Private calls are refused."""


@cache
def _salt_key() -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    from app.utils.encryption.secret_key_ring import deployment_ring

    ring = deployment_ring()
    if ring is None:
        # Never a default: a key every install shares would let anyone compute another conversation's salt.
        raise SaltSecretMissing("SECRET_KEY is not set")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=_SALT_LABEL, info=b"hmac-sha256").derive(
        ring.current.encode("utf-8")
    )


def random_salt() -> str:
    return secrets.token_hex(SALT_HEX_CHARS // 2)


def stable_salt(org_id: str, conversation_id: str, asker_id: str) -> str:
    fields = ("chat-v1", org_id, conversation_id, asker_id)
    message = "|".join(f"{len(f)}:{f}" for f in fields).encode()
    return hmac.new(_salt_key(), message, hashlib.sha256).hexdigest()[:SALT_HEX_CHARS]


def call_salt() -> str:
    """The salt for the current call, recomputed every time. Stable (so the conversation's own history stays
    cached) only for a conversation's main answer call with a bound org, conversation and person asking; every
    other call (side calls, indexing, calls with nothing bound) gets a fresh random one. Raises
    ``SaltSecretMissing`` for a stable salt without the deployment secret."""
    from app.services.model_identity.call_context import (
        current_llm_purpose,
        peek_call_context,
    )
    from harness_core.kernel.core.usage_source import MAIN_SOURCE

    ctx = peek_call_context()
    if ctx is None or not ctx.principal.is_user or current_llm_purpose() != MAIN_SOURCE:
        return random_salt()
    org, conversation, asker = ctx.principal.org_id, ctx.conversation_id, ctx.principal.subject_id
    if not (org and conversation and asker):
        return random_salt()
    return stable_salt(org, conversation, asker)


def salt_line(salt: str) -> str:
    return f"<conversation id={salt}/>\n"


def add_salt(messages: list[Any], salt: str) -> bool:
    """Put the salt line first in the first user message, in place. False when there is no user message to carry
    it; the caller then must not let the server reuse a cached prompt."""
    line = salt_line(salt)
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            messages[index] = {**message, "content": line + content}
            return True
        if isinstance(content, list):
            parts = list(content)
            first_text = next(
                (i for i, part in enumerate(parts) if isinstance(part, dict) and part.get("type") == "text"), None
            )
            if first_text is not None and isinstance(parts[first_text].get("text"), str):
                parts[first_text] = {**parts[first_text], "text": line + parts[first_text]["text"]}
            else:
                parts.insert(0, {"type": "text", "text": line})
            messages[index] = {**message, "content": parts}
            return True
        return False
    return False


def lower_output_limit(body: dict[str, Any], limit: int | None) -> None:
    """Lower every output-limit field ``body`` sets to ``limit``; set ``max_tokens`` when it sets none."""
    if limit is None:
        return
    present = [name for name in _OUTPUT_FIELDS if isinstance(body.get(name), int)]
    for name in present:
        body[name] = min(body[name], limit)
    if not present:
        body["max_tokens"] = limit


def lower_ollama_output_limit(body: dict[str, Any], limit: int | None) -> None:
    """Native Ollama (``/api/chat``) takes its output limit as ``options.num_predict``; a negative one is unlimited."""
    if limit is None:
        return
    options = body.get("options")
    options = dict(options) if isinstance(options, dict) else {}
    current = options.get("num_predict")
    has_limit = isinstance(current, int) and not isinstance(current, bool) and current >= 0
    options["num_predict"] = min(current, limit) if has_limit else limit
    body["options"] = options


def static_prefix_messages(messages: list[Any]) -> list[Any]:
    """The leading system (and developer) messages: the part every conversation shares."""
    prefix: list[Any] = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") in ("system", "developer"):
            prefix.append(message)
        else:
            break
    return prefix


def reset_for_tests() -> None:
    _salt_key.cache_clear()
